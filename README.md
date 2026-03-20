# Twitter/X to Telegram Forwarder

Python 3.11 application that monitors selected X accounts with the official X API, filters new posts by per-account keywords, and forwards matching posts to Telegram channels. Administration happens through an admin-only Telegram bot. Runtime configuration uses YAML, secrets come from `.env`, and JSON files persist monitored accounts and deduplication state.

## Features

- Official X API polling with retry/backoff.
- Per-account keyword filters with case-insensitive substring matching.
- Admin-only Telegram bot for adding, removing, enabling, disabling, and updating monitored accounts.
- Persistent JSON storage for monitored accounts and processed post state.
- No historical replay on first sync. The app starts from the current latest post for newly added accounts.
- Timed rotating file logs with 2-day retention.
- Critical alerts sent to a Telegram admin channel.
- Dockerized runtime with a convenient `start.sh` script.

## Project Layout

```text
app/
  main.py
  config.py
  logging_setup.py
  telegram_bot.py
  twitter_client.py
  account_store.py
  state_store.py
  models.py
  notifier.py
  utils.py
config/
  config.yaml
data/
  monitored_accounts.json
  state.json
logs/
.env.example
requirements.txt
Dockerfile
docker-compose.yml
start.sh
README.md
```

## Prerequisites

- Docker and Docker Compose
- An official X API bearer token with access to `GET /2/users/by/username/:username` and `GET /2/users/:id/tweets`
- A Telegram bot token
- The Telegram bot added to each destination channel/chat with permission to post
- Your Telegram numeric user ID for admin access

## Setup

1. Copy `.env.example` to `.env`.
2. Put real values into `.env`.
3. Edit [config/config.yaml](/c:/Users/User/Documents/Projects/TwitterParser/config/config.yaml) and set:
   - `telegram.admin_user_ids`
   - `telegram.admin_channel_id`
   - polling/logging settings if needed
4. Make sure the bot is already present in each destination channel.
5. Start the stack:

```bash
chmod +x start.sh
./start.sh
```

Use `./start.sh --no-build` to skip rebuilding the image.

## Configuration

Secrets are referenced in YAML with the format `%{secrets.someKey}` and resolved from `.env`.

Example `.env` keys:

- `telegramBotToken`
- `twitterBearerToken`

The default config points storage and logs at Docker-mounted paths:

- `/app/data/monitored_accounts.json`
- `/app/data/state.json`
- `/app/logs`

## Telegram Bot Commands

- `/start`
- `/help`
- `/list_accounts`
- `/add_account`
- `/add_account <x_username> <chat_id|@channel> [keyword1,keyword2,...]`
- `/remove_account <x_username>`
- `/enable_account <x_username>`
- `/disable_account <x_username>`
- `/set_channel <x_username> <chat_id|@channel>`
- `/set_keywords <x_username> <keyword1,keyword2,...>`
- `/clear_keywords <x_username>`
- `/show_account <x_username>`
- `/reload_config`
- `/status`
- `/test_admin_channel`

`/add_account` supports both direct arguments and an interactive step-by-step flow.

Unauthorized Telegram users receive a rejection message and cannot manage configuration.

## Forwarding Rules

- If an account has no keywords configured, all new posts are forwarded.
- If keywords exist, a post is forwarded only when at least one keyword appears in the post text.
- Matching is case-insensitive.
- Processed post IDs are persisted so the same post is not forwarded twice after restart.
- On the first sync for a newly added account, the current latest post becomes the baseline and is not forwarded.

## Logs and Persistence

- Account configuration is stored in [data/monitored_accounts.json](/c:/Users/User/Documents/Projects/TwitterParser/data/monitored_accounts.json)
- Deduplication and sync state are stored in [data/state.json](/c:/Users/User/Documents/Projects/TwitterParser/data/state.json)
- File logs are written to `logs/app.log`
- Docker mounts `./data` and `./logs` into the container so state survives container recreation

## Running Without Docker

Docker is the intended deployment target, but local execution also works if you adjust [config/config.yaml](/c:/Users/User/Documents/Projects/TwitterParser/config/config.yaml) paths away from `/app/...` and then run:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m app.main
```

## Operational Notes

- The app uses polling rather than streaming because it is simpler and more predictable in Docker deployments.
- `/reload_config` applies changed polling, logging, admin IDs, admin channel, and Twitter client settings. Bot token or storage path changes still require a restart.
- Critical issues such as corrupted storage, Telegram startup failures, and repeated Twitter polling failures are sent to the configured admin channel when possible.
