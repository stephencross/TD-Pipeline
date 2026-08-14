#!/usr/bin/env python3
"""
TD Pipeline
========================================
Downloads the most recent recording from Restream, processes it through
Auphonic using a preset, then uploads the result to YouTube.

SETUP
-----
1. Install dependencies:
       pip install requests requests-toolbelt google-api-python-client google-auth-oauthlib tqdm python-dotenv

2. Create a Restream app at https://developers.restream.io/apps
   - Set redirect URI to:  http://localhost:8080/callback
   - Enable scopes:  events.read  recordings.read  (or the equivalents shown in the app)

3. Copy .env.example to .env and fill in real values:
       RESTREAM_CLIENT_ID, RESTREAM_CLIENT_SECRET, AUPHONIC_API_KEY, DESCRIPT_API_TOKEN
   .env is loaded automatically on startup and is gitignored — never commit it,
   and never hardcode credentials back into CONFIG below.

4. Fill in the rest of CONFIG (Auphonic preset, YouTube client secrets path).

5. Run:
       python td-pipeline.py

   FIRST RUN  — opens a browser to authorise both Restream and YouTube.
                Tokens are saved to restream_token.json / youtube_token.json.
   LATER RUNS — fully headless; tokens are refreshed automatically.

   To target a specific Restream event instead of the most recent:
       python td-pipeline.py --event-id <uuid>
"""

import argparse
import http.server
import json
import mimetypes
import os
import secrets
import sys
import time
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Optional

import requests
from dotenv import load_dotenv
from requests_toolbelt import MultipartEncoder, MultipartEncoderMonitor
from tqdm import tqdm

# Load variables from a .env file in the script's directory (if present)
# into the environment before CONFIG reads them below.
load_dotenv(Path(__file__).resolve().parent / ".env")

# ── Google / YouTube imports ──────────────────────────────────────────────────
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

# ============================================================
#  CONFIG  — edit here or export as environment variables
# ============================================================

CONFIG = {
    # Restream OAuth app credentials
    # Create your app at: https://developers.restream.io/apps
    # Set redirect URI to: http://localhost:8080/callback
    # No defaults here on purpose — set these as environment variables
    # instead of hardcoding credentials in source.
    "RESTREAM_CLIENT_ID":     os.getenv("RESTREAM_CLIENT_ID",     ""),
    "RESTREAM_CLIENT_SECRET": os.getenv("RESTREAM_CLIENT_SECRET", ""),
    "RESTREAM_TOKEN_FILE":    os.getenv("RESTREAM_TOKEN_FILE",    "restream_token.json"),
    "RESTREAM_REDIRECT_URI":  "http://localhost:8080/callback",

    # Auphonic
    # No default here on purpose — set AUPHONIC_API_KEY as an environment
    # variable instead of hardcoding a credential in source.
    "AUPHONIC_API_KEY": os.getenv("AUPHONIC_API_KEY", ""),
    "AUPHONIC_PRESET":  os.getenv("AUPHONIC_PRESET",  "49DFXFXDUTeLC7S92kdCjT"),

    # YouTube OAuth
    # Download client_secrets.json from Google Cloud Console:
    # APIs & Services → Credentials → OAuth 2.0 Client IDs → Download JSON
    "YOUTUBE_CLIENT_SECRETS": os.getenv("YOUTUBE_CLIENT_SECRETS", "client_secrets.json"),
    "YOUTUBE_TOKEN_FILE":     os.getenv("YOUTUBE_TOKEN_FILE",     "youtube_token.json"),
    "YOUTUBE_PRIVACY":        os.getenv("YOUTUBE_PRIVACY",        "private"),

    # Local working directory for downloaded / processed files
    "WORK_DIR": os.getenv("WORK_DIR", "./pipeline_work"),

    # Descript
    # Get your API token from Descript: Settings → API Tokens
    # No default here on purpose — set DESCRIPT_API_TOKEN as an environment
    # variable instead of hardcoding a credential in source.
    "DESCRIPT_API_TOKEN": os.getenv("DESCRIPT_API_TOKEN", ""),

    # Local working directory for downloaded / processed files
    "WORK_DIR": os.getenv("WORK_DIR", "./pipeline_work"),
}

