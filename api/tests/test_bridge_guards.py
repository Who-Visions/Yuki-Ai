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


@pytest.mark.parametrize("text,style", [
    ("turn me into 8-bit", "8bit"), ("make me 16 bit Ryu", "16bit"), ("32bit PS1 Cloud", "32bit"),
    ("SNES sprite of me", "16bit"), ("Ichigo cosplay", "cosplay"), ("", "cosplay"),
])
def test_detect_style(text, style):
    assert b.detect_style(text) == style


def test_style_prompt_wraps_only_bit_styles():
    assert b.style_prompt("Link in Hyrule", "cosplay") == "Link in Hyrule"
    for s in ("8bit", "16bit", "32bit"):
        p = b.style_prompt("Link in Hyrule", s)
        assert "reference photo" in p and p.endswith("Link in Hyrule")


def test_structured_user_words_beat_model_style():
    obj = b._structured('{"action":"generate","style":"cosplay"}', True, "make me 8-bit")
    assert obj["style"] == "8bit" and obj["action"] == "generate"
    assert b._structured('{"action":"chat","style":"weird"}', False, "hi")["style"] == "cosplay"


def test_unknown_style_refused():
    r = client.post("/generate", headers=H, data={"prompt": "x", "style": "64bit"},
                    files={"file": ("a.jpg", b"x", "image/jpeg")})
    assert r.status_code == 400


def test_first_named_style_wins_and_cosplay_overrides_model():
    assert b.detect_style("16-bit, not 8-bit") == "16bit"
    assert b._structured('{"action":"generate","style":"8bit"}', True, "make this cosplay")["style"] == "cosplay"


def test_health_reports_discovered_nougen_and_renders_mount():
    j = client.get("/health", headers=H).json()
    assert "nougen" in j and "vertex_image" in j
    assert b.RENDER_URL.endswith("/renders")
    assert any(getattr(r, "path", "") == "/renders" for r in b.app.routes)
