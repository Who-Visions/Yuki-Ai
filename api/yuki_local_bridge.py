"""
Yuki local bridge (127.0.0.1:8093 by default, YUKI_BRIDGE_PORT) for yuki-app.

  POST /v1/chat/completions  free smart-router chain, OpenAI-compatible reply
       1) NVIDIA NIM   2) OpenRouter :free   3) Gemini free-tier keys (2.5-flash)
       Vertex / the paid Gemini key are never used for chat.
  POST /generate             multipart (file, prompt) -> Vertex gemini-nano-banana-3
       (2K, 3:4, credit project via ADC) -> saved in Cosplay_Lab/Renders, served at /renders
  GET  /health

Keys come from the keymaker at startup, never from env (a stale env var shadows
the vault: keymaker.get_secret reads os.environ first, so they are popped).

Needs NouGen's keymaker (src/nougen_shards) and tools/vertex_image.py + vertex_lane.py. They are found
by searching NOUGEN_DIR and the usual checkouts (see _nougen_roots); renders are served at /renders.
Run:  python api/yuki_local_bridge.py
"""
import json, os, re, sys, time, uuid, shutil, tempfile, urllib.request, urllib.error

HOME = os.path.expanduser("~")
def _nougen_roots():
    """Existing dirs that may hold src/nougen_shards or tools/vertex_*.py, NOUGEN_DIR first."""
    obs = os.path.join(HOME, "The Observatory", "NouGen")
    cands = [os.environ.get("NOUGEN_DIR"), os.path.join(HOME, "Outpost", "NouGen"),
             os.path.join(HOME, ".nougen"), os.path.join(HOME, ".nougen", "yuki-site-main"),
             os.path.join(obs, "nougenshards")]
    return [c for c in cands if c and os.path.isdir(c)]


def _find(rel):
    """First root containing rel, or None."""
    return next((r for r in _nougen_roots() if os.path.exists(os.path.join(r, rel))), None)


# Each piece is looked up on its own: keymaker, vertex_lane and vertex_image need not share one checkout.
for _rel, _sub in (("tools/vertex_image.py", "tools"), ("tools/vertex_lane.py", "tools"),
                   ("src/nougen_shards", "src")):
    _root = _find(_rel)
    if _root and os.path.join(_root, _sub) not in sys.path:
        sys.path.append(os.path.join(_root, _sub))
NOUGEN = _find("src/nougen_shards") or "(not found)"
os.environ["NOUGEN_VAULT_DIR"] = os.path.join(HOME, ".nougen", "shards")
os.environ["NOUGEN_SECRETS_VAULT_DIR"] = os.path.join(HOME, ".nougen", "secrets")

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RENDERS = os.environ.get("YUKI_RENDERS_DIR") or os.path.join(REPO, "Cosplay_Lab", "Renders")
# 8080 is NouGenFlix on phoebus; the bridge defaults to 8093 and serves its own renders.
PORT = int(os.environ.get("YUKI_BRIDGE_PORT", "8093"))
RENDER_URL = f"http://127.0.0.1:{PORT}/renders"
ORIGINS = ["http://localhost:8081", "http://127.0.0.1:8081"]

from typing import List, Optional
from fastapi import FastAPI, File, Form, UploadFile, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

_SECRETS = {}


def secret(name: str) -> str:
    if name not in _SECRETS:
        os.environ.pop(name, None)  # env shadows the vault
        from nougen_shards import keymaker
        _SECRETS[name] = (keymaker.get_secret(name) or "").strip()
    return _SECRETS[name]