# Restream API base
RESTREAM_API = "https://api.restream.io/v2"
RESTREAM_AUTH_URL   = "https://api.restream.io/login"
RESTREAM_TOKEN_URL  = "https://api.restream.io/oauth/token"

# YouTube OAuth scope
YOUTUBE_SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]

# Auphonic polling interval (seconds)
AUPHONIC_POLL_INTERVAL = 15

# Descript job-status polling interval (seconds)
DESCRIPT_POLL_INTERVAL = 10


# ============================================================
#  HELPERS
# ============================================================

def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def require(value: str, name: str) -> str:
    if not value or value.startswith("YOUR_"):
        sys.exit(f"ERROR: {name} is not configured. Set it in CONFIG or as an environment variable.")
    return value


# ============================================================
#  RESTREAM OAUTH
# ============================================================

class _OAuthCallbackHandler(http.server.BaseHTTPRequestHandler):
    """Minimal HTTP handler that captures ?code= and ?error= from Restream."""
    code  = None
    error = None
    state = None

    def do_GET(self):
        params = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        _OAuthCallbackHandler.code  = params.get("code",  [None])[0]
        _OAuthCallbackHandler.error = params.get("error", [None])[0]
        _OAuthCallbackHandler.state = params.get("state", [None])[0]

        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        if _OAuthCallbackHandler.error:
            body = f"<h2>Authorization failed: {_OAuthCallbackHandler.error}</h2><p>You can close this tab.</p>"
        else:
            body = "<h2>Authorization successful!</h2><p>You can close this tab and return to the terminal.</p>"
        self.wfile.write(body.encode())

    def log_message(self, *args):  # silence server logs
        pass


def _run_local_server(port: int, timeout: int = 120):
    """Spin up a one-shot local HTTP server; return (code, state) or raise."""
    _OAuthCallbackHandler.code  = None
    _OAuthCallbackHandler.error = None
    _OAuthCallbackHandler.state = None

    server = http.server.HTTPServer(("localhost", port), _OAuthCallbackHandler)
    server.timeout = timeout

    # Handle exactly one request then stop
    server.handle_request()
    server.server_close()

    if _OAuthCallbackHandler.error:
        sys.exit(f"ERROR: Restream authorization denied: {_OAuthCallbackHandler.error}")
    if not _OAuthCallbackHandler.code:
        sys.exit("ERROR: No authorization code received from Restream (timed out?).")

    return _OAuthCallbackHandler.code, _OAuthCallbackHandler.state


def restream_authorize(client_id: str, client_secret: str,
                       redirect_uri: str, token_file: str) -> str:
    """
    Full OAuth 2.0 authorization code flow for Restream.
    Opens a browser on first run; returns a valid access token.
    Saves / refreshes tokens in token_file automatically.
    """
    token_path = Path(token_file)

    # ── Try to load saved tokens ──────────────────────────────────────────────
    if token_path.exists():
        with open(token_path) as f:
            saved = json.load(f)

        access_token  = saved.get("access_token")
        refresh_token = saved.get("refresh_token")
        expires_at    = saved.get("expires_at", 0)

        # Still valid?
        if access_token and time.time() < expires_at - 60:
            log("Restream: using cached access token.")
            return access_token

        # Try to refresh
        if refresh_token:
            log("Restream: refreshing access token …")
            r = requests.post(
                RESTREAM_TOKEN_URL,
                auth=(client_id, client_secret),
                data={
                    "grant_type":    "refresh_token",
                    "refresh_token": refresh_token,
                    "redirect_uri":  redirect_uri,
                },
                timeout=30,
            )
            if r.ok:
                _save_restream_tokens(r.json(), token_path)
                log("Restream: token refreshed successfully.")
                return r.json()["access_token"]
            else:
                log(f"Restream: token refresh failed ({r.status_code}), re-authorizing …")

    # ── Full browser-based authorization ─────────────────────────────────────
    state = secrets.token_urlsafe(16)
    auth_url = (
        f"{RESTREAM_AUTH_URL}"
        f"?response_type=code"
        f"&client_id={urllib.parse.quote(client_id)}"
        f"&redirect_uri={urllib.parse.quote(redirect_uri)}"
        f"&state={state}"
    )

    port = int(urllib.parse.urlparse(redirect_uri).port or 8080)

    log("Restream: opening browser for authorization …")
    log(f"  If the browser doesn't open automatically, visit:\n  {auth_url}")
    webbrowser.open(auth_url)

    code, returned_state = _run_local_server(port)

    if returned_state != state:
        sys.exit("ERROR: OAuth state mismatch — possible CSRF attack. Aborting.")

    # Exchange code for tokens
    log("Restream: exchanging authorization code for tokens …")
    r = requests.post(
        RESTREAM_TOKEN_URL,
        auth=(client_id, client_secret),
        data={
            "grant_type":   "authorization_code",
            "code":         code,
            "redirect_uri": redirect_uri,
        },
        timeout=30,
    )
    r.raise_for_status()
    token_data = r.json()
    _save_restream_tokens(token_data, token_path)
    log(f"Restream: authorized. Token saved to {token_file}")
    return token_data["access_token"]


