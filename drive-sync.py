#!/usr/bin/env python3

"""
Google Drive local home folder syncer. 

It uploads your local folders to Google Drive in case you need to share it
with other devices or for backup purposes.

It also automatically detects files to ignore with .ignore and .gitignore
in each directory.
"""

# Default values
DEFAULT_FOLDERS = ["Documents", "Pictures", "Videos", "Music"]
DEFAULT_FOLDER_ID = ""  # Empty = root folder

SKIP_HIDDEN = True # If true, files starting with . will be skipped

import argparse
import json
import mimetypes
import os
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import *

from pathspec import GitIgnoreSpec
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

SCOPES = ["https://www.googleapis.com/auth/drive"]

HOME_DIR = Path.home()
CREDENTIALS_FILE = HOME_DIR / ".ggl_credentials"
TOKEN_FILE = HOME_DIR / ".ggl_token"
STATE_FILE = HOME_DIR / ".gdrive_sync_state.json"

FOLDER_MIME = "application/vnd.google-apps.folder"
IGNORE_FILENAMES = (".gitignore", ".ignore")

localThread = threading.local()
lockState = threading.Lock()


def get_credentials() -> Credentials:
    """Load, refresh, or initialize OAuth2 credentials and persist to disk."""
    creds: Credentials | None = None

    if TOKEN_FILE.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            print("[AUTH] Refreshing expired access token...")
            creds.refresh(Request())
        else:
            if not CREDENTIALS_FILE.exists():
                raise FileNotFoundError(
                    f"Missing OAuth client file at {CREDENTIALS_FILE}. " +
                    "Download your Desktop OAuth client JSON from Google Cloud Console."
                )
            print("[AUTH] Launching browser for initial OAuth2 authorization...")
            flow = InstalledAppFlow.from_client_secrets_file(
                str(CREDENTIALS_FILE), SCOPES
            )
            creds = flow.run_local_server(port=0)

        TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")
        os.chmod(TOKEN_FILE, 0o600)

    return creds


def get_thread_service(creds: Credentials):
    """Return a thread-local Google Drive v3 service instance."""
    if not hasattr(localThread, "service"):
        localThread.service = build(
            "drive", "v3", credentials=creds, cache_discovery=False
        )
    return localThread.service


def load_state() -> dict[str, dict]:
    """Load local modification tracking state from disk."""
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if "folders" in data and "files" in data:
                return data
        except json.JSONDecodeError:
            print("[ERROR] Corrupted state file detected, starting with fresh state.")
    return {"folders": {}, "files": {}}


def save_state(state: dict[str, dict]) -> None:
    """Atomically write the updated state file to disk."""
    tempfile = STATE_FILE.with_suffix(".tmp")
    with lockState:
        tempfile.write_text(json.dumps(state, indent=2), encoding="utf-8")
        tempfile.replace(STATE_FILE)


def load_dir_ignore_spec(directory: Path) -> Optional[GitIgnoreSpec]:
    """
    Load .gitignore and .ignore from `directory` if present.
    .ignore is read after .gitignore so its rules can override/negate .gitignore
    """
    combined_lines: list[str] = []
    for fname in IGNORE_FILENAMES:
        ignore_path = directory / fname
        if ignore_path.is_file():
            try:
                lines = ignore_path.read_text(encoding="utf-8", errors="replace").splitlines()
                combined_lines.extend(lines)
            except OSError as exc:
                print(f"[WARN] Could not read {ignore_path}: {exc}")

    if not combined_lines:
        return None

    return GitIgnoreSpec.from_lines(combined_lines)


def is_ignored(target_path: Path, is_dir: bool, active_specs: List[Tuple[Path, GitIgnoreSpec]]) -> bool:
    """
    Evaluate `target_path` against all ancestor (base_dir, GitIgnoreSpec) rules
    from shallowest to deepest so deeper negation rules can override parent rules.
    """
    ignored = False
    for base_dir, spec in active_specs:
        try:
            relativePath = target_path.relative_to(base_dir).as_posix()
        except ValueError:
            continue

        check_path = f"{relativePath}/" if is_dir else relativePath

        # Check individual patterns
        for pattern in spec.patterns:
            if pattern.include is not None and pattern.match_file(check_path) is not None:
                ignored = pattern.include

    return ignored


