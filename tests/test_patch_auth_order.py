"""PATCH must authenticate before any part of the request body is stored."""

import pytest
from fastapi import FastAPI, Header, HTTPException
from fastapi.testclient import TestClient

from tuspyserver import create_tus_router
from tuspyserver.storage.local import LocalFileStorage

TOKEN = {"Authorization": "Bearer owner"}
TUS = {"Tus-Resumable": "1.0.0"}
FIRST = b"owner-first-chunk-----"
REST = b"owner-second-chunk----"


def require_token(authorization: str = Header(None)) -> None:
    if authorization != TOKEN["Authorization"]:
        raise HTTPException(status_code=401, detail="Unauthorized")


@pytest.fixture(params=["local", "storage"])
def server(request, tmp_path):
    completed = []
    calls = []

    def auth(authorization: str = Header(None)) -> None:
        calls.append(authorization)
        require_token(authorization)

    storage = LocalFileStorage(str(tmp_path)) if request.param == "storage" else None
    app = FastAPI()
    app.include_router(
        create_tus_router(
            files_dir=str(tmp_path),
            auth=auth,
            storage=storage,
            on_upload_complete=lambda path, _: completed.append(
                open(path, "rb").read()
            ),
        )
    )
    return TestClient(app), completed, calls


def _create(client: TestClient) -> str:
    response = client.post(
        "/files/",
        headers={
            **TOKEN,
            **TUS,
            "Upload-Length": str(len(FIRST + REST)),
            "Upload-Metadata": "filename YS50eHQ=,filetype dGV4dC9wbGFpbg==",
        },
    )
    assert response.status_code == 201, response.text
    return response.headers["location"].rsplit("/", 1)[-1]


def _patch(client, uid, offset, body, auth=None, method="PATCH", extra=None):
    return client.request(
        method,
        f"/files/{uid}",
        headers={
            **TUS,
            **(auth or {}),
            **(extra or {}),
            "Upload-Offset": str(offset),
            "Content-Type": "application/offset+octet-stream",
        },
        content=body,
    )


def _offset(client, uid) -> int:
    response = client.head(f"/files/{uid}", headers={**TOKEN, **TUS})
    assert response.status_code == 200, response.text
    return int(response.headers["upload-offset"])


@pytest.mark.parametrize(
    "method,extra",
    [("PATCH", None), ("POST", {"X-HTTP-Method-Override": "PATCH"})],
)
def test_unauthenticated_patch_stores_nothing(server, method, extra):
    client, completed, _ = server
    uid = _create(client)
    assert _patch(client, uid, 0, FIRST, TOKEN).status_code == 204

    evil = _patch(client, uid, len(FIRST), b"<<ATTACKER>>", None, method, extra)

    assert evil.status_code == 401
    assert _offset(client, uid) == len(FIRST)
    assert _patch(client, uid, len(FIRST), REST, TOKEN).status_code == 204
    assert completed == [FIRST + REST]


def test_unauthenticated_patch_does_not_reveal_upload_state(server):
    client, _, _ = server
    uid = _create(client)

    assert _patch(client, uid, 7, b"x").status_code == 401
    assert _patch(client, "0" * 32, 0, b"x").status_code == 401


def test_auth_runs_once_per_patch(server):
    client, _, calls = server
    uid = _create(client)
    calls.clear()

    assert _patch(client, uid, 0, FIRST, TOKEN).status_code == 204
    assert len(calls) == 1


def test_rejecting_completion_dependency_stores_nothing(tmp_path):
    def completion_dep(authorization: str = Header(None)):
        require_token(authorization)
        return lambda path, metadata: None

    app = FastAPI()
    app.include_router(
        create_tus_router(files_dir=str(tmp_path), upload_complete_dep=completion_dep)
    )
    client = TestClient(app)
    uid = _create(client)

    assert _patch(client, uid, 0, FIRST).status_code == 401
    assert _offset(client, uid) == 0
