import asyncio
import collections
import hashlib
import hmac
import io
import json
import logging
import os
import shutil
import subprocess
import tempfile

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import PlainTextResponse
from PIL import Image, ImageDraw

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("stickerbot")

try:
    import imageio_ffmpeg

    FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
except Exception:  # pragma: no cover - fallback when a system ffmpeg exists
    FFMPEG = shutil.which("ffmpeg")

VERIFY_TOKEN = os.environ.get("VERIFY_TOKEN", "stickerbot-verify")
WA_TOKEN = os.environ.get("WA_TOKEN", "")
PHONE_NUMBER_ID = os.environ.get("PHONE_NUMBER_ID", "")
APP_SECRET = os.environ.get("APP_SECRET", "")
GRAPH = os.environ.get("GRAPH_VERSION", "v21.0")
API = f"https://graph.facebook.com/{GRAPH}"

STICKER_MAX_BYTES = 450_000
SEEN = set()
STATUSES = collections.deque(maxlen=100)
PENDING = {}
TASKS = set()

app = FastAPI()


@app.get("/")
def root():
    return {"service": "sticker-bot", "status": "ok", "ffmpeg": bool(FFMPEG)}


def _test_images():
    img = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((16, 16, 496, 496), fill=(255, 80, 0, 255))
    d.rectangle((196, 166, 316, 346), fill=(255, 255, 255, 255))
    w = io.BytesIO()
    img.save(w, "WEBP", quality=85, method=6)
    rgb = Image.new("RGB", (512, 512), (30, 120, 200))
    dr = ImageDraw.Draw(rgb)
    dr.ellipse((16, 16, 496, 496), fill=(255, 80, 0))
    j = io.BytesIO()
    rgb.save(j, "JPEG", quality=85)
    return w.getvalue(), j.getvalue()


@app.get("/selftest")
async def selftest(request: Request):
    if request.query_params.get("token") != VERIFY_TOKEN:
        return PlainTextResponse("forbidden", status_code=403)
    to = request.query_params.get("to") or ""
    if not to:
        return PlainTextResponse("missing to", status_code=400)
    res = {}
    ok, mid = await _send(
        {"messaging_product": "whatsapp", "to": to, "type": "text",
         "text": {"body": "Bot test 1 of 3: plain text. If you see this, text delivery works."}},
        "text",
    )
    res["text"] = {"ok": ok, "id": mid}
    webp, jpeg = await asyncio.to_thread(_test_images)
    res["sticker_bytes"] = len(webp)
    try:
        sid = await upload_media(webp, "image/webp", "sticker.webp")
        ok, mid = await send_sticker(to, sid)
        res["sticker"] = {"ok": ok, "id": mid}
    except Exception as e:
        res["sticker"] = {"error": str(e)[:300]}
    await send_image(to, jpeg)
    res["image_bytes"] = len(jpeg)
    return res


@app.get("/statuses")
def statuses(request: Request):
    if request.query_params.get("token") != VERIFY_TOKEN:
        return PlainTextResponse("forbidden", status_code=403)
    return {"statuses": list(STATUSES)}


@app.get("/webhook")
def verify(request: Request):
    q = request.query_params
    if q.get("hub.mode") == "subscribe" and q.get("hub.verify_token") == VERIFY_TOKEN:
        return PlainTextResponse(q.get("hub.challenge", ""))
    return PlainTextResponse("forbidden", status_code=403)


def valid_signature(body: bytes, header: str) -> bool:
    if not APP_SECRET:
        return True
    if not header or not header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(APP_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header)


@app.post("/webhook")
async def receive(request: Request):
    body = await request.body()
    if not valid_signature(body, request.headers.get("x-hub-signature-256", "")):
        log.warning("bad signature")
        return Response(status_code=403)
    try:
        data = await request.json()
    except Exception:
        return Response(status_code=400)

    for entry in data.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            if value.get("errors"):
                log.error("webhook errors: %s", json.dumps(value["errors"])[:1500])
            for st in value.get("statuses", []):
                rec = {
                    "id": st.get("id"),
                    "status": st.get("status"),
                    "recipient": st.get("recipient_id"),
                    "ts": st.get("timestamp"),
                    "conversation": (st.get("conversation") or {}).get("id"),
                    "errors": st.get("errors"),
                }
                STATUSES.append(rec)
                log.info("status %s -> %s recipient=%s errors=%s",
                         rec["id"], rec["status"], rec["recipient"],
                         json.dumps(rec["errors"])[:800] if rec["errors"] else "none")
                if rec["status"] == "failed":
                    fb = PENDING.pop(rec["id"], None)
                    if fb:
                        log.warning("sticker %s failed, sending image fallback", rec["id"])
                        task = asyncio.create_task(send_image(fb["to"], fb["image"]))
                        TASKS.add(task)
                        task.add_done_callback(TASKS.discard)
            for msg in value.get("messages", []):
                mid = msg.get("id")
                if mid and mid in SEEN:
                    continue
                if mid:
                    SEEN.add(mid)
                    if len(SEEN) > 2000:
                        SEEN.clear()
                task = asyncio.create_task(safe_handle(msg))
                TASKS.add(task)
                task.add_done_callback(TASKS.discard)
    return {"status": "ok"}


