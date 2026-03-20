from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Awaitable, Callable

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from app.account_store import AccountStore, AccountStoreError
from app.config import ConfigManager
from app.models import MonitoredAccount
from app.state_store import StateStore
from app.twitter_client import TwitterClient, TwitterClientError, TwitterUserNotFoundError
from app.utils import format_keywords, normalize_username, parse_keywords_input, validate_chat_id


ADD_USERNAME, ADD_CHANNEL, ADD_KEYWORDS = range(3)


@dataclass
class AddAccountDraft:
    username: str | None = None
    target_chat_id: str | None = None


class TelegramBotService:
    def __init__(
        self,
        config_manager: ConfigManager,
        account_store: AccountStore,
        state_store: StateStore,
        twitter_client: TwitterClient,
        reload_callback: Callable[[], Awaitable[str]],
        status_provider: Callable[[], str],
        notifier_send_message: Callable[[str, str, bool], Awaitable[None]],
        logger: logging.Logger | None = None,
    ):
        self.config_manager = config_manager
        self.account_store = account_store
        self.state_store = state_store
        self.twitter_client = twitter_client
        self.reload_callback = reload_callback
        self.status_provider = status_provider
        self.notifier_send_message = notifier_send_message
        self.logger = logger or logging.getLogger(__name__)
        self.application = (
            Application.builder().token(self.config_manager.get().telegram.bot_token).build()
        )
        self._register_handlers()

    async def start(self) -> None:
        await self.application.initialize()
        await self.application.start()
        if self.application.updater is None:
            raise RuntimeError("Telegram updater is not available.")
        await self.application.updater.start_polling(drop_pending_updates=False)
        self.logger.info("Telegram admin bot started")

    async def stop(self) -> None:
        if self.application.updater is not None:
            await self.application.updater.stop()
        await self.application.stop()
        await self.application.shutdown()
        self.logger.info("Telegram admin bot stopped")

    def _register_handlers(self) -> None:
        self.application.add_handler(CommandHandler("start", self.start_command))
        self.application.add_handler(CommandHandler("help", self.help_command))
        self.application.add_handler(CommandHandler("list_accounts", self.list_accounts_command))
        self.application.add_handler(CommandHandler("remove_account", self.remove_account_command))
        self.application.add_handler(CommandHandler("enable_account", self.enable_account_command))
        self.application.add_handler(CommandHandler("disable_account", self.disable_account_command))
        self.application.add_handler(CommandHandler("set_channel", self.set_channel_command))
        self.application.add_handler(CommandHandler("set_keywords", self.set_keywords_command))
        self.application.add_handler(CommandHandler("clear_keywords", self.clear_keywords_command))
        self.application.add_handler(CommandHandler("show_account", self.show_account_command))
        self.application.add_handler(CommandHandler("reload_config", self.reload_config_command))
        self.application.add_handler(CommandHandler("status", self.status_command))
        self.application.add_handler(CommandHandler("test_admin_channel", self.test_admin_channel_command))

        add_account_handler = ConversationHandler(
            entry_points=[CommandHandler("add_account", self.add_account_entry)],
            states={
                ADD_USERNAME: [
                    MessageHandler(filters.TEXT & ~filters.COMMAND, self.add_account_username)
                ],
                ADD_CHANNEL: [
                    MessageHandler(filters.TEXT & ~filters.COMMAND, self.add_account_channel)
                ],
                ADD_KEYWORDS: [
                    MessageHandler(filters.TEXT & ~filters.COMMAND, self.add_account_keywords)
                ],
            },
            fallbacks=[CommandHandler("cancel", self.cancel_command)],
            name="add-account",
            persistent=False,
        )
        self.application.add_handler(add_account_handler)

    async def start_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not await self._ensure_admin(update, "/start"):
            return
        await self._reply(update, "Admin bot ready.\n\n" + self._build_help_text())

    async def help_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not await self._ensure_admin(update, "/help"):
            return
        await self._reply(update, self._build_help_text())

    async def list_accounts_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not await self._ensure_admin(update, "/list_accounts"):
            return

        accounts = self.account_store.list_accounts()
        if not accounts:
            await self._reply(update, "No X accounts are configured.")
            return

        lines = []
        for account in accounts:
            status = "enabled" if account.enabled else "disabled"
            lines.append(
                f"@{account.username} | {status} | channel={account.target_chat_id} | "
                f"keywords={format_keywords(account.keywords)}"
            )
        await self._reply(update, "\n".join(lines))

    async def add_account_entry(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> int:
        if not await self._ensure_admin(update, "/add_account"):
            return ConversationHandler.END

        if context.args and len(context.args) >= 2:
            username = context.args[0]
            target_chat_id = context.args[1]
            keywords = parse_keywords_input(" ".join(context.args[2:])) if len(context.args) > 2 else []
            try:
                account = await self._create_account(username, target_chat_id, keywords)
            except Exception as exc:
                await self._reply(update, str(exc))
                return ConversationHandler.END
            await self._reply(
                update,
                self._format_account_summary(account, "Account added successfully."),
            )
            return ConversationHandler.END

        context.user_data["add_account_draft"] = AddAccountDraft()
        await self._reply(update, "Send the X username to monitor. Example: OpenAI")
        return ADD_USERNAME

    async def add_account_username(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> int:
        if not await self._ensure_admin(update, "add_account:username"):
            return ConversationHandler.END
        try:
            username = normalize_username(update.effective_message.text)
        except ValueError as exc:
            await self._reply(update, str(exc))
            return ADD_USERNAME

        context.user_data["add_account_draft"] = AddAccountDraft(username=username)
        await self._reply(
            update,
            "Send the target Telegram chat id or @channelusername. "
            "Example: -1001234567890",
        )
        return ADD_CHANNEL

    async def add_account_channel(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> int:
        if not await self._ensure_admin(update, "add_account:channel"):
            return ConversationHandler.END

        draft = self._get_add_account_draft(context)
        if draft.username is None:
            await self._reply(update, "Add account session expired. Start again with /add_account.")
            return ConversationHandler.END

        try:
            target_chat_id = validate_chat_id(update.effective_message.text)
            await self._validate_target_chat(target_chat_id)
        except ValueError as exc:
            await self._reply(update, str(exc))
            return ADD_CHANNEL
        except RuntimeError as exc:
            await self._reply(update, str(exc))
            return ADD_CHANNEL

        draft.target_chat_id = target_chat_id
        context.user_data["add_account_draft"] = draft
        await self._reply(
            update,
            "Send keywords separated by commas, or send 'none' to forward every new post.",
        )
        return ADD_KEYWORDS

    async def add_account_keywords(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> int:
        if not await self._ensure_admin(update, "add_account:keywords"):
            return ConversationHandler.END

        draft = self._get_add_account_draft(context)
        if draft.username is None or draft.target_chat_id is None:
            await self._reply(update, "Add account session expired. Start again with /add_account.")
            return ConversationHandler.END

        keywords = parse_keywords_input(update.effective_message.text)
        try:
            account = await self._create_account(draft.username, draft.target_chat_id, keywords)
        except Exception as exc:
            await self._reply(update, str(exc))
            return ConversationHandler.END

        context.user_data.pop("add_account_draft", None)
        await self._reply(
            update,
            self._format_account_summary(account, "Account added successfully."),
        )
        return ConversationHandler.END

    async def remove_account_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not await self._ensure_admin(update, "/remove_account"):
            return
        if len(context.args) != 1:
            await self._reply(update, "Usage: /remove_account <x_username>")
            return

        username = context.args[0]
        removed = self.account_store.remove_account(username)
        normalized_username = normalize_username(username)
        if not removed:
            await self._reply(update, f"Account @{normalized_username} is not configured.")
            return
        self.state_store.reset_account(username)
        self.logger.info("Removed monitored account username=%s", normalized_username)
        await self._reply(update, f"Removed @{normalized_username}.")

    async def enable_account_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        await self._toggle_account(update, context, enabled=True)

    async def disable_account_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        await self._toggle_account(update, context, enabled=False)

    async def set_channel_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not await self._ensure_admin(update, "/set_channel"):
            return
        if len(context.args) != 2:
            await self._reply(update, "Usage: /set_channel <x_username> <chat_id|@channel>")
            return

        username = context.args[0]
        try:
            target_chat_id = validate_chat_id(context.args[1])
            await self._validate_target_chat(target_chat_id)
            account = self.account_store.set_channel(username, target_chat_id)
        except (ValueError, RuntimeError, AccountStoreError) as exc:
            await self._reply(update, str(exc))
            return

        self.logger.info(
            "Updated target channel username=%s target_chat_id=%s",
            account.username,
            account.target_chat_id,
        )
        await self._reply(update, self._format_account_summary(account, "Target channel updated."))

    async def set_keywords_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not await self._ensure_admin(update, "/set_keywords"):
            return
        if len(context.args) < 2:
            await self._reply(
                update,
                "Usage: /set_keywords <x_username> <keyword1,keyword2,...>",
            )
            return

        username = context.args[0]
        keywords = parse_keywords_input(" ".join(context.args[1:]))
        if not keywords:
            await self._reply(update, "Provide at least one keyword or use /clear_keywords.")
            return

        try:
            account = self.account_store.set_keywords(username, keywords)
        except AccountStoreError as exc:
            await self._reply(update, str(exc))
            return

        self.logger.info("Updated keywords username=%s keywords=%s", account.username, account.keywords)
        await self._reply(update, self._format_account_summary(account, "Keywords updated."))

    async def clear_keywords_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not await self._ensure_admin(update, "/clear_keywords"):
            return
        if len(context.args) != 1:
            await self._reply(update, "Usage: /clear_keywords <x_username>")
            return

        try:
            account = self.account_store.set_keywords(context.args[0], [])
        except AccountStoreError as exc:
            await self._reply(update, str(exc))
            return

        self.logger.info("Cleared keywords username=%s", account.username)
        await self._reply(update, self._format_account_summary(account, "Keywords cleared."))

    async def show_account_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not await self._ensure_admin(update, "/show_account"):
            return
        if len(context.args) != 1:
            await self._reply(update, "Usage: /show_account <x_username>")
            return

        normalized_username = normalize_username(context.args[0])
        account = self.account_store.get_account(normalized_username)
        if account is None:
            await self._reply(update, f"Account @{normalized_username} is not configured.")
            return

        await self._reply(update, self._format_account_summary(account, "Account details:"))

    async def reload_config_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not await self._ensure_admin(update, "/reload_config"):
            return
        try:
            result = await self.reload_callback()
        except Exception as exc:
            await self._reply(update, f"Config reload failed: {exc}")
            return
        await self._reply(update, result)

    async def status_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not await self._ensure_admin(update, "/status"):
            return
        await self._reply(update, self.status_provider())

    async def test_admin_channel_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not await self._ensure_admin(update, "/test_admin_channel"):
            return
        try:
            await self.notifier_send_message(
                self.config_manager.get().telegram.admin_channel_id,
                "Admin channel test message from the Twitter parser application.",
                True,
            )
        except Exception as exc:
            await self._reply(update, f"Test message failed: {exc}")
            return
        await self._reply(update, "Admin channel test message sent.")

    async def cancel_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> int:
        context.user_data.pop("add_account_draft", None)
        if await self._ensure_admin(update, "/cancel", reject_unauthorized=False):
            await self._reply(update, "Operation cancelled.")
        return ConversationHandler.END

    async def _toggle_account(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        enabled: bool,
    ) -> None:
        command_name = "/enable_account" if enabled else "/disable_account"
        if not await self._ensure_admin(update, command_name):
            return
        if len(context.args) != 1:
            await self._reply(update, f"Usage: {command_name} <x_username>")
            return

        try:
            account = self.account_store.set_enabled(context.args[0], enabled)
        except AccountStoreError as exc:
            await self._reply(update, str(exc))
            return

        self.logger.info("Updated enabled status username=%s enabled=%s", account.username, enabled)
        await self._reply(
            update,
            self._format_account_summary(
                account,
                f"Account {'enabled' if enabled else 'disabled'}.",
            ),
        )

    async def _create_account(
        self,
        username: str,
        target_chat_id: str,
        keywords: list[str],
    ) -> MonitoredAccount:
        normalized_username = normalize_username(username)
        validated_chat_id = validate_chat_id(target_chat_id)

        if self.account_store.get_account(normalized_username) is not None:
            raise AccountStoreError(f"Account @{normalized_username} already exists.")

        try:
            await self.twitter_client.resolve_user(normalized_username)
        except TwitterUserNotFoundError as exc:
            raise ValueError(str(exc)) from exc
        except TwitterClientError as exc:
            raise RuntimeError(f"Twitter validation failed: {exc}") from exc

        await self._validate_target_chat(validated_chat_id)

        account = MonitoredAccount(
            username=normalized_username,
            target_chat_id=validated_chat_id,
            keywords=keywords,
            enabled=True,
        )
        saved = self.account_store.add_account(account)
        self.state_store.reset_account(saved.username)
        self.logger.info(
            "Added monitored account username=%s target_chat_id=%s keywords=%s",
            saved.username,
            saved.target_chat_id,
            saved.keywords,
        )
        return saved

    async def _validate_target_chat(self, target_chat_id: str) -> None:
        try:
            await self.application.bot.get_chat(target_chat_id)
        except TelegramError as exc:
            raise RuntimeError(
                "Bot cannot access the target chat. Add the bot to the channel and grant posting rights."
            ) from exc

    async def _ensure_admin(
        self,
        update: Update,
        command_name: str,
        reject_unauthorized: bool = True,
    ) -> bool:
        user = update.effective_user
        user_id = user.id if user else None
        self.logger.info("Telegram command received command=%s user_id=%s", command_name, user_id)

        admin_ids = set(self.config_manager.get().telegram.admin_user_ids)
        if user_id in admin_ids:
            return True

        self.logger.warning(
            "Unauthorized Telegram command user_id=%s command=%s",
            user_id,
            command_name,
        )
        if reject_unauthorized:
            await self._reply(update, "You are not authorized to use this bot.")
        return False

    async def _reply(self, update: Update, text: str) -> None:
        message = update.effective_message
        if message is not None:
            await message.reply_text(text)

    def _format_account_summary(self, account: MonitoredAccount, heading: str) -> str:
        last_seen_post_id = self.state_store.get_last_seen_post_id(account.username)
        initialized = self.state_store.is_initialized(account.username)
        return (
            f"{heading}\n\n"
            f"Username: @{account.username}\n"
            f"Enabled: {'yes' if account.enabled else 'no'}\n"
            f"Target chat: {account.target_chat_id}\n"
            f"Keywords: {format_keywords(account.keywords)}\n"
            f"Initial sync complete: {'yes' if initialized else 'no'}\n"
            f"Last seen post id: {last_seen_post_id or 'n/a'}"
        )

    def _build_help_text(self) -> str:
        return (
            "Available commands:\n"
            "/list_accounts\n"
            "/add_account <x_username> <chat_id|@channel> [keyword1,keyword2]\n"
            "/remove_account <x_username>\n"
            "/enable_account <x_username>\n"
            "/disable_account <x_username>\n"
            "/set_channel <x_username> <chat_id|@channel>\n"
            "/set_keywords <x_username> <keyword1,keyword2,...>\n"
            "/clear_keywords <x_username>\n"
            "/show_account <x_username>\n"
            "/reload_config\n"
            "/status\n"
            "/test_admin_channel\n"
            "/cancel"
        )

    @staticmethod
    def _get_add_account_draft(context: ContextTypes.DEFAULT_TYPE) -> AddAccountDraft:
        draft = context.user_data.get("add_account_draft")
        if isinstance(draft, AddAccountDraft):
            return draft
        return AddAccountDraft()
