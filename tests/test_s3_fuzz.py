"""Random uploads against an S3 that keeps failing.

Every confirmed offset is compared with what S3 really holds. Writes fail
before or after they are applied, chunk sizes vary, two replicas take turns.
Parts are 5 bytes here, so an upload takes milliseconds.
"""

import random
import time

import pytest

import tuspyserver.storage.s3 as s3_module
from test_s3_storage import FakeS3, Server, TUS

PART = 5
WRITES = {"upload_part", "put_object", "complete_multipart_upload", "delete_object"}


class UnreliableS3(FakeS3):
    def __init__(self, rng):
        super().__init__()
        self.rng, self.rate, self.failing = rng, rng.choice([0.02, 0.1, 0.25]), False

    def _call(self, op, key, number=None, apply=lambda: None):
        if op == "upload_part":
            time.sleep(self.rng.random() * 0.0005)  # let parts finish in any order
        rate = self.rate if op in WRITES else self.rate / 6
        if self.failing and self.rng.random() < rate:
            if op in WRITES and self.rng.random() < 0.5:
                apply()
            raise RuntimeError("SlowDown")
        return apply()

    def holds(self, uid, payload, offset):
        key = f"tus/{uid}"
        if key in self.objects:
            return self.objects[key][0] == payload
        (parts,) = self.uploads.values()
        full, parked = divmod(offset, PART)
        if any(
            parts.get(i + 1) != payload[i * PART : (i + 1) * PART] for i in range(full)
        ):
            return False
        tail = self.objects.get(f"{key}.part", (b"", {}))[0]
        return tail[:parked] == payload[full * PART : offset]


@pytest.mark.parametrize("seed", range(0, 200, 20))
def test_confirmed_bytes_are_always_stored(seed, monkeypatch):
    monkeypatch.setattr(s3_module, "S3_MIN_PART_SIZE", PART)
    monkeypatch.setattr("test_s3_storage.PART", PART)
    for run in range(seed, seed + 20):
        rng = random.Random(run)
        s3 = UnreliableS3(rng)
        replicas = [
            Server(s3_module.S3Storage("bucket", s3, part_size=PART)) for _ in "ab"
        ]
        payload = bytes(rng.randrange(256) for _ in range(rng.randint(1, 60)))
        uid = replicas[0].create(len(payload))
        fixed = rng.choice([0, 3, 5, 7, 20])
        offset = 0
        for step in range(300):
            s3.failing = step < 150  # then the outage ends and it must finish
            chunk = fixed or rng.randint(1, 30)
            server = rng.choice(replicas)
            try:
                r = server.patch(uid, offset, payload[offset : offset + chunk])
                confirmed = r.status_code == 204
                if not confirmed:
                    r = server.http.head(f"/files/{uid}", headers=TUS)
            except RuntimeError:
                continue  # S3 failed on a read outside the handler: a plain 500
            if r.is_success:
                offset = int(r.headers["upload-offset"])
            if confirmed:
                assert s3.holds(uid, payload, offset), f"run {run} lost bytes"
            if offset == len(payload):
                break
        assert offset == len(payload), f"run {run} got stuck at {offset}"
        assert s3.objects[f"tus/{uid}"][0] == payload
