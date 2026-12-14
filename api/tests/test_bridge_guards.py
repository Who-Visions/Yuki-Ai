import io, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import pytest
from fastapi.testclient import TestClient
import yuki_local_bridge as b

H = {"host": "127.0.0.1:8080"}
client = TestClient(b.app)


def test_host_must_be_loopback():
    assert client.get("/health", headers={"host": "evil.example"}).status_code == 403
    assert client.get("/health", headers=H).status_code == 200


def test_cross_site_post_refused():
    r = client.post("/generate", headers={**H, "origin": "https://evil.example"}, data={"prompt": "x"})
    assert r.status_code == 403


def test_allowed_origin_passes_guard_then_needs_photo():
    r = client.post("/generate", headers={**H, "origin": "http://localhost:8081"}, data={"prompt": "x"})
    assert r.status_code == 400


def test_content_length_cap():
    r = client.post("/generate", headers={**H, "content-length": str(b.MAX_UPLOAD + 1)}, data={"prompt": "x"})
    assert r.status_code == 413


def test_copy_capped_enforces_real_bytes():
    out = io.BytesIO()
    assert b._copy_capped(io.BytesIO(b"a" * 10), out, 10) == 10
    with pytest.raises(b.UploadTooLarge):
        b._copy_capped(io.BytesIO(b"a" * 11), io.BytesIO(), 10)
