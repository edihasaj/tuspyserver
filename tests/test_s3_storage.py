"""S3 backend behaviour, against an in-memory S3 that can be told to fail."""

import asyncio
import base64
import io
import os
import threading
import time
from collections import Counter

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tuspyserver import create_tus_router
from tuspyserver.storage.local import LocalFileStorage
from tuspyserver.storage.s3 import S3Storage

TUS = {"Tus-Resumable": "1.0.0"}
MiB = 1024 * 1024
PART = 5 * MiB


class NotFound(Exception):
    def __init__(self, code="NoSuchKey"):
        self.response = {
            "Error": {"Code": code},
            "ResponseMetadata": {"HTTPStatusCode": 404},
        }


class FakeS3:
    class exceptions:
        NoSuchKey = NotFound

    def __init__(self):
        self.objects = {}  # key -> (body, metadata)
        self.uploads = {}  # upload id -> {part number: body}
        self.calls = []
        self.fail = None  # (op, key suffix, part number or None) -> raise once
        self.after = False  # apply the failing write, then raise
        self.gone = NotFound("NoSuchUpload")

    def _call(self, op, key, number=None, apply=lambda: None):
        self.calls.append(op)
        if self.fail and self.fail[0] == op and key.endswith(self.fail[1]):
            if self.fail[2] in (None, number):
                self.fail = None
                if self.after:
                    apply()
                raise RuntimeError("SlowDown")
        return apply()

    def get_object(self, Bucket, Key):
        self._call("get_object", Key)
        if Key not in self.objects:
            raise NotFound()
        body, metadata = self.objects[Key]
        return {"Body": io.BytesIO(body), "Metadata": metadata}

    def put_object(self, Bucket, Key, Body, Metadata=None):
        self._call(
            "put_object",
            Key,
            apply=lambda: self.objects.update({Key: (Body, Metadata or {})}),
        )

    def delete_object(self, Bucket, Key):
        self._call("delete_object", Key, apply=lambda: self.objects.pop(Key, None))

    def head_object(self, Bucket, Key):
        self._call("head_object", Key)
        if Key not in self.objects:
            raise NotFound("404")
        return {"ContentLength": len(self.objects[Key][0])}

    def create_multipart_upload(self, Bucket, Key):
        self._call("create_multipart_upload", Key)
        upload_id = f"mpu-{len(self.uploads)}"
        self.uploads[upload_id] = {}
        return {"UploadId": upload_id}

    def _parts(self, upload_id):
        if upload_id not in self.uploads:
            raise self.gone
        return self.uploads[upload_id]

    def upload_part(self, Bucket, Key, PartNumber, UploadId, Body):
        parts = self._parts(UploadId)
        self._call(
            "upload_part",
            Key,
            PartNumber,
            lambda: parts.update({PartNumber: Body}),
        )
        return {"ETag": f"etag-{PartNumber}"}

    def list_parts(self, Bucket, Key, UploadId, PartNumberMarker=0):
        self._call("list_parts", Key)
        parts = self._parts(UploadId)
        numbers = [n for n in sorted(parts) if n > PartNumberMarker]
        page = numbers[:2]  # small pages, so pagination is exercised
        return {
            "Parts": [
                {"PartNumber": n, "Size": len(parts[n]), "ETag": f"etag-{n}"}
                for n in page
            ],
            "IsTruncated": len(numbers) > len(page),
            "NextPartNumberMarker": page[-1] if page else 0,
        }

    def complete_multipart_upload(self, Bucket, Key, UploadId, MultipartUpload):
        parts = self._parts(UploadId)
        numbers = [p["PartNumber"] for p in MultipartUpload["Parts"]]
        assert numbers == sorted(parts)
        assert all(len(parts[n]) >= PART for n in numbers[:-1]), "EntityTooSmall"

        def apply():
            self.objects[Key] = (b"".join(parts[n] for n in numbers), {})
            del self.uploads[UploadId]

        self._call("complete_multipart_upload", Key, apply=apply)

    def abort_multipart_upload(self, Bucket, Key, UploadId):
        self._call("abort_multipart_upload", Key)
        self.uploads.pop(UploadId, None)


