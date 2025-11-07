#!/usr/bin/env python3
"""
CLI utility for downloading the contents of a Dropbox folder (recursively) while
streaming large files to disk. Requires a Dropbox API access token with at
least files.content.read permission.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import time
from pathlib import Path, PurePosixPath
from typing import Iterable

import dropbox
from dropbox.exceptions import ApiError, AuthError, HttpError
from dropbox.files import FileMetadata, FolderMetadata, ListFolderResult
from dotenv import load_dotenv
from requests import exceptions as requests_exceptions

# Load environment variables from .env file
load_dotenv()


def format_bytes(num: float) -> str:
    """Return a human-friendly string for a byte count."""
    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    value = float(num)
    for unit in units:
        if abs(value) < 1024 or unit == units[-1]:
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} {units[-1]}"


class ProgressTracker:
    """Track and render aggregate download progress with per-file updates."""

    def __init__(self, total_bytes: int) -> None:
        self.total_bytes = max(total_bytes, 0)
        self.completed_bytes = 0
        self.current_file_bytes = 0
        self.current_file_size = 0
        self.current_file_label = ""
        self._term_width = shutil.get_terminal_size(fallback=(100, 20)).columns
        self._active = self.total_bytes > 0

    def _refresh_terminal_width(self) -> None:
        self._term_width = shutil.get_terminal_size(fallback=(100, 20)).columns

    def start_file(self, label: str, size: int) -> None:
        if not self._active:
            return
        self._refresh_terminal_width()
        self.current_file_bytes = 0
        self.current_file_size = max(size, 0)
        self.current_file_label = label
        self._render()

    def advance(self, byte_count: int) -> None:
        if not self._active:
            return
        self.current_file_bytes += byte_count
        self._render()

    def finish_file(self) -> None:
        if not self._active:
            return
        self.completed_bytes += self.current_file_size
        self.current_file_bytes = 0
        self.current_file_size = 0
        self.current_file_label = ""
        self._render()

    def skip_file(self, size: int) -> None:
        if not self._active:
            return
        self.completed_bytes += max(size, 0)
        self.current_file_bytes = 0
        self.current_file_size = 0
        self.current_file_label = ""
        self._render()

    def retry_file(self) -> None:
        if not self._active:
            return
        self.current_file_bytes = 0
        self._render()

    def print_status(self, message: str) -> None:
        if not self._active:
            print(message)
            return
        self._clear_line()
        print(message)
        self._render()

    def complete(self) -> None:
        if not self._active:
            return
        self._clear_line()
        summary = (
            f"[done] Downloaded {format_bytes(self.completed_bytes)}"
            if self.total_bytes
            else "[done] No files required downloading."
        )
        print(summary)

    def _render(self) -> None:
        if not self._active:
            return
        overall = self.completed_bytes + self.current_file_bytes
        percent = (overall / self.total_bytes * 100) if self.total_bytes else 100.0
        bar_width = max(10, min(40, self._term_width - 60))
        filled = int(bar_width * percent / 100)
        bar = "#" * filled + "-" * (bar_width - filled)
        file_percent = (
            (self.current_file_bytes / self.current_file_size * 100)
            if self.current_file_size
            else 0.0
        )
        file_label = self.current_file_label or "idle"
        message = (
            f"[{bar}] {percent:5.1f}% "
            f"({format_bytes(overall)}/{format_bytes(self.total_bytes)}) "
            f"file: {file_label} ({file_percent:5.1f}%)"
        )
        sys.stdout.write("\r" + message[: self._term_width].ljust(self._term_width))
        sys.stdout.flush()

    def _clear_line(self) -> None:
        sys.stdout.write("\r" + " " * self._term_width + "\r")
        sys.stdout.flush()


def parse_args(argv: Iterable[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Download a Dropbox folder (recursively) into a local directory, "
            "streaming large files to avoid high memory usage."
        )
    )
    parser.add_argument(
        "--token",
        help="Dropbox API access token with files.content.read scope. Can also be set via DROPBOX_ACCESS_TOKEN environment variable.",
    )
    parser.add_argument(
        "--refresh-token",
        help="Dropbox OAuth refresh token. Reads from DROPBOX_REFRESH_TOKEN when omitted.",
    )
    parser.add_argument(
        "--app-key",
        help="Dropbox App Key used with refresh tokens. Reads from DROPBOX_APP_KEY when omitted.",
    )
    parser.add_argument(
        "--app-secret",
        help="Dropbox App Secret used with refresh tokens. Reads from DROPBOX_APP_SECRET when omitted.",
    )
    parser.add_argument(
        "--dropbox-path",
        required=True,
        help="Dropbox path to the folder you want to download (e.g. /Videos/Project).",
    )
    parser.add_argument(
        "--dest",
        default="downloads",
        help="Local directory where the folder will be downloaded (default: ./downloads).",
    )
    parser.add_argument(
        "--chunk-size-mb",
        type=int,
        default=16,
        help="Chunk size in MiB used when streaming file content (default: 16).",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Overwrite existing files (defaults to skipping files that already exist with the same size).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List the files that would be downloaded without saving anything.",
    )
    parser.add_argument(
        "--no-root-folder",
        action="store_true",
        help=(
            "Flatten the output by omitting the top-level Dropbox folder name when writing "
            "to the destination directory."
        ),
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=3,
        help="Maximum number of retry attempts per file when transient errors occur (default: 3).",
    )
    return parser.parse_args(argv)


def normalise_dropbox_path(path: str) -> PurePosixPath:
    if not path:
        raise ValueError("Dropbox path must not be empty.")
    if path == "/":
        return PurePosixPath("/")
    if not path.startswith("/"):
        path = f"/{path}"
    return PurePosixPath(path)


def ensure_destination(path: Path) -> None:
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(f"Failed to create destination directory {path}: {exc}") from exc


def iter_folder_entries(dbx: dropbox.Dropbox, dropbox_path: PurePosixPath) -> Iterable:
    """Yield metadata objects for every entry in the target folder (recursive)."""
    api_path = "" if str(dropbox_path) == "/" else str(dropbox_path)
    try:
        result: ListFolderResult = dbx.files_list_folder(
            api_path, recursive=True, include_deleted=False
        )
    except ApiError as exc:
        raise RuntimeError(f"Unable to list folder '{dropbox_path}': {exc}") from exc

    yield from result.entries
    while result.has_more:
        try:
            result = dbx.files_list_folder_continue(result.cursor)
        except ApiError as exc:
            raise RuntimeError(f"Unable to continue listing folder '{dropbox_path}': {exc}") from exc
        yield from result.entries


def compute_local_path(
    entry_path_display: str,
    dropbox_root: PurePosixPath,
    local_root: Path,
    *,
    include_root_folder: bool,
) -> Path:
    entry_parts = [part for part in PurePosixPath(entry_path_display).parts if part not in ("", "/")]
    root_parts = [part for part in dropbox_root.parts if part not in ("", "/")]

    if len(entry_parts) < len(root_parts):
        raise RuntimeError(
            f"Entry path '{entry_path_display}' is shorter than the requested root '{dropbox_root}'."
        )

    # Compare the prefix segments ignoring case to ensure we align with the requested folder.
    entry_prefix = [part.casefold() for part in entry_parts[: len(root_parts)]]
    root_prefix = [part.casefold() for part in root_parts]
    if entry_prefix != root_prefix:
        raise RuntimeError(
            f"Entry '{entry_path_display}' is outside of the requested folder '{dropbox_root}'."
        )

    relative_parts = entry_parts[len(root_parts) :]
    base_parts = relative_parts
    if include_root_folder and root_parts:
        base_parts = root_parts[-1:] + relative_parts
    relative_path = Path(*base_parts) if base_parts else Path(".")
    return local_root.joinpath(relative_path)


def download_file(
    dbx: dropbox.Dropbox,
    entry: FileMetadata,
    destination: Path,
    *,
    chunk_size: int,
    overwrite: bool,
    max_retries: int,
    progress: ProgressTracker | None = None,
) -> None:
    ensure_destination(destination.parent)

    if destination.exists() and not overwrite:
        existing_size = destination.stat().st_size
        if existing_size == entry.size:
            if progress:
                progress.skip_file(entry.size)
                progress.print_status(f"[skip] {destination} (already exists and sizes match)")
            else:
                print(f"[skip] {destination} (already exists and sizes match)")
            return
        warning = (
            f"[warn] {destination} exists but size differs "
            f"(local={existing_size}, remote={entry.size}); skipping."
        )
        if progress:
            progress.skip_file(entry.size)
            progress.print_status(warning)
        else:
            print(warning)
        return

    tmp_path = destination.with_suffix(destination.suffix + ".part")
    attempts = 0
    backoff = 2.0
    while True:
        attempts += 1
        try:
            if progress:
                progress.start_file(destination.name or str(destination), entry.size)
            metadata, response = dbx.files_download(entry.path_lower)
            with tmp_path.open("wb") as fh:
                for chunk in response.iter_content(chunk_size=chunk_size):
                    if chunk:
                        fh.write(chunk)
                        if progress:
                            progress.advance(len(chunk))
            response.close()
            tmp_path.replace(destination)
            if progress:
                progress.finish_file()
                progress.print_status(f"[ok]   {destination} ({metadata.size} bytes)")
            else:
                print(f"[ok]   {destination} ({metadata.size} bytes)")
            return
        except (HttpError, ApiError, requests_exceptions.RequestException) as exc:
            response = locals().get("response")
            if response is not None:
                response.close()
            if attempts > max_retries:
                if progress:
                    progress.retry_file()
                raise RuntimeError(f"Failed to download '{entry.path_display}': {exc}") from exc
            sleep_for = backoff ** (attempts - 1)
            if progress:
                progress.retry_file()
                progress.print_status(
                    f"[retry] {entry.path_display} due to {exc}; retrying in {sleep_for:.1f}s "
                    f"(attempt {attempts}/{max_retries})"
                )
            else:
                print(
                    f"[retry] {entry.path_display} due to {exc}; retrying in {sleep_for:.1f}s "
                    f"(attempt {attempts}/{max_retries})"
                )
            time.sleep(sleep_for)
        except Exception:
            response = locals().get("response")
            if response is not None:
                response.close()
            raise
        finally:
            if tmp_path.exists() and not destination.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass


def handle_folder(
    entry: FolderMetadata,
    local_root: Path,
    dropbox_root: PurePosixPath,
    dry_run: bool,
    include_root_folder: bool,
) -> None:
    local_path = compute_local_path(
        entry.path_display,
        dropbox_root,
        local_root,
        include_root_folder=include_root_folder,
    )
    if dry_run:
        print(f"[dir]  {local_path}")
        return
    ensure_destination(local_path)


def download_folder(
    dbx: dropbox.Dropbox,
    dropbox_root: PurePosixPath,
    local_root: Path,
    *,
    chunk_size: int,
    overwrite: bool,
    dry_run: bool,
    max_retries: int,
    include_root_folder: bool,
) -> None:
    ensure_destination(local_root)

    if str(dropbox_root) != "/":
        try:
            metadata = dbx.files_get_metadata(str(dropbox_root))
        except ApiError as exc:
            raise RuntimeError(f"Failed to get metadata for '{dropbox_root}': {exc}") from exc
        if not isinstance(metadata, FolderMetadata):
            raise RuntimeError(f"Requested path '{dropbox_root}' is not a folder.")
        if include_root_folder:
            root_parts = [part for part in dropbox_root.parts if part not in ("", "/")]
            if root_parts:
                root_dir = local_root.joinpath(root_parts[-1])
            else:
                root_dir = local_root
            ensure_destination(root_dir)

    entries = list(iter_folder_entries(dbx, dropbox_root))
    folder_entries = [
        entry for entry in entries if isinstance(entry, FolderMetadata)
    ]
    file_entries = [
        entry for entry in entries if isinstance(entry, FileMetadata)
    ]

    folder_entries.sort(key=lambda e: len(PurePosixPath(e.path_display).parts))

    if dry_run:
        for entry in folder_entries:
            handle_folder(
                entry,
                local_root,
                dropbox_root,
                True,
                include_root_folder,
            )
        for entry in file_entries:
            destination = compute_local_path(
                entry.path_display,
                dropbox_root,
                local_root,
                include_root_folder=include_root_folder,
            )
            print(f"[file] {destination} ({entry.size} bytes)")
        return

    total_bytes = sum(entry.size for entry in file_entries)
    progress = ProgressTracker(total_bytes) if total_bytes else None

    for entry in folder_entries:
        handle_folder(
            entry,
            local_root,
            dropbox_root,
            False,
            include_root_folder,
        )

    for entry in file_entries:
        destination = compute_local_path(
            entry.path_display,
            dropbox_root,
            local_root,
            include_root_folder=include_root_folder,
        )
        download_file(
            dbx,
            entry,
            destination,
            chunk_size=chunk_size,
            overwrite=overwrite,
            max_retries=max_retries,
            progress=progress,
        )

    if progress:
        progress.complete()


def main(argv: Iterable[str]) -> int:
    args = parse_args(argv)

    try:
        dropbox_path = normalise_dropbox_path(args.dropbox_path)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    token = args.token or os.getenv("DROPBOX_ACCESS_TOKEN")
    refresh_token = args.refresh_token or os.getenv("DROPBOX_REFRESH_TOKEN")
    app_key = args.app_key or os.getenv("DROPBOX_APP_KEY")
    app_secret = args.app_secret or os.getenv("DROPBOX_APP_SECRET")

    client_kwargs: dict[str, object] = {"timeout": 900}
    if refresh_token and app_key and app_secret:
        client_kwargs.update(
            {
                "oauth2_refresh_token": refresh_token,
                "app_key": app_key,
                "app_secret": app_secret,
            }
        )
        if token:
            client_kwargs["oauth2_access_token"] = token
    elif token:
        client_kwargs["oauth2_access_token"] = token
    else:
        print(
            "Error: Provide either an access token (--token/DROPBOX_ACCESS_TOKEN) or "
            "a refresh token with app credentials (--refresh-token, --app-key, --app-secret "
            "or matching environment variables).",
            file=sys.stderr,
        )
        return 2

    local_root = Path(args.dest).expanduser().resolve()
    chunk_size_bytes = max(1, args.chunk_size_mb) * 1024 * 1024

    try:
        dbx = dropbox.Dropbox(**client_kwargs)
        dbx.users_get_current_account()
    except AuthError as exc:
        print(f"Authentication failed: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"Failed to create Dropbox client: {exc}", file=sys.stderr)
        return 1

    try:
        download_folder(
            dbx,
            dropbox_path,
            local_root,
            chunk_size=chunk_size_bytes,
            overwrite=args.overwrite,
            dry_run=args.dry_run,
            max_retries=max(1, args.max_retries),
            include_root_folder=not args.no_root_folder,
        )
    except KeyboardInterrupt:
        print("Interrupted by user.", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
