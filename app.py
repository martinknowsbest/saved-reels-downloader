import os
import re
import shutil
import subprocess
import tempfile

import yt_dlp
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

ACCESS_KEY = os.environ.get("ACCESS_KEY", "")
FB_COOKIES = os.environ.get("FB_COOKIES", "")  # optional, Netscape cookies.txt content
ORIGINS = [o.strip() for o in os.environ.get(
    "ALLOWED_ORIGINS",
    "https://saved-reels-studio-mk26.web.app,https://saved-reels-studio-mk26.firebaseapp.com",
).split(",") if o.strip()]

# Facebook's progressive "hd"/"sd" files are H.264 + AAC (what iPhone Photos
# accepts); the DASH streams are often AV1/VP9 or video-only.
FORMAT = "hd/sd/b[ext=mp4][acodec!=none]/bv*[ext=mp4]+ba[ext=m4a]/b"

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


def _streams(path: str):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_name",
         "-of", "csv=p=0", path],
        capture_output=True, text=True, timeout=60,
    ).stdout
    rows = [line.split(",") for line in out.strip().splitlines() if line.strip()]
    vcodec = next((r[0] for r in rows if len(r) > 1 and r[1] == "video"), "")
    has_audio = any(len(r) > 1 and r[1] == "audio" for r in rows)
    return vcodec, has_audio


def _ydl(url: str, tmp: str, fmt: str, name: str, cookiefile: str | None):
    opts = {
        "outtmpl": os.path.join(tmp, f"{name}.%(ext)s"),
        "format": fmt,
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "noprogress": True,
        "no_warnings": True,
        "socket_timeout": 30,
    }
    if cookiefile:
        opts["cookiefile"] = cookiefile
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])
    files = [f for f in os.listdir(tmp) if f.startswith(name + ".")]
    if not files:
        raise RuntimeError("Nothing was downloaded.")
    return os.path.join(tmp, files[0])


def _fetch(reel_id: str, tmp: str, cookiefile: str | None):
    url = f"https://www.facebook.com/reel/{reel_id}"
    video = _ydl(url, tmp, FORMAT, "video", cookiefile)
    vcodec, has_audio = _streams(video)
    print(f"[diag] streams: vcodec={vcodec} has_audio={has_audio}", flush=True)

    # Facebook sometimes serves a silent "hd" file to datacenter IPs:
    # fetch the audio track separately and add it.
    audio = None
    if not has_audio:
        try:
            audio = _ydl(url, tmp, "ba[ext=m4a]/ba", "audio", cookiefile)
            print(f"[diag] audio fetched: {audio}", flush=True)
        except Exception as exc:
            print(f"[diag] audio fetch failed: {exc!r}", flush=True)
            audio = None  # the reel may really have no sound

    needs_video_encode = vcodec != "h264"  # iPhone Photos wants H.264
    if audio is None and not needs_video_encode:
        return video

    final = os.path.join(tmp, "final.mp4")
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", video]
    if audio:
        cmd += ["-i", audio, "-map", "0:v:0", "-map", "1:a:0", "-shortest"]
    else:
        cmd += ["-map", "0:v:0", "-map", "0:a?"]
    cmd += (["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p"]
            if needs_video_encode else ["-c:v", "copy"])
    cmd += ["-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", final]
    subprocess.run(cmd, check=True, capture_output=True, timeout=240)
    return final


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