class Server:
    def __init__(self, storage):
        self.completed = []
        app = FastAPI()
        app.include_router(
            create_tus_router(
                prefix="files",
                storage=storage,
                on_upload_complete=lambda path, _: self.completed.append(path),
            )
        )
        self.http = TestClient(app)

    def create(self, length):
        b64 = base64.b64encode(b"a").decode()
        size = (
            {"Upload-Defer-Length": "1"}
            if length is None
            else {"Upload-Length": str(length)}
        )
        r = self.http.post(
            "/files/",
            headers={**TUS, **size, "Upload-Metadata": f"filename {b64},filetype {b64}"},
        )
        assert r.status_code == 201, r.text
        return r.headers["location"].rsplit("/", 1)[-1]

    def patch(self, uid, offset, body, **headers):
        return self.http.patch(
            f"/files/{uid}",
            headers={
                **TUS,
                **headers,
                "Upload-Offset": str(offset),
                "Content-Type": "application/offset+octet-stream",
            },
            content=body,
        )

    def offset(self, uid):
        r = self.http.head(f"/files/{uid}", headers=TUS)
        assert r.status_code == 200, r.text
        return int(r.headers["upload-offset"])

    def upload(self, uid, payload, chunk, attempts=30):
        """Send ``payload`` the way tus-js-client does: on error, HEAD, resume.

        Returns the statuses of the failed PATCHes.
        """
        failures = []
        offset = self.offset(uid)
        for _ in range(attempts):
            if offset >= len(payload):
                return failures
            r = self.patch(uid, offset, payload[offset : offset + chunk])
            if r.status_code == 204:
                offset = int(r.headers["upload-offset"])
            else:
                failures.append(r.status_code)
                offset = self.offset(uid)
        raise AssertionError(f"upload never finished: {failures}")


@pytest.fixture
def s3():
    return FakeS3()


@pytest.fixture
def server(s3):
    return Server(S3Storage("bucket", s3))


CHUNKS = [PART, 2 * MiB, 16 * MiB, 7 * MiB]


@pytest.mark.parametrize("chunk", CHUNKS)
def test_roundtrip(s3, server, chunk):
    payload = os.urandom(33 * MiB + 17)
    uid = server.create(len(payload))

    assert server.upload(uid, payload, chunk) == []

    assert s3.objects[f"tus/{uid}"][0] == payload
    assert server.completed == [f"s3://bucket/tus/{uid}"]
    assert set(s3.objects) == {f"tus/{uid}", f"tus/{uid}.info"}


@pytest.mark.parametrize("after", [False, True], ids=["rejected", "answer-lost"])
@pytest.mark.parametrize(
    "op,suffix,number",
    [
        ("upload_part", "", 1),
        ("upload_part", "", 2),
        ("upload_part", "", 4),
        ("put_object", ".part", None),
        ("put_object", ".info", None),
        ("complete_multipart_upload", "", None),
    ],
)
@pytest.mark.parametrize("chunk", CHUNKS)
def test_failed_write_is_retried_not_lost(s3, server, chunk, op, suffix, number, after):
    """A write S3 refuses must reach the client as an error.

    It used to be answered with 204 and an advanced offset, so the client moved
    on and the finished object was silently missing those bytes.
    """
    payload = os.urandom(21 * MiB + 17)
    uid = server.create(len(payload))
    s3.fail, s3.after = (op, suffix, number), after

    failures = server.upload(uid, payload, chunk)

    assert s3.fail is None, "the failure was never triggered"
    completed_anyway = after and op == "complete_multipart_upload"
    assert failures == ([] if completed_anyway else [503])
    assert s3.objects[f"tus/{uid}"][0] == payload
    assert len(server.completed) == 1


def test_info_failure_on_every_chunk_boundary(s3, server):
    """Bytes stored but not recorded must not end up in the object twice."""
    payload = os.urandom(12 * MiB)
    uid = server.create(len(payload))
    offset = 0
    while offset < len(payload):
        s3.fail, s3.after = ("put_object", ".info", None), False
        body = payload[offset : offset + 2 * MiB]
        assert server.patch(uid, offset, body).status_code == 503
        assert server.offset(uid) == offset
        assert server.patch(uid, offset, body).status_code == 204
        offset += len(body)
    assert s3.objects[f"tus/{uid}"][0] == payload


@pytest.mark.parametrize("retry", [1, MiB - 1, 2 * MiB, 9 * MiB])
def test_retry_with_another_length(s3, server, retry):
    """The bytes parked by the unrecorded attempt run past the offset."""
    payload = os.urandom(12 * MiB)
    uid = server.create(len(payload))
    assert server.patch(uid, 0, payload[: 2 * MiB]).status_code == 204
    s3.fail = ("put_object", ".info", None)
    assert server.patch(uid, 2 * MiB, payload[2 * MiB : 3 * MiB]).status_code == 503

    end = 2 * MiB + retry
    assert server.patch(uid, 2 * MiB, payload[2 * MiB : end]).status_code == 204
    assert server.upload(uid, payload, PART) == []
    assert s3.objects[f"tus/{uid}"][0] == payload