# (label, url, key name, models)
CHAIN = [
    ("nim", "https://integrate.api.nvidia.com/v1/chat/completions", "NVIDIA_API_KEY",
     ["nvidia/nemotron-3.5-lightning-30b-a3b", "mistralai/mistral-large-4-1t-a52b",
      "nvidia/nemotron-3-ultra-550b-a55b"]),
    ("openrouter", "https://openrouter.ai/api/v1/chat/completions", "OPENROUTER_API_KEY",
     ["google/gemma-4-31b-it:free", "google/gemma-4-26b-a4b-it:free"]),
    ("gemini-free-1", "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
     "GEMINI_API_KEY_FALLBACK", ["gemini-2.5-flash"]),
    ("gemini-free-2", "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
     "GEMINI_API_KEY_FALLBACK_2", ["gemini-2.5-flash"]),
]

SYSTEM = (
    "You are Yuki, a senior cosplay architect. Be brief, encouraging, focused.\n"
    "Reply with ONE JSON object and nothing else, keys: "
    '"message" (short text to the user), '
    '"action" ("generate" | "chat" | "ask_for_photo"), '
    '"refined_prompt" (a vivid photorealistic cosplay render prompt built from the request), '
    '"thought" (one line of reasoning), '
    '"style" ("cosplay" | "8bit" | "16bit" | "32bit"; cosplay unless they ask for a retro/pixel/bit render). '
    'For a bit style, refined_prompt describes the character and scene only; the render style is added for you. '
    'Use "generate" when a reference photo is attached and the user wants a render; '
    '"ask_for_photo" when they want a render but no photo is attached; otherwise "chat".'
)

app = FastAPI(title="Yuki local bridge")
app.add_middleware(CORSMiddleware, allow_origins=ORIGINS, allow_methods=["*"], allow_headers=["*"])
os.makedirs(RENDERS, exist_ok=True)
app.mount("/renders", StaticFiles(directory=RENDERS), name="renders")
MAX_REFS = int(os.environ.get("YUKI_MAX_REFS") or 4)  # nb3 takes up to 4 character refs
MAX_UPLOAD = int(os.environ.get("YUKI_MAX_UPLOAD_BYTES") or 15 * 1024 * 1024)


@app.middleware("http")
async def origin_guard(request: Request, call_next):
    """CORS only hides the reply; it does not stop a cross-site POST from spending Vertex credit.
    Browsers always send Origin on cross-site POSTs, so refuse any non-allowlisted one."""
    # DNS-rebinding guard: only answer to a loopback Host.
    host = (request.headers.get("host") or "").rsplit(":", 1)[0].strip("[]").lower()
    if host not in ("127.0.0.1", "localhost", "::1"):
        return JSONResponse({"error": "host not allowed"}, status_code=403)
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        if origin is not None and origin not in ORIGINS:
            return JSONResponse({"error": "origin not allowed"}, status_code=403)
        length = request.headers.get("content-length")
        if length and length.isdigit() and int(length) > MAX_UPLOAD:
            return JSONResponse({"error": "upload too large"}, status_code=413)
    return await call_next(request)


class UploadTooLarge(Exception):
    pass


def _copy_capped(src, dst, budget):
    """Copy src to dst, raising once more than `budget` bytes are read. Content-Length can be absent
    (chunked) or lie, so the cap is enforced on the bytes actually read."""
    used = 0
    while True:
        chunk = src.read(1024 * 1024)
        if not chunk:
            return used
        used += len(chunk)
        if used > budget:
            raise UploadTooLarge()
        dst.write(chunk)


def _flatten(messages):
    """OpenAI messages -> text-only messages; report whether an image was attached."""
    has_image, out = False, []
    for m in messages:
        c = m.get("content")
        if isinstance(c, list):
            texts = []
            for part in c:
                if part.get("type") == "text":
                    texts.append(part.get("text", ""))
                elif part.get("type") == "image_url":
                    has_image = True
            c = "\n".join(texts) + ("\n[reference photo attached]" if has_image and m.get("role") == "user" else "")
        out.append({"role": m.get("role", "user"), "content": c or ""})
    return has_image, out


