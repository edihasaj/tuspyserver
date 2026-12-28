"""S3 (and S3-compatible) storage backend -- opt-in.

Uploads stream straight into an S3 multipart upload, so no shared filesystem
is involved and any replica can serve any chunk of any upload. Verified
against AWS semantics and OVH Object Storage.

Layout per upload id::

    <prefix><uid>          final object, created by CompleteMultipartUpload
    <prefix><uid>.info     tus info sidecar (JSON)
    <prefix><uid>.mpu      multipart UploadId, so a PATCH can resume
    <prefix><uid>.part     bytes not yet big enough to be a part (see below)

The awkward constraint is that S3 requires every part except the last to be at
least 5 MiB, while tus lets a client PATCH any number of bytes it likes. Bytes
below the threshold are therefore parked in the ``.part`` object and prepended
to the next PATCH, exactly as tusd does it. Clients whose chunk size is a
multiple of the part size never touch that path.

Every part but the last is exactly one part size long, so the upload offset
alone says which part a PATCH writes and how much of ``.part`` belongs to it.
Two things follow. A PATCH does not have to list the parts already stored,
which gets slower with every part. And a retried PATCH overwrites the parts of
the failed attempt instead of adding a second copy of them.

boto3 is synchronous, so every call runs in a thread to keep the event loop
free. Parts have their own threads; everything else uses ``asyncio.to_thread``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from concurrent.futures import ThreadPoolExecutor
from collections import OrderedDict, defaultdict
from typing import Any, AsyncContextManager, Callable, Dict, List, NamedTuple, Optional, Tuple

from tuspyserver.storage import TusStorage, TusStorageError

#: S3 rejects CompleteMultipartUpload with EntityTooSmall if any part other
#: than the last is below this. Not configurable downwards.
S3_MIN_PART_SIZE = 5 * 1024 * 1024

#: A multipart upload may have at most this many parts, which together with
#: the part size sets the largest uploadable file.
S3_MAX_PARTS = 10_000

#: Object metadata: the part size an upload was created with (on ``.mpu``) and
#: the upload offset the parked bytes run up to (on ``.part``). Objects written
#: by older versions have neither.
_META_PART_SIZE = "tus-part-size"
_META_END_OFFSET = "tus-end-offset"

#: Threads per ``S3Storage`` for writing parts, all uploads together. Separate
#: from the default executor, which is small and shared with the application.
_PART_THREADS = 32

#: Uploads whose multipart id is remembered between ``exists`` and ``commit``.
_MAX_REMEMBERED = 1024

_SAFE_UID = re.compile(r"\A[A-Za-z0-9_-]{1,128}\Z")


def _check_uid(uid: str) -> str:
    """Reject anything that could escape the key prefix (CWE-22)."""
    if not uid or not _SAFE_UID.match(uid):
        raise ValueError(f"unsafe upload id: {uid!r}")
    return uid


class _Multipart(NamedTuple):
    upload_id: str
    #: ``None`` for uploads created before the part size was recorded.
    part_size: Optional[int]


class S3Storage(TusStorage):
    """Store tus uploads as S3 multipart uploads.

    :param bucket: destination bucket, must already exist.
    :param client: a configured ``boto3`` S3 client. Passing it in keeps this
        class free of credential and endpoint handling, and lets an app reuse
        the client it already has.
    :param prefix: key prefix for every object written.
    :param part_size: bytes buffered before a part is flushed. Must be at
        least ``S3_MIN_PART_SIZE``. Larger means fewer requests but more
        memory held per in-flight upload. Uploads already in progress keep the
        size they were created with.
    :param upload_concurrency: parts of one PATCH written at the same time.
        Only matters for PATCHes larger than ``part_size``. A write to an
        object store mostly waits, so this makes large chunks faster. Give the
        client a ``max_pool_connections`` to match.
    :param lock_factory: optional ``uid -> async context manager`` providing a
        cross-process lock. Without one, PATCHes are serialized only within
        this process, which is not enough when several replicas can receive
        chunks of the same upload -- see :meth:`lock`.
    """

    def __init__(
        self,
        bucket: str,
        client: Any,
        prefix: str = "tus/",
        part_size: int = S3_MIN_PART_SIZE,
        lock_factory: Optional[Callable[[str], AsyncContextManager[None]]] = None,
        upload_concurrency: int = 4,
    ) -> None:
        if upload_concurrency < 1:
            raise ValueError("upload_concurrency must be at least 1")
        if part_size < S3_MIN_PART_SIZE:
            raise ValueError(
                f"part_size must be >= {S3_MIN_PART_SIZE} bytes (S3 minimum); got {part_size}"
            )
        self.bucket = bucket
        self.client = client
        self.prefix = prefix
        self.part_size = part_size
        self._lock_factory = lock_factory
        self.upload_concurrency = upload_concurrency
        self._part_threads = ThreadPoolExecutor(_PART_THREADS, "tus-s3-part")
        # Bytes received during the current PATCH, not yet flushed to S3.
        self._pending: Dict[str, bytearray] = defaultdict(bytearray)
        self._locks: Dict[str, asyncio.Lock] = {}
        self._multiparts: "OrderedDict[str, _Multipart]" = OrderedDict()

    # --- key helpers ----------------------------------------------------
    def _key(self, uid: str) -> str:
        return f"{self.prefix}{_check_uid(uid)}"

    def _info_key(self, uid: str) -> str:
        return f"{self._key(uid)}.info"

    def _mpu_key(self, uid: str) -> str:
        return f"{self._key(uid)}.mpu"

    def _part_key(self, uid: str) -> str:
        return f"{self._key(uid)}.part"

    def location(self, uid: str) -> str:
        return f"s3://{self.bucket}/{self._key(uid)}"

    # --- low level ------------------------------------------------------
    async def _get(self, key: str) -> Optional[bytes]:
        found = await self._get_with_metadata(key)
        return None if found is None else found[0]

    async def _get_with_metadata(self, key: str) -> Optional[Tuple[bytes, Dict]]:
        def _do() -> Optional[Tuple[bytes, Dict]]:
            try:
                resp = self.client.get_object(Bucket=self.bucket, Key=key)
                return resp["Body"].read(), resp.get("Metadata") or {}
            except self.client.exceptions.NoSuchKey:
                return None
            except Exception as exc:  # 404 surfaces as ClientError on some backends
                if _is_not_found(exc):
                    return None
                raise

        return await asyncio.to_thread(_do)

    async def _put(
        self, key: str, body: bytes, metadata: Optional[Dict[str, str]] = None
    ) -> None:
        await asyncio.to_thread(
            lambda: self.client.put_object(
                Bucket=self.bucket, Key=key, Body=body, Metadata=metadata or {}
            )
        )

    async def _delete_key(self, key: str) -> None:
        with contextlib.suppress(Exception):
            await asyncio.to_thread(
                lambda: self.client.delete_object(Bucket=self.bucket, Key=key)
            )

    async def _multipart(self, uid: str) -> Optional[_Multipart]:
        found = await self._get_with_metadata(self._mpu_key(uid))
        if not found or not found[0]:
            self._multiparts.pop(uid, None)
            return None
        raw, metadata = found
        part_size = metadata.get(_META_PART_SIZE)
        multipart = _Multipart(raw.decode(), int(part_size) if part_size else None)
        self._remember(uid, multipart)
        return multipart

    def _remember(self, uid: str, multipart: _Multipart) -> None:
        self._multiparts[uid] = multipart
        if len(self._multiparts) > _MAX_REMEMBERED:
            self._multiparts.popitem(last=False)

    async def _upload_part(
        self, uid: str, upload_id: str, number: int, body: bytes
    ) -> Dict:
        resp = await asyncio.get_running_loop().run_in_executor(
            self._part_threads,
            lambda: self.client.upload_part(
                Bucket=self.bucket,
                Key=self._key(uid),
                PartNumber=number,
                UploadId=upload_id,
                Body=body,
            )
        )
        return {"PartNumber": number, "ETag": resp["ETag"], "Size": len(body)}

    async def _tail(self, uid: str, offset: int, parked: int) -> Optional[bytes]:
        """The ``parked`` bytes before ``offset``, ``None`` if they are gone.

        A PATCH that failed halfway can leave a ``.part`` behind that runs past
        ``offset`` or belongs elsewhere. Using it as is would corrupt the upload.
        """
        found = await self._get_with_metadata(self._part_key(uid))
        if found is None:
            return None
        tail, metadata = found
        recorded = metadata.get(_META_END_OFFSET)
        start = (int(recorded) if recorded else offset) - len(tail)
        if start != offset - parked or len(tail) < parked:
            return None
        return tail[:parked]

    async def _parts(self, uid: str, upload_id: str) -> List[Dict]:
        """All parts uploaded so far. Slow for large uploads: S3 pages through
        every part, so this must not run on every PATCH."""

        def _do() -> List[Dict]:
            out: List[Dict] = []
            marker = 0
            while True:
                resp = self.client.list_parts(
                    Bucket=self.bucket,
                    Key=self._key(uid),
                    UploadId=upload_id,
                    PartNumberMarker=marker,
                )
                out.extend(resp.get("Parts", []))
                if not resp.get("IsTruncated"):
                    return out
                marker = resp["NextPartNumberMarker"]

        return await asyncio.to_thread(_do)

    # --- TusStorage -----------------------------------------------------
    async def create(self, uid: str) -> None:
        if await self._multipart(uid) is not None:
            return
        key = self._key(uid)
        resp = await asyncio.to_thread(
            lambda: self.client.create_multipart_upload(Bucket=self.bucket, Key=key)
        )
        upload_id = resp["UploadId"]
        await self._put(
            self._mpu_key(uid),
            upload_id.encode(),
            {_META_PART_SIZE: str(self.part_size)},
        )
        self._remember(uid, _Multipart(upload_id, self.part_size))

    async def _object_size(self, uid: str) -> Optional[int]:
        """Length of the finished object, ``None`` if there is none."""

        def _do() -> Optional[int]:
            try:
                return self.client.head_object(Bucket=self.bucket, Key=self._key(uid))[
                    "ContentLength"
                ]
            except Exception as exc:
                if _is_not_found(exc):
                    return None
                raise

        return await asyncio.to_thread(_do)

    async def exists(self, uid: str) -> bool:
        if await self._multipart(uid) is not None:
            return True
        return await self._object_size(uid) is not None

    async def size(self, uid: str) -> int:
        multipart = await self._multipart(uid)
        if multipart is None:
            # Already finalized: the object itself carries the length.
            return await self._object_size(uid) or 0
        stored = await self._stored(uid, multipart)
        if stored is None:
            return await self._object_size(uid) or 0
        parts, tail = stored
        return sum(p["Size"] for p in parts) + len(tail)

    async def _stored(
        self, uid: str, multipart: _Multipart
    ) -> Optional[Tuple[List[Dict], bytes]]:
        """Parts and parked bytes, ``None`` if S3 already completed the upload.

        The latter happens when the process died before it could delete the
        ``.mpu``, which then names a multipart upload that is gone. The object
        only exists once its upload is complete, so finding it settles that
        whatever error the store answers with.
        """
        try:
            parts = await self._parts(uid, multipart.upload_id)
        except Exception:
            if await self._object_size(uid) is None:
                raise
            await self._forget_multipart(uid)
            return None
        # A PATCH that failed can leave parts behind after one that is missing.
        parts.sort(key=lambda p: p["PartNumber"])
        parts = [p for i, p in enumerate(parts, 1) if p["PartNumber"] == i]
        in_parts = sum(p["Size"] for p in parts)
        found = await self._get_with_metadata(self._part_key(uid))
        if found is None:
            return parts, b""
        tail, metadata = found
        recorded = metadata.get(_META_END_OFFSET)
        if recorded is not None and int(recorded) != in_parts + len(tail):
            return parts, b""
        return parts, tail

    async def append(self, uid: str, chunk: bytes) -> None:
        self._pending[_check_uid(uid)].extend(chunk)

    async def discard(self, uid: str) -> None:
        self._pending.pop(uid, None)

    async def flush(self, uid: str) -> None:
        if not self._pending.get(uid):
            return
        await self.create(uid)
        await self.commit(uid, await self.size(uid))

    async def commit(self, uid: str, offset: int) -> None:
        pending = self._pending.pop(uid, None)
        if not pending:
            return
        end = offset + len(pending)
        try:
            await self._store(uid, offset, pending)
        except Exception:
            # Already completed by S3, see ``_stored``. All bytes are there.
            if await self._object_size(uid) != end:
                raise
            await self._forget_multipart(uid)

    async def _store(self, uid: str, offset: int, pending: bytearray) -> None:
        end = offset + len(pending)

        # Usually still known from the ``exists`` check of this same request.
        multipart = self._multiparts.get(uid) or await self._multipart(uid)
        placed = await self._place(uid, multipart, offset) if multipart else None
        if placed is None:
            # The bytes before ``offset`` are not where they should be. That is
            # fine if an earlier attempt at this very PATCH stored everything
            # and only failed to say so; anything else must not be papered over.
            if await self._holds(uid, multipart, end):
                return
            raise TusStorageError(
                f"upload {uid}: stored data does not end at offset {offset}"
            )
        number, part_size, tail = placed
        pending[:0] = tail
        buf = memoryview(pending)

        # Emit as many full-size parts as the buffer allows; whatever is left
        # is below the S3 minimum and has to wait for more bytes.
        full = len(buf) // part_size
        if number + full - 1 > S3_MAX_PARTS:
            raise TusStorageError(
                f"upload {uid} exceeds the {S3_MAX_PARTS}-part S3 limit at "
                f"part_size={part_size}; raise part_size"
            )
        # Without a recorded part size the next number comes from the parts
        # already there, so those must never have a gap.
        slots = asyncio.Semaphore(
            self.upload_concurrency if multipart.part_size is not None else 1
        )
        failed = False

        async def write(index: int) -> None:
            nonlocal failed
            async with slots:
                if failed:
                    return
                start = index * part_size
                # Copied only now, so at most ``upload_concurrency`` parts are
                # in memory on top of the chunk itself.
                body = bytes(buf[start : start + part_size])
                try:
                    await self._upload_part(
                        uid, multipart.upload_id, number + index, body
                    )
                except Exception:
                    failed = True
                    raise

        # Wait for every write, also after a failure, so that none is still
        # running when the client retries. Only cancelling the request can leave
        # some behind. Those are harmless: a retry writes the same bytes.
        results = await asyncio.gather(
            *(write(i) for i in range(full)), return_exceptions=True
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result

        remainder = bytes(buf[full * part_size :])
        if remainder:
            await self._put(
                self._part_key(uid), remainder, {_META_END_OFFSET: str(end)}
            )
        elif tail:
            await self._delete_key(self._part_key(uid))

    async def _holds(
        self, uid: str, multipart: Optional[_Multipart], end: int
    ) -> bool:
        """Whether every byte before ``end`` is stored.

        ``size`` cannot tell: parts left behind by a failed PATCH can lie past
        ``end``.
        """
        if multipart is None or multipart.part_size is None:
            return await self.size(uid) == end
        full, parked = divmod(end, multipart.part_size)
        stored = await self._stored(uid, multipart)
        if stored is None:
            return await self._object_size(uid) == end
        if len(stored[0]) < full:
            return False
        return not parked or await self._tail(uid, end, parked) is not None

    async def _place(
        self, uid: str, multipart: _Multipart, offset: int
    ) -> Optional[Tuple[int, int, bytes]]:
        """Part number, part size and parked bytes for a write at ``offset``.

        ``None`` if what is stored does not lead up to ``offset``.
        """
        if multipart.part_size is None:
            # Created before the part size was recorded: ask S3.
            stored = await self._stored(uid, multipart)
            if stored is None:
                return None
            parts, tail = stored
            if sum(p["Size"] for p in parts) + len(tail) != offset:
                return None
            number = max((p["PartNumber"] for p in parts), default=0) + 1
            return number, self.part_size, tail

        full_parts, parked = divmod(offset, multipart.part_size)
        tail = await self._tail(uid, offset, parked) if parked else b""
        if tail is None:
            return None
        return full_parts + 1, multipart.part_size, tail

    async def finalize(self, uid: str) -> None:
        multipart = await self._multipart(uid)
        if multipart is None:
            return  # already finalized
        upload_id = multipart.upload_id

        # The trailing bytes are the last part, so the 5 MiB floor does not
        # apply to them.
        stored = await self._stored(uid, multipart)
        if stored is None:
            return
        parts, tail = stored
        if tail:
            number = max((p["PartNumber"] for p in parts), default=0) + 1
            parts.append(await self._upload_part(uid, upload_id, number, tail))

        if not parts:
            # Zero-byte upload: multipart cannot express it, write directly.
            await asyncio.to_thread(
                lambda: self.client.abort_multipart_upload(
                    Bucket=self.bucket, Key=self._key(uid), UploadId=upload_id
                )
            )
            await self._put(self._key(uid), b"")
        else:
            ordered = sorted(parts, key=lambda p: p["PartNumber"])
            length = sum(p["Size"] for p in ordered)
            try:
                await asyncio.to_thread(
                    lambda: self.client.complete_multipart_upload(
                        Bucket=self.bucket,
                        Key=self._key(uid),
                        UploadId=upload_id,
                        MultipartUpload={
                            "Parts": [
                                {"PartNumber": p["PartNumber"], "ETag": p["ETag"]}
                                for p in ordered
                            ]
                        },
                    )
                )
            except Exception:
                # S3 may have completed it and only the answer got lost, in
                # which case the client's own retry reports NoSuchUpload.
                if await self._object_size(uid) != length:
                    raise

        await self._forget_multipart(uid)

    async def _forget_multipart(self, uid: str) -> None:
        await self._delete_key(self._part_key(uid))
        await self._delete_key(self._mpu_key(uid))
        self._multiparts.pop(uid, None)

    async def read(self, uid: str) -> Optional[bytes]:
        return await self._get(self._key(uid))

    async def delete(self, uid: str) -> None:
        multipart = await self._multipart(uid)
        if multipart:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(
                    lambda: self.client.abort_multipart_upload(
                        Bucket=self.bucket,
                        Key=self._key(uid),
                        UploadId=multipart.upload_id,
                    )
                )
        self._multiparts.pop(uid, None)
        self._pending.pop(uid, None)
        for key in (
            self._part_key(uid),
            self._mpu_key(uid),
            self._info_key(uid),
            self._key(uid),
        ):
            await self._delete_key(key)

    async def read_info(self, uid: str) -> Optional[Dict]:
        raw = await self._get(self._info_key(uid))
        if not raw:
            return None
        try:
            return json.loads(raw.decode())
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None

    async def write_info(self, uid: str, data: Dict) -> None:
        # A single PUT is already atomic in S3 -- no temp-and-rename needed.
        await self._put(self._info_key(uid), json.dumps(data, default=str).encode())

    async def list_uids(self) -> List[str]:
        def _do() -> List[str]:
            uids: List[str] = []
            token = None
            while True:
                kwargs = {"Bucket": self.bucket, "Prefix": self.prefix}
                if token:
                    kwargs["ContinuationToken"] = token
                resp = self.client.list_objects_v2(**kwargs)
                for obj in resp.get("Contents", []):
                    name = obj["Key"][len(self.prefix) :]
                    if name.endswith(".info"):
                        uids.append(name[: -len(".info")])
                if not resp.get("IsTruncated"):
                    return uids
                token = resp.get("NextContinuationToken")

        return await asyncio.to_thread(_do)

    @contextlib.asynccontextmanager
    async def lock(self, uid: str):
        """Serialize PATCHes for one upload.

        PATCH is read-modify-write on the offset, so two concurrent requests
        for one upload must not interleave. The in-process lock below is only
        enough for a single-replica deployment: S3 has no lock primitive, so
        with several replicas the tus ``Upload-Offset`` precondition is the
        only remaining guard, and that check is itself read-then-write.

        Pass ``lock_factory`` to close that gap with a real distributed lock.
        Both are taken when a factory is present -- the local one still saves a
        network round trip for same-process contention.
        """
        local = self._locks.setdefault(uid, asyncio.Lock())
        async with local:
            if self._lock_factory is None:
                yield
                return
            async with self._lock_factory(uid):
                yield


def _is_not_found(exc: Exception) -> bool:
    resp = getattr(exc, "response", None)
    if not isinstance(resp, dict):
        return False
    code = str(resp.get("Error", {}).get("Code", ""))
    status = resp.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return code in {"404", "NoSuchKey", "NoSuchUpload", "NotFound"} or status == 404


__all__ = ["S3Storage", "S3_MIN_PART_SIZE", "S3_MAX_PARTS"]
