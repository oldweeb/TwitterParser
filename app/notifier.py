from __future__ import annotations

import asyncio
import html
import logging

from telegram import Bot
from telegram.constants import ParseMode
from telegram.error import NetworkError, RetryAfter, TelegramError, TimedOut

from app.models import MonitoredAccount, TweetPost
from app.utils import format_datetime, truncate_text


class TelegramNotifier:
    def __init__(
        self,
        bot_token: str,
        admin_channel_id: str,
        logger: logging.Logger | None = None,
    ):
        self._admin_channel_id = admin_channel_id
        self._bot = Bot(token=bot_token)
        self.logger = logger or logging.getLogger(__name__)
        self._initialized = False

    async def start(self) -> None:
        if self._initialized:
            return
        await self._bot.initialize()
        self._initialized = True
        self.logger.info("Initialized Telegram notifier")

    async def close(self) -> None:
        if not self._initialized:
            return
        await self._bot.shutdown()
        self._initialized = False
        self.logger.info("Closed Telegram notifier")

    def update_admin_channel(self, admin_channel_id: str) -> None:
        self._admin_channel_id = admin_channel_id
        self.logger.info("Updated Telegram admin channel id=%s", admin_channel_id)

    async def send_post(self, account: MonitoredAccount, post: TweetPost) -> None:
        message = self._build_post_message(post)
        await self.send_message(account.target_chat_id, message, disable_preview=False)

    async def send_filtered_post_notice(
        self,
        account: MonitoredAccount,
        post: TweetPost,
    ) -> None:
        message = self._build_filtered_post_notice(account, post)
        await self.send_message(self._admin_channel_id, message, disable_preview=False)

    async def send_admin_alert(self, message: str) -> None:
        text = f"<b>Critical application alert</b>\n\n{html.escape(truncate_text(message, 3500))}"
        await self.send_message(self._admin_channel_id, text, disable_preview=True)

    async def send_message(
        self,
        chat_id: str,
        text: str,
        disable_preview: bool = True,
    ) -> None:
        if not self._initialized:
            raise RuntimeError("Telegram notifier has not been started.")

        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            try:
                await self._bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=disable_preview,
                )
                return
            except RetryAfter as exc:
                delay_seconds = int(exc.retry_after) + 1
            except (TimedOut, NetworkError) as exc:
                delay_seconds = min(2**attempt, 10)
                self.logger.warning(
                    "Transient Telegram send failure attempt=%s delay=%ss error=%s",
                    attempt,
                    delay_seconds,
                    exc,
                )
            except TelegramError as exc:
                raise RuntimeError(f"Telegram API error: {exc}") from exc
            if attempt == max_attempts:
                raise RuntimeError("Telegram message could not be delivered after retries.")
            await asyncio.sleep(delay_seconds)

    def _build_post_message(self, post: TweetPost) -> str:
        escaped_account = html.escape(f"@{post.username}")
        escaped_name = html.escape(post.display_name)
        escaped_timestamp = html.escape(format_datetime(post.created_at))
        escaped_text = html.escape(truncate_text(post.text, 3200))
        escaped_url = html.escape(post.url, quote=True)
        return (
            f"<b>X Account:</b> {escaped_account}\n"
            f"<b>Name:</b> {escaped_name}\n"
            f"<b>Posted:</b> {escaped_timestamp}\n\n"
            f"{escaped_text}\n\n"
            f"<a href=\"{escaped_url}\">Open post on X</a>"
        )

    def _build_filtered_post_notice(
        self,
        account: MonitoredAccount,
        post: TweetPost,
    ) -> str:
        escaped_account = html.escape(f"@{post.username}")
        escaped_name = html.escape(post.display_name)
        escaped_timestamp = html.escape(format_datetime(post.created_at))
        escaped_keywords = html.escape(", ".join(account.keywords))
        escaped_target_chat = html.escape(account.target_chat_id)
        escaped_text = html.escape(truncate_text(post.text, 3000))
        escaped_url = html.escape(post.url, quote=True)
        return (
            "<b>Filtered X post</b>\n\n"
            f"<b>X Account:</b> {escaped_account}\n"
            f"<b>Name:</b> {escaped_name}\n"
            f"<b>Posted:</b> {escaped_timestamp}\n"
            f"<b>Target chat:</b> {escaped_target_chat}\n"
            f"<b>Keywords:</b> {escaped_keywords}\n\n"
            f"{escaped_text}\n\n"
            f"<a href=\"{escaped_url}\">Open post on X</a>"
        )
