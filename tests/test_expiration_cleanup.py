import json
from datetime import datetime, timedelta, timezone, tzinfo
from email.utils import format_datetime, parsedate_to_datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import tuspyserver.file as upload_file
from tuspyserver import create_tus_router
from tuspyserver.file import gc_files
from tuspyserver.router import TusRouterOptions


@pytest.mark.parametrize("date_format", ["http", "local-iso", "offset-iso"])
def test_cleanup_deletes_only_expired_uploads(
    tmp_path: Path, date_format: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    options = TusRouterOptions(
        prefix="files",
        files_dir=str(tmp_path),
        max_size=1024,
        auth=None,
        days_to_keep=1,
        on_upload_complete=None,
        upload_complete_dep=None,
        pre_create_hook=None,
        pre_create_dep=None,
        file_dep=None,
        tags=None,
        tus_version="1.0.0",
        tus_extension="expiration",
        strict_offset_validation=False,
    )
    app = FastAPI()
    app.include_router(create_tus_router("expired", str(tmp_path), days_to_keep=-1))
    app.include_router(create_tus_router("active", str(tmp_path), days_to_keep=1))
    payload = b"upload data"

    with TestClient(app) as client:
        uploads = {}
        for prefix in ("expired", "active"):
            response = client.post(
                f"/{prefix}/",
                headers={
                    "Tus-Resumable": "1.0.0",
                    "Upload-Length": str(len(payload)),
                    "Content-Type": "application/offset+octet-stream",
                },
                content=payload,
            )
            assert response.status_code == 201, response.text
            header = response.headers["Upload-Expires"]
            expires = parsedate_to_datetime(header)
            assert format_datetime(expires, usegmt=True) == header
            path = tmp_path / response.headers["Location"].rsplit("/", 1)[-1]
            assert path.read_bytes() == payload
            info_path = path.with_suffix(".info")
            info = json.loads(info_path.read_bytes())
            assert info["expires"] == header
            uploads[prefix] = (path, expires)
            if date_format != "http":
                if date_format == "local-iso":
                    expires = expires.astimezone().replace(tzinfo=None)
                else:
                    expires = expires.astimezone(timezone(timedelta(hours=5, minutes=30)))
                info["expires"] = expires.isoformat()
                info_path.write_text(json.dumps(info))

    expired, _ = uploads["expired"]
    active, active_expiry = uploads["active"]
    active_info = active.with_suffix(".info").read_bytes()
    now = active_expiry - timedelta(seconds=1)

    class CleanupClock(datetime):
        @classmethod
        def now(cls, tz: Optional[tzinfo] = None) -> datetime:
            if tz is None:
                return now.astimezone().replace(tzinfo=None)
            return now.astimezone(tz)

    monkeypatch.setattr(upload_file, "datetime", SimpleNamespace(datetime=CleanupClock))

    gc_files(options)

    assert not expired.exists()
    assert not expired.with_suffix(".info").exists()
    assert active.read_bytes() == payload
    assert active.with_suffix(".info").read_bytes() == active_info

    now = active_expiry
    gc_files(options)
    assert active.read_bytes() == payload
    assert active.with_suffix(".info").read_bytes() == active_info

    now = active_expiry + timedelta(seconds=1)
    gc_files(options)
    assert not active.exists()
    assert not active.with_suffix(".info").exists()
