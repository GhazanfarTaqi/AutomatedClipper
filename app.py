"""ClipBot dashboard: FastAPI backend. Run: uvicorn app:app --host 127.0.0.1 --port 8000"""
import json, math, mimetypes, os, secrets, shutil, sqlite3, subprocess, sys, threading, time, uuid, datetime as dt
from pathlib import Path
from urllib.parse import urlencode
import requests
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool
from apscheduler.schedulers.background import BackgroundScheduler
import ai_video

ROOT = Path(__file__).parent
DB = ROOT / "clipbot.db"
OUT = ROOT / "out"; OUT.mkdir(exist_ok=True)
VIDEO_DIR = ROOT / "video_uploads"; VIDEO_DIR.mkdir(exist_ok=True)
BASE = os.environ.get("CLIPBOT_BASE_URL", "http://localhost:8000").rstrip("/")
G = "https://graph.facebook.com/v21.0"
GV = "https://graph-video.facebook.com/v21.0"
MAX_VIDEO_BYTES = 2 * 1024 * 1024 * 1024
MAX_VIDEO_SECONDS = 4 * 60 * 60
MAX_CLIP_SECONDS = 180
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".mkv", ".webm"}
AI_DEFAULTS = {
    "provider": "groq",
    "chat_model": ai_video.CHAT_MODEL_DEFAULT,
    "transcription_model": ai_video.TRANSCRIBE_MODEL_DEFAULT,
}

DEFAULTS = {
    "game_name": "Grand Theft Auto VI", "lookback_hours": 6, "min_views": 50, "max_seconds": 60,
    "max_posts_per_run": 3, "hashtags": "#GTA6 #GTAVI #gaming",
    "post_youtube": True, "post_facebook": True, "post_instagram": True,
    "youtube_privacy": "private", "auto_run": False, "interval_minutes": 60,
}

# ---------- storage ----------
def db():
    c = sqlite3.connect(DB); c.row_factory = sqlite3.Row
    c.executescript("""
    CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
    CREATE TABLE IF NOT EXISTS streamers(login TEXT PRIMARY KEY, name TEXT, avatar TEXT, permission INT DEFAULT 0);
    CREATE TABLE IF NOT EXISTS posted(clip_id TEXT PRIMARY KEY, streamer TEXT, title TEXT, yt TEXT, fb TEXT, ig TEXT, ts TEXT);
    CREATE TABLE IF NOT EXISTS log(id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, msg TEXT);
    CREATE TABLE IF NOT EXISTS media_jobs(
        id TEXT PRIMARY KEY, original_name TEXT, extension TEXT, duration REAL,
        status TEXT, transcript TEXT, candidates TEXT, error TEXT,
        preview_start REAL, preview_end REAL, post_results TEXT, created_at TEXT
    );""")
    return c

def kv_get(k, default=None):
    with db() as c:
        r = c.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    return json.loads(r["v"]) if r else default

def kv_set(k, v):
    with db() as c:
        c.execute("INSERT OR REPLACE INTO kv VALUES(?,?)", (k, json.dumps(v)))

def settings():
    return {**DEFAULTS, **kv_get("settings", {})}

def ai_config():
    return {**AI_DEFAULTS, **kv_get("ai_settings", {})}

def ai_api_key():
    return kv_get("ai_api_key", "") or ""

