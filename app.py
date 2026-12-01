import os
import re
import shutil
import tempfile

import yt_dlp
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

ACCESS_KEY = os.environ.get("ACCESS_KEY", "")
FB_COOKIES = os.environ.get("FB_COOKIES", "")
ORIGINS = [o.strip() for o in os.environ.get(
    "ALLOWED_ORIGINS",
    "https://saved-reels-studio-mk26.web.app,https://saved-reels-studio-mk26.firebaseapp.com",
).split(",") if o.strip()]

FORMAT = (
    "b[ext=mp4][vcodec^=avc1][acodec!=none]"
    "/bv*[ext=mp4][vcodec^=avc1]+ba[ext=m4a]"
    "/b[ext=mp4][acodec!=none]/bv*+ba/b"
)

app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=ORIGINS,
    allow_methods=["GET"],
    allow_headers=["*"],
    expose_headers=["Content-Length", "Content-Disposition"],
)


@app.get("/")
@app.get("/health")
def health():
    return {"ok": True, "ytdlp": yt_dlp.version.__version__}


def _fetch(reel_id: str, tmp: str, cookiefile: str | None):
    opts = {
        "outtmpl": os.path.join(tmp, "%(id)s.%(ext)s"),
        "format": FORMAT,
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
    }
    if cookiefile:
        opts["cookiefile"] = cookiefile
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([f"https://www.facebook.com/reel/{reel_id}"])
    files = [f for f in os.listdir(tmp) if f.endswith(".mp4")]
    if not files:
        raise RuntimeError("No MP4 was produced.")
    return os.path.join(tmp, files[0])


@app.get("/download")
def download(id: str = Query(...), key: str = Query("")):
    if not ACCESS_KEY or key != ACCESS_KEY:
        raise HTTPException(status_code=403, detail="Forbidden")
    if not re.fullmatch(r"\d{5,25}", id):
        raise HTTPException(status_code=400, detail="Invalid reel id")
    tmp = tempfile.mkdtemp()
    try:
        try:
            path = _fetch(id, tmp, None)
        except Exception:
            if not FB_COOKIES:
                raise
            cookiefile = os.path.join(tmp, "cookies.txt")
            with open(cookiefile, "w") as fh:
                fh.write(FB_COOKIES)
            path = _fetch(id, tmp, cookiefile)
    except Exception as exc:
        shutil.rmtree(tmp, ignore_errors=True)
        raise HTTPException(status_code=502, detail=f"Download failed: {str(exc)[:300]}")
    return FileResponse(
        path,
        media_type="video/mp4",
        filename=f"saved-reel-{id}.mp4",
        background=BackgroundTask(shutil.rmtree, tmp, ignore_errors=True),
    )
