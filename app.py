"""YouTube Downloader - a small desktop app built on yt-dlp.

Run `python app.py` to open the app window (or `python app.py --browser`
to use your web browser instead). Build a macOS .app with ./build_app.sh.
"""

import json
import os
import socket
import subprocess
import sys
import threading
import uuid
import webbrowser
from pathlib import Path

import imageio_ffmpeg
import yt_dlp
from flask import Flask, jsonify, render_template, request

# In a windowed .app there is no console; yt-dlp still expects streams to exist.
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")

HOST = "127.0.0.1"
# Bundled by PyInstaller, resources live in sys._MEIPASS instead of next to this file.
BASE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
DOWNLOAD_DIR = Path.home() / "Downloads" / "YT Downloader"  # default save folder
FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
# Remembers the chosen save folder between launches (outside the .app, so rebuilds keep it).
if sys.platform == "darwin":
    SETTINGS_FILE = Path.home() / "Library" / "Application Support" / "YT Downloader" / "settings.json"
else:
    SETTINGS_FILE = Path.home() / ".config" / "yt-downloader" / "settings.json"

# Prefer H.264 + AAC so MP4s play in QuickTime/Photos/iMovie (AV1/VP9 + Opus often don't).
COMPAT = ["vcodec:h264", "res", "acodec:m4a"]

# Format presets shown in the UI: key -> (label, yt-dlp options)
PRESETS = {
    "best": ("Best quality (MP4)", {
        "format": "bv*+ba/b",
        "merge_output_format": "mp4",
        "format_sort": COMPAT,
    }),
    "1080": ("1080p (MP4)", {
        "format": "bv*[height<=1080]+ba/b[height<=1080]",
        "merge_output_format": "mp4",
        "format_sort": COMPAT,
    }),
    "720": ("720p (MP4)", {
        "format": "bv*[height<=720]+ba/b[height<=720]",
        "merge_output_format": "mp4",
        "format_sort": COMPAT,
    }),
    "480": ("480p (MP4)", {
        "format": "bv*[height<=480]+ba/b[height<=480]",
        "merge_output_format": "mp4",
        "format_sort": COMPAT,
    }),
    "mp3": ("Audio only (MP3)", {
        "format": "ba/b",
        "postprocessors": [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }, {
            "key": "FFmpegMetadata",  # title / artist tags
        }, {
            "key": "FFmpegThumbnailsConvertor",  # YouTube serves webp; MP3 covers need jpg
            "format": "jpg",
            "when": "before_dl",
        }, {
            "key": "EmbedThumbnail",  # cover art shown in Music / Finder
        }],
        "writethumbnail": True,
    }),
}

app = Flask(__name__, template_folder=str(BASE_DIR / "templates"))
jobs = {}  # job_id -> status dict
jobs_lock = threading.Lock()
state = {"folder": DOWNLOAD_DIR, "window": None}  # current save folder; app window if any


def update_job(job_id, **fields):
    with jobs_lock:
        jobs[job_id].update(fields)


def load_folder():
    """The saved save folder, or the default if none is saved or it's gone (e.g. drive unplugged)."""
    if not SETTINGS_FILE.exists():
        return DOWNLOAD_DIR
    try:
        saved = json.loads(SETTINGS_FILE.read_text()).get("folder")
    except (OSError, ValueError, AttributeError) as e:
        print(f"Ignoring unreadable settings file {SETTINGS_FILE}: {e}", file=sys.stderr)
        return DOWNLOAD_DIR
    if saved and Path(saved).is_dir():
        return Path(saved)
    return DOWNLOAD_DIR


def save_folder(folder):
    SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps({"folder": str(folder)}, indent=2))


def pick_folder(start):
    """Open the native folder picker. Returns the chosen path, or None if cancelled."""
    if state["window"] is not None:
        import webview
        result = state["window"].create_file_dialog(webview.FileDialog.FOLDER, directory=str(start))
        return result[0] if result else None
    if sys.platform == "darwin":  # --browser mode: no app window, ask Finder via AppleScript
        script = [
            "on run argv",
            'POSIX path of (choose folder with prompt "Choose where to save downloads"'
            " default location (POSIX file (item 1 of argv)))",
            "end run",
        ]
        args = ["osascript"] + [a for line in script for a in ("-e", line)] + [str(start)]
        res = subprocess.run(args, capture_output=True, text=True)
        if res.returncode == 0:
            return res.stdout.strip()
        if "-128" in res.stderr:  # user clicked Cancel
            return None
        raise RuntimeError(res.stderr.strip() or "Could not open the folder picker.")
    raise RuntimeError("Choosing a folder isn't supported here.")