def media_job(video_id):
    if not video_id or not all(ch in "0123456789abcdef" for ch in video_id.lower()):
        raise HTTPException(404, "Video not found")
    with db() as c:
        row = c.execute("SELECT * FROM media_jobs WHERE id=?", (video_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Video not found")
    return dict(row)

def media_video_path(job):
    return VIDEO_DIR / f"{job['id']}{job['extension']}"

def media_preview_path(video_id):
    return VIDEO_DIR / f"{video_id}_preview.mp4"

def update_media_job(video_id, **fields):
    allowed = {"status", "transcript", "candidates", "error", "preview_start", "preview_end", "post_results"}
    if not fields or any(key not in allowed for key in fields):
        raise ValueError("Invalid media job update")
    assignments = ", ".join(f"{key}=?" for key in fields)
    values = [json.dumps(value) if key in {"transcript", "candidates", "post_results"} and value is not None else value
              for key, value in fields.items()]
    with db() as c:
        c.execute(f"UPDATE media_jobs SET {assignments} WHERE id=?", (*values, video_id))

def media_job_response(job):
    return {
        "id": job["id"], "original_name": job["original_name"], "duration": job["duration"],
        "status": job["status"], "transcript": json.loads(job["transcript"] or "[]"),
        "candidates": json.loads(job["candidates"] or "[]"), "error": job["error"],
        "preview_ready": media_preview_path(job["id"]).is_file(),
        "preview_start": job["preview_start"], "preview_end": job["preview_end"],
        "post_results": json.loads(job["post_results"] or "{}"), "created_at": job["created_at"],
    }

def log(msg):
    print(msg)
    with db() as c:
        c.execute("INSERT INTO log(ts,msg) VALUES(?,?)", (dt.datetime.now().strftime("%m-%d %H:%M:%S"), msg))

# ---------- app ----------
app = FastAPI()
sched = BackgroundScheduler()
run_lock = threading.Lock()
oauth_states = set()
media_analysis_lock = threading.Lock()
active_media_analysis = set()

@app.on_event("startup")
def _start():
    sched.start(); reschedule()

def reschedule():
    s = settings()
    if sched.get_job("clip"):
        sched.remove_job("clip")
    if s["auto_run"]:
        sched.add_job(run_job, "interval", minutes=max(5, int(s["interval_minutes"])), id="clip")

@app.get("/")
def index():
    return FileResponse(ROOT / "index.html")

# ----- credentials / status -----
CRED_KEYS = ["twitch_client_id", "twitch_client_secret", "google_client_id", "google_client_secret",
             "meta_app_id", "meta_app_secret", "meta_config_id"]

@app.get("/api/status")
def status():
    cr, meta, yt = kv_get("creds", {}), kv_get("meta", {}), kv_get("youtube", {})
    return {
        "creds_set": {k: bool(cr.get(k)) for k in CRED_KEYS},
        "youtube_connected": bool(yt.get("refresh_token")),
        "meta_connected": bool(meta.get("user_token")),
        "pages": [{"id": p["id"], "name": p["name"], "ig": (p.get("instagram_business_account") or {}).get("username")}
                  for p in meta.get("pages", [])],
        "selected_page": meta.get("page_id"), "ig_username": meta.get("ig_username"),
        "redirects": {"google": f"{BASE}/auth/google/callback", "meta": f"{BASE}/auth/meta/callback"},
        "running": run_lock.locked(),
    }

@app.put("/api/credentials")
async def put_creds(req: Request):
    body = await req.json()
    cr = kv_get("creds", {})
    cr.update({k: v.strip() for k, v in body.items() if k in CRED_KEYS and v.strip()})
    kv_set("creds", cr)
    return {"ok": True}

@app.get("/api/settings")
def get_settings(): return settings()

@app.put("/api/settings")
async def put_settings(req: Request):
    body = await req.json()
    kv_set("settings", {k: body[k] for k in DEFAULTS if k in body})
    reschedule()
    return settings()

# ----- AI configuration and user-supplied videos -----
@app.get("/api/ai/settings")
def get_ai_settings():
    return {**ai_config(), "api_key_set": bool(ai_api_key())}

@app.put("/api/ai/settings")
async def put_ai_settings(req: Request):
    body = await req.json()
    config = ai_config()
    provider = body.get("provider", config["provider"])
    if provider != "groq":
        raise HTTPException(400, "Only Groq is currently supported")
    config["provider"] = provider
    for key in ("chat_model", "transcription_model"):
        if key in body:
            value = str(body[key]).strip()
            if not value or len(value) > 160 or any(ord(char) < 33 for char in value):
                raise HTTPException(400, f"Enter a valid {key.replace('_', ' ')}")
            config[key] = value
    kv_set("ai_settings", config)

    if body.get("clear_api_key"):
        kv_set("ai_api_key", "")
    elif "api_key" in body and str(body["api_key"]).strip():
        kv_set("ai_api_key", str(body["api_key"]).strip())
    return get_ai_settings()

@app.post("/api/ai/test")
def test_ai_connection():
    key = ai_api_key()
    if not key:
        raise HTTPException(400, "Save a Groq API key first")
    config = ai_config()
    try:
        reply = ai_video.test_chat_model(key, config["chat_model"])
    except (requests.RequestException, RuntimeError) as exc:
        raise HTTPException(502, f"Groq connection test failed: {str(exc)[:500]}") from exc
    return {"ok": True, "model": config["chat_model"], "reply": str(reply)[:120]}

@app.get("/api/videos")
def list_videos():
    with db() as c:
        rows = c.execute("SELECT * FROM media_jobs ORDER BY created_at DESC LIMIT 20").fetchall()
    return [{
        "id": row["id"], "original_name": row["original_name"], "duration": row["duration"],
        "status": row["status"], "error": row["error"], "created_at": row["created_at"],
        "preview_ready": media_preview_path(row["id"]).is_file(),
    } for row in rows]

@app.post("/api/videos")
async def upload_video(file: UploadFile = File(...)):
    original_name = Path(file.filename or "video").name[:255]
    extension = Path(original_name).suffix.lower()
    if extension not in VIDEO_EXTENSIONS:
        raise HTTPException(415, "Upload an MP4, MOV, M4V, MKV, or WebM video")

    video_id = uuid.uuid4().hex
    destination = VIDEO_DIR / f"{video_id}{extension}"
    size = 0
    try:
        with destination.open("wb") as output:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_VIDEO_BYTES:
                    raise HTTPException(413, "Video exceeds the 2 GB upload limit")
                output.write(chunk)
        if not size:
            raise HTTPException(400, "The uploaded video is empty")
        try:
            duration = ai_video.probe_duration(destination)
        except (RuntimeError, subprocess.SubprocessError) as exc:
            raise HTTPException(415, f"Could not read this video: {str(exc)[:300]}") from exc
        if duration > MAX_VIDEO_SECONDS:
            raise HTTPException(413, "Videos longer than four hours are not supported")
        with db() as c:
            c.execute(
                "INSERT INTO media_jobs(id,original_name,extension,duration,status,transcript,candidates,error,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (video_id, original_name, extension, duration, "uploaded", "[]", "[]", None,
                 dt.datetime.now().isoformat(timespec="seconds")),
            )
        return {"id": video_id, "original_name": original_name, "duration": duration, "status": "uploaded"}
    except Exception:
        destination.unlink(missing_ok=True)
        raise
    finally:
        await file.close()

@app.get("/api/videos/{video_id}")
def get_video(video_id: str):
    return media_job_response(media_job(video_id))

@app.get("/api/videos/{video_id}/source")
def get_video_source(video_id: str):
    job = media_job(video_id)
    path = media_video_path(job)
    if not path.is_file():
        raise HTTPException(404, "Uploaded video file is missing")
    media_type = mimetypes.guess_type(job["original_name"])[0] or "application/octet-stream"
    return FileResponse(path, media_type=media_type)

@app.post("/api/videos/{video_id}/analyze")
def analyze_uploaded_video(video_id: str):
    job = media_job(video_id)
    if not ai_api_key():
        raise HTTPException(400, "Save your Groq API key in Settings before analyzing a video")
    with media_analysis_lock:
        if video_id in active_media_analysis:
            raise HTTPException(409, "This video is already being analyzed")
        active_media_analysis.add(video_id)
    media_preview_path(video_id).unlink(missing_ok=True)
    update_media_job(video_id, status="analyzing", transcript=[], candidates=[], error=None,
                     preview_start=None, preview_end=None)
    threading.Thread(target=analyze_media_job, args=(video_id,), daemon=True).start()
    return {"started": True}

def analyze_media_job(video_id):
    work_dir = VIDEO_DIR / f"{video_id}_audio"
    try:
        job = media_job(video_id)
        config = ai_config()
        result = ai_video.analyze_video(
            media_video_path(job), work_dir, ai_api_key(),
            config["transcription_model"], config["chat_model"],
        )
        update_media_job(video_id, status="ready", transcript=result["transcript"],
                         candidates=result["candidates"], error=None)
        log(f"AI analysis ready for video {video_id[:8]} ({len(result['candidates'])} clip suggestions)")
    except Exception as exc:
        message = str(exc)[:1000] or type(exc).__name__
        update_media_job(video_id, status="error", error=message)
        log(f"AI analysis failed for video {video_id[:8]}: {message}")
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
        with media_analysis_lock:
            active_media_analysis.discard(video_id)

def validate_clip_range(job, body):
    try:
        start, end = float(body["start"]), float(body["end"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(400, "Enter valid clip start and end times")
    if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end <= start:
        raise HTTPException(400, "Clip end time must be after its start time")
    if end > job["duration"] or end - start > MAX_CLIP_SECONDS:
        raise HTTPException(400, f"Clip must be within the video and no longer than {MAX_CLIP_SECONDS} seconds")
    return round(start, 2), round(end, 2)

@app.post("/api/videos/{video_id}/preview")
async def preview_video_clip(video_id: str, req: Request):
    job = media_job(video_id)
    if job["status"] not in ("ready", "posted"):
        raise HTTPException(409, "Wait until transcription and suggestions finish first")
    start, end = validate_clip_range(job, await req.json())
    destination = media_preview_path(video_id)
    try:
        # FFmpeg is CPU-heavy and blocking; keep it off the ASGI event loop so
        # source/preview downloads and other requests continue during rendering.
        await run_in_threadpool(
            ai_video.render_vertical_clip, media_video_path(job), destination, start, end
        )
    except (RuntimeError, subprocess.SubprocessError) as exc:
        raise HTTPException(500, f"Could not render preview: {str(exc)[:500]}") from exc
    update_media_job(video_id, status="previewed", preview_start=start, preview_end=end)
    return {"ok": True, "duration": round(end - start, 2), "url": f"/api/videos/{video_id}/preview"}

@app.get("/api/videos/{video_id}/preview")
def get_video_preview(video_id: str):
    media_job(video_id)
    path = media_preview_path(video_id)
    if not path.is_file():
        raise HTTPException(404, "Render a preview first")
    return FileResponse(path, media_type="video/mp4", headers={"Cache-Control": "no-store"})

@app.post("/api/videos/{video_id}/post")
async def post_approved_video_clip(video_id: str, req: Request):
    job = media_job(video_id)
    body = await req.json()
    start, end = validate_clip_range(job, body)
    if job["preview_start"] is None or abs(start - job["preview_start"]) > 0.05 or abs(end - job["preview_end"]) > 0.05:
        raise HTTPException(409, "Render a preview of these exact times before approving the post")
    video_path = media_preview_path(video_id)
    if not video_path.is_file():
        raise HTTPException(409, "The preview file is missing; render it again before posting")

    title = str(body.get("title") or Path(job["original_name"]).stem)[:100]
    description = str(body.get("description") or "")[:5000]
    config = settings()
    youtube = kv_get("youtube", {})
    meta = kv_get("meta", {})
    targets = []
    if config["post_youtube"] and youtube.get("refresh_token"):
        targets.append("youtube")
    if config["post_facebook"] and meta.get("page_id"):
        targets.append("facebook")
    if config["post_instagram"] and meta.get("ig_id"):
        targets.append("instagram")
    if not targets:
        raise HTTPException(400, "Enable and connect at least one posting platform in Settings and Accounts")

    all_post_results = json.loads(job["post_results"] or "{}")
    range_key = f"{start:.2f}-{end:.2f}"
    previous_results = all_post_results.get(range_key, {})
    targets = [target for target in targets if not previous_results.get(target, {}).get("ok")]
    if not targets:
        return {"ok": True, "results": previous_results, "message": "This segment has already been posted to all enabled platforms."}

    results = dict(previous_results)
    for target in targets:
        try:
            if target == "youtube":
                result = await run_in_threadpool(
                    post_youtube, video_path, title, description, config["youtube_privacy"]
                )
            elif target == "facebook":
                result = await run_in_threadpool(post_facebook, video_path, title, description)
            else:
                result = await run_in_threadpool(
                    post_instagram, video_path, f"{title}\n{description}".strip()
                )
            results[target] = {"ok": True, "id": result}
        except Exception as exc:
            results[target] = {"ok": False, "error": str(exc)[:500]}
        log(f"Video clip {video_id[:8]} {target}: {'posted' if results[target]['ok'] else 'failed'}")

    posted_any = any(result["ok"] for result in results.values())
    all_post_results[range_key] = results
    update_media_job(video_id, status="posted" if posted_any else "previewed", post_results=all_post_results)
    return {"ok": posted_any, "results": results}

@app.delete("/api/videos/{video_id}")
def delete_uploaded_video(video_id: str):
    job = media_job(video_id)
    with media_analysis_lock:
        if video_id in active_media_analysis:
            raise HTTPException(409, "Cannot delete a video while it is being analyzed")
    media_video_path(job).unlink(missing_ok=True)
    media_preview_path(video_id).unlink(missing_ok=True)
    shutil.rmtree(VIDEO_DIR / f"{video_id}_audio", ignore_errors=True)
    with db() as c:
        c.execute("DELETE FROM media_jobs WHERE id=?", (video_id,))
    return {"ok": True}

# ----- streamers -----
def twitch_headers():
    cr = kv_get("creds", {})
    if not (cr.get("twitch_client_id") and cr.get("twitch_client_secret")):
        raise HTTPException(400, "Add Twitch credentials in Accounts first")
    r = requests.post("https://id.twitch.tv/oauth2/token", params={
        "client_id": cr["twitch_client_id"], "client_secret": cr["twitch_client_secret"],
        "grant_type": "client_credentials"}, timeout=30)
    r.raise_for_status()
    return {"Client-Id": cr["twitch_client_id"], "Authorization": f"Bearer {r.json()['access_token']}"}

@app.get("/api/streamers")
def list_streamers():
    with db() as c:
        return [dict(r) for r in c.execute("SELECT * FROM streamers ORDER BY login")]

@app.post("/api/streamers")
async def add_streamer(req: Request):
    body = await req.json()
    login = body["login"].strip().lower().lstrip("@")
    u = requests.get("https://api.twitch.tv/helix/users", headers=twitch_headers(),
                     params={"login": login}, timeout=30).json().get("data", [])
    if not u:
        raise HTTPException(404, f"No Twitch user '{login}'")
    with db() as c:
        c.execute("INSERT OR REPLACE INTO streamers VALUES(?,?,?,?)",
                  (login, u[0]["display_name"], u[0]["profile_image_url"], int(bool(body.get("permission")))))
    return {"ok": True}

@app.patch("/api/streamers/{login}")
async def patch_streamer(login: str, req: Request):
    body = await req.json()
    with db() as c:
        c.execute("UPDATE streamers SET permission=? WHERE login=?", (int(bool(body["permission"])), login))
    return {"ok": True}

@app.delete("/api/streamers/{login}")
def del_streamer(login: str):
    with db() as c:
        c.execute("DELETE FROM streamers WHERE login=?", (login,))
    return {"ok": True}

# ----- Google / YouTube OAuth -----
@app.get("/auth/google")
def google_login():
    cr = kv_get("creds", {})
    if not cr.get("google_client_id"):
        raise HTTPException(400, "Add Google credentials first")
    st = secrets.token_urlsafe(16); oauth_states.add(st)
    q = urlencode({"client_id": cr["google_client_id"], "redirect_uri": f"{BASE}/auth/google/callback",
                   "response_type": "code", "scope": "https://www.googleapis.com/auth/youtube.upload",
                   "access_type": "offline", "prompt": "consent", "state": st})
    return RedirectResponse(f"https://accounts.google.com/o/oauth2/v2/auth?{q}")

@app.get("/auth/google/callback")
def google_cb(code: str = None, state: str = None, error: str = None):
    if not state or state not in oauth_states:
        raise HTTPException(400, "Google authorization state is missing or expired. Please try connecting again.")
    oauth_states.discard(state)
    if error:
        raise HTTPException(400, f"Google authorization was not completed ({error}). Please try connecting again.")
    if not code:
        raise HTTPException(400, "Google did not return an authorization code. Please try connecting again.")

    cr = kv_get("creds", {})
    if not cr.get("google_client_id") or not cr.get("google_client_secret"):
        raise HTTPException(400, "Save both Google OAuth client ID and client secret before connecting YouTube.")

    try:
        r = requests.post("https://oauth2.googleapis.com/token", data={
            "code": code, "client_id": cr["google_client_id"], "client_secret": cr["google_client_secret"],
            "redirect_uri": f"{BASE}/auth/google/callback", "grant_type": "authorization_code"}, timeout=30)
        r.raise_for_status()
        token_data = r.json()
    except requests.HTTPError as exc:
        detail = "Google rejected the OAuth token exchange"
        try:
            provider_error = exc.response.json()
            code = provider_error.get("error")
            description = provider_error.get("error_description")
            if code:
                detail += f" ({code})"
            if description:
                detail += f": {description[:300]}"
        except (AttributeError, ValueError):
            pass
        log(detail)
        raise HTTPException(502, f"{detail}. Check the Google OAuth client ID/secret and exact redirect URI.") from exc
    except (requests.RequestException, ValueError) as exc:
        log(f"Google OAuth token exchange failed ({type(exc).__name__})")
        raise HTTPException(502, "Google token exchange failed due to a network or invalid JSON response. Check the server connection and try again.") from exc

    # Google may omit refresh_token on a later authorization. Keep the existing
    # token rather than replacing it with an unusable empty connection.
    previous = kv_get("youtube", {})
    refresh_token = token_data.get("refresh_token") or previous.get("refresh_token")
    if not refresh_token:
        raise HTTPException(400, "Google did not provide a refresh token. Revoke this app's access in your Google Account, then connect again and approve offline access.")

    kv_set("youtube", {"refresh_token": refresh_token})
    log("YouTube connected")
    return RedirectResponse("/#accounts")

# ----- Meta (Facebook Page + Instagram) OAuth -----
@app.get("/auth/meta")
def meta_login():
    cr = kv_get("creds", {})
    if not all(cr.get(key) for key in ("meta_app_id", "meta_app_secret", "meta_config_id")):
        raise HTTPException(400, "Add the Meta App ID, App Secret, and Facebook Login for Business configuration ID in Accounts first")
    st = secrets.token_urlsafe(16); oauth_states.add(st)
    q = urlencode({"client_id": cr["meta_app_id"], "redirect_uri": f"{BASE}/auth/meta/callback",
                   "response_type": "code", "state": st, "config_id": cr["meta_config_id"]})
    return RedirectResponse(f"https://www.facebook.com/v21.0/dialog/oauth?{q}")

@app.get("/auth/meta/callback")
def meta_cb(code: str = None, state: str = None, error: str = None, error_description: str = None):
    if not state or state not in oauth_states:
        raise HTTPException(400, "Meta authorization state is missing or expired. Please try connecting again.")
    oauth_states.discard(state)
    if error:
        detail = f"Meta authorization failed ({error})"
        if error_description:
            detail += f": {error_description[:300]}"
        raise HTTPException(400, detail)
    if not code:
        raise HTTPException(400, "Meta did not return an authorization code. Please try connecting again.")
    cr = kv_get("creds", {})
    base = {"client_id": cr["meta_app_id"], "client_secret": cr["meta_app_secret"]}
    t = requests.get(f"{G}/oauth/access_token", params={**base, "code": code,
                     "redirect_uri": f"{BASE}/auth/meta/callback"}, timeout=30).json()
    ll = requests.get(f"{G}/oauth/access_token", params={**base, "grant_type": "fb_exchange_token",
                      "fb_exchange_token": t["access_token"]}, timeout=30).json()
    tok = ll["access_token"]
    pages = requests.get(f"{G}/me/accounts", params={
        "fields": "name,access_token,instagram_business_account{id,username}", "access_token": tok},
        timeout=30).json().get("data", [])
    meta = {"user_token": tok, "pages": pages}
    if len(pages) == 1:
        meta.update(_pick(pages[0]))
    kv_set("meta", meta)
    log("Facebook/Instagram connected")
    return RedirectResponse("/#accounts")

def _pick(p):
    ig = p.get("instagram_business_account") or {}
    return {"page_id": p["id"], "page_token": p["access_token"], "ig_id": ig.get("id"),
            "ig_username": ig.get("username")}

@app.post("/api/meta/select")
async def meta_select(req: Request):
    pid = (await req.json())["page_id"]
    meta = kv_get("meta", {})
    p = next((x for x in meta.get("pages", []) if x["id"] == pid), None)
    if not p: raise HTTPException(404)
    meta.update(_pick(p)); kv_set("meta", meta)
    return {"ok": True}

@app.post("/api/disconnect/{which}")
def disconnect(which: str):
    if which in ("youtube", "meta"):
        kv_set(which, {})
    return {"ok": True}

# ----- pipeline -----
def fetch_clips(s):
    h = twitch_headers()
    with db() as c:
        logins = [r["login"] for r in c.execute("SELECT login FROM streamers WHERE permission=1")]
        done = {r["clip_id"] for r in c.execute("SELECT clip_id FROM posted")}
    if not logins:
        log("No streamers with permission confirmed"); return []
    since = (dt.datetime.utcnow() - dt.timedelta(hours=int(s["lookback_hours"]))).strftime("%Y-%m-%dT%H:%M:%SZ")
    users = requests.get("https://api.twitch.tv/helix/users", headers=h,
                         params=[("login", l) for l in logins], timeout=30).json()["data"]
    gid = None
    if s["game_name"]:
        g = requests.get("https://api.twitch.tv/helix/games", headers=h, params={"name": s["game_name"]}, timeout=30).json()["data"]
        gid = g[0]["id"] if g else None
    clips = []
    for u in users:
        p = {"broadcaster_id": u["id"], "started_at": since, "first": 20}
        if gid: p["game_id"] = gid
        for c in requests.get("https://api.twitch.tv/helix/clips", headers=h, params=p, timeout=30).json()["data"]:
            if c["id"] not in done and c["view_count"] >= int(s["min_views"]) and c["duration"] <= int(s["max_seconds"]):
                clips.append(c)
    clips.sort(key=lambda c: c["view_count"], reverse=True)
    return clips[: int(s["max_posts_per_run"])]

def make_vertical(c):
    raw, out = OUT / f"{c['id']}_raw.mp4", OUT / f"{c['id']}.mp4"
    subprocess.run([sys.executable, "-m", "yt_dlp", "-o", str(raw), "-f", "best[ext=mp4]/best", c["url"]], check=True, capture_output=True)
    vf = ("[0:v]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=25:5[bg];"
          "[0:v]scale=1080:-2[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2")
    subprocess.run(["ffmpeg", "-y", "-i", str(raw), "-filter_complex", vf, "-c:v", "libx264", "-preset", "veryfast",
                    "-crf", "23", "-c:a", "aac", "-b:a", "128k", str(out)], check=True, capture_output=True)
    return out

def post_youtube(path, title, desc, privacy):
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload
    cr = kv_get("creds", {})
    creds = Credentials(None, refresh_token=kv_get("youtube")["refresh_token"],
                        token_uri="https://oauth2.googleapis.com/token",
                        client_id=cr["google_client_id"], client_secret=cr["google_client_secret"])
    yt = build("youtube", "v3", credentials=creds)
    req = yt.videos().insert(part="snippet,status", body={
        "snippet": {"title": title, "description": desc, "categoryId": "20"},
        "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False}},
        # A finite resumable chunk avoids loading the entire video into memory.
        media_body=MediaFileUpload(str(path), chunksize=8 * 1024 * 1024, resumable=True))
    resp = None
    while resp is None:
        _, resp = req.next_chunk()
    return resp["id"]

def post_facebook(path, title, desc):
    from requests_toolbelt.multipart.encoder import MultipartEncoder

    m = kv_get("meta")
    with open(path, "rb") as f:
        body = MultipartEncoder(fields={
            "access_token": m["page_token"],
            "title": title,
            "description": desc,
            "source": (path.name, f, "video/mp4"),
        })
        r = requests.post(f"{GV}/{m['page_id']}/videos", data=body,
                          headers={"Content-Type": body.content_type}, timeout=600)
    r.raise_for_status()
    return r.json()["id"]

def post_instagram(path, caption):
    m = kv_get("meta")
    if not m.get("ig_id"):
        raise RuntimeError("Selected Page has no linked Instagram Business account")
    tok = m["page_token"]
    r = requests.post(f"{G}/{m['ig_id']}/media", data={"media_type": "REELS", "upload_type": "resumable",
                      "caption": caption, "access_token": tok}, timeout=60)
    r.raise_for_status()
    cid = r.json()["id"]
    uri = r.json().get("uri") or f"https://rupload.facebook.com/ig-api-upload/v21.0/{cid}"
    with open(path, "rb") as f:
        requests.post(uri, headers={"Authorization": f"OAuth {tok}", "offset": "0",
                      "file_size": str(path.stat().st_size),
                      "Content-Type": "application/octet-stream"}, data=f, timeout=600).raise_for_status()
    for _ in range(60):
        st = requests.get(f"{G}/{cid}", params={"fields": "status_code", "access_token": tok}, timeout=30).json()
        if st.get("status_code") == "FINISHED": break
        if st.get("status_code") == "ERROR": raise RuntimeError("Instagram failed to process video")
        time.sleep(5)
    p = requests.post(f"{G}/{m['ig_id']}/media_publish", data={"creation_id": cid, "access_token": tok}, timeout=60)
    p.raise_for_status()
    return p.json()["id"]

def run_job():
    if not run_lock.acquire(blocking=False):
        return
    try:
        s = settings()
        log("Run started")
        clips = fetch_clips(s)
        log(f"{len(clips)} new clip(s)")
        for c in clips:
            ids = {"yt": None, "fb": None, "ig": None}
            try:
                vid = make_vertical(c)
                name = c["broadcaster_name"]
                title = f"{c['title']} | {name} #GTA6 #Shorts"[:100]
                desc = (f"Clip from {name} - watch live: https://twitch.tv/{c['broadcaster_login']}\n"
                        f"Original clip: {c['url']}\n{s['hashtags']}")
                if s["post_youtube"] and kv_get("youtube", {}).get("refresh_token"):
                    ids["yt"] = post_youtube(vid, title, desc, s["youtube_privacy"])
                if s["post_facebook"] and kv_get("meta", {}).get("page_id"):
                    ids["fb"] = post_facebook(vid, title, desc)
                if s["post_instagram"] and kv_get("meta", {}).get("ig_id"):
                    ids["ig"] = post_instagram(vid, f"{c['title']}\nClip from {name} (twitch.tv/{c['broadcaster_login']})\n{s['hashtags']}")
                with db() as d:
                    d.execute("INSERT OR REPLACE INTO posted VALUES(?,?,?,?,?,?,?)",
                              (c["id"], name, c["title"], ids["yt"], ids["fb"], ids["ig"], dt.datetime.now().isoformat(timespec="minutes")))
                log(f"Posted '{c['title']}' ({name}) -> " + ", ".join(k.upper() for k, v in ids.items() if v))
            except Exception as e:
                log(f"FAILED {c['id']}: {e}")
            finally:
                for f in OUT.glob(f"{c['id']}*"): f.unlink(missing_ok=True)
        log("Run finished")
    except Exception as e:
        log(f"Run error: {e}")
    finally:
        run_lock.release()

@app.post("/api/run")
def run_now():
    if run_lock.locked():
        raise HTTPException(409, "Already running")
    threading.Thread(target=run_job, daemon=True).start()
    return {"started": True}

@app.get("/api/log")
def get_log():
    with db() as c:
        return [dict(r) for r in c.execute("SELECT ts,msg FROM log ORDER BY id DESC LIMIT 100")]

@app.get("/api/posted")
def get_posted():
    with db() as c:
        return [dict(r) for r in c.execute("SELECT * FROM posted ORDER BY ts DESC LIMIT 50")]