def _save_restream_tokens(token_data: dict, path: Path) -> None:
    expires_in = token_data.get("expires_in") or token_data.get("accessTokenExpiresIn") or 3600
    token_data["expires_at"] = time.time() + int(expires_in)
    with open(path, "w") as f:
        json.dump(token_data, f, indent=2)


# ============================================================
#  RESTREAM: get event + recording
# ============================================================

def restream_headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def get_latest_event(token: str, event_id: Optional[str] = None) -> dict:
    base    = f"{RESTREAM_API}/user/events"
    headers = restream_headers(token)

    if event_id:
        log(f"Fetching Restream event {event_id} …")
        r = requests.get(f"{base}/{event_id}", headers=headers, timeout=30)
        r.raise_for_status()
        event = r.json()
        if event.get("status") != "finished":
            sys.exit(f"ERROR: Event {event_id} is not finished (status={event.get('status')})")
        return event

    log("Fetching Restream events history …")
    r = requests.get(f"{RESTREAM_API}/user/events/history", headers=headers, timeout=30)
    r.raise_for_status()
    payload = r.json()

    # Unwrap envelope if the API returns {"data": [...]} or similar
    if isinstance(payload, dict):
        events = payload.get("data") or payload.get("events") or payload.get("items") or []
    else:
        events = payload

    if not events:
        sys.exit(f"ERROR: No finished Restream events found. Raw response: {payload}")

    # History endpoint returns finished events; sort most-recent first
    events.sort(key=lambda e: e.get("finishedAt", 0), reverse=True)
    event = events[0]
    log(f"Most recent event: '{event.get('title', 'Untitled')}' (id={event['id']})")
    return event


def get_recording_filename(token: str, event_id: str) -> str:
    url = f"{RESTREAM_API}/user/events/{event_id}/recordings"
    r   = requests.get(url, headers=restream_headers(token), timeout=30)
    r.raise_for_status()
    payload = r.json()

    log(f"Recordings raw response: {payload}")

    # Restream returns {"primaryVideos": [...], "secondaryVideos": [...], "audio": [...]}
    if isinstance(payload, dict):
        recordings = payload.get("primaryVideos") or payload.get("data") or payload.get("items") or []
    else:
        recordings = payload

    # Filter to dicts that have a fileName ending in .mp4
    mp4_files = [rec for rec in recordings if isinstance(rec, dict) and rec.get("fileName", "").endswith(".mp4")]
    if not mp4_files:
        sys.exit(f"ERROR: No MP4 recording found for this event. Raw response: {payload}")

    filename = mp4_files[0]["fileName"]
    log(f"Found recording: {filename}")
    return filename


def get_download_url(token: str, event_id: str, filename: str) -> str:
    url = f"{RESTREAM_API}/user/events/{event_id}/recordings/download-url"
    r   = requests.post(
        url,
        headers={**restream_headers(token), "Content-Type": "application/json"},
        json={"fileName": filename},
        timeout=30,
    )
    r.raise_for_status()
    download_url = r.json().get("downloadUrl") or r.json().get("url")
    if not download_url:
        sys.exit(f"ERROR: Unexpected Restream download-url response: {r.text}")
    return download_url


def download_file(url: str, dest: Path) -> Path:
    log(f"Downloading to {dest} …")
    with requests.get(url, stream=True, timeout=120) as r:
        r.raise_for_status()
        total = int(r.headers.get("content-length", 0))
        with open(dest, "wb") as f, tqdm(
            total=total, unit="B", unit_scale=True, desc=dest.name
        ) as bar:
            for chunk in r.iter_content(chunk_size=1024 * 256):
                f.write(chunk)
                bar.update(len(chunk))
    log(f"Download complete: {dest}")
    return dest


