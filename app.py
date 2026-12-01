import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.request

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


def _pick(formats):
    """Choose the progressive video format and the audio-only format from ONE
    extraction. Facebook's progressive "hd"/"sd" files are H.264 (what iPhone
    Photos accepts) but are often served silent to datacenter IPs; the DASH
    audio track from the same extraction carries the sound. Returns
    (video, audio, alt_video): alt_video is the other progressive format,
    a last-resort candidate that may still carry its audio baked in."""
    video = None
    alt_video = None
    for wanted in ("hd", "sd"):
        fmt = next((f for f in formats
                    if f.get("format_id") == wanted and f.get("url")), None)
        if fmt is not None:
            if video is None:
                video = fmt
            else:
                alt_video = fmt
    if video is None:
        has_video = [f for f in formats
                     if f.get("url") and f.get("vcodec") not in (None, "none")]
        progressive = [f for f in has_video
                       if f.get("acodec") not in (None, "none")]
        pool = progressive or has_video
        if pool:
            video = max(pool, key=lambda f: (f.get("height") or 0,
                                             f.get("tbr") or 0))
    audio = None
    audio_only = [f for f in formats
                  if f.get("url") and f.get("vcodec") in (None, "none")
                  and f.get("acodec") not in (None, "none")]
    if audio_only:
        audio = max(audio_only, key=lambda f: (f.get("ext") == "m4a",
                                               f.get("abr") or f.get("tbr") or 0))
    return video, audio, alt_video


def _download_url(url: str, headers, dest: str):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=120) as resp, open(dest, "wb") as fh:
        shutil.copyfileobj(resp, fh)
    return dest


def _remux(video: str, audio: str | None, tmp: str, needs_video_encode: bool):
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


def _extract(url: str, cookiefile: str | None):
    opts = {
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
    }
    if cookiefile:
        opts["cookiefile"] = cookiefile
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if info.get("entries"):
        info = info["entries"][0]
    return info


def _fetch(reel_id: str, tmp: str, cookiefile: str | None):
    url = f"https://www.facebook.com/reel/{reel_id}"
    # ONE extraction first: a second extraction from a datacenter IP can come
    # back with a reduced format list (no audio formats at all), which is why
    # fetching the audio in a separate yt-dlp download failed on Render.
    info = _extract(url, cookiefile)
    vfmt, afmt, altfmt = _pick(info.get("formats") or [])
    print(f"[downloader] reel {reel_id}: video={vfmt and vfmt.get('format_id')} "
          f"audio={afmt and afmt.get('format_id')}", flush=True)
    if vfmt is None:
        raise RuntimeError("No video format was offered.")
    headers = info.get("http_headers") or {}
    video = _download_url(vfmt["url"], headers,
                          os.path.join(tmp, f"video.{vfmt.get('ext') or 'mp4'}"))
    vcodec, has_audio = _streams(video)

    # Facebook's answer varies from request to request: if the video came
    # down silent and this extraction offered no audio track, ask again
    # (bounded) before giving up on the sound.
    if not has_audio and afmt is None:
        for attempt in range(2):
            time.sleep(2)
            try:
                info = _extract(url, cookiefile)
            except Exception:
                continue
            _, afmt, _ = _pick(info.get("formats") or [])
            print(f"[downloader] reel {reel_id}: retry {attempt + 1} "
                  f"audio={afmt and afmt.get('format_id')}", flush=True)
            if afmt is not None:
                headers = info.get("http_headers") or headers
                break

    audio = None
    if not has_audio and afmt is not None:
        audio = _download_url(afmt["url"], headers,
                              os.path.join(tmp, f"audio.{afmt.get('ext') or 'm4a'}"))

    needs_video_encode = vcodec != "h264"  # iPhone Photos wants H.264
    if audio is None and not needs_video_encode:
        if not has_audio and altfmt is not None:
            # Last resort: the other progressive file may carry its audio.
            alt_path = _download_url(
                altfmt["url"], headers,
                os.path.join(tmp, f"video-alt.{altfmt.get('ext') or 'mp4'}"))
            alt_vcodec, alt_has_audio = _streams(alt_path)
            print(f"[downloader] reel {reel_id}: alt video="
                  f"{altfmt.get('format_id')} has_audio={alt_has_audio}",
                  flush=True)
            if alt_has_audio:
                if alt_vcodec == "h264":
                    return alt_path
                return _remux(alt_path, None, tmp, True)
        return video
    return _remux(video, audio, tmp, needs_video_encode)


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
