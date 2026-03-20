from __future__ import annotations

import os
from pathlib import Path
from threading import RLock
from typing import Any

import yaml
from dotenv import dotenv_values

from app.models import AppConfig
from app.utils import SECRET_PATTERN


class ConfigurationError(RuntimeError):
    """Raised when YAML or secret resolution fails."""


class ConfigLoader:
    def __init__(self, config_path: Path, env_path: Path):
        self.config_path = config_path
        self.env_path = env_path

    def load(self) -> AppConfig:
        if not self.config_path.exists():
            raise ConfigurationError(f"Config file does not exist: {self.config_path}")

        secrets = self._load_secrets()
        try:
            with self.config_path.open("r", encoding="utf-8") as handle:
                raw_config = yaml.safe_load(handle) or {}
        except yaml.YAMLError as exc:
            raise ConfigurationError(f"Failed to parse YAML config: {exc}") from exc

        if not isinstance(raw_config, dict):
            raise ConfigurationError("Top-level YAML config must be a mapping.")

        resolved_config = self._resolve_secrets(raw_config, secrets)
        try:
            return AppConfig.model_validate(resolved_config)
        except Exception as exc:
            raise ConfigurationError(f"Config validation failed: {exc}") from exc

    def _load_secrets(self) -> dict[str, str]:
        secrets: dict[str, str] = {}
        if self.env_path.exists():
            file_values = dotenv_values(self.env_path)
            secrets.update(
                {key: value for key, value in file_values.items() if value is not None}
            )
        secrets.update({key: value for key, value in os.environ.items() if value})
        return secrets

    def _resolve_secrets(self, value: Any, secrets: dict[str, str]) -> Any:
        if isinstance(value, dict):
            return {key: self._resolve_secrets(item, secrets) for key, item in value.items()}
        if isinstance(value, list):
            return [self._resolve_secrets(item, secrets) for item in value]
        if isinstance(value, str):
            return SECRET_PATTERN.sub(
                lambda match: self._lookup_secret(match.group(1), secrets),
                value,
            )
        return value

    @staticmethod
    def _lookup_secret(key: str, secrets: dict[str, str]) -> str:
        secret_value = secrets.get(key)
        if not secret_value:
            raise ConfigurationError(f"Missing secret value for '{key}'.")
        return secret_value


class ConfigManager:
    def __init__(self, loader: ConfigLoader):
        self._loader = loader
        self._config: AppConfig | None = None
        self._lock = RLock()

    def load(self) -> AppConfig:
        config = self._loader.load()
        with self._lock:
            self._config = config
        return config

    def reload(self) -> AppConfig:
        return self.load()

    def get(self) -> AppConfig:
        with self._lock:
            if self._config is None:
                raise ConfigurationError("Configuration has not been loaded yet.")
            return self._config

