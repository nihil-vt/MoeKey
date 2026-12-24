import requests

from .config import DEFAULT_DRIVE_ROOT_FOLDER, VALID_RATINGS, log
from .posting import MisskeyAPIError, _misskey_response_json, _retry_request


class DriveOrganizer:
    """Best-effort organizer for files uploaded by this bot."""

    def __init__(
        self,
        cfg,
        file_ratings=None,
        organized_files=None,
        drive_folders=None,
        force=False,
    ):
        drive_cfg = cfg.get("drive", {})
        self.enabled = bool(force or drive_cfg.get("organize", False))
        self.instance_url = cfg["misskey"]["instance_url"].rstrip("/")
        self.token = cfg["misskey"]["token"]
        self.root_folder = drive_cfg.get("root_folder", DEFAULT_DRIVE_ROOT_FOLDER)
        self.file_ratings = file_ratings if file_ratings is not None else {}
        self.organized_files = organized_files if organized_files is not None else set()
        self.drive_folders = drive_folders if drive_folders is not None else {}
        self._folders_loaded = False
        self._folders_ok = False
        self._folders = []

    def _api(self, endpoint, payload, action):
        url = f"{self.instance_url}/api/{endpoint}"
        body = {"i": self.token, **payload}
        resp = _retry_request(action, lambda: requests.post(url, json=body, timeout=30))
        if resp.status_code >= 400:
            _misskey_response_json(resp, action)
        try:
            data = resp.json()
        except ValueError:
            data = None
        if isinstance(data, dict) and data.get("error"):
            _misskey_response_json(resp, action)
        return data

    def _load_folders(self):
        if self._folders_loaded:
            return
        self._folders_loaded = True
        folders = []
        params = {"limit": 100}
        seen = set()
        try:
            while True:
                data = self._api("drive/folders", dict(params), "list drive folders")
                if isinstance(data, dict):
                    items = data.get("folders") or data.get("items") or []
                elif isinstance(data, list):
                    items = data
                else:
                    items = []
                if not isinstance(items, list) or not items:
                    break
                folders.extend(item for item in items if isinstance(item, dict))
                if len(items) < 100:
                    break
                last_id = str(items[-1].get("id") or "")
                if not last_id or last_id in seen:
                    break
                seen.add(last_id)
                params["untilId"] = last_id
        except Exception as e:
            log.warning("Could not list Misskey drive folders: %s", e)
            self._folders_ok = False
            return
        self._folders = folders
        self._folders_ok = True

    def _find_folder(self, name, parent_id):
        for folder in self._folders:
            if folder.get("name") != name:
                continue
            folder_parent = folder.get("parentId")
            if folder_parent in (None, "") and parent_id in (None, ""):
                return folder
            if str(folder_parent) == str(parent_id):
                return folder
        return None

    def _create_folder(self, name, parent_id):
        payload = {"name": name}
        if parent_id:
            payload["parentId"] = parent_id
        data = self._api("drive/folders/create", payload, f"create drive folder {name}")
        if not isinstance(data, dict) or not data.get("id"):
            raise MisskeyAPIError(
                f"Misskey drive folder creation returned no id for {name!r}"
            )
        folder = {
            "id": str(data["id"]),
            "name": name,
            "parentId": parent_id,
        }
        self._folders.append(folder)
        return folder["id"]

    def _invalidate_folder_path(self, path):
        for key in list(self.drive_folders):
            if key == path or key.startswith(path + "/"):
                folder_id = self.drive_folders.pop(key)
                self._folders = [
                    folder
                    for folder in self._folders
                    if str(folder.get("id")) != str(folder_id)
                ]

    def _is_folder_error(self, error):
        if not isinstance(error, MisskeyAPIError):
            return False
        if error.status_code == 404:
            return True
        code = str(error.code or "").upper()
        if "FOLDER" in code:
            return True
        return "folder" in str(error).lower()

    def ensure_folder(self, rating, media_type):
        self._load_folders()
        parent_id = None
        parts = [self.root_folder, rating, media_type]
        for index in range(1, len(parts) + 1):
            path = "/".join(parts[:index])
            name = parts[index - 1]
            cached = self.drive_folders.get(path)
            if cached:
                parent_id = cached
                continue
            existing = self._find_folder(name, parent_id) if self._folders_ok else None
            if existing:
                folder_id = str(existing["id"])
            else:
                folder_id = self._create_folder(name, parent_id)
            self.drive_folders[path] = folder_id
            parent_id = folder_id
        return parent_id

    def _move_file(self, file_id, folder_id):
        self._api(
            "drive/files/update",
            {"fileId": file_id, "folderId": folder_id},
            "move drive file",
        )

    def organize_file(
        self,
        file_id,
        rating,
        media_type,
        current_folder_id=None,
    ):
        if not self.enabled:
            return False
        file_id = str(file_id)
        if rating not in VALID_RATINGS:
            rating = "general"
        if media_type not in ("photos", "videos"):
            media_type = "photos"
        path = f"{self.root_folder}/{rating}/{media_type}"
        action = ""
        for attempt in range(2):
            try:
                folder_id = self.ensure_folder(rating, media_type)
                if current_folder_id and str(current_folder_id) == folder_id:
                    action = "already in"
                else:
                    self._move_file(file_id, folder_id)
                    action = "moved to"
                break
            except Exception as e:
                if attempt == 0 and self._is_folder_error(e):
                    log.warning(
                        "Cached drive folder for %s appears stale (%s); recreating",
                        path,
                        e,
                    )
                    self._invalidate_folder_path(path)
                    continue
                log.warning("Could not organize drive file %s: %s", file_id, e)
                return False
        self.file_ratings[file_id] = rating
        self.organized_files.add(file_id)
        log.info(
            "Drive file %s %s %s",
            file_id,
            action,
            path,
        )
        return True

    def _list_drive_files(self):
        files = {}
        params = {"limit": 100}
        seen = set()
        while True:
            data = self._api("drive/files", dict(params), "list drive files")
            if isinstance(data, dict):
                items = data.get("files") or data.get("items")
                if not isinstance(items, list):
                    raise MisskeyAPIError(
                        "Misskey drive file listing returned unexpected data"
                    )
            elif isinstance(data, list):
                items = data
            else:
                raise MisskeyAPIError(
                    "Misskey drive file listing returned unexpected data"
                )
            if not items:
                break
            for item in items:
                if isinstance(item, dict) and item.get("id"):
                    files[str(item["id"])] = item
            if len(items) < 100:
                break
            last_id = str(items[-1].get("id") or "")
            if not last_id or last_id in seen:
                break
            seen.add(last_id)
            params["untilId"] = last_id
        return files

    def _show_file(self, file_id):
        try:
            data = self._api(
                "drive/files/show",
                {"fileId": file_id},
                "get drive file",
            )
        except MisskeyAPIError as e:
            if e.status_code == 404 or e.code in (
                "NO_SUCH_FILE",
                "NO_SUCH_DRIVE_FILE",
            ):
                return None
            raise
        return data if isinstance(data, dict) else None

    def backfill(self, file_ids_by_post, save_callback=None, progress_callback=None):
        stats = {"organized": 0, "missing": 0, "failed": 0}
        if not self.enabled:
            return stats
        tracked = {str(value) for value in (file_ids_by_post or {}).values() if value}
        pending = sorted(
            file_id for file_id in tracked if file_id not in self.organized_files
        )
        if not pending:
            log.info("Drive organization: all tracked files are already organized")
            return stats

        log.info(
            "Drive organization: checking %d tracked file(s) not yet organized",
            len(pending),
        )
        listed = None
        try:
            listed = self._list_drive_files()
        except Exception as e:
            log.warning(
                "Could not list drive files (%s); falling back to per-file lookups",
                e,
            )

        for index, file_id in enumerate(pending, 1):
            try:
                metadata = listed.get(file_id) if listed is not None else None
                if metadata is None:
                    metadata = self._show_file(file_id)
                if metadata is None:
                    self.organized_files.add(file_id)
                    stats["missing"] += 1
                else:
                    rating = self.file_ratings.get(file_id)
                    if rating not in VALID_RATINGS:
                        rating = (
                            "sensitive" if metadata.get("isSensitive") else "general"
                        )
                    file_type = str(metadata.get("type") or "")
                    media_type = (
                        "videos" if file_type.startswith("video/") else "photos"
                    )
                    if self.organize_file(
                        file_id,
                        rating,
                        media_type,
                        current_folder_id=metadata.get("folderId"),
                    ):
                        stats["organized"] += 1
                    else:
                        stats["failed"] += 1
            except Exception as e:
                stats["failed"] += 1
                log.warning("Drive backfill failed for %s: %s", file_id, e)

            if progress_callback:
                progress_callback(index, len(pending))
            if save_callback and index % 25 == 0:
                save_callback()

        if save_callback:
            save_callback()
        log.info(
            "Drive organization finished: %d organized, %d missing, %d failed",
            stats["organized"],
            stats["missing"],
            stats["failed"],
        )
        return stats