@pytest.mark.parametrize("error", [NotFound("NoSuchUpload"), RuntimeError("500")])
@pytest.mark.parametrize("part_left_behind", [True, False])
@pytest.mark.parametrize("length", [PART + 17, 2 * PART, 2 * PART + 17])
def test_process_killed_right_after_completing(
    s3, server, length, part_left_behind, error
):
    """``.mpu`` still names a multipart upload that S3 has already completed."""
    s3.gone = error
    payload = os.urandom(length)
    uid = server.create(length)
    last = PART
    assert server.patch(uid, 0, payload[:last]).status_code == 204
    leftovers = {k: v for k, v in s3.objects.items() if k.endswith((".mpu", ".info"))}
    assert server.patch(uid, last, payload[last:]).status_code == 204
    s3.objects.update(leftovers)
    if part_left_behind and length % PART:
        tail = payload[length - length % PART :]
        s3.objects[f"tus/{uid}.part"] = (tail, {"tus-end-offset": str(length)})
    server.completed.clear()

    assert server.offset(uid) == last
    assert server.upload(uid, payload, length) == []
    assert s3.objects[f"tus/{uid}"][0] == payload
    assert server.completed == [f"s3://bucket/tus/{uid}"]
    assert set(s3.objects) == {f"tus/{uid}", f"tus/{uid}.info"}


def test_upload_is_finalized_once(s3):
    finalized = []

    class Counting(S3Storage):
        async def finalize(self, uid):
            finalized.append(uid)
            await super().finalize(uid)

    server = Server(Counting("bucket", s3))
    uid = server.create(10)
    assert server.patch(uid, 0, b"0123456789").status_code == 204
    assert finalized == [uid]


def test_missing_part_is_never_sealed(s3, server):
    payload = os.urandom(3 * PART)
    uid = server.create(len(payload))
    for offset in (0, PART):
        assert server.patch(uid, offset, payload[offset : offset + PART]).status_code == 204
    del s3.uploads["mpu-0"][1]

    assert server.patch(uid, 2 * PART, payload[2 * PART :]).status_code == 503
    assert server.offset(uid) == 2 * PART, "client would think the upload is done"
    assert server.completed == []


def test_rejected_body_does_not_leak_into_the_next_patch(s3, server):
    uid = server.create(10)
    assert server.patch(uid, 0, b"x" * 11).status_code == 400
    assert server.patch(uid, 0, b"0123456789").status_code == 204
    assert s3.objects[f"tus/{uid}"][0] == b"0123456789"


def test_deferred_length(s3, server):
    uid = server.create(None)
    assert server.patch(uid, 0, b"01234").status_code == 204
    r = server.patch(uid, 5, b"56789", **{"Upload-Length": "10"})
    assert r.status_code == 204
    assert s3.objects[f"tus/{uid}"][0] == b"0123456789"
    assert len(server.completed) == 1


def test_cost_of_a_patch_does_not_grow(s3, server):
    """Listing the parts on every PATCH made each chunk slower than the last."""
    payload = bytes(8 * PART)
    uid = server.create(len(payload))
    per_patch = []
    for offset in range(0, len(payload) - PART, PART):
        s3.calls.clear()
        assert server.patch(uid, offset, payload[offset : offset + PART]).status_code == 204
        per_patch.append(Counter(s3.calls))

    assert per_patch[0] == {"get_object": 3, "upload_part": 1, "put_object": 1}
    assert all(calls == per_patch[0] for calls in per_patch)


@pytest.mark.parametrize("chunk", CHUNKS)
def test_upload_started_by_an_older_version_can_finish(s3, server, chunk):
    """Uploads begun before 4.4.5 carry no part size or tail offset."""
    payload = os.urandom(23 * MiB)
    uid = server.create(len(payload))
    first = 7 * MiB
    assert server.patch(uid, 0, payload[:first]).status_code == 204
    for suffix in (".mpu", ".part"):
        key = f"tus/{uid}{suffix}"
        s3.objects[key] = (s3.objects[key][0], {})

    assert server.upload(uid, payload, chunk) == []
    assert s3.objects[f"tus/{uid}"][0] == payload


def test_part_size_change_keeps_running_uploads_intact(s3):
    payload = os.urandom(27 * MiB)
    before = Server(S3Storage("bucket", s3))
    uid = before.create(len(payload))
    assert before.patch(uid, 0, payload[: 6 * MiB]).status_code == 204

    after = Server(S3Storage("bucket", s3, part_size=8 * MiB))
    assert after.upload(uid, payload, 8 * MiB) == []
    assert s3.objects[f"tus/{uid}"][0] == payload


def test_replicas_can_alternate(s3):
    replicas = [Server(S3Storage("bucket", s3)) for _ in range(3)]
    payload = os.urandom(23 * MiB)
    uid = replicas[0].create(len(payload))
    for i, offset in enumerate(range(0, len(payload), 2 * MiB)):
        body = payload[offset : offset + 2 * MiB]
        assert replicas[i % 3].patch(uid, offset, body).status_code == 204
    assert s3.objects[f"tus/{uid}"][0] == payload


