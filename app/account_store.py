from __future__ import annotations

import json
import logging
from pathlib import Path
from threading import RLock

from app.models import MonitoredAccount
from app.utils import atomic_write_json, ensure_directory, normalize_username, utcnow_iso


class AccountStoreError(RuntimeError):
    """Raised when monitored account persistence fails."""


class AccountStore:
    def __init__(self, path: Path, logger: logging.Logger | None = None):
        self.path = path
        self.logger = logger or logging.getLogger(__name__)
        self._lock = RLock()
        self._accounts: dict[str, MonitoredAccount] = {}
        self.reload()

    def reload(self) -> None:
        with self._lock:
            ensure_directory(self.path.parent)
            if not self.path.exists():
                self._accounts = {}
                self._persist_unlocked()
                self.logger.info("Created default account store path=%s", self.path)
                return

            try:
                with self.path.open("r", encoding="utf-8") as handle:
                    raw_payload = json.load(handle)
            except json.JSONDecodeError as exc:
                raise AccountStoreError(
                    f"Account store JSON is corrupted: {self.path}"
                ) from exc

            if isinstance(raw_payload, list):
                raw_accounts = raw_payload
            elif isinstance(raw_payload, dict):
                raw_accounts = raw_payload.get("accounts", [])
            else:
                raise AccountStoreError(
                    f"Account store must be a JSON object or list: {self.path}"
                )

            accounts: dict[str, MonitoredAccount] = {}
            try:
                for item in raw_accounts:
                    account = MonitoredAccount.model_validate(item)
                    accounts[account.username] = account
            except Exception as exc:
                raise AccountStoreError(f"Invalid account entry in {self.path}: {exc}") from exc

            self._accounts = accounts
            self.logger.info(
                "Loaded account store path=%s count=%s",
                self.path,
                len(self._accounts),
            )

    def list_accounts(self) -> list[MonitoredAccount]:
        with self._lock:
            return [
                account.model_copy(deep=True)
                for account in sorted(self._accounts.values(), key=lambda item: item.username)
            ]

    def get_account(self, username: str) -> MonitoredAccount | None:
        normalized = normalize_username(username)
        with self._lock:
            account = self._accounts.get(normalized)
            return account.model_copy(deep=True) if account else None

    def add_account(self, account: MonitoredAccount) -> MonitoredAccount:
        with self._lock:
            if account.username in self._accounts:
                raise AccountStoreError(f"Account @{account.username} already exists.")
            self._accounts[account.username] = account.model_copy(deep=True)
            self._persist_unlocked()
            return account.model_copy(deep=True)

    def remove_account(self, username: str) -> bool:
        normalized = normalize_username(username)
        with self._lock:
            removed = self._accounts.pop(normalized, None)
            if removed is None:
                return False
            self._persist_unlocked()
            return True

    def set_enabled(self, username: str, enabled: bool) -> MonitoredAccount:
        normalized = normalize_username(username)
        with self._lock:
            account = self._accounts.get(normalized)
            if account is None:
                raise AccountStoreError(f"Account @{normalized} is not configured.")
            updated = account.model_copy(update={"enabled": enabled})
            self._accounts[normalized] = updated
            self._persist_unlocked()
            return updated.model_copy(deep=True)

    def set_channel(self, username: str, target_chat_id: str) -> MonitoredAccount:
        normalized = normalize_username(username)
        with self._lock:
            account = self._accounts.get(normalized)
            if account is None:
                raise AccountStoreError(f"Account @{normalized} is not configured.")
            updated = account.model_copy(update={"target_chat_id": target_chat_id})
            self._accounts[normalized] = updated
            self._persist_unlocked()
            return updated.model_copy(deep=True)

    def set_keywords(self, username: str, keywords: list[str]) -> MonitoredAccount:
        normalized = normalize_username(username)
        with self._lock:
            account = self._accounts.get(normalized)
            if account is None:
                raise AccountStoreError(f"Account @{normalized} is not configured.")
            updated = account.model_copy(update={"keywords": keywords})
            self._accounts[normalized] = updated
            self._persist_unlocked()
            return updated.model_copy(deep=True)

    def _persist_unlocked(self) -> None:
        payload = {
            "accounts": [account.model_dump(mode="json") for account in self._accounts.values()],
            "updated_at": utcnow_iso(),
        }
        atomic_write_json(self.path, payload)

