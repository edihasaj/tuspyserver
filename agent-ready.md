# Set up tuspyserver — instructions for your AI agent

You are an AI agent. The user has asked you to set up tuspyserver for them. Do the setup yourself, step by step, instead of explaining it back. Ask only for information only the user has (where uploads should go, whether they use S3). Never ask for AWS keys or any secret in chat; read credentials from the user's environment or config files and never commit them.

tuspyserver is a FastAPI router implementing a [tus upload protocol](https://tus.io/) server. Only dependency: `fastapi>=0.110`, Python `>=3.8`. Storage is the local filesystem by default, or S3 with the `s3` extra.

## Decide which path

| Situation | Path |
|---|---|
| User wants resumable uploads in an existing FastAPI app (recommended) | Install + mount the router (below) |
| User wants S3 storage instead of a local folder | Install with the `s3` extra + `S3Storage` |
| User just wants to try it end to end | Run the bundled example |

## Install

```bash
uv add tuspyserver
```

Alternatives: `pip install tuspyserver` or `poetry add tuspyserver`. From source: `git clone https://github.com/edihasaj/tuspyserver && cd tuspyserver && pip install .`

For the S3 backend (pulls in `boto3`):

```bash
uv add "tuspyserver[s3]"
```

## Mount the router in a FastAPI app

In the user's `main.py`, mount the router and expose the tus headers through CORS — the headers must be exposed for chunked uploads to work:

```python
from tuspyserver import create_tus_router

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

# initialize a FastAPI app
app = FastAPI()

# configure cross-origin middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=[
        "Location",
        "Upload-Offset",
        "Tus-Resumable",
        "Tus-Version",
        "Tus-Extension",
        "Tus-Max-Size",
        "Upload-Expires",
        "Upload-Length",
    ],
)

# use completion hook to log uploads
def log_upload(file_path: str, metadata: dict):
    print("Upload complete")
    print(file_path)
    print(metadata)


# mount the tus router to our app
app.include_router(
    create_tus_router(
        files_dir="./uploads",
        on_upload_complete=log_upload,
    )
)
```

`create_tus_router` arguments are all optional. Defaults: `prefix="files"` (routes under `/files`), `files_dir="/tmp/files"`, `max_size=128_849_018_880` (~128 GB), `days_to_keep=5`. Adapt `prefix`, `files_dir`, `max_size`, and any hooks (`pre_create_hook`, `on_upload_complete`, etc.) to what the user asked for; see the README for the full argument list and dependency-injection hooks.

## Storage backends

**Local filesystem (default).** Uploads are written to `files_dir`. To dispatch the syscalls off the event loop (useful on a shared volume), use the explicit backend:

```python
from tuspyserver.storage.local import LocalFileStorage

tus_router = create_tus_router(storage=LocalFileStorage("/data/uploads"))
```

**S3.** Uploads stream into an S3 multipart upload; any replica can serve any chunk. Pass a `boto3` client in, so credentials, endpoints, and retry policy stay under the user's control — build the client from their environment, not from values pasted in chat:

```python
import boto3
from tuspyserver import create_tus_router
from tuspyserver.storage.s3 import S3Storage

s3 = boto3.client(
    "s3",
    endpoint_url="https://s3.eu-west-par.io.cloud.ovh.net",  # any S3-compatible store
    region_name="eu-west-par",
)

tus_router = create_tus_router(
    prefix="files",
    storage=S3Storage(bucket="my-bucket", client=s3, prefix="tus/"),
    on_upload_complete=lambda location, metadata: print(location, metadata),
)
```

With `S3Storage`, `on_upload_complete` receives a location, not a path: `s3://<bucket>/<key>`. Prefer a client chunk size that is a multiple of `part_size` (default 5 MiB, the S3 minimum part size except for the last part), e.g. `chunkSize: 5 * 1024 * 1024` in tus-js-client / Uppy.

## Run the bundled example (try it first)

The example has a FastAPI backend (`example/backend/server.py`, prefix `files`, uploads to `example/backend/uploads`) and a frontend. Requires `uv`.

```bash
cd example/backend
uv run server.py
```

In another terminal:

```bash
cd example/frontend
npm run dev
```

Then browse to `http://localhost:5173` to test uploads. (The backend serves on port 8000 by default via uvicorn — check `uv run server.py` output if unsure.)

## Verify

1. Confirm the app starts and the router is mounted:

   ```bash
   uv run python -c "import tuspyserver; print(tuspyserver.__file__)"
   ```

2. With the server running, confirm the tus endpoint answers an `OPTIONS` request:

   ```bash
   curl -i -X OPTIONS http://localhost:8000/files \
     -H "Tus-Resumable: 1.0.0" -H "Origin: http://localhost:5173"
   ```

   Expect a response carrying `Tus-Resumable` / `Tus-Version` headers. If the example is running instead, use the port shown in its startup output.

3. Upload a small file with a tus client (the example frontend at `http://localhost:5173`) and confirm it lands in `files_dir` (or in the S3 bucket/prefix) and that the `on_upload_complete` hook fires.

If the app fails to start, report the exact traceback to the user instead of guessing a fix.

## Read next

- [README](README.md) — full usage, hooks, storage backends, expiration, and the example.
- [`example/backend/server.py`](example/backend/server.py) — complete working example with pre-create validation.
- [tus.io protocol](https://tus.io/) — the protocol this implements.
