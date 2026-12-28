from __future__ import annotations
import hashlib, hmac, json, math, mimetypes, os, re, secrets, shutil, threading, time, uuid
from pathlib import Path
from typing import Any
import requests
from fastapi import FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

API = "https://apis.viggle.ai/v1"
ROOT = Path(os.getenv("NEX_WORK_DIR", "/tmp/nex-character-swap"))
JOBS_DIR = ROOT / "jobs"
JOBS_DIR.mkdir(parents=True, exist_ok=True)
PASSWORD = os.getenv("NEX_ACCESS_PASSWORD", "").strip()
SESSION_SECRET = os.getenv("NEX_SESSION_SECRET", "")
TTL = 7 * 24 * 3600
MAX_VIDEO = 100 * 1024 * 1024
MAX_IMAGE = 20 * 1024 * 1024
KEY_RE = re.compile(r"sk-[A-Za-z0-9._-]{12,500}\Z")
VIDEO_EXT = {".mp4", ".mov", ".webm"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff"}
ORIGINS = {x.strip().rstrip("/") for x in os.getenv("NEX_FRONTEND_ORIGINS", "https://nexchatacterswap.netlify.app").split(",") if x.strip()}
ORIGIN = os.getenv("NEX_FRONTEND_ORIGIN", "https://nexchatacterswap.netlify.app").strip().rstrip("/")
if ORIGIN:
    ORIGINS.add(ORIGIN)

app = FastAPI(title="NEX Character Swap API", version="12.0.0")
# NEX uses explicit Bearer tokens, not browser cookies. Wildcard CORS is
# therefore safe here and avoids stale Netlify subdomain/origin mismatches.
# CORS is applied as the outer ASGI wrapper at the end of this file.

JOBS: dict[str, dict[str, Any]] = {}
LOCK = threading.Lock()
LOGIN_COUNTS: dict[str, tuple[int, float]] = {}
LOGIN_LOCK = threading.Lock()

def issue_session() -> str:
    expiry = int(time.time()) + TTL
    nonce = secrets.token_urlsafe(24)
    payload = f"{expiry}.{nonce}"
    sig = hmac.new(SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"

def valid_session(token: str | None) -> bool:
    if not token or not SESSION_SECRET:
        return False
    try:
        expiry_s, nonce, sig = token.split(".", 2)
        expiry = int(expiry_s)
        if expiry < int(time.time()) or expiry > int(time.time()) + TTL + 60:
            return False
        payload = f"{expiry_s}.{nonce}"
        expected = hmac.new(SESSION_SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
        return secrets.compare_digest(sig, expected)
    except (ValueError, TypeError):
        return False

def bearer(request: Request) -> str | None:
    value = request.headers.get("authorization", "")
    return value[7:].strip() if value.lower().startswith("bearer ") else None

@app.middleware("http")
async def private_api(request: Request, call_next):
    # Browser CORS preflight requests never carry the Bearer token.
    # They must reach CORSMiddleware first; otherwise the browser reports
    # a misleading "Failed to fetch" before the authenticated request runs.
    if request.method == "OPTIONS":
        return await call_next(request)
    # The login page can check harmless app metadata before it has a session.
    public_paths = {"/api/login", "/api/logout", "/api/status"}
    if request.url.path.startswith("/api/") and request.url.path not in public_paths:
        if not valid_session(bearer(request)):
            return JSONResponse({"detail": "Esta web es privada. Inicia sesión para continuar."}, status_code=401)
    return await call_next(request)

def set_job(job_id: str, **values):
    with LOCK:
        if job_id in JOBS:
            JOBS[job_id].update(values)

def safe_name(value: str, fallback: str) -> str:
    name = Path(value or fallback).name
    name = "".join(c for c in name if c.isalnum() or c in "._- ").strip()
    return name[:100] or fallback

async def save_upload(file: UploadFile, dest: Path, allowed: set[str], limit: int):
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in allowed:
        raise HTTPException(400, f"Formato no permitido: {suffix or 'desconocido'}.")
    total = 0
    try:
        with dest.open("wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    raise HTTPException(413, "El archivo supera el límite permitido.")
                out.write(chunk)
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    if total == 0:
        dest.unlink(missing_ok=True)
        raise HTTPException(400, "El archivo está vacío.")

def normalize_mode(mode: str) -> str:
    # Keep the older frontend label "lite", but Viggle's API calls this "normal".
    value = (mode or "").strip().lower()
    return {"lite": "normal", "standard": "normal"}.get(value, value)


def mode_limits(mode: str):
    # Viggle Remake currently accepts normal/planner for 5–16 s and agent for 5–60 s.
    modes = {"normal": (5, 16, 1), "planner": (5, 16, 5), "agent": (5, 60, 10)}
    api_mode = normalize_mode(mode)
    if api_mode not in modes:
        raise ValueError("Selecciona un modo válido.")
    return modes[api_mode]

def viggle_error(resp: requests.Response) -> str:
    try:
        body = resp.json()
        err = body.get("error", body) if isinstance(body, dict) else body
        if isinstance(err, dict):
            return str(err.get("message") or err.get("detail") or json.dumps(err, ensure_ascii=False))
        return str(err)
    except Exception:
        return (resp.text or f"HTTP {resp.status_code}")[:800]

def worker(job_id: str, key: str, video: Path, image: Path, folder: Path, mode: str, duration: float, watermark: bool):
    output = folder / "NEX_result.mp4"
    try:
        minimum, maximum, rate = mode_limits(mode)
        if duration and not minimum <= duration <= maximum:
            raise RuntimeError(f"El modo {mode.upper()} acepta {minimum}–{maximum} segundos; tu vídeo dura {duration:.2f} s.")
        set_job(job_id, status="running", progress=7, message="Enviando vídeo e imagen a Viggle Remake…")
        headers = {"Authorization": f"Bearer {key}"}
        with video.open("rb") as vf, image.open("rb") as im:
            resp = requests.post(API + "/videos", headers=headers,
                data={"enhance_mode": normalize_mode(mode), "watermark": "true" if watermark else "false"},
                files={
                    "driving_video": (video.name, vf, mimetypes.guess_type(video.name)[0] or "video/mp4"),
                    "character_image": (image.name, im, mimetypes.guess_type(image.name)[0] or "image/jpeg")
                }, timeout=(30, 900))
        if not resp.ok:
            detail = viggle_error(resp)
            if resp.status_code == 401:
                raise RuntimeError("Viggle rechazó la clave API (401). Comprueba que sea correcta.")
            if resp.status_code == 402:
                raise RuntimeError("No hay créditos suficientes en esa cuenta de Viggle (402).")
            if resp.status_code == 429:
                raise RuntimeError(f"Viggle limitó temporalmente las solicitudes (429): {detail}")
            raise RuntimeError(f"Viggle respondió HTTP {resp.status_code}: {detail}")
        remote = resp.json()
        remote_id = remote.get("id")
        if not remote_id:
            raise RuntimeError("Viggle aceptó la solicitud, pero no devolvió un ID de trabajo.")
        charged = math.ceil(duration) * rate if duration else None
        note = f"Coste estimado: {charged} créditos." if charged else "Viggle calculará el coste según la duración."
        set_job(job_id, status="processing", progress=13, viggle_id=remote_id, message=f"Viggle aceptó el trabajo. {note}")
        failures = 0
        for attempt in range(720):
            time.sleep(10)
            # A paid Viggle job may continue after a temporary polling failure.
            try:
                poll = requests.get(f"{API}/videos/{remote_id}", headers=headers, timeout=(20, 90))
                if poll.status_code == 429 or poll.status_code >= 500:
                    raise requests.HTTPError(f"HTTP {poll.status_code}")
                if not poll.ok:
                    raise RuntimeError(f"Error consultando Viggle (HTTP {poll.status_code}): {viggle_error(poll)} (ID {remote_id})")
                result = poll.json()
            except (requests.RequestException, ValueError) as exc:
                failures += 1
                if failures >= 30:
                    raise RuntimeError(f"No se pudo consultar Viggle. El trabajo puede seguir allí con ID {remote_id}.") from exc
                set_job(job_id, message="Conexión con Viggle interrumpida. Reintentando…")
                continue
            failures = 0
            state = str(result.get("status", "")).lower()
            if state == "ready":
                url = result.get("video_url")
                if not url:
                    raise RuntimeError("Viggle terminó, pero no devolvió el enlace del MP4.")
                set_job(job_id, progress=92, message="Vídeo listo. Descargando el MP4…")
                for retry in range(3):
                    try:
                        download = requests.get(url, stream=True, timeout=(30, 900))
                        download.raise_for_status()
                        size = 0
                        with output.open("wb") as out:
                            for chunk in download.iter_content(1024 * 1024):
                                if chunk:
                                    out.write(chunk)
                                    size += len(chunk)
                        break
                    except requests.RequestException as exc:
                        if retry == 2:
                            raise RuntimeError(f"No se pudo descargar el MP4. Recupéralo en Viggle antes de 24 h (ID {remote_id}).") from exc
                        time.sleep(5)
                if size < 1024:
                    raise RuntimeError("El archivo descargado no parece ser un MP4 válido.")
                set_job(job_id, status="done", progress=100, message="Reemplazo terminado. Ya puedes descargar el MP4.", output=str(output))
                return
            if state in {"failed", "cancelled"}:
                raise RuntimeError(f"Viggle terminó con estado {state}: {result.get('error') or result.get('message') or ''}")
            queue = result.get("queue_position")
            msg = f"Viggle está en cola (posición {queue})." if queue is not None else "Viggle está procesando el reemplazo…"
            set_job(job_id, progress=min(88, 16 + int(attempt / 720 * 70)), message=msg)
        raise TimeoutError("Viggle sigue procesando; se agotó el tiempo máximo de espera.")
    except requests.RequestException as exc:
        set_job(job_id, status="error", progress=0, message=f"No se pudo conectar con Viggle: {str(exc)[:500]}")
    except Exception as exc:
        set_job(job_id, status="error", progress=0, message=str(exc)[:900] or exc.__class__.__name__)
    finally:
        key = ""

def job_for(job_id: str, token: str | None):
    if not token:
        raise HTTPException(401, "Falta el token del trabajo.")
    with LOCK:
        job = JOBS.get(job_id)
        expected = job.get("token_hash") if job else None
    digest = hashlib.sha256(token.encode()).hexdigest()
    if not expected or not secrets.compare_digest(expected, digest):
        raise HTTPException(404, "Trabajo no encontrado o token incorrecto.")
    with LOCK:
        job = JOBS.get(job_id)
        if not job:
            raise HTTPException(404, "Trabajo no encontrado.")
        return dict(job)

@app.get("/healthz")
async def healthz():
    return {"ok": True}

@app.post("/api/login")
async def login(request: Request):
    if not PASSWORD or not SESSION_SECRET:
        raise HTTPException(503, "Falta configurar NEX_ACCESS_PASSWORD o NEX_SESSION_SECRET en Render.")
    ip = request.client.host if request.client else "unknown"
    now = time.time()
    with LOGIN_LOCK:
        count, since = LOGIN_COUNTS.get(ip, (0, now))
        if now - since > 600:
            count, since = 0, now
        if count >= 8:
            raise HTTPException(429, "Demasiados intentos. Espera 10 minutos.")
    try:
        body = await request.json()
    except Exception:
        body = {}
    supplied = body.get("password", "") if isinstance(body, dict) else ""
    if not isinstance(supplied, str) or not secrets.compare_digest(supplied.strip().encode("utf-8", "replace"), PASSWORD.encode("utf-8")):
        with LOGIN_LOCK:
            LOGIN_COUNTS[ip] = (count + 1, since)
        raise HTTPException(401, "Contraseña incorrecta.")
    with LOGIN_LOCK:
        LOGIN_COUNTS.pop(ip, None)
    return {"ok": True, "session_token": issue_session()}

@app.post("/api/logout")
async def logout():
    return {"ok": True}

@app.get("/api/status")
async def status():
    return {
        "app": "NEX Character Swap", "version": "12.1.0", "provider": "Viggle Remake API",
        "api_key_mode": "per-browser-session", "base_url": API,
        "modes": {
            "lite": {"enhance_mode": "normal", "minimum_seconds": 5, "maximum_seconds": 16, "credits_per_second": 1},
            "planner": {"enhance_mode": "planner", "minimum_seconds": 5, "maximum_seconds": 16, "credits_per_second": 5},
            "agent": {"enhance_mode": "agent", "minimum_seconds": 5, "maximum_seconds": 60, "credits_per_second": 10}
        },
        "limits": {"video_mb": 100, "image_mb": 20, "video_formats": ["MP4", "MOV", "WebM"]}
    }

@app.post("/api/generate-replace")
async def generate_replace(
    api_key: str = Form(...), video: UploadFile = File(...), character: UploadFile = File(...),
    mode: str = Form("lite"), duration_seconds: float = Form(0), watermark: bool = Form(False)
):
    key = api_key.strip()
    if not KEY_RE.fullmatch(key):
        raise HTTPException(400, "La clave Viggle no tiene el formato esperado (debe comenzar por sk-).")
    try:
        minimum, maximum, _ = mode_limits(mode)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if duration_seconds and not minimum <= duration_seconds <= maximum:
        raise HTTPException(400, f"El modo {mode.upper()} acepta vídeos de {minimum} a {maximum} segundos; tu vídeo dura {duration_seconds:.2f} s.")
    job_id = uuid.uuid4().hex
    token = secrets.token_urlsafe(32)
    folder = JOBS_DIR / job_id
    folder.mkdir(parents=True, exist_ok=True)
    video_path = folder / safe_name(video.filename or "video.mp4", "video.mp4")
    image_path = folder / safe_name(character.filename or "personaje.png", "personaje.png")
    try:
        await save_upload(video, video_path, VIDEO_EXT, MAX_VIDEO)
        await save_upload(character, image_path, IMAGE_EXT, MAX_IMAGE)
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    with LOCK:
        JOBS[job_id] = {
            "status": "queued", "progress": 3, "message": "Archivos preparados. Enviando a Viggle…",
            "created": time.time(), "output": None,
            "token_hash": hashlib.sha256(token.encode()).hexdigest()
        }
    threading.Thread(target=worker, args=(job_id, key, video_path, image_path, folder, mode, duration_seconds, watermark), daemon=True).start()
    return {"job_id": job_id, "job_token": token, "status": "queued", "provider": "Viggle Remake API"}

@app.get("/api/jobs/{job_id}")
async def job_status(job_id: str, x_nex_job_token: str | None = Header(default=None, alias="X-NEX-Job-Token")):
    job = job_for(job_id, x_nex_job_token)
    return {k: v for k, v in job.items() if k not in {"output", "token_hash"}} | {"has_output": bool(job.get("output"))}

@app.get("/api/jobs/{job_id}/download")
async def download(job_id: str, x_nex_job_token: str | None = Header(default=None, alias="X-NEX-Job-Token")):
    job = job_for(job_id, x_nex_job_token)
    output = job.get("output")
    if not output or not Path(output).is_file():
        raise HTTPException(404, "El vídeo todavía no está disponible.")
    return FileResponse(output, filename=f"NEX_{job_id[:12]}.mp4", media_type="video/mp4")


# Apply CORS outside FastAPI's auth middleware. This ensures preflight OPTIONS
# requests are answered before the private API middleware checks Bearer tokens.
app = asgi_app = CORSMiddleware(
    app,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition"],
    max_age=600,
)