def ensure_drive_folder(service, name: str, parent_id: str, state: Dict[str, dict], state_key: str) -> str:
    """Find or create a folder inside `parent_id` on Google Drive."""
    cachedID = state["folders"].get(state_key)
    if cachedID:
        return cachedID

    newname = name.replace("\\", "\\\\").replace("'", "\\'")
    query = (
        f"name = '{newname}' and " +
        f"'{parent_id}' in parents and " +
        f"mimeType = '{FOLDER_MIME}' and " +
        f"trashed = false"
    )
    res = (
        service.files()
        .list(q=query, spaces="drive", fields="files(id, name)", pageSize=1)
        .execute()
    )
    files = res.get("files", [])

    if files:
        folder_id = files[0]["id"]
    else:
        metadata = {
            "name": name,
            "mimeType": FOLDER_MIME,
            "parents": [parent_id],
        }
        folder = service.files().create(body=metadata, fields="id").execute()
        folder_id = folder["id"]
        print(f"[SYNC] Created folder: {state_key} -> ID: {folder_id}")

    state["folders"][state_key] = folder_id
    return folder_id


def upload_single_file(
    creds: Credentials,
    local_path: Path,
    rel_key: str,
    parent_drive_id: str,
    mtime: float,
    existing_file_id: Optional[str],
    state: dict[str, dict],
) -> Tuple[str, bool, str]:
    """Worker function to upload or update a single file in a thread."""
    service = get_thread_service(creds)
    mime_type, _ = mimetypes.guess_type(str(local_path))
    if not mime_type:
        mime_type = "application/octet-stream"

    file_size = local_path.stat().st_size
    is_resumable = file_size > 5 * 1024 * 1024
    media = MediaFileUpload(str(local_path), mimetype=mime_type, resumable=is_resumable)

    try:
        drive_file_id = None
        action = "Uploaded"

        if existing_file_id:
            try:
                updated = (
                    service.files()
                    .update(
                        fileId=existing_file_id,
                        media_body=media,
                        fields="id",
                    )
                    .execute()
                )
                drive_file_id = updated["id"]
                action = "Updated"
            except HttpError as err:
                if err.resp.status != 404:
                    raise

        if not drive_file_id:
            metadata = {
                "name": local_path.name,
                "parents": [parent_drive_id],
            }
            created = (
                service.files()
                .create(body=metadata, media_body=media, fields="id")
                .execute()
            )
            drive_file_id = created["id"]

        with lockState:
            state["files"][rel_key] = {
                "mtime": mtime,
                "file_id": drive_file_id,
            }

        return (rel_key, True, action)

    except Exception as exc:
        return (rel_key, False, str(exc))


