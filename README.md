# Dropbox Folder Downloader

Utility for downloading a single folder (recursively) from Dropbox while streaming
large files directly to disk. Ideal for folders containing oversized video assets
that do not fit in a standard `.zip` export.

## Prerequisites

- Python 3.9+ (tested with the system Python 3 installed on macOS)
- Dropbox API access token with the `files.content.read` scope

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Configuration

### Option 1: Environment Variables (Recommended)
Copy the example environment file and fill in your credentials:
```bash
cp .env.example .env
# Edit .env with your actual Dropbox app credentials
```

### Option 2: Command Line Arguments
You can also pass the token directly via command line.

## Usage

With environment variables (recommended):
```bash
python src/download_dropbox_folder.py \
  --dropbox-path "/Path/To/Folder" \
  --dest ./local-downloads
```

Or with command line token:
```bash
python src/download_dropbox_folder.py \
  --token "$DROPBOX_TOKEN" \
  --dropbox-path "/Path/To/Folder" \
  --dest ./local-downloads
```

The script automatically loads a `.env` file (via `python-dotenv`). Supply
credentials either as CLI options or environment variables:

- `DROPBOX_ACCESS_TOKEN` (or `--token`) for long-lived tokens.
- `DROPBOX_REFRESH_TOKEN`, `DROPBOX_APP_KEY`, and `DROPBOX_APP_SECRET`
  (plus optional `DROPBOX_ACCESS_TOKEN`) for short-lived tokens that require
  automatic refresh.

Key options:

- `--chunk-size-mb`: size of streaming chunks (default 16 MiB). Increase if you
  have fast storage and want fewer HTTP round-trips.
- `--overwrite`: re-download files that already exist locally (default skips
  files where the sizes match).
- `--dry-run`: list what would be downloaded without writing files; helpful for
  verifying scopes and folder paths.
- `--no-root-folder`: flatten the output so files land directly under `--dest`
  instead of being nested inside the Dropbox folder name (default keeps the
  parent directory, e.g. `downloads/MyFolder/...`).
- `--refresh-token`, `--app-key`, `--app-secret`: supply refresh-token based
  credentials explicitly (reads from the environment by default).
- `--max-retries`: number of attempts per file before the script gives up on
  transient errors (default 3 attempts).

## Notes

- The script creates the destination directory if it does not exist.
- Downloads are streamed and flushed to a temporary `.part` file before being
  moved into place, preventing partial files from replacing the originals.
- A live progress bar shows the current file and overall transfer, using file
  sizes discovered up front for accurate completion estimates.
- For the root of your Dropbox, pass `--dropbox-path /`.
- Keep your access token private. Prefer using an environment variable, a
  secrets manager, or prompting for input instead of hard-coding it in scripts.
  For short-lived access tokens, generate a refresh token via the Dropbox OAuth
  flow and populate the related environment variables to avoid expiry issues.

## Next Steps

- Add automated smoke tests once you have a non-production Dropbox app token
  available for CI.
- Consider wrapping the CLI in a small container or launch agent if you need to
  run it on a schedule.
