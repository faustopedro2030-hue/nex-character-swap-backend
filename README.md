# NEX Character Swap backend

API backend for the private Netlify site: https://nexchatacterswap.netlify.app

## Deploy on Render
1. Open https://dashboard.render.com/blueprints and choose New Blueprint Instance.
2. Connect this repository and select branch main.
3. Render reads render.yaml and creates the service.
4. Set NEX_ACCESS_PASSWORD to a strong shared password. Render generates NEX_SESSION_SECRET.
5. Wait until Live. Open https://YOUR-SERVICE.onrender.com/healthz; it must return {"ok":true}.
6. Paste the base Render URL (without /healthz) into the NEX login page.

## Architecture
Netlify hosts the frontend. This FastAPI service handles private sessions, uploads, Viggle Remake jobs, polling, and MP4 download. Each person supplies their own Viggle API key from their browser. Keys are sent over HTTPS for a generation and are not written into GitHub, disk, or environment variables.

The only public application endpoint is /healthz. Other /api routes require the signed bearer token returned by /api/login. Uploaded files and MP4s use temporary host storage; download results promptly.

Viggle Remake uses POST https://apis.viggle.ai/v1/videos with multipart fields driving_video, character_image, enhance_mode, and watermark. The job is polled at GET /v1/videos/{id} until ready.
