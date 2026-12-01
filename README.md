# Saved Reels Downloader

On-demand MP4 fetcher for a personal Saved Reels app.

FastAPI + yt-dlp service. Endpoints:

- `GET /health` returns `{"ok": true, "ytdlp": "<version>"}`.
- `GET /download?id=<facebook reel id>&key=<ACCESS_KEY>` returns the reel as an MP4 file.

Configuration is by environment variables: `ACCESS_KEY` (required),
`ALLOWED_ORIGINS` (CORS, defaults to the Saved Reels Studio origins) and
`FB_COOKIES` (optional Netscape-format cookies file content, used as a
fallback when a public fetch fails).

Deployed on Render as a Docker web service. The Dockerfile listens on port
7860; set the service port accordingly (Render detects the Dockerfile port).