def sync_folders_to_drive(
    folder_names: list[str],
    target_folder_id: str = "",
    max_workers: int = 6,
) -> None:
    """
    Main synchronization routine.
    :param folder_names: List of folder paths relative to
    :param target_folder_id: Destination Google Drive folder ID 
    :param max_workers: # of parallel upload threads
    """
    dest_root_id = target_folder_id.strip() if target_folder_id else "root"
    creds = get_credentials()
    main_service = get_thread_service(creds)
    state = load_state()

    upload_queue: list[Tuple[Path, str, str, float, Optional[str]]] = []
    skipped_unchanged = 0
    skipped_ignored = 0

    # Cache of compiled GitIgnoreSpecs keyed by directory Path
    spec_cache: Dict[Path, Optional[GitIgnoreSpec]] = {}

    def get_cached_spec(d: Path) -> Optional[GitIgnoreSpec]:
        if d not in spec_cache:
            spec_cache[d] = load_dir_ignore_spec(d)
        return spec_cache[d]

    print(f"[SYNC] Target Drive Folder ID: '{dest_root_id}'")

    # PHASE 1: Walk local directories, apply .gitignore/.ignore filters, and queue modified files
    for relativeFolderStr in folder_names:
        cleanRelativeRoot = Path(relativeFolderStr.strip("/"))
        localRoot = HOME_DIR / cleanRelativeRoot

        if not localRoot.exists() or not localRoot.is_dir():
            print(f"[WARN] Local folder does not exist: {localRoot}")
            continue

        for root, dirs, files in os.walk(localRoot):
            curDir = Path(root)
            relativeDirHome = curDir.relative_to(HOME_DIR)

            # Collect active ignore specs from HOME_DIR down to current local dir
            active_specs: List[Tuple[Path, GitIgnoreSpec]] = []
            check_dir = HOME_DIR
            home_spec = get_cached_spec(check_dir)
            if home_spec:
                active_specs.append((check_dir, home_spec))

            for part in relativeDirHome.parts:
                check_dir = check_dir / part
                dir_spec = get_cached_spec(check_dir)
                if dir_spec:
                    active_specs.append((check_dir, dir_spec))

            # Prune hidden dirs and .gitignore/.ignore matched directories in-place
            kept_dirs: List[str] = []
            for d in dirs:
                if d.startswith(".") and SKIP_HIDDEN:
                    continue
                subDirPath = curDir / d
                if is_ignored(subDirPath, is_dir=True, active_specs=active_specs):
                    skipped_ignored += 1
                    continue
                kept_dirs.append(d)
            dirs[:] = kept_dirs

            # Ensure the Drive folder chain exists for the current non-ignored directory
            parent_id = dest_root_id
            accumulated_parts: List[str] = []
            for part in relativeDirHome.parts:
                accumulated_parts.append(part)
                folder_state_key = f"{dest_root_id}:{'/'.join(accumulated_parts)}"
                parent_id = ensure_drive_folder(
                    main_service, part, parent_id, state, folder_state_key
                )

            # Filter and queue files in the current directory
            for filename in files:
                if filename.startswith("."):
                    continue

                filepath = curDir / filename
                if not filepath.is_file():
                    continue

                if is_ignored(filepath, is_dir=False, active_specs=active_specs):
                    skipped_ignored += 1
                    continue

                rel_file_path = filepath.relative_to(HOME_DIR).as_posix()
                file_state_key = f"{dest_root_id}:{rel_file_path}"
                current_mtime = filepath.stat().st_mtime

                recorded = state["files"].get(file_state_key)
                if recorded and current_mtime <= (recorded.get("mtime", 0) + 0.001):
                    skipped_unchanged += 1
                    continue

                existing_id = recorded.get("file_id") if recorded else None
                upload_queue.append(
                    (filepath, file_state_key, parent_id, current_mtime, existing_id)
                )

    save_state(state)

    if not upload_queue:
        print(
            f"[DONE] All files up to date " +
            f"({skipped_unchanged} unchanged, {skipped_ignored} ignored by .gitignore/.ignore)."
        )
        return

    print(
        f"[SYNC] Uploading {len(upload_queue)} modified/new file(s) " +
        f"({skipped_unchanged} unchanged, {skipped_ignored} ignored) " +
        f"using {max_workers} threads..."
    )

    # PHASE 2: Upload modified files in parallel
    success_count = 0
    fail_count = 0

    try:
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [
                executor.submit(
                    upload_single_file,
                    creds,
                    item[0],
                    item[1],
                    item[2],
                    item[3],
                    item[4],
                    state,
                )
                for item in upload_queue
            ]

            for idx, future in enumerate(as_completed(futures), 1):
                rel_key, ok, detail = future.result()
                display_path = rel_key.split(":", 1)[-1]
                if ok:
                    success_count += 1
                    print(f"  [{idx}/{len(upload_queue)}] {detail}: ~/{display_path}")
                else:
                    fail_count += 1
                    print(f"  [{idx}/{len(upload_queue)}] FAILED (~/{display_path}): {detail}")

                if idx % 20 == 0:
                    save_state(state)
    finally:
        save_state(state)

    print(f"[SUMMARY] Completed: {success_count} succeeded, {fail_count} failed.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Sync relative home folders to Google Drive respecting .gitignore and .ignore."
    )
    parser.add_argument(
        "-f",
        "--folders",
        nargs="+",
        default=DEFAULT_FOLDERS,
        help="List of folder names relative to ~ (default: Documents)",
    )
    parser.add_argument(
        "-d",
        "--folder-id",
        type=str,
        default=DEFAULT_FOLDER_ID,
        help="Destination Google Drive folder ID (leave empty for root)",
    )
    parser.add_argument(
        "-w",
        "--workers",
        type=int,
        default=12,
        help="Number of parallel upload threads (default: 6)",
    )

    args = parser.parse_args()
    sync_folders_to_drive(
        folder_names=args.folders,
        target_folder_id=args.folder_id,
        max_workers=args.workers,
    )
