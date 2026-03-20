from __future__ import annotations

import json
import logging
from collections import deque
from pathlib import Path
from threading import RLock

from app.utils import atomic_write_json, ensure_directory, normalize_username, utcnow_iso


class StateStoreError(RuntimeError):
    """Raised when application state persistence fails."""


class StateStore:
    MAX_PROCESSED_IDS = 10000

    def __init__(self, path: Path, logger: logging.Logger | None = None):
        self.path = path
        self.logger = logger or logging.getLogger(__name__)
        self._lock = RLock()
        self._initialized_accounts: set[str] = set()
        self._last_seen_post_ids: dict[str, str] = {}
        self._processed_post_ids = deque[str]()
        self._processed_post_lookup: set[str] = set()
        self.reload()

    def reload(self) -> None:
        with self._lock:
            ensure_directory(self.path.parent)
            if not self.path.exists():
                self._initialized_accounts = set()
                self._last_seen_post_ids = {}
                self._processed_post_ids = deque()
                self._processed_post_lookup = set()
                self._persist_unlocked()
                self.logger.info("Created default state store path=%s", self.path)
                return

            try:
                with self.path.open("r", encoding="utf-8") as handle:
                    raw_payload = json.load(handle)
            except json.JSONDecodeError as exc:
                raise StateStoreError(f"State store JSON is corrupted: {self.path}") from exc

            if not isinstance(raw_payload, dict):
                raise StateStoreError(f"State store must be a JSON object: {self.path}")

            initialized_accounts = {
                normalize_username(item)
                for item in raw_payload.get("initialized_accounts", [])
            }

            last_seen_raw = raw_payload.get("last_seen_post_ids", {})
            if not isinstance(last_seen_raw, dict):
                raise StateStoreError("last_seen_post_ids must be a JSON object.")
            last_seen = {
                normalize_username(key): str(value)
                for key, value in last_seen_raw.items()
                if value is not None
            }

            processed_raw = raw_payload.get("processed_post_ids", [])
            if not isinstance(processed_raw, list):
                raise StateStoreError("processed_post_ids must be a JSON array.")

            processed_queue = deque[str]()
            processed_lookup: set[str] = set()
            for item in processed_raw:
                post_id = str(item).strip()
                if not post_id or post_id in processed_lookup:
                    continue
                processed_lookup.add(post_id)
                processed_queue.append(post_id)

            while len(processed_queue) > self.MAX_PROCESSED_IDS:
                removed_post_id = processed_queue.popleft()
                processed_lookup.discard(removed_post_id)

            self._initialized_accounts = initialized_accounts
            self._last_seen_post_ids = last_seen
            self._processed_post_ids = processed_queue
            self._processed_post_lookup = processed_lookup
            self.logger.info("Loaded state store path=%s", self.path)

    def is_initialized(self, username: str) -> bool:
        normalized = normalize_username(username)
        with self._lock:
            return normalized in self._initialized_accounts

    def initialize_account(self, username: str, last_seen_post_id: str | None = None) -> None:
        normalized = normalize_username(username)
        with self._lock:
            self._initialized_accounts.add(normalized)
            if last_seen_post_id is None:
                self._last_seen_post_ids.pop(normalized, None)
            else:
                self._last_seen_post_ids[normalized] = str(last_seen_post_id)
            self._persist_unlocked()

    def reset_account(self, username: str) -> None:
        normalized = normalize_username(username)
        with self._lock:
            self._initialized_accounts.discard(normalized)
            self._last_seen_post_ids.pop(normalized, None)
            self._persist_unlocked()

    def get_last_seen_post_id(self, username: str) -> str | None:
        normalized = normalize_username(username)
        with self._lock:
            return self._last_seen_post_ids.get(normalized)

    def set_last_seen_post_id(self, username: str, post_id: str) -> None:
        normalized = normalize_username(username)
        with self._lock:
            self._initialized_accounts.add(normalized)
            self._last_seen_post_ids[normalized] = str(post_id)
            self._persist_unlocked()

    def is_processed(self, post_id: str) -> bool:
        with self._lock:
            return str(post_id) in self._processed_post_lookup

    def mark_post_handled(self, username: str, post_id: str) -> None:
        normalized_post_id = str(post_id)
        normalized_username = normalize_username(username)
        with self._lock:
            self._initialized_accounts.add(normalized_username)
            self._last_seen_post_ids[normalized_username] = normalized_post_id
            if normalized_post_id not in self._processed_post_lookup:
                self._processed_post_ids.append(normalized_post_id)
                self._processed_post_lookup.add(normalized_post_id)
                while len(self._processed_post_ids) > self.MAX_PROCESSED_IDS:
                    removed_post_id = self._processed_post_ids.popleft()
                    self._processed_post_lookup.discard(removed_post_id)
            self._persist_unlocked()

    def _persist_unlocked(self) -> None:
        payload = {
            "initialized_accounts": sorted(self._initialized_accounts),
            "last_seen_post_ids": self._last_seen_post_ids,
            "processed_post_ids": list(self._processed_post_ids),
            "updated_at": utcnow_iso(),
        }
        atomic_write_json(self.path, payload)