async def safe_handle(msg: dict) -> None:
    try:
        await handle_message(msg)
    except Exception:
        log.exception("handler failed")


async def handle_message(msg: dict) -> None:
    sender = msg.get("from")
    if not sender:
        return
    mtype = msg.get("type")
    log.info("message from %s type=%s", sender, mtype)

    if mtype in ("image", "sticker"):
        media_id = msg[mtype]["id"]
        raw = await fetch_media(media_id)
        sticker = await asyncio.to_thread(make_sticker, raw)
        new_id = await upload_media(sticker, "image/webp", "sticker.webp")
        ok, _ = await send_sticker(sender, new_id, fallback_image=raw)
        if not ok:
            await send_image(sender, raw)
        return

    if mtype == "video":
        if not FFMPEG:
            await send_text(sender, "Video support is not available on this server.")
            return
        media_id = msg["video"]["id"]
        raw = await fetch_media(media_id)
        log.info("video received: %d bytes", len(raw))
        sticker, audio, video = await asyncio.to_thread(process_video, raw)
        if not sticker:
            await send_text(sender, "I could not turn that video into a sticker.")
            return
        new_id = await upload_media(sticker, "image/webp", "sticker.webp")
        await send_sticker(sender, new_id)
        if video:
            video_id = await upload_media(video, "video/mp4", "clip.mp4")
            await send_video(sender, video_id)
        if audio:
            audio_id = await upload_media(audio, "audio/ogg", "voice.ogg")
            await send_audio(sender, audio_id, voice=True)
        return

    await send_text(
        sender,
        "Send me a photo or a video and I will send it back as a sticker. "
        "Videos also come back with their sound: the clip itself plus a voice note.",
    )


