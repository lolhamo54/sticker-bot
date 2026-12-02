import hashlib
import hmac
import io
import logging
import os

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import PlainTextResponse
from PIL import Image

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("stickerbot")

VERIFY_TOKEN = os.environ.get("VERIFY_TOKEN", "stickerbot-verify")
WA_TOKEN = os.environ.get("WA_TOKEN", "")
PHONE_NUMBER_ID = os.environ.get("PHONE_NUMBER_ID", "")
APP_SECRET = os.environ.get("APP_SECRET", "")
GRAPH = os.environ.get("GRAPH_VERSION", "v21.0")
API = f"https://graph.facebook.com/{GRAPH}"

app = FastAPI()


@app.get("/")
def root():
    return {"service": "sticker-bot", "status": "ok"}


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
            for msg in value.get("messages", []):
                try:
                    await handle_message(msg)
                except Exception:
                    log.exception("handler failed")
    return {"status": "ok"}


async def handle_message(msg: dict) -> None:
    sender = msg.get("from")
    if not sender:
        return
    mtype = msg.get("type")
    log.info("message from %s type=%s", sender, mtype)

    if mtype == "image":
        media_id = msg["image"]["id"]
        raw = await fetch_media(media_id)
        sticker = make_sticker(raw)
        new_id = await upload_media(sticker, "image/webp")
        await send_sticker(sender, new_id)
        return

    if mtype == "sticker":
        media_id = msg["sticker"]["id"]
        raw = await fetch_media(media_id)
        sticker = make_sticker(raw)
        new_id = await upload_media(sticker, "image/webp")
        await send_sticker(sender, new_id)
        return

    await send_text(sender, "Send me a photo or a sticker and I will send it back as a sticker.")


def make_sticker(raw: bytes) -> bytes:
    img = Image.open(io.BytesIO(raw))
    img = img.convert("RGBA")
    side = max(img.size)
    canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    canvas.paste(img, ((side - img.width) // 2, (side - img.height) // 2), img)
    canvas = canvas.resize((512, 512), Image.LANCZOS)
    out = io.BytesIO()
    canvas.save(out, "WEBP", quality=90, method=6)
    return out.getvalue()


async def fetch_media(media_id: str) -> bytes:
    headers = {"Authorization": f"Bearer {WA_TOKEN}"}
    async with httpx.AsyncClient(timeout=30) as client:
        meta = await client.get(f"{API}/{media_id}", headers=headers)
        meta.raise_for_status()
        url = meta.json()["url"]
        blob = await client.get(url, headers=headers)
        blob.raise_for_status()
        return blob.content


async def upload_media(data: bytes, mime: str) -> str:
    headers = {"Authorization": f"Bearer {WA_TOKEN}"}
    files = {"file": ("sticker.webp", data, mime)}
    payload = {"messaging_product": "whatsapp", "type": mime}
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(
            f"{API}/{PHONE_NUMBER_ID}/media", headers=headers, data=payload, files=files
        )
        r.raise_for_status()
        return r.json()["id"]


async def send_sticker(to: str, media_id: str) -> None:
    headers = {"Authorization": f"Bearer {WA_TOKEN}", "Content-Type": "application/json"}
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": to,
        "type": "sticker",
        "sticker": {"id": media_id},
    }
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(f"{API}/{PHONE_NUMBER_ID}/messages", headers=headers, json=payload)
        log.info("send sticker -> %s", r.status_code)
        if r.status_code >= 300:
            log.error("send failed: %s", r.text[:500])


async def send_text(to: str, text: str) -> None:
    headers = {"Authorization": f"Bearer {WA_TOKEN}", "Content-Type": "application/json"}
    payload = {
        "messaging_product": "whatsapp",
        "to": to,
        "type": "text",
        "text": {"body": text},
    }
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(f"{API}/{PHONE_NUMBER_ID}/messages", headers=headers, json=payload)
        log.info("send text -> %s", r.status_code)