def run_download(job_id, url, preset, playlist, folder):
    def on_progress(d):
        if d["status"] == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            done = d.get("downloaded_bytes") or 0
            info = d.get("info_dict") or {}
            update_job(
                job_id,
                state="downloading",
                percent=round(done / total * 100, 1) if total else None,
                speed=d.get("_speed_str", "").strip(),
                eta=d.get("_eta_str", "").strip(),
                title=info.get("title", jobs[job_id]["title"]),
                item=info.get("playlist_index"),
                items=info.get("n_entries"),
            )
        elif d["status"] == "finished":
            update_job(job_id, state="processing", percent=100)

    def on_postprocess(d):
        if d["status"] == "finished":
            path = d.get("info_dict", {}).get("filepath")
            if path:
                update_job(job_id, file=path)

    opts = {
        **PRESETS[preset][1],
        "outtmpl": str(folder / "%(title)s [%(id)s].%(ext)s"),
        "ffmpeg_location": FFMPEG,
        "noplaylist": not playlist,
        "progress_hooks": [on_progress],
        "postprocessor_hooks": [on_postprocess],
        "quiet": True,
        "no_warnings": True,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
        update_job(job_id, state="done", percent=100)
    except Exception as e:  # yt-dlp raises many error types; surface them all
        msg = str(e).replace("ERROR: ", "")
        update_job(job_id, state="error", error=msg)


@app.route("/")
def index():
    presets = [(k, v[0]) for k, v in PRESETS.items() if k != "mp3"]  # MP3 has its own button
    return render_template(
        "index.html", presets=presets, folder=str(state["folder"]), home=str(Path.home())
    )


@app.post("/api/info")
def info():
    url = (request.json or {}).get("url", "").strip()
    if not url:
        return jsonify(error="Please paste a link."), 400
    try:
        opts = {"quiet": True, "no_warnings": True, "extract_flat": "in_playlist"}
        with yt_dlp.YoutubeDL(opts) as ydl:
            data = ydl.extract_info(url, download=False)
    except Exception as e:
        return jsonify(error=str(e).replace("ERROR: ", "")), 400
    is_playlist = data.get("_type") == "playlist"
    return jsonify(
        title=data.get("title"),
        uploader=data.get("uploader") or data.get("channel"),
        duration=data.get("duration_string"),
        thumbnail=data.get("thumbnail") or (data.get("thumbnails") or [{}])[-1].get("url"),
        playlist=is_playlist,
        count=len(data.get("entries") or []) if is_playlist else None,
    )


@app.post("/api/download")
def download():
    body = request.json or {}
    url = body.get("url", "").strip()
    preset = body.get("preset", "best")
    if not url or preset not in PRESETS:
        return jsonify(error="Invalid request."), 400
    job_id = uuid.uuid4().hex[:8]
    folder = state["folder"]  # fixed per job, so changing the folder later doesn't move it
    with jobs_lock:
        jobs[job_id] = {
            "state": "starting", "percent": 0, "title": body.get("title") or url,
            "folder": str(folder),
        }
    threading.Thread(
        target=run_download,
        args=(job_id, url, preset, bool(body.get("playlist")), folder),
        daemon=True,
    ).start()
    return jsonify(id=job_id)


@app.get("/api/jobs")
def list_jobs():
    with jobs_lock:
        return jsonify({k: dict(v) for k, v in jobs.items()})


@app.post("/api/folder")
def choose_folder():
    """Let the user pick a new save folder. New downloads go there; running ones don't move."""
    # The default folder may not exist yet, and the picker needs an existing place to start.
    current = state["folder"]
    start = next(p for p in (current, *current.parents) if p.is_dir())
    try:
        chosen = pick_folder(start)
    except RuntimeError as e:
        return jsonify(error=str(e)), 500
    if chosen is None:
        return jsonify(folder=str(state["folder"]))
    folder = Path(chosen)
    if not folder.is_dir() or not os.access(folder, os.W_OK):
        return jsonify(error=f"Can't save to {folder}. Pick a folder you can write to."), 400
    try:
        save_folder(folder)
    except OSError as e:
        return jsonify(error=f"Couldn't remember this folder: {e}"), 500
    state["folder"] = folder
    return jsonify(folder=str(folder))


@app.post("/api/reveal")
def reveal():
    """Open the downloads folder (or highlight a file) in Finder/Explorer."""
    path = (request.json or {}).get("file")
    target = Path(path) if path and Path(path).exists() else state["folder"]
    if target == DOWNLOAD_DIR:  # only created once it's used: here, or by yt-dlp when downloading
        target.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        cmd = ["open", "-R", str(target)] if target.is_file() else ["open", str(target)]
    elif sys.platform == "win32":
        cmd = ["explorer", f"/select,{target}"] if target.is_file() else ["explorer", str(target)]
    else:
        cmd = ["xdg-open", str(target.parent if target.is_file() else target)]
    subprocess.Popen(cmd)
    return jsonify(ok=True)


def free_port():
    with socket.socket() as s:
        s.bind((HOST, 0))
        return s.getsockname()[1]


def main():
    state["folder"] = load_folder()
    port = free_port()
    url = f"http://{HOST}:{port}"

    if "--browser" in sys.argv:
        print(f"YouTube Downloader running at {url}  (Ctrl+C to quit)")
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
        app.run(host=HOST, port=port, debug=False)
        return

    import webview

    threading.Thread(
        target=app.run, kwargs={"host": HOST, "port": port, "debug": False}, daemon=True
    ).start()
    state["window"] = webview.create_window("YT Downloader", url, width=760, height=820, min_size=(420, 500))
    webview.start()  # blocks until the window is closed; the server thread dies with us


if __name__ == "__main__":
    main()
