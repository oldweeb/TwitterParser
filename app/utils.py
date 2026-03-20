from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


SECRET_PATTERN = re.compile(r"%\{secrets\.([A-Za-z0-9_]+)\}")


def ensure_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def atomic_write_json(path: Path, payload: Any) -> None:
    ensure_directory(path.parent)
    temp_path = path.with_suffix(f"{path.suffix}.tmp")
    with temp_path.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, ensure_ascii=True)
        handle.write("\n")
    os.replace(temp_path, path)


def normalize_username(value: str) -> str:
    normalized = value.strip().lstrip("@").lower()
    if not normalized:
        raise ValueError("Twitter username is required.")
    if not normalized.replace("_", "").isalnum():
        raise ValueError(
            "Twitter username may contain only letters, numbers, and underscores."
        )
    return normalized


def validate_chat_id(value: str) -> str:
    chat_id = value.strip()
    if not chat_id:
        raise ValueError("Telegram chat id is required.")
    if chat_id.startswith("@"):
        if not re.fullmatch(r"@[A-Za-z0-9_]{4,}", chat_id):
            raise ValueError("Telegram @channel usernames must contain letters, numbers, or underscores.")
        return chat_id
    if not re.fullmatch(r"-?\d+", chat_id):
        raise ValueError("Telegram chat id must be numeric or an @channel username.")
    return chat_id


def parse_keywords_input(raw_value: str) -> list[str]:
    text = raw_value.strip()
    if not text or text.casefold() in {"none", "null", "no", "clear", "-"}:
        return []

    keywords: list[str] = []
    seen: set[str] = set()
    for part in text.split(","):
        keyword = part.strip()
        if not keyword:
            continue
        lowered = keyword.casefold()
        if lowered in seen:
            continue
        seen.add(lowered)
        keywords.append(keyword)
    return keywords


def matches_keywords(text: str, keywords: Iterable[str]) -> bool:
    keyword_list = list(keywords)
    if not keyword_list:
        return True

    haystack = text.casefold()
    return any(keyword.casefold() in haystack for keyword in keyword_list)


def format_keywords(keywords: Iterable[str]) -> str:
    keyword_list = list(keywords)
    if not keyword_list:
        return "all posts"
    return ", ".join(keyword_list)


def truncate_text(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    return f"{value[: limit - 3].rstrip()}..."


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def utcnow_iso() -> str:
    return utcnow().isoformat().replace("+00:00", "Z")


def format_datetime(value: datetime | None) -> str:
    if value is None:
        return "n/a"
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def install_signal_handlers(stop_event: asyncio.Event, logger: logging.Logger) -> None:
    def handle_signal(received_signal: signal.Signals) -> None:
        logger.info("Shutdown signal received signal=%s", received_signal.name)
        stop_event.set()

    loop = asyncio.get_running_loop()
    for current_signal in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(
                current_signal,
                lambda current_signal=current_signal: handle_signal(current_signal),
            )
        except NotImplementedError:
            signal.signal(
                current_signal,
                lambda signum, _frame, current_signal=current_signal: handle_signal(
                    signal.Signals(signum)
                ),
            )


async def wait_for_stop(stop_event: asyncio.Event, timeout_seconds: int) -> None:
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=timeout_seconds)
    except TimeoutError:
        return