def make_sticker(raw: bytes) -> bytes:
    img = Image.open(io.BytesIO(raw))
    img = img.convert("RGBA")
    side = max(img.size)
    canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    canvas.paste(img, ((side - img.width) // 2, (side - img.height) // 2), img)
    canvas = canvas.resize((512, 512), Image.LANCZOS)
    blob = b""
    for q in (90, 80, 70, 55, 40, 25):
        out = io.BytesIO()
        canvas.save(out, "WEBP", quality=q, method=6)
        blob = out.getvalue()
        if len(blob) <= 90_000:  # WhatsApp static sticker limit is 100 KB
            break
    log.info("sticker bytes=%d", len(blob))
    return blob


def _run(args, timeout=240):
    return subprocess.run(args, capture_output=True, timeout=timeout)


def process_video(raw: bytes):
    """Return (animated_webp or None, ogg_opus or None, mp4 with sound or None)."""
    sticker = None
    audio = None
    video = None
    with tempfile.TemporaryDirectory() as d:
        src = os.path.join(d, "in")
        with open(src, "wb") as f:
            f.write(raw)

        attempts = [(12, 60, 6), (10, 50, 6), (8, 40, 5), (8, 25, 4), (6, 20, 3)]
        for fps, q, dur in attempts:
            out = os.path.join(d, f"s_{fps}_{q}.webp")
            vf = (
                "scale=512:512:force_original_aspect_ratio=decrease,"
                f"pad=512:512:(ow-iw)/2:(oh-ih)/2:color=black@0,fps={fps}"
            )
            try:
                _run(
                    [
                        FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
                        "-t", str(dur), "-i", src, "-vf", vf,
                        "-c:v", "libwebp_anim", "-lossless", "0",
                        "-q:v", str(q), "-loop", "0", "-an", out,
                    ]
                )
            except Exception:
                log.exception("ffmpeg sticker attempt failed fps=%s q=%s", fps, q)
                continue
            if not os.path.exists(out):
                continue
            blob = open(out, "rb").read()
            log.info("sticker attempt fps=%s q=%s bytes=%d", fps, q, len(blob))
            if len(blob) <= STICKER_MAX_BYTES:
                sticker = blob
                break
            if sticker is None or len(blob) < len(sticker):
                sticker = blob

        aout = os.path.join(d, "voice.ogg")
        try:
            _run(
                [
                    FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
                    "-i", src, "-vn", "-c:a", "libopus",
                    "-b:a", "32k", "-ac", "1", "-ar", "48000", aout,
                ]
            )
        except Exception:
            log.exception("ffmpeg audio extraction failed")
        if os.path.exists(aout) and os.path.getsize(aout) > 1200:
            audio = open(aout, "rb").read()
            log.info("voice note bytes=%d", len(audio))

        # Playable copy of the clip with its sound, as an extra message.
        for w, crf in ((640, 30), (480, 34), (360, 36)):
            vout = os.path.join(d, f"v_{w}.mp4")
            vf = (
                f"scale={w}:{w}:force_original_aspect_ratio=decrease:"
                "force_divisible_by=2,fps=24"
            )
            try:
                _run(
                    [
                        FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
                        "-t", "20", "-i", src,
                        "-map", "0:v:0", "-map", "0:a:0?",
                        "-vf", vf,
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
                        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "64k", "-ac", "2",
                        "-movflags", "+faststart", vout,
                    ]
                )
            except Exception:
                log.exception("ffmpeg video encode failed w=%s", w)
                continue
            if not os.path.exists(vout):
                continue
            blob = open(vout, "rb").read()
            log.info("video copy w=%s crf=%s bytes=%d", w, crf, len(blob))
            if 1000 < len(blob) <= 14_000_000:
                video = blob
                break
    return sticker, audio, video


async def fetch_media(media_id: str) -> bytes:
    headers = {"Authorization": f"Bearer {WA_TOKEN}"}
    async with httpx.AsyncClient(timeout=60) as client:
        meta = await client.get(f"{API}/{media_id}", headers=headers)
        meta.raise_for_status()
        url = meta.json()["url"]
        blob = await client.get(url, headers=headers)
        blob.raise_for_status()
        return blob.content


async def upload_media(data: bytes, mime: str, filename: str) -> str:
    headers = {"Authorization": f"Bearer {WA_TOKEN}"}
    files = {"file": (filename, data, mime)}
    payload = {"messaging_product": "whatsapp", "type": mime}
    async with httpx.AsyncClient(timeout=120) as client:
        r = await client.post(
            f"{API}/{PHONE_NUMBER_ID}/media", headers=headers, data=payload, files=files
        )
        r.raise_for_status()
        return r.json()["id"]


async def _send(payload: dict, what: str) -> bool:
    headers = {"Authorization": f"Bearer {WA_TOKEN}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post(f"{API}/{PHONE_NUMBER_ID}/messages", headers=headers, json=payload)
        log.info("send %s -> %s", what, r.status_code)
        if r.status_code >= 300:
            log.error("send %s failed: %s", what, r.text[:500])
            return False, None
        try:
            mid = r.json().get("messages", [{}])[0].get("id")
        except Exception:
            mid = None
        return True, mid


async def send_sticker(to: str, media_id: str, fallback_image: bytes = None):
    ok, mid = await _send(
        {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
            "type": "sticker",
            "sticker": {"id": media_id},
        },
        "sticker",
    )
    if ok and mid and fallback_image:
        PENDING[mid] = {"to": to, "image": fallback_image}
        if len(PENDING) > 20:
            PENDING.pop(next(iter(PENDING)))
    return ok, mid


async def send_image(to: str, data: bytes) -> None:
    try:
        media_id = await upload_media(data, "image/jpeg", "image.jpg")
    except Exception:
        log.exception("image upload failed")
        return
    await _send(
        {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
            "type": "image",
            "image": {"id": media_id},
        },
        "image",
    )


async def send_audio(to: str, media_id: str, voice: bool = True) -> None:
    base = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "audio",
    }
    if voice:
        ok, _ = await _send({**base, "audio": {"id": media_id, "voice": True}}, "audio (voice)")
        if ok:
            return
    await _send({**base, "audio": {"id": media_id}}, "audio")


async def send_video(to: str, media_id: str) -> None:
    await _send(
        {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to,
            "type": "video",
            "video": {"id": media_id},
        },
        "video",
    )


async def send_text(to: str, text: str) -> None:
    await _send(
        {"messaging_product": "whatsapp", "to": to, "type": "text", "text": {"body": text}},
        "text",
    )
