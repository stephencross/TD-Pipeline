# TD Pipeline

Automates the full post-production workflow for live streams:

1. Downloads the most recent recording from **Restream**
2. Uploads it to **Auphonic**, runs a preset (audio leveling, noise reduction, etc.), and downloads all output files (MP4 + MP3)
3. Uploads the processed MP4 to **YouTube**
4. Uploads the processed MP4 to **Descript** for editing

Each step can be skipped or short-circuited independently via flags.

---

## Requirements

- Python 3.10+
- pip dependencies:

```bash
pip install requests requests-toolbelt google-api-python-client google-auth-oauthlib tqdm python-dotenv
```

---

## Setup

### 1. Restream

1. Go to [developers.restream.io/apps](https://developers.restream.io/apps) and create a new app
2. Set the redirect URI to exactly: `http://localhost:8080/callback`
3. Enable scopes: `events.read` and `recordings.read`
4. Copy the **Client ID** and **Client Secret** into `.env` (see [Configuration](#configuration))

On first run the script opens a browser for one-time authorization. The token is saved to `restream_token.json` and refreshed automatically on every subsequent run. Access tokens expire after 1 hour; refresh tokens last 1 year.

### 2. Auphonic

1. Log in at [auphonic.com](https://auphonic.com) and find your API key at [auphonic.com/api/](https://auphonic.com/api/)
2. Create or note the name/UUID of the preset you want to apply
3. Add the API key to `.env`; the preset name/UUID goes in the `CONFIG` block in the script (not a secret)

### 3. YouTube

1. Go to [console.cloud.google.com](https://console.cloud.google.com) and create a project (or select an existing one)
2. Go to **APIs & Services → Library**, search for **YouTube Data API v3**, and enable it
3. Go to **APIs & Services → OAuth consent screen**:
   - Choose **External**
   - Fill in app name and your email
   - Under **Test users**, add your own Google account email
4. Go to **APIs & Services → Credentials → Create Credentials → OAuth 2.0 Client ID**:
   - Application type: **Desktop app**
   - Download the JSON and rename it `client_secrets.json`
   - Place it in the same folder as the script
5. On first run a browser will open for authorization. Click **Advanced → Go to [app name] (unsafe)** to proceed past the unverified app warning (expected for personal scripts). The token is saved to `youtube_token.json` and refreshed automatically.

### 4. Descript (optional)

1. In Descript go to **Settings → API Tokens** and create a token
2. Add it to `.env` as `DESCRIPT_API_TOKEN`

If `DESCRIPT_API_TOKEN` is not configured, the Descript step is silently skipped without needing `--skip-descript`.

---

## Configuration

Credentials live in a `.env` file (gitignored), never in the script itself.

1. Copy the template:
   ```bash
   cp .env.example .env
   ```
2. Fill in real values in `.env`:
   ```
   RESTREAM_CLIENT_ID=your-client-id
   RESTREAM_CLIENT_SECRET=your-client-secret
   AUPHONIC_API_KEY=your-api-key
   DESCRIPT_API_TOKEN=your-descript-token
   ```

`.env` is loaded automatically on startup (via `python-dotenv`) before anything else runs. `.env` is gitignored — never commit it, and never paste real credentials back into the `CONFIG` block in `td-pipeline.py`.

Non-secret settings still live directly in the `CONFIG` block near the top of the script:

```python
CONFIG = {
    "AUPHONIC_PRESET":        "your-preset-name-or-uuid",
    "YOUTUBE_CLIENT_SECRETS": "client_secrets.json",
    "YOUTUBE_PRIVACY":        "private",   # public | private | unlisted
    "WORK_DIR":               "./pipeline_work",
}
```

---

## Flags

| Flag | Description |
|---|---|
| `--event-id <uuid>` | Target a specific Restream event instead of the most recent finished one |
| `--input-file <path>` | Skip Restream download; upload a local file directly to Auphonic and continue the pipeline |
| `--auphonic-uuid <uuid>` | Skip Restream entirely; download outputs from an existing Auphonic production and proceed to upload |
| `--skip-auphonic` | Skip Auphonic processing; upload the raw Restream file directly to YouTube/Descript |
| `--skip-youtube` | Skip the YouTube upload step |
| `--skip-descript` | Skip the Descript upload step |
| `--prefix <string>` | Prefix prepended to all saved filenames (e.g. `td557-`) |
| `--title "..."` | Override the video title (defaults to the Restream event title) |
| `--description "..."` | Set the YouTube video description |
| `--privacy <value>` | YouTube privacy: `public`, `private`, or `unlisted` (default: `private`) |

---

## Usage Examples

**Full pipeline — most recent stream:**
```bash
python3 td-pipeline.py
```

**Full pipeline — most recent stream, with filename prefix:**
```bash
python3 td-pipeline.py --prefix "td557-"
```
Produces: `td557-video-2026-06-09-15-45-47.mp4`, `td557-video-2026-06-09-15-45-47.mp3`

**Full pipeline — specific Restream event:**
```bash
python3 td-pipeline.py --event-id 9751921a-925c-474b-830b-13272b628c2c
```

**Full pipeline — specific event with prefix and title:**
```bash
python3 td-pipeline.py \
  --event-id 9751921a-925c-474b-830b-13272b628c2c \
  --prefix "td557-" \
  --title "Talking Drupal #557 - Test-Driven Drupal eBook"
```

**Resume from a local file — skip Restream download, upload directly to Auphonic:**
```bash
python3 td-pipeline.py \
  --input-file ./pipeline_work/td557-video-2026-06-09-15-45-47.mp4 \
  --title "Talking Drupal #557 - Test-Driven Drupal eBook"
```

**Resume from an existing Auphonic production (skip re-uploading to Auphonic):**
```bash
python3 td-pipeline.py --auphonic-uuid 49DFXFXDUTeLC7S92kdCjT
```

**Resume from Auphonic with prefix, custom title, upload as unlisted:**
```bash
python3 td-pipeline.py \
  --auphonic-uuid 49DFXFXDUTeLC7S92kdCjT \
  --prefix "td557-" \
  --title "Talking Drupal #557 - Test-Driven Drupal eBook" \
  --privacy unlisted
```

**Skip YouTube, upload to Descript only:**
```bash
python3 td-pipeline.py --skip-youtube
```

**Skip Descript, upload to YouTube only:**
```bash
python3 td-pipeline.py --skip-descript
```

**Download from Auphonic only, skip all uploads:**
```bash
python3 td-pipeline.py \
  --auphonic-uuid 49DFXFXDUTeLC7S92kdCjT \
  --skip-youtube \
  --skip-descript
```

**Skip Auphonic processing entirely — raw file straight to YouTube:**
```bash
python3 td-pipeline.py --skip-auphonic --skip-descript
```

---

## Token Files

The script creates and manages these files automatically:

| File | Purpose | Expires |
|---|---|---|
| `restream_token.json` | Restream OAuth access + refresh token | Refresh token: 1 year |
| `youtube_token.json` | YouTube OAuth access + refresh token | Auto-refreshed |

To force re-authorization for either service, delete the corresponding token file and run the script again.

---

## Output Files

All downloaded files are saved to `./pipeline_work/` (configurable via `WORK_DIR`):

| File | Source |
|---|---|
| `{prefix}video-YYYY-MM-DD-HH-MM-SS.mp4` | Raw download from Restream |
| `{prefix}video-YYYY-MM-DD-HH-MM-SS.mp4` | Processed video from Auphonic |
| `{prefix}video-YYYY-MM-DD-HH-MM-SS.mp3` | Processed audio from Auphonic |

`{prefix}` is empty by default; set via `--prefix` (e.g. `--prefix "td557-"` → `td557-video-....mp4`).

---

## Pipeline Flow

```
Restream (OAuth)
    ↓  download recording (.mp4)
Auphonic
    ↓  upload + run preset + poll until done
    ↓  download all outputs (.mp4 + .mp3)
YouTube  ←─ --skip-youtube to bypass
    ↓  resumable upload with progress
Descript ←─ --skip-descript to bypass
    ↓  import via API
Done
```

---

🤖 Built with [Claude Code](https://claude.com/claude-code)
