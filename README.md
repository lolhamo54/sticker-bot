# sticker-bot

WhatsApp Cloud API sticker bot.

- Photo or sticker in -> 512x512 WebP sticker back.
- Video in -> animated 512x512 WebP sticker (under WhatsApp's 500KB sticker limit) plus the video's audio as an OGG/Opus voice note.

Env vars: WA_TOKEN, PHONE_NUMBER_ID, VERIFY_TOKEN, APP_SECRET (optional; when set, webhook signatures are enforced).

ffmpeg comes from the imageio-ffmpeg wheel, so no system packages are needed.