# ============================================================
#  AUPHONIC
# ============================================================

def auphonic_headers(api_key: str) -> dict:
    return {"Authorization": f"Bearer {api_key}"}


def auphonic_create_and_upload(api_key: str, preset: str,
                                input_file: Path, title: str) -> str:
    # Step 1: create the production (no file yet)
    log("Creating Auphonic production …")
    r = requests.post(
        "https://auphonic.com/api/productions.json",
        headers={**auphonic_headers(api_key), "Content-Type": "application/json"},
        json={"preset": preset, "title": title},
        timeout=30,
    )
    r.raise_for_status()
    uuid = r.json().get("data", {}).get("uuid")
    if not uuid:
        sys.exit(f"ERROR: Auphonic did not return a UUID: {r.text}")
    log(f"Auphonic production created: {uuid}")

    # Step 2: upload the file to the production
    log("Uploading file to Auphonic …")
    file_size = input_file.stat().st_size
    max_retries = 4
    for attempt in range(1, max_retries + 1):
        try:
            with open(input_file, "rb") as fh, tqdm(
                total=file_size, unit="B", unit_scale=True,
                desc=f"Auphonic upload (attempt {attempt})"
            ) as bar:
                encoder = MultipartEncoder(fields={
                    "input_file": (input_file.name, fh, "video/mp4"),
                })

                def _progress(monitor):
                    bar.n = monitor.bytes_read
                    bar.refresh()

                monitor = MultipartEncoderMonitor(encoder, _progress)

                r = requests.post(
                    f"https://auphonic.com/api/production/{uuid}/upload.json",
                    headers={**auphonic_headers(api_key), "Content-Type": monitor.content_type},
                    data=monitor,
                    timeout=(30, 1800),
                )
            r.raise_for_status()
            log("File uploaded successfully.")
            break

        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            if attempt == max_retries:
                sys.exit(f"ERROR: Auphonic upload failed after {max_retries} attempts: {e}")
            wait = 2 ** attempt
            log(f"  Upload error ({e}), retrying in {wait}s … (attempt {attempt}/{max_retries})")
            time.sleep(wait)

    # Step 3: start processing
    log("Starting Auphonic processing …")
    r = requests.post(
        f"https://auphonic.com/api/production/{uuid}/start.json",
        headers=auphonic_headers(api_key),
        timeout=30,
    )
    r.raise_for_status()
    log(f"Auphonic production started: {uuid}")
    return uuid


def auphonic_wait_for_completion(api_key: str, uuid: str) -> dict:
    log("Waiting for Auphonic to finish processing …")
    url = f"https://auphonic.com/api/production/{uuid}.json"
    while True:
        r = requests.get(url, headers=auphonic_headers(api_key), timeout=30)
        r.raise_for_status()
        data   = r.json().get("data", {})
        status = data.get("status_string", "")
        log(f"  Auphonic status: {status}")
        if status == "Done":
            return data
        if status in ("Error", "Failed"):
            sys.exit(f"ERROR: Auphonic production failed: {data.get('error_message')}")
        time.sleep(AUPHONIC_POLL_INTERVAL)


def _auphonic_download_one(api_key: str, output_file: dict, dest_dir: Path, prefix: str = "") -> Path:
    """Download a single Auphonic output file, return its local path."""
    download_url = output_file.get("download_url")
    if not download_url:
        sys.exit(f"ERROR: Auphonic output file has no download URL: {output_file}")

    filename = output_file.get("filename") or Path(download_url).name
    dest     = dest_dir / f"{prefix}{filename}"

    log(f"Downloading Auphonic result: {filename} …")
    r = requests.get(
        download_url,
        headers=auphonic_headers(api_key),
        stream=True,
        timeout=600,
    )
    r.raise_for_status()
    total = int(r.headers.get("content-length", 0))
    with open(dest, "wb") as f, tqdm(
        total=total, unit="B", unit_scale=True, desc=dest.name
    ) as bar:
        for chunk in r.iter_content(chunk_size=1024 * 256):
            f.write(chunk)
            bar.update(len(chunk))

    log(f"Saved: {dest}")
    return dest