def test_flush_still_works_on_its_own(s3):
    """``flush`` is the abstract contract; ``commit`` only refines it."""
    storage = S3Storage("bucket", s3)

    async def run():
        await storage.create("u")
        for _ in range(3):
            await storage.append("u", b"x" * (3 * MiB))
            await storage.flush("u")
        assert await storage.size("u") == 9 * MiB
        await storage.finalize("u")

    asyncio.run(run())
    assert s3.objects["tus/u"][0] == b"x" * (9 * MiB)


def test_local_storage_retry_after_partial_write(tmp_path, monkeypatch):
    storage = LocalFileStorage(str(tmp_path))
    server = Server(storage)
    uid = server.create(10)
    assert server.patch(uid, 0, b"01234").status_code == 204

    real_fsync = os.fsync

    def full_disk(fd):
        monkeypatch.setattr(os, "fsync", real_fsync)
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "fsync", full_disk)
    assert server.patch(uid, 5, b"56789").status_code == 503
    assert server.offset(uid) == 5
    assert server.patch(uid, 5, b"56789").status_code == 204
    assert (tmp_path / uid).read_bytes() == b"0123456789"


class SlowS3(FakeS3):
    """Every part takes a while; remembers how many were written at once."""

    def __init__(self):
        super().__init__()
        self.lock = threading.Lock()
        self.running = self.peak = 0

    def upload_part(self, **kwargs):
        with self.lock:
            self.running += 1
            self.peak = max(self.peak, self.running)
        try:
            time.sleep(0.05)
            return super().upload_part(**kwargs)
        finally:
            with self.lock:
                self.running -= 1


@pytest.mark.parametrize("concurrency", [1, 4])
def test_parts_of_one_patch_are_written_together(concurrency):
    s3 = SlowS3()
    server = Server(S3Storage("bucket", s3, upload_concurrency=concurrency))
    payload = os.urandom(8 * PART + 3)
    uid = server.create(len(payload))

    assert server.patch(uid, 0, payload).status_code == 204

    assert s3.peak == concurrency
    assert s3.objects[f"tus/{uid}"][0] == payload


@pytest.mark.parametrize("bad", [1, 2, 3, 4])
@pytest.mark.parametrize("retry", [4 * PART, PART, 2 * MiB])
def test_gap_left_by_a_failed_part_is_filled(bad, retry):
    """One part fails while its neighbours succeed, then the client resumes."""
    s3 = SlowS3()
    server = Server(S3Storage("bucket", s3))
    payload = os.urandom(6 * PART + 17)
    uid = server.create(len(payload))
    s3.fail = ("upload_part", "", bad)

    assert server.patch(uid, 0, payload[: 4 * PART]).status_code == 503
    assert s3.running == 0, "a write outlived the request"
    assert server.offset(uid) == 0
    assert server.upload(uid, payload, retry) == []

    assert s3.objects[f"tus/{uid}"][0] == payload
    assert len(server.completed) == 1


def test_older_uploads_never_get_a_gap():
    """Their next part number is derived from the parts already stored."""
    s3 = SlowS3()
    server = Server(S3Storage("bucket", s3))
    payload = os.urandom(5 * PART)
    uid = server.create(len(payload))
    s3.objects[f"tus/{uid}.mpu"] = (s3.objects[f"tus/{uid}.mpu"][0], {})

    assert server.patch(uid, 0, payload[: 4 * PART]).status_code == 204
    assert s3.peak == 1
    assert server.upload(uid, payload, 4 * PART) == []
    assert s3.objects[f"tus/{uid}"][0] == payload


@pytest.mark.parametrize("bad", [3, 5])
@pytest.mark.parametrize("then", ["same", "longer"])
def test_leftover_parts_never_pass_for_stored_bytes(bad, then):
    """Parts of a failed PATCH stay behind, some of them after a gap.

    The next PATCH is stored but not recorded, so its retry has to find out
    whether its bytes are there. Counting the leftovers gets that wrong.
    """
    s3 = SlowS3()
    server = Server(S3Storage("bucket", s3))
    payload = os.urandom(30 * MiB)
    uid = server.create(len(payload))

    def patch(start, end):
        return server.patch(uid, start * MiB, payload[start * MiB : end * MiB])

    assert patch(0, 7).status_code == 204
    s3.fail = ("upload_part", "", bad)
    assert patch(7, 30).status_code == 503
    s3.fail = ("put_object", ".info", None)
    assert patch(7, 10).status_code == 503

    if then == "longer":
        r = patch(7, 25)
        assert r.status_code == 503, "part 3 or 5 was never stored"
        assert server.offset(uid) == 7 * MiB
    assert patch(7, 10).status_code == 204
    assert server.upload(uid, payload, 4 * PART) == []
    assert s3.objects[f"tus/{uid}"][0] == payload
    assert len(server.completed) == 1
