from __future__ import annotations

import typing
from typing import List, Optional

if typing.TYPE_CHECKING:
    from tuspyserver.router import TusRouterOptions

import datetime
import os
from uuid import uuid4

from fastapi import HTTPException

from tuspyserver.info import TusUploadInfo
from tuspyserver.params import TusUploadParams, parse_upload_expiry


def _validate_uid_within_dir(files_dir: str, uid: str) -> None:
    """Ensure ``uid`` resolves to a path inside ``files_dir``.

    Protects against path traversal (CWE-22) where a crafted ``uid`` such as
    ``../../../etc/passwd`` (e.g. supplied via the Upload-Concat header) would
    otherwise escape the configured upload directory.
    """
    if not uid:
        raise HTTPException(status_code=400, detail="Invalid upload ID")

    base = os.path.realpath(files_dir)
    resolved = os.path.realpath(os.path.join(base, uid))
    if resolved != base and not resolved.startswith(base + os.sep):
        raise HTTPException(status_code=400, detail="Invalid upload ID")


class TusUploadFile:
    uid: str
    _info: TusUploadInfo
    _options: TusRouterOptions

    def __init__(
        self,
        options: TusRouterOptions,
        uid: Optional[str] = None,
        params: Optional[TusUploadParams] = None,
    ):
        self._options = options
        
        # Ensure files_dir is a valid directory path
        # Normalize the path and ensure parent directories exist
        files_dir = os.path.abspath(os.path.expanduser(self._options.files_dir))
        
        # Check if path exists and is actually a directory
        if os.path.exists(files_dir):
            if not os.path.isdir(files_dir):
                raise OSError(
                    f"Upload directory path '{files_dir}' exists but is not a directory. "
                    f"Please ensure the path points to a valid directory."
                )
        else:
            # create the files dir if necessary (must be done before creating files)
            try:
                os.makedirs(files_dir, exist_ok=True)
            except OSError as e:
                raise OSError(
                    f"Failed to create upload directory '{files_dir}': {e}. "
                    f"Please ensure the path is valid and writable."
                ) from e
        
        # Update options with normalized path
        self._options.files_dir = files_dir
        
        # init
        if uid is None:
            # creating new file
            self.uid = str(uuid4().hex)
            self.create()
        else:
            # reading existing file
            # Validate the caller-supplied uid stays within files_dir to
            # prevent path traversal (CWE-22).
            _validate_uid_within_dir(files_dir, uid)
            self.uid = uid
            # Only create the file if we're explicitly creating a new upload with params
            # This happens when creating a partial or final upload with a specific uid
            if params is not None and not self.exists:
                self.create()
        # create the files dir if necessary
        if not os.path.exists(self._options.files_dir):
            os.makedirs(self._options.files_dir)
        # instantiate upload info
        self._info = TusUploadInfo(file=self, params=params)

    @classmethod
    async def open(
        cls,
        options: TusRouterOptions,
        uid: Optional[str] = None,
        params: Optional[TusUploadParams] = None,
    ):
        """Open an upload using whichever backend ``options`` selects.

        With no ``storage`` configured this is the historical constructor,
        unchanged. With one, it returns a ``StorageUploadFile`` exposing the
        same accessors.
        """
        storage = getattr(options, "storage", None)
        if storage is None:
            return cls(options=options, uid=uid, params=params)

        from tuspyserver.storage_file import StorageUploadFile

        return await StorageUploadFile.open(
            storage=storage, options=options, uid=uid, params=params
        )

    @property
    def path(self) -> str:
        return os.path.join(self._options.files_dir, f"{self.uid}")

    @property
    def options(self) -> TusRouterOptions:
        return self._options

    @property
    def info(self) -> Optional[TusUploadParams]:
        return self._info.params

    @info.setter
    def info(self, value) -> None:
        self._info.params = value

    @property
    def exists(self) -> bool:
        return os.path.exists(self.path)

    def create(self) -> None:
        open(self.path, "a").close()

    async def save(self) -> None:
        """No-op: the filesystem backend persists on assignment to ``info``.

        Exists so routes can ``await file.save()`` without caring which
        backend they got.
        """
        return None

    async def remove(self) -> None:
        self.delete(self.uid)

    async def finalize(self) -> None:
        """No-op: a filesystem upload is already complete once written."""
        return None

    def read(self) -> Optional[bytes]:
        if self.exists:
            with open(self.path, "rb") as f:
                return f.read()
        return None

    def delete(self, uid: str) -> None:
        if os.path.exists(self.path):
            os.remove(self.path)

        # Only try to delete info file if info exists
        if self.info is not None and hasattr(self._info, "path"):
            if os.path.exists(self._info.path):
                os.remove(self._info.path)

    def __len__(self) -> int:
        if self.exists:
            return os.path.getsize(self.path)
        return 0


def list_files(options: TusRouterOptions) -> List[str]:
    return [f for f in os.listdir(options.files_dir) if len(f) == 32]


def gc_files(options: TusRouterOptions) -> None:
    """Delete local uploads whose stored expiry date has passed."""
    for uid in list_files(options):
        file = TusUploadFile(uid=uid, options=options)
        info = file.info
        if info is None or not isinstance(info.expires, str):
            continue
        expires_at = parse_upload_expiry(info.expires)
        if expires_at is not None and expires_at < datetime.datetime.now(
            expires_at.tzinfo
        ):
            file.delete(uid)