def auphonic_download_result(api_key: str, production: dict, dest_dir: Path, prefix: str = "") -> Path:
    """Download ALL Auphonic output files; return the MP4 path for YouTube upload."""
    output_files = production.get("output_files", [])
    if not output_files:
        sys.exit("ERROR: Auphonic production has no output files.")

    log(f"Auphonic produced {len(output_files)} output file(s):")
    for f in output_files:
        log(f"  filename={f.get('filename')}  format={f.get('format')}  download_url={f.get('download_url')}")

    mp4_path = None
    last_path = None
    for output_file in output_files:
        local_path = _auphonic_download_one(api_key, output_file, dest_dir, prefix)
        last_path = local_path
        if local_path.suffix.lower() == ".mp4":
            mp4_path = local_path

    if mp4_path is None:
        log("WARNING: No MP4 output found; falling back to last downloaded file.")
        mp4_path = last_path

    log(f"File for YouTube upload: {mp4_path}")
    return mp4_path


# ============================================================
#  YOUTUBE
# ============================================================

def get_youtube_service(secrets_file: str, token_file: str):
    creds = None
    if Path(token_file).exists():
        creds = Credentials.from_authorized_user_file(token_file, YOUTUBE_SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            log("Refreshing YouTube access token …")
            creds.refresh(Request())
        else:
            if not Path(secrets_file).exists():
                sys.exit(
                    f"ERROR: YouTube client secrets file not found: {secrets_file}\n"
                    "Download it from Google Cloud Console → APIs & Services → Credentials."
                )
            log("Opening browser for YouTube authorisation …")
            flow  = InstalledAppFlow.from_client_secrets_file(secrets_file, YOUTUBE_SCOPES)
            creds = flow.run_local_server(port=0)

        with open(token_file, "w") as f:
            f.write(creds.to_json())
        log(f"YouTube token saved to {token_file}")

    return build("youtube", "v3", credentials=creds)


def upload_to_youtube(youtube, video_path: Path, title: str,
                      description: str, privacy: str) -> str:
    log(f"Uploading to YouTube: {video_path.name} …")
    body = {
        "snippet": {
            "title":       title,
            "description": description,
            "categoryId":  "22",  # People & Blogs — adjust as needed
        },
        "status": {
            "privacyStatus":           privacy,
            "selfDeclaredMadeForKids": False,
        },
    }
    media   = MediaFileUpload(str(video_path), mimetype="video/mp4",
                              resumable=True, chunksize=10 * 1024 * 1024)
    request = youtube.videos().insert(part="snippet,status", body=body, media_body=media)

    response = None
    retry    = 0
    while response is None:
        try:
            status, response = request.next_chunk()
            if status:
                log(f"  Upload progress: {int(status.progress() * 100)}%")
        except Exception as e:
            retry += 1
            if retry > 5:
                sys.exit(f"ERROR: YouTube upload failed after retries: {e}")
            wait = 2 ** retry
            log(f"  Upload error ({e}), retrying in {wait}s …")
            time.sleep(wait)

    video_id = response.get("id")
    log(f"YouTube upload complete — video ID: {video_id}")
    log(f"  → https://www.youtube.com/watch?v={video_id}")
    return video_id


# ============================================================
#  DESCRIPT
# ============================================================

def upload_to_descript(api_token: str, video_path: Path, title: str) -> str:
    """Upload a local file to Descript via the project-media import job API
    (direct-upload flow: request a signed URL, PUT the bytes, poll the job
    until it finishes); return the project URL."""
    log(f"Uploading to Descript: {video_path.name} …")

    media_key    = video_path.name
    file_size    = video_path.stat().st_size
    content_type = mimetypes.guess_type(video_path.name)[0] or "application/octet-stream"

    # Step 1: create the import job and request a signed upload URL
    r = requests.post(
        "https://descriptapi.com/v1/jobs/import/project_media",
        headers={
            "Authorization": f"Bearer {api_token}",
            "Content-Type": "application/json",
        },
        json={
            "project_name": title,
            "add_media": {
                media_key: {
                    "content_type": content_type,
                    "file_size": file_size,
                },
            },
            "add_compositions": [
                {
                    "name": title,
                    "clips": [{"media": media_key}],
                },
            ],
        },
        timeout=30,
    )
    r.raise_for_status()
    data        = r.json()
    job_id      = data.get("job_id")
    upload_url  = ((data.get("upload_urls") or {}).get(media_key) or {}).get("upload_url")
    project_url = data.get("project_url") or "(see Descript dashboard)"

    if not job_id or not upload_url:
        sys.exit(f"ERROR: Descript did not return a job/upload URL: {r.text}")

    # Step 2: PUT the raw file bytes to the signed upload URL.
    # NOTE: this must be a real file object, not a plain generator — requests
    # can only determine Content-Length (and thus avoid switching to chunked
    # transfer encoding) for objects it can fstat/seek. Presigned S3-style
    # URLs like this one reject chunked uploads with a 400, so we stream the
    # file itself and use tqdm.wrapattr for progress instead of a generator.
    log("  Uploading file to Descript storage …")
    with open(video_path, "rb") as f, tqdm.wrapattr(
        f, "read", total=file_size, desc=video_path.name
    ) as wrapped_f:
        upload_r = requests.put(
            upload_url,
            data=wrapped_f,
            headers={"Content-Type": "application/octet-stream"},
            timeout=600,
        )
        upload_r.raise_for_status()

    # Step 3: poll the job until Descript finishes processing the import
    log("  Waiting for Descript to finish processing …")
    status_url = f"https://descriptapi.com/v1/jobs/{job_id}"
    while True:
        status_r = requests.get(
            status_url,
            headers={"Authorization": f"Bearer {api_token}"},
            timeout=30,
        )
        status_r.raise_for_status()
        job   = status_r.json()
        state = job.get("job_state")
        log(f"  Descript job state: {state}")
        if state == "stopped":
            result = job.get("result", {})
            if result.get("status") != "success":
                sys.exit(f"ERROR: Descript import job did not succeed: {job}")
            project_url = job.get("project_url") or project_url
            break
        time.sleep(DESCRIPT_POLL_INTERVAL)

    log(f"Descript upload complete! Project: {project_url}")
    return project_url


# ============================================================
#  MAIN
# ============================================================

def main():
    parser = argparse.ArgumentParser(
        description="TD Pipeline",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  Full pipeline (most recent stream):
    python3 td-pipeline.py

  Specific Restream event:
    python3 td-pipeline.py --event-id <uuid>

  Resume from existing Auphonic production:
    python3 td-pipeline.py --auphonic-uuid <uuid>

  Start from a local file (skip Restream download, upload directly to Auphonic):
    python3 td-pipeline.py --input-file ./pipeline_work/recording.mp4 --title "My Stream"

  Skip YouTube and Descript (just download from Auphonic):
    python3 td-pipeline.py --auphonic-uuid <uuid> --skip-youtube --skip-descript
        """
    )

    # Input shortcuts
    parser.add_argument("--event-id",      help="Restream event ID (default: most recent finished event)")
    parser.add_argument("--auphonic-uuid", help="Skip Restream + Auphonic upload; use existing Auphonic production UUID")
    parser.add_argument("--input-file",    help="Path to a local file; skip Restream download and upload this file to Auphonic")

    # Skip flags
    parser.add_argument("--skip-auphonic",  action="store_true", help="Skip Auphonic; upload raw Restream file directly")
    parser.add_argument("--skip-youtube",   action="store_true", help="Skip YouTube upload")
    parser.add_argument("--skip-descript",  action="store_true", help="Skip Descript upload")

    # Metadata
    parser.add_argument("--prefix",        default="", help="Prefix to prepend to all saved filenames (e.g. 'td557-')")
    parser.add_argument("--title",         help="Override video title (default: Restream event title)")
    parser.add_argument("--description",   default="", help="YouTube video description")
    parser.add_argument("--privacy",       choices=["public", "private", "unlisted"],
                        default=CONFIG["YOUTUBE_PRIVACY"],
                        help="YouTube privacy status (default: private)")
    args = parser.parse_args()

    # Validate config
    restream_client_id     = require(CONFIG["RESTREAM_CLIENT_ID"],     "RESTREAM_CLIENT_ID")
    restream_client_secret = require(CONFIG["RESTREAM_CLIENT_SECRET"], "RESTREAM_CLIENT_SECRET")
    auphonic_key           = require(CONFIG["AUPHONIC_API_KEY"],       "AUPHONIC_API_KEY")
    auphonic_preset        = require(CONFIG["AUPHONIC_PRESET"],        "AUPHONIC_PRESET")

    work_dir = Path(CONFIG["WORK_DIR"])
    work_dir.mkdir(parents=True, exist_ok=True)

    # ── Step 1 & 2 ───────────────────────────────────────────────────────────
    if args.input_file:
        # Start from a local file — skip Restream, go straight to Auphonic upload
        raw_file    = Path(args.input_file)
        if not raw_file.exists():
            sys.exit(f"ERROR: --input-file not found: {raw_file}")
        event_title = args.title or raw_file.stem
        log(f"=== Skipping Restream — using local file: {raw_file} ===")

        if args.skip_auphonic:
            log("=== Skipping Auphonic (--skip-auphonic flag) ===")
            upload_file = raw_file
        else:
            log("=== STEP 2: Auphonic ===")
            production_uuid = auphonic_create_and_upload(
                auphonic_key, auphonic_preset, raw_file, event_title
            )
            production  = auphonic_wait_for_completion(auphonic_key, production_uuid)
            upload_file = auphonic_download_result(auphonic_key, production, work_dir, args.prefix)

    elif args.auphonic_uuid:
        # Resume from an existing Auphonic production — skip Restream entirely
        log(f"=== Skipping Restream — using Auphonic production {args.auphonic_uuid} ===")
        event_title = args.title or f"Auphonic {args.auphonic_uuid}"
        log("=== STEP 2: Auphonic (download only) ===")
        production  = auphonic_wait_for_completion(auphonic_key, args.auphonic_uuid)
        upload_file = auphonic_download_result(auphonic_key, production, work_dir, args.prefix)

    else:
        # ── Step 1: Restream ─────────────────────────────────────────────────
        log("=== STEP 1: Restream ===")
        restream_token = restream_authorize(
            client_id     = restream_client_id,
            client_secret = restream_client_secret,
            redirect_uri  = CONFIG["RESTREAM_REDIRECT_URI"],
            token_file    = CONFIG["RESTREAM_TOKEN_FILE"],
        )

        event       = get_latest_event(restream_token, args.event_id)
        event_id    = event["id"]
        event_title = args.title or event.get("title") or f"Stream {event_id}"

        filename     = get_recording_filename(restream_token, event_id)
        download_url = get_download_url(restream_token, event_id, filename)
        raw_file     = work_dir / f"{args.prefix}{filename}"
        download_file(download_url, raw_file)

        # ── Step 2: Auphonic ─────────────────────────────────────────────────
        if args.skip_auphonic:
            log("=== Skipping Auphonic (--skip-auphonic flag) ===")
            upload_file = raw_file
        else:
            log("=== STEP 2: Auphonic ===")
            production_uuid = auphonic_create_and_upload(
                auphonic_key, auphonic_preset, raw_file, event_title
            )
            production  = auphonic_wait_for_completion(auphonic_key, production_uuid)
            upload_file = auphonic_download_result(auphonic_key, production, work_dir, args.prefix)

    # ── Step 3: YouTube ───────────────────────────────────────────────────────
    if args.skip_youtube:
        log("=== Skipping YouTube (--skip-youtube flag) ===")
    else:
        log("=== STEP 3: YouTube ===")
        youtube  = get_youtube_service(CONFIG["YOUTUBE_CLIENT_SECRETS"],
                                       CONFIG["YOUTUBE_TOKEN_FILE"])
        video_id = upload_to_youtube(
            youtube,
            upload_file,
            title       = event_title,
            description = args.description,
            privacy     = args.privacy,
        )
        log(f"YouTube URL: https://www.youtube.com/watch?v={video_id}")

    # ── Step 4: Descript ─────────────────────────────────────────────────────
    if args.skip_descript:
        log("=== Skipping Descript (--skip-descript flag) ===")
    else:
        descript_token = CONFIG.get("DESCRIPT_API_TOKEN", "")
        if not descript_token or descript_token.startswith("YOUR_"):
            log("=== Skipping Descript (DESCRIPT_API_TOKEN not configured) ===")
        else:
            log("=== STEP 4: Descript ===")
            upload_to_descript(descript_token, upload_file, event_title)

    log("=== Pipeline complete! ===")


if __name__ == "__main__":
    main()
