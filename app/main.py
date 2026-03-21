from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from app.account_store import AccountStore, AccountStoreError
from app.config import ConfigLoader, ConfigManager, ConfigurationError
from app.logging_setup import setup_logging
from app.models import MonitoredAccount
from app.notifier import TelegramNotifier
from app.state_store import StateStore, StateStoreError
from app.telegram_bot import TelegramBotService
from app.twitter_client import (
    TwitterAuthError,
    TwitterClient,
    TwitterTransientError,
    TwitterUserNotFoundError,
)
from app.utils import format_datetime, format_keywords, install_signal_handlers, matches_keywords, wait_for_stop


@dataclass
class RuntimeMetrics:
    started_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    last_poll_started_at: datetime | None = None
    last_poll_completed_at: datetime | None = None
    consecutive_twitter_failures: int = 0
    failure_alert_sent: bool = False


class TwitterForwarderApplication:
    def __init__(self, config_manager: ConfigManager):
        self.config_manager = config_manager
        self.logger = logging.getLogger("app.main")
        self.runtime = RuntimeMetrics()
        self.stop_event = asyncio.Event()
        self.account_store: AccountStore | None = None
        self.state_store: StateStore | None = None
        self.notifier: TelegramNotifier | None = None
        self.twitter_client: TwitterClient | None = None
        self.telegram_bot: TelegramBotService | None = None
        self.monitor_task: asyncio.Task[None] | None = None

    async def run(self) -> None:
        install_signal_handlers(self.stop_event, self.logger)
        stop_wait_task: asyncio.Task[bool] | None = None
        try:
            await self.start()
            stop_wait_task = asyncio.create_task(self.stop_event.wait(), name="stop-wait")
            monitored_tasks = {stop_wait_task}
            if self.monitor_task is not None:
                monitored_tasks.add(self.monitor_task)

            done, pending = await asyncio.wait(
                monitored_tasks,
                return_when=asyncio.FIRST_COMPLETED,
            )

            if self.monitor_task is not None and self.monitor_task in done:
                worker_exception = self.monitor_task.exception()
                if worker_exception is not None:
                    self.logger.error(
                        "Unhandled exception in main worker",
                        exc_info=(
                            type(worker_exception),
                            worker_exception,
                            worker_exception.__traceback__,
                        ),
                    )
                    await self._safe_admin_alert(
                        f"Unhandled exception in main worker: {worker_exception}"
                    )
                    raise worker_exception

            self.stop_event.set()

            for pending_task in pending:
                pending_task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        finally:
            if stop_wait_task is not None and not stop_wait_task.done():
                stop_wait_task.cancel()
                await asyncio.gather(stop_wait_task, return_exceptions=True)
            await self.stop()

    async def start(self) -> None:
        config = self.config_manager.get()
        self.logger.info("Application startup initiated")
        self.logger.info("Loaded configuration summary=%s", config.redacted_summary())

        self.notifier = TelegramNotifier(
            bot_token=config.telegram.bot_token,
            admin_channel_id=config.telegram.admin_channel_id,
            logger=logging.getLogger("app.notifier"),
        )
        try:
            await self.notifier.start()
        except Exception as exc:
            self.logger.exception("Failed to initialize Telegram notifier")
            raise RuntimeError(f"Failed to initialize Telegram notifier: {exc}") from exc

        try:
            self.account_store = AccountStore(
                path=config.storage.accounts_file,
                logger=logging.getLogger("app.account_store"),
            )
            self.state_store = StateStore(
                path=config.storage.state_file,
                logger=logging.getLogger("app.state_store"),
            )
        except (AccountStoreError, StateStoreError) as exc:
            await self._safe_admin_alert(f"Corrupted or invalid storage detected: {exc}")
            raise

        self.twitter_client = TwitterClient(
            settings=config.twitter,
            logger=logging.getLogger("app.twitter_client"),
        )
        try:
            await self.twitter_client.start()
        except Exception as exc:
            await self._safe_admin_alert(f"Failed to initialize Twitter client: {exc}")
            raise RuntimeError(f"Failed to initialize Twitter client: {exc}") from exc

        self.telegram_bot = TelegramBotService(
            config_manager=self.config_manager,
            account_store=self.account_store,
            state_store=self.state_store,
            twitter_client=self.twitter_client,
            reload_callback=self.reload_config,
            status_provider=self.get_status_text,
            notifier_send_message=self.notifier.send_message,
            logger=logging.getLogger("app.telegram_bot"),
        )
        try:
            await self.telegram_bot.start()
        except Exception as exc:
            await self._safe_admin_alert(f"Failed to initialize Telegram bot: {exc}")
            raise RuntimeError(f"Failed to initialize Telegram bot: {exc}") from exc

        accounts = self.account_store.list_accounts()
        enabled_count = sum(1 for account in accounts if account.enabled)
        self.logger.info(
            "Startup summary total_accounts=%s enabled_accounts=%s polling_interval_seconds=%s",
            len(accounts),
            enabled_count,
            config.app.polling_interval_seconds,
        )
        self.monitor_task = asyncio.create_task(self._monitoring_loop(), name="twitter-monitor")
        self.logger.info("Application startup completed")

    async def stop(self) -> None:
        self.logger.info("Application shutdown initiated")
        self.stop_event.set()

        if self.monitor_task is not None:
            await self._wait_for_task(self.monitor_task, "twitter monitor")
            self.monitor_task = None

        if self.telegram_bot is not None:
            try:
                await self.telegram_bot.stop()
            except Exception:
                self.logger.exception("Error while stopping Telegram bot")

        if self.twitter_client is not None:
            try:
                await self.twitter_client.close()
            except Exception:
                self.logger.exception("Error while closing Twitter client")

        if self.notifier is not None:
            try:
                await self.notifier.close()
            except Exception:
                self.logger.exception("Error while closing Telegram notifier")

        self.logger.info("Application shutdown completed")

    async def reload_config(self) -> str:
        previous_config = self.config_manager.get()
        new_config = self.config_manager.reload()
        setup_logging(new_config.logging, new_config.app.log_level)
        self.logger = logging.getLogger("app.main")
        self.logger.info("Configuration reloaded summary=%s", new_config.redacted_summary())

        if self.twitter_client is not None:
            self.twitter_client.update_settings(new_config.twitter)
        if self.notifier is not None:
            self.notifier.update_admin_channel(new_config.telegram.admin_channel_id)
        if self.account_store is not None:
            self.account_store.reload()
        if self.state_store is not None:
            self.state_store.reload()

        notes: list[str] = ["Configuration reloaded successfully."]
        if new_config.telegram.bot_token != previous_config.telegram.bot_token:
            notes.append("Bot token changes require a container restart.")
        if new_config.storage != previous_config.storage:
            notes.append("Storage path changes require a container restart.")
        return " ".join(notes)

    def get_status_text(self) -> str:
        if self.account_store is None:
            return "Application is still starting."

        config = self.config_manager.get()
        accounts = self.account_store.list_accounts()
        enabled_accounts = sum(1 for account in accounts if account.enabled)
        return (
            "Runtime status\n\n"
            f"Started: {format_datetime(self.runtime.started_at)}\n"
            f"Last poll started: {format_datetime(self.runtime.last_poll_started_at)}\n"
            f"Last poll completed: {format_datetime(self.runtime.last_poll_completed_at)}\n"
            f"Configured accounts: {len(accounts)}\n"
            f"Enabled accounts: {enabled_accounts}\n"
            f"Polling interval: {config.app.polling_interval_seconds}s\n"
            f"Twitter failure streak: {self.runtime.consecutive_twitter_failures}"
        )

    async def _monitoring_loop(self) -> None:
        if self.account_store is None or self.state_store is None or self.twitter_client is None:
            raise RuntimeError("Application services are not initialized.")

        self.logger.info("Twitter monitoring loop started")
        while not self.stop_event.is_set():
            poll_had_error = False
            self.runtime.last_poll_started_at = datetime.now(timezone.utc)
            accounts = [account for account in self.account_store.list_accounts() if account.enabled]
            self.logger.info("Polling cycle started enabled_accounts=%s", len(accounts))

            for account in accounts:
                if self.stop_event.is_set():
                    break
                try:
                    await self._process_account(account)
                except TwitterUserNotFoundError as exc:
                    poll_had_error = True
                    self.logger.warning(
                        "Configured X account could not be resolved username=%s error=%s",
                        account.username,
                        exc,
                    )
                except (TwitterTransientError, TwitterAuthError) as exc:
                    poll_had_error = True
                    self.logger.warning(
                        "Twitter/X polling error username=%s error=%s",
                        account.username,
                        exc,
                    )
                except Exception as exc:
                    poll_had_error = True
                    self.logger.exception(
                        "Unhandled monitoring error username=%s error=%s",
                        account.username,
                        exc,
                    )

            self.runtime.last_poll_completed_at = datetime.now(timezone.utc)
            self._update_failure_state(poll_had_error)

            await wait_for_stop(
                self.stop_event,
                self.config_manager.get().app.polling_interval_seconds,
            )

        self.logger.info("Twitter monitoring loop stopped")

    async def _process_account(self, account: MonitoredAccount) -> None:
        assert self.state_store is not None
        assert self.twitter_client is not None
        assert self.notifier is not None

        if not self.state_store.is_initialized(account.username):
            latest_post_id = await self.twitter_client.get_latest_post_id(account.username)
            self.state_store.initialize_account(account.username, latest_post_id)
            if latest_post_id:
                self.logger.info(
                    "Initialized account state username=%s last_seen_post_id=%s",
                    account.username,
                    latest_post_id,
                )
            else:
                self.logger.info(
                    "Initialized account state username=%s with no existing posts",
                    account.username,
                )
            return

        last_seen_post_id = self.state_store.get_last_seen_post_id(account.username)
        posts = await self.twitter_client.fetch_recent_posts(
            username=account.username,
            since_id=last_seen_post_id,
            max_results=self.config_manager.get().twitter.max_results_per_poll,
        )
        if not posts:
            self.logger.info("No new posts username=%s", account.username)
            return

        for post in posts:
            if self.stop_event.is_set():
                return

            if self.state_store.is_processed(post.id):
                self.logger.info(
                    "Skipping already processed post username=%s post_id=%s",
                    account.username,
                    post.id,
                )
                self.state_store.set_last_seen_post_id(account.username, post.id)
                continue

            if matches_keywords(post.text, account.keywords):
                self.logger.info(
                    "Forwarding post username=%s post_id=%s keywords=%s",
                    account.username,
                    post.id,
                    format_keywords(account.keywords),
                )
                await self.notifier.send_post(account, post)
                self.logger.info(
                    "Forwarded post username=%s post_id=%s target_chat_id=%s",
                    account.username,
                    post.id,
                    account.target_chat_id,
                )
            else:
                self.logger.info(
                    "Skipped post username=%s post_id=%s reason=keyword_miss keywords=%s",
                    account.username,
                    post.id,
                    format_keywords(account.keywords),
                )
                try:
                    await self.notifier.send_filtered_post_notice(account, post)
                except Exception:
                    self.logger.exception(
                        "Failed to send filtered-post notice username=%s post_id=%s",
                        account.username,
                        post.id,
                    )

            self.state_store.mark_post_handled(account.username, post.id)

    def _update_failure_state(self, poll_had_error: bool) -> None:
        threshold = self.config_manager.get().twitter.repeated_failure_threshold
        if poll_had_error:
            self.runtime.consecutive_twitter_failures += 1
            self.logger.warning(
                "Polling cycle completed with errors consecutive_failures=%s",
                self.runtime.consecutive_twitter_failures,
            )
            if (
                self.runtime.consecutive_twitter_failures >= threshold
                and not self.runtime.failure_alert_sent
            ):
                self.runtime.failure_alert_sent = True
                asyncio.create_task(
                    self._safe_admin_alert(
                        "Repeated Twitter/X polling failures detected. "
                        f"Failure streak: {self.runtime.consecutive_twitter_failures}."
                    )
                )
        else:
            if self.runtime.consecutive_twitter_failures > 0:
                self.logger.info("Twitter/X polling recovered")
            self.runtime.consecutive_twitter_failures = 0
            self.runtime.failure_alert_sent = False

    async def _safe_admin_alert(self, message: str) -> None:
        if self.notifier is None:
            self.logger.error("Unable to send admin alert because notifier is unavailable")
            return
        try:
            await self.notifier.send_admin_alert(message)
        except Exception:
            self.logger.exception("Failed to send admin alert")

    async def _wait_for_task(self, task: asyncio.Task[None], task_name: str) -> None:
        try:
            await asyncio.wait_for(task, timeout=15)
        except TimeoutError:
            self.logger.warning("Cancelling slow task name=%s", task_name)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        except Exception:
            self.logger.exception("Task exited with an error name=%s", task_name)


async def async_main() -> int:
    config_path = Path(os.getenv("APP_CONFIG_PATH", "config/config.yaml"))
    env_path = Path(os.getenv("APP_ENV_PATH", ".env"))
    config_manager = ConfigManager(ConfigLoader(config_path=config_path, env_path=env_path))

    try:
        config = config_manager.load()
    except ConfigurationError as exc:
        logging.basicConfig(
            level=logging.ERROR,
            format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        )
        logging.getLogger("app.bootstrap").critical("Configuration loading failed: %s", exc)
        return 1

    setup_logging(config.logging, config.app.log_level)
    app = TwitterForwarderApplication(config_manager=config_manager)

    try:
        await app.run()
    except (AccountStoreError, StateStoreError) as exc:
        logging.getLogger("app.main").critical("Storage initialization failed: %s", exc)
        return 1
    except Exception:
        logging.getLogger("app.main").exception("Unhandled fatal application error")
        return 1
    return 0


def main() -> int:
    try:
        return asyncio.run(async_main())
    except KeyboardInterrupt:
        logging.getLogger("app.main").info("Interrupted by user")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
