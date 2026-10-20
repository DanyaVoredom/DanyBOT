# DanyBOT

DanyBOT is a Telegram assistant that runs as a Telegram userbot, a regular Telegram bot, or both. It connects to an OpenAI-compatible API and supports streamed replies, tool calls, configurable prompts, and persistent chat state.

## Features

- Telegram userbot via Telethon and Telegram bot via aiogram
- OpenAI-compatible API configuration, including DanyAPI and DeepSeek models
- Streaming responses, per-chat model and reasoning settings, and Russian/English localization
- Optional tools for web lookup, file operations, shell commands, and subagents in autonomous mode
- Background tool calls: a slow owner tool keeps running after the answer, its result is posted to the chat and the model resumes automatically
- Manual memory: send a text or JSON memory file in a private chat and it is injected into the system prompt
- Proxy support and configurable Telegram data center selection
- SQLite-backed state and history
- Environment-based configuration

## Requirements

- Python 3.14
- Telegram API credentials from [my.telegram.org](https://my.telegram.org/) for the userbot
- An API endpoint and key compatible with the OpenAI chat completions API
- A Telegram bot token from [@BotFather](https://t.me/BotFather) when bot mode is enabled

## Setup

```bash
git clone https://codeberg.org/DanyaVoredom/DanyBOT.git
cd DanyBOT
python -m venv .venv
```

Activate the virtual environment, then install dependencies and create the configuration file:

```bash
python -m pip install -r requirements.txt
cp .env.example .env
```

On Windows, use `Copy-Item .env.example .env` instead of `cp`.

Set at least `API_ID`, `API_HASH`, `DANYAPI_URL`, `DANYAPI_MODEL`, and `DANYAPI_KEY` in `.env`. Set `SESSION_NAME` to a desired session filename. Configure `BOT_TOKEN` if `ENABLE_BOT=1`, and set `OWNER_IDS` to the Telegram user IDs that may use owner-only commands and autonomous tools. Keep `.env` and generated session files private.

Start the application with:

```bash
python main.py
```

The first userbot startup may ask for the Telegram login code and two-factor password in the terminal.

## Configuration

All settings are read from `.env`. The complete list of available variables and their defaults is in [`.env.example`](.env.example).

Useful settings:

| Variable | Purpose |
| --- | --- |
| `ENABLE_USERBOT` | Enable the Telethon userbot mode |
| `ENABLE_BOT` | Enable the aiogram bot mode |
| `BOT_TOKEN` | Telegram bot token |
| `DANYAPI_URL` | OpenAI-compatible API base URL |
| `DANYAPI_MODEL` | Default model name |
| `DANYAPI_KEY` | API key |
| `OWNER_IDS` | Comma-separated Telegram owner IDs |
| `SHUTDOWN_GRACE` | Seconds to wait for running requests before shutdown (default 60); set below the service stop timeout |
| `PROXY_ENABLED` | Enable proxy configuration |
| `PROXY_TYPE`, `PROXY_HOST`, `PROXY_PORT` | Proxy connection settings |
| `AUTONOMOUS_ROOT` | Default working directory for autonomous tools |
| `BACKGROUND_AFTER` | Seconds before a running owner tool is detached to run in the background (default 60, 0 disables) |
| `BACKGROUND_DEBOUNCE` | Seconds to collect finished background tasks before one notification (default 3) |
| `BACKGROUND_CHAIN_MAX` | Max consecutive background notifications that auto-resume the model without new user input (default 5) |
| `CONTRACT_ENABLED`, `CONTRACT_URL` | Load optional agent instructions |

## Commands

The bot provides `/help` and `/settings`. Owners can use commands for model selection, history management, tool visibility, reasoning settings, and autonomous mode. Userbot message triggers and available commands are configurable through the application prompts and environment settings.

`/memory` (or `.db memory` in userbot mode) shows or clears the manual memory of the chat. To import manual memory, send a text file (`.txt`, `.md`, `.json`, `.csv`) named `memory.*` or attach any text file with a caption containing `/memory` or `.db memory`. The stored memory is added to the system prompt for that chat.

`/role` manages prompt roles. `/role` shows the active role and the available roles, `/role <name>` enables a role for the chat (or `.db role <name>` in userbot mode), and `/role off` clears it. Owners can add, delete, and inspect roles with `/role add <name> <prompt>`, `/role del <name>`, and `/role show <name>`. The active role prompt is added to the system prompt for that chat.

Owners can ignore a chat entirely with `.ignore` (or `.ai ignore` / `.db ignore` in userbot mode). Ignored chats are skipped, including triggers, history, and file imports. Use `.unignore` to restore normal handling.

In userbot mode, `.db messages on` includes all regular chat messages in the model context, not just triggers and bot answers. `.db messages off` limits the context to triggers and answers. The setting is stored per chat.

Owners can run `.dox` with an @username, phone number, birth date or full name (also `.osint`, `.whois`, `.info`, `.lookup`, `.userinfo`, `.tg`, `.profile`, `.докс`, `.осинт`, `.пробив`) in private chats and groups. With no target, a private chat doxes its peer, and a reply doxes the replied user. Only the final AI summary is sent to the chat. `.autodox` (also `.chain`, `.deep`, `.цепочка`, `.автодокс`) follows found @usernames, phones, emails and t.me links up to three levels. `.ai //dox` and `.ai //autodox` still work.

Autonomous mode exposes powerful local tools, including shell and file operations. Enable it only for trusted owners and configure `AUTONOMOUS_ROOT` for the intended working directory.

## License

Distributed under the MIT License. See [LICENSE](LICENSE).