def _call(url, key, model, messages, timeout=30):
    body = json.dumps({"model": model, "messages": messages, "max_tokens": 2048}).encode()
    req = urllib.request.Request(url, body, {"Authorization": "Bearer " + key,
                                             "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        j = json.load(r)
    text = (j["choices"][0]["message"].get("content") or "").strip()
    if not text:
        raise RuntimeError("empty content")
    return text


# Render styles beyond photoreal cosplay. Each wraps the subject prompt; the reference photo keeps identity.
STYLES = {
    "cosplay": None,
    "8bit": ("8-bit NES-era pixel art sprite of the person in the reference photo. "
             "Very low resolution chunky square pixels, limited 4-color-per-sprite palette, flat colors, "
             "no anti-aliasing, no gradients, simple tiled background, keep their recognizable hair, "
             "skin tone and outfit colors. Scene: {prompt}"),
    "16bit": ("16-bit SNES / Genesis era pixel art of the person in the reference photo. "
              "Crisp pixels, richer 16-64 color palette with dithered shading, detailed sprite with clear "
              "silhouette, parallax-style layered background, keep their recognizable face, hair and "
              "outfit. Scene: {prompt}"),
    "32bit": ("32-bit PS1 / Saturn era render of the person in the reference photo. "
              "Low-poly 3D model with visible polygon edges, low-resolution affine-warped textures, "
              "vertex lighting, slight dithering, 320x240 CRT look, pre-rendered style background, "
              "keep their recognizable likeness. Scene: {prompt}"),
}
_STYLE_RX = [("8bit", r"\b8[\s-]?bit\b|\bnes\b"), ("16bit", r"\b16[\s-]?bit\b|\bsnes\b|\bgenesis\b"),
             ("32bit", r"\b32[\s-]?bit\b|\bps1\b|\bpsx\b|\bplaystation 1\b"),
             ("cosplay", r"\bcosplay\b|\bphoto-?real")]


def named_style(text):
    """The style the text names first, or None when it names none."""
    hits = [(m.start(), name) for name, rx in _STYLE_RX for m in [re.search(rx, text or "", re.I)] if m]
    return min(hits)[1] if hits else None


def detect_style(*texts):
    """First style named in the texts, else cosplay."""
    for t in texts:
        found = named_style(t)
        if found:
            return found
    return "cosplay"


def style_prompt(prompt, style):
    tpl = STYLES.get(style)
    if not tpl:
        return prompt
    return tpl.format(prompt=prompt.strip() or "heroic pose")


def _structured(text, has_image, user_text):
    m = re.search(r"\{.*\}", text, re.S)
    obj = {}
    if m:
        try:
            obj = json.loads(m.group(0))
        except Exception:
            obj = {}
    if not obj:
        obj = {"message": text, "action": "chat", "refined_prompt": user_text, "thought": ""}
    obj.setdefault("message", "Let's get this render started!")
    obj.setdefault("refined_prompt", user_text)
    obj.setdefault("thought", "")
    if obj.get("action") not in ("generate", "chat", "ask_for_photo"):
        obj["action"] = "chat"
    # The user's own words win over the model's guess; an unknown value falls back to cosplay.
    asked = named_style(user_text)
    if asked:
        obj["style"] = asked
    elif obj.get("style") not in STYLES:
        obj["style"] = "cosplay"
    # Deterministic rule: a reference image means render; a render ask without one asks for it.
    if has_image and obj["action"] != "chat":
        obj["action"] = "generate"
    elif has_image and re.search(r"render|generate|cosplay|make|turn|\bbit\b|pixel", user_text, re.I):
        obj["action"] = "generate"
    if not has_image and obj["action"] == "generate":
        obj["action"] = "ask_for_photo"
    return obj


@app.get("/health")
def health():
    return {"ok": True, "chat_chain": [c[0] for c in CHAIN], "render_dir": RENDERS, "nougen": NOUGEN,
            "vertex_image": bool(_find("tools/vertex_image.py"))}


@app.post("/v1/chat/completions")
async def chat(request: Request):
    req = await request.json()
    has_image, msgs = _flatten(req.get("messages", []))
    user_text = next((m["content"] for m in reversed(msgs) if m["role"] == "user"), "")
    user_text = user_text.replace("\n[reference photo attached]", "")
    if not msgs or msgs[0]["role"] != "system":
        msgs.insert(0, {"role": "system", "content": SYSTEM})
    else:
        msgs[0]["content"] = msgs[0]["content"] + "\n\n" + SYSTEM
    errors = []
    for label, url, keyname, models in CHAIN:
        key = secret(keyname)
        if not key:
            errors.append(f"{label}: no key")
            continue
        for model in models:
            try:
                text = _call(url, key, model, msgs)
                obj = _structured(text, has_image, user_text)
                return {"id": "chatcmpl-" + uuid.uuid4().hex, "object": "chat.completion",
                        "created": int(time.time()), "model": f"{label}/{model}",
                        "choices": [{"index": 0, "finish_reason": "stop",
                                     "message": {"role": "assistant", "content": json.dumps(obj)}}]}
            except urllib.error.HTTPError as e:
                errors.append(f"{label}/{model}: HTTP {e.code}")
                if e.code in (401, 403):
                    break  # key-level failure: skip this lane's other models
            except Exception as e:
                errors.append(f"{label}/{model}: {type(e).__name__}")
    return JSONResponse({"error": {"message": "all chat routes failed", "tried": errors}}, status_code=502)


@app.post("/generate")
def generate(file: Optional[UploadFile] = File(None), files: List[UploadFile] = File(default=[]),
             prompt: str = Form(...), style: Optional[str] = Form(None)):
    """One or more reference photos: send `file` (single, what the app sends) and/or repeat `files`.
    Up to MAX_REFS images are used as identity references. `style`: cosplay (default), 8bit, 16bit, 32bit;
    when omitted it is read from the prompt text."""
    if style is not None and style not in STYLES:
        return JSONResponse({"status": "error", "error": f"unknown style; use one of {sorted(STYLES)}"},
                            status_code=400)
    style = style or detect_style(prompt)
    uploads = ([file] if file is not None else []) + list(files or [])
    uploads = [u for u in uploads if u and u.filename is not None][:MAX_REFS]
    if not uploads:
        return JSONResponse({"status": "error", "error": "send at least one reference photo (field `file` or `files`)"},
                            status_code=400)
    import vertex_image
    os.makedirs(RENDERS, exist_ok=True)
    tmpdir = tempfile.mkdtemp(prefix="yuki-ref-")
    refs = []
    remaining = MAX_UPLOAD
    try:
        for i, up in enumerate(uploads):
            suffix = os.path.splitext(up.filename or "")[1] or ".jpg"
            ref = os.path.join(tmpdir, f"ref{i}{suffix}")
            with open(ref, "wb") as fh:
                remaining -= _copy_capped(up.file, fh, remaining)
            refs.append(ref)
        saved = vertex_image.generate(style_prompt(prompt, style), model="nb3", n=1, out_dir=RENDERS,
                                      aspect="3:4", size="2K", identity=refs,
                                      prefix=f"yuki-app-{style}-" + time.strftime("%Y%m%d-%H%M%S"))
    except UploadTooLarge:
        return JSONResponse({"status": "error", "error": "upload too large"}, status_code=413)
    except Exception as e:
        return JSONResponse({"status": "error", "error": str(e)[:300]}, status_code=502)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    if not saved:
        return JSONResponse({"status": "error", "error": "no image returned (safety block or text-only reply)"},
                            status_code=502)
    return {"status": "success", "style": style, "image": f"{RENDER_URL}/{os.path.basename(saved[0])}"}


if __name__ == "__main__":
    import uvicorn
    print(f"[yuki-bridge] NOUGEN={NOUGEN} RENDERS={RENDERS} origins={ORIGINS}", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=PORT)
