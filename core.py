import asyncio
import contextlib
import json
import math
import os
import re
import stat
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from dotenv import load_dotenv
from telethon.errors import FloodWaitError, MessageNotModifiedError, RPCError

import l10n
import storage

load_dotenv()

TRIGGER_ALIASES = (
    ".db",
    ".ai",
)

THREAD_SEP = ":"


def thread_key(chat_id, thread_id):
    if not thread_id:
        return chat_id
    return (int(chat_id), int(thread_id))


def key_to_text(key) -> str:
    if isinstance(key, tuple):
        return f"{key[0]}{THREAD_SEP}{key[1]}"
    return str(key)


def text_to_key(text):
    raw = str(text)
    if THREAD_SEP in raw:
        left, right = raw.split(THREAD_SEP, 1)
        try:
            return (int(left), int(right))
        except (TypeError, ValueError):
            return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None

AUTO_ON_WORDS = ("on", "1", "true", "yes")
AUTO_OFF_WORDS = ("off", "0", "false", "no")


def _env_str(name: str, default: str) -> str:
    value = os.getenv(name)
    return value.strip() if value else default


def _env_int(name: str, default: int) -> int:
    raw = _env_str(name, "")
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = _env_str(name, "")
    try:
        return float(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = _env_str(name, "")
    if not raw:
        return default
    return raw.lower() not in AUTO_OFF_WORDS


AI_RETRY_ATTEMPTS = max(1, _env_int("AI_RETRY_ATTEMPTS", 5))
AI_RETRY_BASE_DELAY = max(0.0, _env_float("AI_RETRY_BASE_DELAY", 0.5))
AI_RETRY_MAX_DELAY = max(0.0, _env_float("AI_RETRY_MAX_DELAY", 20.0))
RL_RETRY_ATTEMPTS = max(1, _env_int("RL_RETRY_ATTEMPTS", 12))
RL_RETRY_BASE_DELAY = max(0.0, _env_float("RL_RETRY_BASE_DELAY", 2.0))
RL_RETRY_MAX_DELAY = max(0.0, _env_float("RL_RETRY_MAX_DELAY", 90.0))

_TRANSIENT_AI_NAMES = (
    "APIConnectionError",
    "APITimeoutError",
    "RateLimitError",
    "InternalServerError",
    "ConflictError",
    "WebSocketConnectionClosedError",
    "WebSocketQueueFullError",
)

_RATE_LIMIT_MARKERS = (
    "rate limit",
    "rate_limit",
    "rate-limit",
    "too many requests",
    "too many request",
    "too frequent",
    "throttl",
    "requests per minute",
    "tokens per minute",
    "request limit exceeded",
)


def retry_delay(
    attempt: int, base: float | None = None, cap: float | None = None
) -> float:
    b = AI_RETRY_BASE_DELAY if base is None else max(0.0, base)
    c = AI_RETRY_MAX_DELAY if cap is None else max(0.0, cap)
    return min(c, b * (2 ** max(0, attempt)))


def rate_limit_delay(
    attempt: int, base: float | None = None, cap: float | None = None
) -> float:
    b = RL_RETRY_BASE_DELAY if base is None else max(0.0, base)
    c = RL_RETRY_MAX_DELAY if cap is None else max(0.0, cap)
    return min(c, b * (2 ** max(0, attempt)))


def retry_after_seconds(exc: BaseException) -> float | None:
    for holder in (exc, getattr(exc, "response", None), getattr(exc, "body", None)):
        if holder is None:
            continue
        headers = getattr(holder, "headers", None)
        if headers is None and isinstance(holder, dict):
            headers = holder.get("headers")
        if not headers:
            continue
        raw = None
        try:
            raw = headers.get("retry-after") or headers.get("Retry-After")
        except (AttributeError, TypeError):
            raw = None
        if raw is None:
            continue
        try:
            value = float(str(raw).strip())
        except ValueError:
            continue
        if value >= 0:
            return value
    return None


def retry_policy(exc: BaseException, attempt: int) -> tuple[int, float]:
    if is_rate_limit_error(exc):
        delay = rate_limit_delay(attempt)
        header = retry_after_seconds(exc)
        if header is not None:
            delay = max(delay, min(header, RL_RETRY_MAX_DELAY))
        return RL_RETRY_ATTEMPTS, delay
    return AI_RETRY_ATTEMPTS, retry_delay(attempt)


def is_transient_ai_error(exc: BaseException) -> bool:
    if isinstance(exc, (asyncio.TimeoutError, OSError)):
        return True
    if type(exc).__name__ in _TRANSIENT_AI_NAMES:
        return True
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and (status >= 500 or status in (408, 409, 429)):
        return True
    return is_rate_limit_error(exc)


def is_rate_limit_error(exc: BaseException) -> bool:
    if type(exc).__name__ == "RateLimitError":
        return True
    parts = [str(exc), str(getattr(exc, "message", "") or "")]
    body = getattr(exc, "body", None)
    if body is not None:
        with contextlib.suppress(TypeError, ValueError):
            parts.append(json.dumps(body, ensure_ascii=False))
    message = " ".join(parts).lower()
    return any(marker in message for marker in _RATE_LIMIT_MARKERS)


async def call_with_retry(
    factory,
    *,
    attempts=None,
    on_retry=None,
    base_delay=None,
    max_delay=None,
):
    max_attempts = max(1, int(attempts)) if attempts is not None else None
    last = None
    attempt = 0
    while True:
        try:
            return await factory()
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            if not is_transient_ai_error(exc):
                raise
            last = exc
            policy_attempts, delay = retry_policy(exc, attempt)
            tries = max_attempts if max_attempts is not None else policy_attempts
            if base_delay is not None or max_delay is not None:
                delay = retry_delay(attempt, base_delay, max_delay)
            if attempt >= tries - 1:
                break
            attempt += 1
            if on_retry is not None:
                on_retry(exc, attempt, delay)
            if delay > 0:
                await asyncio.sleep(delay)
    if last is None:
        raise RuntimeError("retry loop produced no result")
    raise last


def _bool_command(name, arg):
    low = arg.strip().lower()
    if low in AUTO_ON_WORDS:
        return (name, True)
    if low in AUTO_OFF_WORDS:
        return (name, False)
    return (f"{name}_status", None)


VISIBILITY_COMMANDS = ("reasoning", "reasoning_status", "tools", "tools_status")

OWNER_COMMANDS = ("clear", "model", "models")

VISIBILITY_LABELS = {
    "reasoning": "vis_reasoning",
    "tools": "vis_tools",
}


def apply_visibility_command(command, chat_id, reasoning_shown, tools_shown):
    base = command[0].split("_")[0]
    target = reasoning_shown if base == "reasoning" else tools_shown
    label_key = VISIBILITY_LABELS[base]
    label = l10n.t(label_key)
    if command[0].endswith("_status"):
        state = l10n.t("vis_shown") if chat_id in target else l10n.t("vis_hidden")
        return (f"{label}: {state}", False)
    if command[1]:
        target.add(chat_id)
        state = l10n.t("vis_shown")
    else:
        target.discard(chat_id)
        state = l10n.t("vis_hidden")
    return (f"{label}: {state}", True)


def make_render(render_fn, reasoning_shown, tools_shown, chat_id):
    chat_id = base_chat(chat_id)
    show_reasoning = chat_id in reasoning_shown
    show_tools = chat_id in tools_shown

    def render(prefix, reasoning_parts, tool_parts, answer):
        return render_fn(
            prefix, reasoning_parts, tool_parts, answer, show_reasoning, show_tools
        )

    return render


def _alias_pattern(aliases):
    return r"(?:" + "|".join(re.escape(a) for a in aliases) + r")"


def _build_trigger_re():
    return re.compile(
        r"(?<![a-zа-я0-9])" + _alias_pattern(TRIGGER_ALIASES) + r"(?![a-zа-я0-9])",
        re.IGNORECASE,
    )


TRIGGER_RE = _build_trigger_re()

DC_MAIN = "149.154.167.220"
DC_MAIN_ENV = "DC_MAIN"
DC_FALLBACK = DC_MAIN
DC_FALLBACK_ENV = "DC_FALLBACK"
DC_DISABLED_ENV = "DC_DISABLED"
DC_ORDER_ENV = "DC_ORDER"

DC_ADDRESSES = {
    1: "149.154.175.53",
    2: DC_MAIN,
    3: "149.154.175.100",
    4: "149.154.167.91",
    5: "91.108.56.130",
}

DC_ORDER = (2, 1, 3, 4, 5)

DC_PORT = 443

API_HOST = "api.telegram.org"
API_BASE_URL = f"https://{API_HOST}"

DRAIN_TIMEOUT = 5.0


def _dc_int_set(name: str) -> set[int]:
    raw = _env_str(name, "")
    out: set[int] = set()
    for part in raw.replace(";", ",").split(","):
        chunk = part.strip()
        if not chunk:
            continue
        try:
            value = int(chunk)
        except ValueError:
            continue
        if value in DC_ADDRESSES:
            out.add(value)
    return out


def _dc_order_from_env() -> list[int]:
    parsed: list[int] = []
    for part in _env_str(DC_ORDER_ENV, "").replace(";", ",").split(","):
        chunk = part.strip()
        if not chunk:
            continue
        try:
            value = int(chunk)
        except ValueError:
            continue
        if value in DC_ADDRESSES and value not in parsed:
            parsed.append(value)
    return parsed


def dc_order() -> list[int]:
    return _dc_order_from_env() or list(DC_ORDER)


def dc_main() -> str:
    return _env_str(DC_MAIN_ENV, DC_MAIN) or DC_MAIN


def dc_fallback() -> str:
    return _env_str(DC_FALLBACK_ENV, DC_MAIN) or DC_MAIN


def dc_address(dc=None) -> str:
    if dc is None:
        return ""
    if isinstance(dc, bool):
        return ""
    try:
        value = int(dc)
    except (TypeError, ValueError):
        return ""
    if isinstance(dc, float) and value != dc:
        return ""
    if isinstance(dc, str) and str(value) != dc.strip():
        return ""
    return DC_ADDRESSES.get(value, "")


def dc_api_url(dc=None) -> str | None:
    if not dc_address(dc):
        return None
    return API_BASE_URL


def dc_api_pin(dc=None) -> str:
    if dc is None:
        return dc_fallback()
    return dc_address(dc)


def dc_candidates(extra=()) -> list[dict]:
    disabled = _dc_int_set(DC_DISABLED_ENV)
    order = dc_order()
    for item in extra:
        value = int(item) if str(item).strip().isdigit() else -1
        if value in DC_ADDRESSES and value not in order:
            order.append(value)
    out = [
        {"dc": value, "address": DC_ADDRESSES[value]}
        for value in order
        if value not in disabled
    ]
    seen = {item["address"] for item in out}
    for address in (dc_main(), dc_fallback()):
        if address and address not in seen:
            out.append({"dc": 0, "address": address})
            seen.add(address)
    preferred: list[str] = []
    for address in (dc_main(), dc_fallback()):
        if address and address not in preferred:
            preferred.append(address)
    out.sort(key=lambda item: item["address"] not in preferred)
    return out


SUB_ALIASES = {
    "clear": ("clear",),
    "model": ("model",),
    "models": ("models",),
    "help": ("help", "?"),
    "reasoning": ("reasoning",),
    "reasoning_api": ("reasoning_api", "think"),
    "effort": ("effort", "reasoning_effort"),
    "tools": ("tools",),
    "prompt": ("prompt",),
    "settings": ("settings",),
    "lang": ("lang", "language"),
    "ignore": ("ignore",),
    "unignore": ("unignore",),
    "messages": ("messages",),
    "jailbreak": ("jailbreak", "jb"),
    "compact": ("compact",),
    "autonomous": ("autonomous", "agent"),
    "new": ("new", "thread"),
    "chats": ("chats", "threads"),
    "switch": ("switch", "use"),
    "kill": ("kill",),
    "tasks": ("tasks",),
}

_SUB_LOOKUP = {
    alias: name for name, aliases in SUB_ALIASES.items() for alias in aliases
}

_ALL_ALIASES = tuple(sorted(TRIGGER_ALIASES, key=len, reverse=True))


def _strip_alias_prefix(low):
    for a in _ALL_ALIASES:
        if low.startswith(a):
            tail = low[len(a) :]
            if tail and not tail[0].isspace():
                continue
            return tail.strip(), a
    return None, None


def handle_commands(text) -> tuple[str, Any] | None:
    low = text.strip().lower()
    if not low.startswith("."):
        return None

    if low in (".ignore", ".unignore"):
        return (low[1:], None)

    if low == ".messages" or low.startswith(".messages "):
        return _bool_command("messages", low[len(".messages") :].strip())

    for alias in (".jailbreak", ".jb"):
        if low == alias or low.startswith(alias + " "):
            return _bool_command("jailbreak", low[len(alias) :].strip())

    rest, alias = _strip_alias_prefix(low)
    if alias is None or not rest:
        return None

    raw_rest = text.strip()[len(alias) :].strip()
    raw_parts = raw_rest.split(maxsplit=1)
    sub = raw_parts[0].lower()
    arg = raw_parts[1].strip() if len(raw_parts) > 1 else ""

    cmd = _SUB_LOOKUP.get(sub)
    if cmd is None:
        return None
    if cmd in ("reasoning", "reasoning_api", "tools", "messages", "jailbreak", "autonomous"):
        return _bool_command(cmd, arg)
    if cmd == "model":
        return ("model", arg or None)
    if cmd == "lang":
        return ("lang", arg or None)
    if cmd == "effort":
        return ("effort", arg or None)
    if cmd in ("new", "switch", "kill", "chats", "tasks"):
        return (cmd, arg or None)
    return (cmd, None)


BOT_COMMANDS = {
    "start": ("start", "help", "?"),
    "clear": ("clear",),
    "model": ("model",),
    "models": ("models",),
    "settings": ("settings",),
    "autonomous": ("autonomous", "agent"),
    "reasoning": ("reasoning",),
    "tools": ("tools",),
    "prompt": ("prompt",),
    "lang": ("lang", "language"),
    "compact": ("compact",),
    "jailbreak": ("jailbreak", "jb"),
    "reasoning_api": ("reasoning_api", "think"),
    "effort": ("effort", "reasoning_effort"),
    "help": ("help", "?"),
    "ignore": ("ignore",),
    "unignore": ("unignore",),
    "messages": ("messages",),
    "new": ("new", "thread"),
    "chats": ("chats", "threads"),
    "switch": ("switch", "use"),
    "kill": ("kill",),
    "tasks": ("tasks",),
}

_BOT_CMD_LOOKUP = {
    alias: name for name, aliases in BOT_COMMANDS.items() for alias in aliases
}


def handle_bot_commands(
    text, bot_username: str | None = None
) -> tuple[str, Any] | None:
    stripped = text.strip()
    if not stripped.startswith("/"):
        return None
    body = stripped[1:]
    if not body:
        return None
    parts = body.split(maxsplit=1)
    head = parts[0]
    arg = parts[1].strip() if len(parts) > 1 else ""
    if "@" in head:
        head, target_bot = head.split("@", 1)
        if bot_username and target_bot.lower() != bot_username.lower():
            return None
    cmd = _BOT_CMD_LOOKUP.get(head.lower())
    if cmd is None:
        return None
    if cmd in ("autonomous", "reasoning", "reasoning_api", "tools", "jailbreak", "messages"):
        return _bool_command(cmd, arg)
    if cmd == "model":
        return ("model", arg or None)
    if cmd == "lang":
        return ("lang", arg or None)
    if cmd == "effort":
        return ("effort", arg or None)
    if cmd in ("models", "chats", "tasks", "new", "switch", "kill"):
        return (cmd, arg or None)
    if cmd == "start":
        return ("help", None)
    return (cmd, None)


def strip_role_tag(text: str, bot_name: str = "DanyBOT") -> str:
    low = text.strip().lower()
    if low.startswith(f"{bot_name.lower()}:"):
        return text.split(":", 1)[1].strip()
    m = re.match(r"^\[(user|assistant|system)\]\s*", text, re.IGNORECASE)
    if m:
        return text[m.end() :]
    return text


def models_text(current: str, models) -> str:
    parts = [l10n.t("available_models")]
    for m in models:
        marker = f" ({l10n.t('current_marker')})" if m == current else ""
        parts.append(f"- {m}{marker}")
    if current not in models:
        parts.append(f"- {current} ({l10n.t('current_marker')})")
    return "\n".join(parts)


def _int_int_map(raw) -> dict[int, int]:
    out: dict[int, int] = {}
    if not isinstance(raw, dict):
        return out
    for key, value in raw.items():
        try:
            out[int(key)] = int(value)
        except (TypeError, ValueError):
            continue
    return out


def _threads_map(raw) -> dict[int, dict[int, dict]]:
    out: dict[int, dict[int, dict]] = {}
    if not isinstance(raw, dict):
        return out
    for key, value in raw.items():
        try:
            base = int(key)
        except (TypeError, ValueError):
            continue
        if not isinstance(value, dict):
            continue
        items: dict[int, dict] = {}
        for tkey, item in value.items():
            try:
                tid = int(tkey)
            except (TypeError, ValueError):
                continue
            if not isinstance(item, dict):
                continue
            items[tid] = {
                "name": str(item.get("name", ""))[:40],
                "created": _safe_float(item.get("created")),
            }
        out[base] = items
    return out


def thread_name(threads, chat_id, thread_id) -> str:
    item = (threads.get(chat_id) or {}).get(thread_id) or {}
    return str(item.get("name", ""))


def thread_label(threads, chat_id, thread_id) -> str:
    if not thread_id:
        return ""
    return thread_name(threads, chat_id, thread_id) or str(thread_id)


def new_thread(threads, chat_id, name="") -> int:
    items = threads.setdefault(chat_id, {})
    tid = 1
    while tid in items:
        tid += 1
    items[tid] = {"name": str(name or tid)[:40], "created": time.time()}
    return tid


def drop_thread(threads, chat_id, thread_id) -> bool:
    items = threads.get(chat_id) or {}
    if thread_id not in items:
        return False
    items.pop(thread_id, None)
    if not items:
        threads.pop(chat_id, None)
    return True


def _int_map(raw) -> dict[int, str]:
    out: dict[int, str] = {}
    if not isinstance(raw, dict):
        return out
    for key, value in raw.items():
        try:
            out[int(key)] = str(value)
        except (TypeError, ValueError):
            continue
    return out


def _int_set(raw) -> set[int]:
    out: set[int] = set()
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return out
    for item in raw:
        try:
            out.add(int(item))
        except (TypeError, ValueError):
            continue
    return out


def _migrate_inverted(data, shown_key, off_key, old_hidden_key, old_on_key=None):
    if shown_key in data or off_key in data:
        return _int_set(data.get(shown_key, [])), _int_set(data.get(off_key, []))
    known = set()
    for key in (
        "model_overrides",
        "autonomous_chats",
        "ignored_chats",
        "messages_chats",
        "reasoning_hidden",
        "tools_hidden",
        "reasoning_on",
        "reasoning_efforts",
        "jailbreak_disabled",
    ):
        value = data.get(key)
        if isinstance(value, dict):
            known.update(_int_map(value))
        else:
            known.update(_int_set(value))
    shown = known - _int_set(data.get(old_hidden_key, []))
    if old_on_key is None:
        return shown, set()
    return shown, known - _int_set(data.get(old_on_key, []))


def parse_state_data(data):
    if not isinstance(data, dict):
        raise TypeError("state must be an object")
    reasoning_shown, reasoning_off = _migrate_inverted(
        data, "reasoning_shown", "reasoning_off", "reasoning_hidden", "reasoning_on"
    )
    tools_shown, _ = _migrate_inverted(
        data, "tools_shown", "tools_shown", "tools_hidden"
    )
    state = {
        "model_overrides": _int_map(data.get("model_overrides", {})),
        "autonomous_chats": _int_set(data.get("autonomous_chats", [])),
        "ignored_chats": _int_set(data.get("ignored_chats", [])),
        "messages_chats": _int_set(data.get("messages_chats", [])),
        "reasoning_shown": reasoning_shown,
        "tools_shown": tools_shown,
        "reasoning_off": reasoning_off,
        "reasoning_on": _int_set(data.get("reasoning_on", [])),
        "reasoning_efforts": _int_map(data.get("reasoning_efforts", {})),
        "jailbreak_disabled": _int_set(data.get("jailbreak_disabled", [])),
        "jailbreak_on": _int_set(data.get("jailbreak_on", [])),
        "tasks": data.get("tasks", {}),
        "threads": _threads_map(data.get("threads", {})),
        "active_threads": _int_int_map(data.get("active_threads", {})),
        "thread_seq": _safe_int(data.get("thread_seq", 0)),
    }
    return state


_WRITE_LOCK = threading.Lock()

_REPLACE_ATTEMPTS = 5
_REPLACE_DELAY = 0.05


def _replace_with_retry(tmp_name, path) -> None:
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            os.replace(tmp_name, path)
            return
        except PermissionError:
            if attempt == _REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(_REPLACE_DELAY)


def _build_payload(builder) -> str:
    attempt = 0
    while True:
        try:
            return builder()
        except RuntimeError:
            attempt += 1
            if attempt >= _REPLACE_ATTEMPTS:
                raise
            time.sleep(_REPLACE_DELAY)


def _fsync_dir(directory) -> None:
    if os.name == "nt":
        return
    try:
        fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def _write_text_atomic(path, text) -> bool:
    tmp_name = None
    try:
        with _WRITE_LOCK:
            payload = _build_payload(text) if callable(text) else text
            handle, tmp_name = tempfile.mkstemp(
                dir=str(path.parent), prefix=f"{path.name}.", suffix=".tmp"
            )
            os.close(handle)
            with open(tmp_name, "w", encoding="utf-8") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            if path.is_file():
                os.chmod(tmp_name, stat.S_IMODE(path.stat().st_mode))
            _replace_with_retry(tmp_name, path)
            tmp_name = None
            _fsync_dir(path.parent)
        return True
    except (OSError, TypeError, ValueError, RuntimeError, KeyError, AttributeError):
        return False
    finally:
        if tmp_name is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name)


def _state_payload(state) -> str:
    data = {
        "model_overrides": {str(k): v for k, v in state["model_overrides"].items()},
        "autonomous_chats": sorted(state.get("autonomous_chats", [])),
        "ignored_chats": sorted(state.get("ignored_chats", [])),
        "messages_chats": sorted(state.get("messages_chats", [])),
        "reasoning_shown": sorted(state.get("reasoning_shown", [])),
        "tools_shown": sorted(state.get("tools_shown", [])),
        "reasoning_off": sorted(state.get("reasoning_off", [])),
        "reasoning_on": sorted(state.get("reasoning_on", [])),
        "reasoning_efforts": {
            str(k): v for k, v in state.get("reasoning_efforts", {}).items()
        },
        "jailbreak_disabled": sorted(state.get("jailbreak_disabled", [])),
        "jailbreak_on": sorted(state.get("jailbreak_on", [])),
    }
    if state.get("tasks"):
        data["tasks"] = state["tasks"]
    if state.get("threads"):
        data["threads"] = state["threads"]
    if state.get("active_threads"):
        data["active_threads"] = {
            str(k): int(v) for k, v in state["active_threads"].items()
        }
    if state.get("thread_seq"):
        data["thread_seq"] = int(state["thread_seq"])
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def save_state_to(scope, state) -> bool:
    return storage.save_blob(scope, _state_payload(state))


def load_state_from(scope):
    raw = storage.load_blob(scope)
    if raw is None:
        return None
    try:
        return parse_state_data(json.loads(raw))
    except (
        json.JSONDecodeError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ):
        return None


def load_history_data(raw, dm_limit, group_limit):
    try:
        data = json.loads(raw)
    except (
        json.JSONDecodeError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ):
        return None
    if not isinstance(data, dict):
        return None
    history = {}
    for key, value in data.items():
        chat_id = text_to_key(key)
        if chat_id is None:
            continue
        if not isinstance(value, (list, tuple)):
            continue
        base = base_chat(chat_id)
        limit = dm_limit if base > 0 else group_limit
        history[chat_id] = deque(value, maxlen=limit)
    return history


def load_history_from(scope, dm_limit, group_limit):
    raw = storage.load_blob(scope)
    if raw is None:
        return None
    return load_history_data(raw, dm_limit, group_limit)


def save_history_to(scope, history) -> bool:
    data = {key_to_text(k): list(v) for k, v in history.items()}
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return storage.save_blob(scope, payload)


_MODE_KEYS = (
    "model_overrides",
    "autonomous_chats",
    "ignored_chats",
    "messages_chats",
    "reasoning_shown",
    "tools_shown",
    "reasoning_off",
    "reasoning_on",
    "reasoning_efforts",
    "jailbreak_disabled",
    "jailbreak_on",
    "threads",
    "active_threads",
    "thread_seq",
    "chat_history",
    "ctx_lock",
    "recent_reply_ids",
    "last_chat_activity",
    "seen_msg_keys",
    "request_keys",
)

SAVER_ERRORS: tuple[type[BaseException], ...] = (
    OSError,
    ValueError,
    TypeError,
    RuntimeError,
    KeyError,
)

STREAM_ERRORS: tuple[type[BaseException], ...] = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    AttributeError,
    RuntimeError,
    RecursionError,
    MemoryError,
)


class AsyncSaver:
    _task: Any | None
    _dirty: bool

    def __init__(self, writer: Callable[[], Any], delay=0.5, logger=None):
        self._writer = writer
        self._delay = delay
        self._logger = logger
        self._task = None
        self._dirty = False

    def mark_dirty(self):
        self._dirty = True
        if self._task is not None and not self._task.done():
            return
        coro = self._run()
        try:
            self._task = asyncio.create_task(coro)
        except RuntimeError:
            coro.close()

    async def _write(self) -> bool:
        try:
            result = await asyncio.to_thread(self._writer)
        except SAVER_ERRORS as exc:
            if self._logger:
                self._logger.warning("AsyncSaver write failed: %r", exc)
            return False
        return result is not False

    async def _run(self):
        while True:
            try:
                await asyncio.sleep(self._delay)
            except asyncio.CancelledError:
                return
            self._dirty = False
            try:
                written = await self._write()
            except asyncio.CancelledError:
                self._dirty = True
                raise
            if not written:
                self._dirty = True
                return
            if not self._dirty:
                return

    async def _write_dirty(self) -> None:
        if not self._dirty:
            return
        self._dirty = False
        if not await self._write():
            self._dirty = True

    async def flush(self):
        task = self._task
        if task is not None and not task.done():
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(task), timeout=self._delay + 10)
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        await self._write_dirty()


class ModeStore:
    _ns: dict[str, Any]

    def __init__(self, ns):
        self._ns = ns

    def __getattr__(self, name):
        if name in _MODE_KEYS:
            try:
                return self._ns[name]
            except KeyError as exc:
                raise AttributeError(name) from exc
        raise AttributeError(name)

    def __setattr__(self, name, value):
        if name in _MODE_KEYS:
            self._ns[name] = value
        else:
            object.__setattr__(self, name, value)


def load_state_into(store, scope, logger=None, journal=None):
    raw = storage.load_blob(scope)
    if raw is None:
        return
    try:
        state = parse_state_data(json.loads(raw))
    except (
        json.JSONDecodeError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ):
        if logger is not None:
            logger.warning("Не удалось прочитать состояние %s, сброшено", scope)
        return
    store.model_overrides = state["model_overrides"]
    store.autonomous_chats = state["autonomous_chats"]
    store.ignored_chats = state["ignored_chats"]
    store.messages_chats = state["messages_chats"]
    store.reasoning_shown = state["reasoning_shown"]
    store.tools_shown = state["tools_shown"]
    store.reasoning_off = state["reasoning_off"]
    store.reasoning_on = state["reasoning_on"]
    store.reasoning_efforts = state["reasoning_efforts"]
    store.jailbreak_disabled = state["jailbreak_disabled"]
    store.jailbreak_on = state["jailbreak_on"]
    store.threads = state.get("threads", {})
    store.active_threads = state.get("active_threads", {})
    store.thread_seq = state.get("thread_seq", 0)
    if journal is not None:
        journal.restore(state.get("tasks"))


def save_state_from(store, scope, logger, journal=None) -> bool:
    payload = {
        "model_overrides": store.model_overrides,
        "autonomous_chats": store.autonomous_chats,
        "ignored_chats": store.ignored_chats,
        "messages_chats": store.messages_chats,
        "reasoning_shown": store.reasoning_shown,
        "tools_shown": store.tools_shown,
        "reasoning_off": store.reasoning_off,
        "reasoning_on": store.reasoning_on,
        "reasoning_efforts": store.reasoning_efforts,
        "jailbreak_disabled": store.jailbreak_disabled,
        "jailbreak_on": store.jailbreak_on,
        "threads": store.threads,
        "active_threads": store.active_threads,
        "thread_seq": store.thread_seq,
    }
    if journal is not None:
        payload["tasks"] = journal.snapshot()
    if save_state_to(scope, payload):
        return True
    logger.warning("Не удалось сохранить состояние %s", scope)
    return False


def load_history_into(store, scope, dm_limit, group_limit, logger=None):
    raw = storage.load_blob(scope)
    if raw is None:
        return
    history = load_history_data(raw, dm_limit, group_limit)
    if history is None:
        if logger is not None:
            logger.warning("Не удалось прочитать историю %s, сброшена", scope)
        return
    store.chat_history = history


def save_history_from(store, scope, logger) -> bool:
    if save_history_to(scope, store.chat_history):
        return True
    logger.warning("Не удалось сохранить историю %s", scope)
    return False


MAX_RECENT_IDS = 5000
MAX_SEEN_MSG_KEYS = 20000
_EVICT_BATCH = 1000
_SET_ORDERS: dict[int, deque] = {}


def _evict_oldest(target, limit: int) -> None:
    overflow = len(target) - limit
    if overflow <= 0:
        return
    if isinstance(target, dict):
        for key in list(target)[: min(overflow, _EVICT_BATCH)]:
            target.pop(key, None)
        return
    target_id = id(target)
    order = _SET_ORDERS.get(target_id)
    if order:
        evicted = 0
        batch = min(overflow, _EVICT_BATCH)
        while order and evicted < batch:
            old_key = order.popleft()
            if old_key in target:
                target.discard(old_key)
                evicted += 1
        if len(target) == 0:
            _SET_ORDERS.pop(target_id, None)
        overflow = len(target) - limit
    if overflow > 0:
        for key in list(target)[: min(overflow, _EVICT_BATCH)]:
            target.discard(key)


def _remember_key(target, key, limit: int) -> None:
    if isinstance(target, dict):
        target[key] = None
    else:
        target.add(key)
        target_id = id(target)
        if len(target) == 1:
            order: deque = deque([key])
            _SET_ORDERS[target_id] = order
        else:
            existing = _SET_ORDERS.get(target_id)
            if existing is None:
                existing = deque()
                _SET_ORDERS[target_id] = existing
            existing.append(key)
    _evict_oldest(target, limit)


def request_already_handled(store, chat_id, msg_id) -> bool:
    key = (chat_id, msg_id)
    if key in store.request_keys:
        return True
    _remember_key(store.request_keys, key, MAX_SEEN_MSG_KEYS)
    return False


async def safe_reply(event, text, attempts, recent_ids):
    if not text or not text.strip():
        text = "…"
    for _attempt in range(attempts):
        try:
            sent = await event.reply(text)
        except FloodWaitError as e:
            await asyncio.sleep(min(e.seconds, 30))
            continue
        except (RPCError, OSError, ValueError, TypeError):
            return None
        if sent:
            _remember_key(
                recent_ids, (getattr(event, "chat_id", None), sent.id), MAX_RECENT_IDS
            )
        return sent
    return None


_EDIT_BLOCK_UNTIL = 0.0


async def edit_text(client, chat_id, msg_id, text, attempts, logger=None):
    global _EDIT_BLOCK_UNTIL
    if not text or not text.strip():
        if logger is not None:
            logger.warning("edit_message пропущен: пустой текст")
        return False
    if time.monotonic() < _EDIT_BLOCK_UNTIL:
        return False
    last_error = ""
    for attempt in range(attempts):
        try:
            await client.edit_message(chat_id, msg_id, text)
            return True
        except FloodWaitError as e:
            last_error = f"FloodWait {e.seconds}s"
            if e.seconds > 5:
                _EDIT_BLOCK_UNTIL = time.monotonic() + min(e.seconds, 300)
                if logger is not None:
                    logger.warning(
                        "edit_message флуд-лимит: %ss, правки приостановлены",
                        e.seconds,
                    )
                return False
            if logger is not None:
                logger.warning(
                    "edit_message флуд-лимит: %ss, попытка %d/%d",
                    e.seconds,
                    attempt + 1,
                    attempts,
                )
            await asyncio.sleep(min(e.seconds, 30))
            continue
        except MessageNotModifiedError:
            return True
        except (RPCError, OSError, ValueError, TypeError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            if logger is not None:
                logger.warning("edit_message ошибка: %s", last_error)
            return False
    if logger is not None:
        logger.warning(
            "edit_message не удался после %d попыток: %s", attempts, last_error
        )
    return False


async def fetch_replied_message(message):
    try:
        if not message.is_reply:
            return None
        return await message.get_reply_message()
    except (RPCError, OSError, ValueError, TypeError, AttributeError):
        return None


async def fetch_replied_text(message):
    reply_msg = await fetch_replied_message(message)
    if reply_msg and reply_msg.message:
        return reply_msg.message.strip()
    return None


TASK_RUNNING = "running"
TASK_DONE = "done"
TASK_INTERRUPTED = "interrupted"
TASK_STOPPED = "stopped"
TASK_FAILED = "failed"

TASK_STATUSES = frozenset(
    {TASK_RUNNING, TASK_DONE, TASK_INTERRUPTED, TASK_STOPPED, TASK_FAILED}
)

TASK_LABELS = {
    TASK_RUNNING: "task_running",
    TASK_DONE: "task_done",
    TASK_INTERRUPTED: "task_interrupted",
    TASK_STOPPED: "task_stopped",
    TASK_FAILED: "task_failed",
}

TASK_SHORT_LABELS = {
    TASK_RUNNING: "task_running_short",
    TASK_DONE: "task_done_short",
    TASK_INTERRUPTED: "task_interrupted_short",
    TASK_STOPPED: "task_stopped_short",
    TASK_FAILED: "task_failed_short",
}


def task_state_label(task) -> str:
    if not task:
        return l10n.t("task_none")
    label = l10n.t(TASK_SHORT_LABELS.get(task["status"], str(task["status"])[:20]))
    if task["rounds"] or task["tools"]:
        return f"{label} ({task['rounds']} {l10n.t('task_rounds')}, {task['tools']} {l10n.t('task_calls')})"
    return label


TASK_PROMPT_CHARS = 800
TASK_REASON_CHARS = 200


def compose_prompt(prompt, replied_text, limit):
    if not replied_text:
        return prompt
    quoted = replied_text[: max(1, limit // 2)]
    if not prompt:
        return quoted
    header = l10n.t("quote_header", quoted=quoted)
    if len(header) >= limit:
        room = max(0, limit - len(l10n.t("quote_header", quoted="")))
        header = l10n.t("quote_header", quoted=replied_text[:room])
    return (header + prompt)[:limit]


def check_cooldown(
    chat_id,
    now,
    cooldown,
    last_chat_activity,
    cleanup_threshold=10000,
    cleanup_age=3600,
):
    if len(last_chat_activity) > cleanup_threshold:
        cutoff = now - cleanup_age
        for k in list(last_chat_activity):
            if k == chat_id:
                continue
            if last_chat_activity[k] < cutoff:
                del last_chat_activity[k]
    if cooldown > 0:
        last = last_chat_activity.get(chat_id)
        if last is not None and (now - last) < cooldown:
            return True
    last_chat_activity[chat_id] = now
    return False


def base_chat(chat_id):
    return chat_id[0] if isinstance(chat_id, tuple) else chat_id


def history_limit(chat_id, is_private, dm_limit, group_limit, unbounded=False):
    if unbounded:
        return None
    chat_id = base_chat(chat_id)
    private = chat_id > 0 if is_private is None else bool(is_private)
    return dm_limit if private else group_limit


def history_for(chat_history, chat_id, limit) -> deque:
    hist = chat_history.get(chat_id)
    if hist is not None and hist.maxlen == limit:
        return hist
    fresh = deque(hist if hist is not None else (), maxlen=limit)
    chat_history[chat_id] = fresh
    return fresh


def insert_interrupted_answer(chat_history, chat_id, limit, anchors, content):
    if not content or not content.strip() or not anchors:
        return False
    hist = history_for(chat_history, chat_id, limit)
    items = list(hist)
    index = None
    for position in range(len(items) - 1, -1, -1):
        item = items[position]
        if item.get("role") == "user" and item.get("content") in anchors:
            index = position
            break
    if index is None:
        if items and items[-1].get("role") == "assistant":
            return False
        hist.append({"role": "assistant", "content": content})
        return True
    if any(item.get("role") == "assistant" for item in items[index + 1 :]):
        return False
    hist.insert(index + 1, {"role": "assistant", "content": content})
    return True


HISTORY_CHAR_LIMIT = max(1000, _env_int("HISTORY_CHAR_LIMIT", 12000))


def trim_messages(messages, char_limit=None):
    limit = HISTORY_CHAR_LIMIT if char_limit is None else char_limit
    if limit <= 0:
        return list(messages)
    sized = []
    for item in messages:
        content = item.get("content", "")
        size = len(content) if isinstance(content, str) else 0
        sized.append((item, size))
    total = sum(size for _item, size in sized)
    if total <= limit:
        return [item for item, _size in sized]
    target = max(1, limit // 2)
    kept = []
    kept_total = 0
    for item, size in reversed(sized):
        if kept and kept_total + size > target:
            break
        kept.append(item)
        kept_total += size
    kept.reverse()
    return kept


def handle_command_state(
    command,
    chat_id,
    is_private,
    chat_history,
    model_overrides,
    dm_limit,
    group_limit,
    default_model,
    models_list,
    help_text,
) -> tuple[str, bool, bool] | None:
    cmd = command[0]
    if cmd == "clear":
        limit = history_limit(chat_id, is_private, dm_limit, group_limit)
        hist = history_for(chat_history, chat_id, limit)
        hist.clear()
        return (l10n.t("context_cleared"), False, True)
    if cmd == "model":
        val = command[1]
        if val:
            if models_list and val not in models_list:
                return (models_text(val, models_list), False, False)
            model_overrides[chat_id] = val
            return (l10n.t("model_set", model=val), True, False)
        current = model_overrides.get(chat_id, default_model)
        return (l10n.t("current_model", model=current), False, False)
    if cmd == "models":
        current = model_overrides.get(chat_id, default_model)
        return (models_text(current, models_list), False, False)
    if cmd == "help":
        return (help_text, False, False)
    return None


async def append_group_history(chat_id, content, chat_history, group_limit, ctx_lock):
    async with ctx_lock:
        hist = history_for(chat_history, chat_id, group_limit)
        hist.append({"role": "user", "content": content})


def make_stream_callbacks(
    prefix,
    render_fn,
    edit_text_fn,
    chat_id,
    edit_interval,
    tool_edit_interval=5.0,
    clean_fn=None,
):
    state = {
        "answer_parts": [],
        "last_edit": 0.0,
        "reasoning_parts": [],
        "tool_parts": [],
        "edit_id": None,
    }

    def render():
        answer = "".join(state["answer_parts"])
        if clean_fn is not None:
            answer = clean_fn(answer)
        return render_fn(
            prefix,
            state["reasoning_parts"],
            state["tool_parts"],
            answer,
        )

    async def _maybe_edit(min_interval=None):
        now = time.monotonic()
        wait = edit_interval
        if min_interval is not None:
            wait = max(edit_interval, min_interval)
        if state["edit_id"] is not None and (now - state["last_edit"]) >= wait:
            state["last_edit"] = now
            await edit_text_fn(chat_id, state["edit_id"], render())

    async def on_delta(part):
        state["answer_parts"].append(part)
        await _maybe_edit()

    async def on_reasoning(part):
        state["reasoning_parts"].append(part)
        await _maybe_edit()

    async def on_tool(name):
        state["tool_parts"].append(name)
        await _maybe_edit(tool_edit_interval)

    return state, render, on_delta, on_reasoning, on_tool


async def append_message_context(
    store,
    chat_id,
    msg_id,
    is_private,
    text,
    is_self,
    triggered,
    strip_trigger_fn,
    strip_role_fn,
    sender_label_fn,
    dm_limit,
    group_limit,
    save_history_fn,
    unbounded=False,
    with_label=True,
):
    if not is_private or text.strip() == "…":
        return
    key = (chat_id, msg_id)
    if key in store.seen_msg_keys:
        return
    _remember_key(store.seen_msg_keys, key, MAX_SEEN_MSG_KEYS)
    try:
        stripped = strip_trigger_fn(text, triggered) or text.strip()
        if is_self:
            role = "user"
            content = strip_role_fn(stripped)
        else:
            role = "user"
            if with_label:
                label = await sender_label_fn()
                content = f"{label}: {stripped}" if label else stripped
            else:
                content = stripped
        limit = history_limit(
            chat_id, is_private, dm_limit, group_limit, unbounded=unbounded
        )
        async with store.ctx_lock:
            hist = history_for(store.chat_history, chat_id, limit)
            if not (
                role == "assistant"
                and hist
                and hist[-1].get("role") == "assistant"
                and hist[-1].get("content") == content
            ):
                hist.append({"role": role, "content": content})
    except BaseException:
        store.seen_msg_keys.discard(key)
        raise
    save_history_fn()


async def prepare_messages(
    store, chat_id, dm_limit, group_limit, system_fn, is_private=None, unbounded=False
):
    limit = history_limit(
        chat_id, is_private, dm_limit, group_limit, unbounded=unbounded
    )
    async with store.ctx_lock:
        hist = list(history_for(store.chat_history, chat_id, limit))
    return [{"role": "system", "content": system_fn(chat_id)}, *trim_messages(hist)]


def is_own_cancellation() -> bool:
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


CANCEL_NEW_REQUEST = "new_request"
CANCEL_MODE_OFF = "mode_off"
CANCEL_SHUTDOWN = "shutdown"

# Сколько секунд при остановке ждём завершения активных запросов, прежде чем
# оборвать их. Авторелоад (перезапуск при обновлении кода) тогда не убивает
# запрос на середине, если он успевает завершиться.
SHUTDOWN_GRACE = max(0.0, _env_float("SHUTDOWN_GRACE", 5.0))


async def _run_after(coro, previous):
    pending = {task for task in previous if not task.done()}
    while pending:
        _done, pending = await asyncio.wait(pending)
    return await coro


class SessionRegistry:
    def __init__(self):
        self._slots: dict[Any, dict[str, Any]] = {}
        self._draining: set[Any] = set()
        self._reasons: dict[int, str] = {}

    def _live(self, chat_id) -> list[Any]:
        slot = self._slots.get(chat_id)
        if slot is None:
            return []
        return [task for task in slot["tasks"] if not task.done()]

    def _owner_live(self, slot, live) -> bool:
        scopes = slot["scopes"]
        return any(scopes.get(id(task)) == "owner" for task in live)

    def _drop(self, chat_id, task, coro) -> None:
        self._draining.discard(task)
        self._reasons.pop(id(task), None)
        slot = self._slots.get(chat_id)
        if slot is not None:
            slot["scopes"].pop(id(task), None)
            if task in slot["tasks"]:
                slot["tasks"].remove(task)
            if not slot["tasks"] and self._slots.get(chat_id) is slot:
                del self._slots[chat_id]
        with contextlib.suppress(Exception):
            coro.close()

    def _watcher(self, chat_id, coro):
        def _on_done(task) -> None:
            self._drop(chat_id, task, coro)

        return _on_done

    def start(self, chat_id, coro, logger=None, scope="other"):
        live = self._live(chat_id)
        slot = self._slots.get(chat_id)
        if not live:
            task = asyncio.ensure_future(coro)
        elif scope != "owner" and slot is not None and self._owner_live(slot, live):
            if logger is not None:
                logger.info(
                    "Запрос в чате %s ждёт завершения работы владельца", chat_id
                )
            task = asyncio.ensure_future(_run_after(coro, live))
        else:
            self.cancel(chat_id, reason=CANCEL_NEW_REQUEST, logger=logger)
            slot = None
            task = asyncio.ensure_future(coro)
        if slot is None:
            slot = {"tasks": [], "scopes": {}}
            self._slots[chat_id] = slot
        slot["tasks"].append(task)
        slot["scopes"][id(task)] = scope
        task.add_done_callback(self._watcher(chat_id, coro))
        return task

    def cancel(self, chat_id, reason="", logger=None) -> bool:
        slot = self._slots.pop(chat_id, None)
        if slot is None:
            return False
        stopped = False
        for task in list(slot["tasks"]):
            if task.done():
                continue
            self._draining.add(task)
            self._reasons[id(task)] = reason or ""
            task.cancel()
            stopped = True
        if stopped and logger is not None:
            logger.info("Прерван запрос в чате %s: %s", chat_id, reason or "причина")
        return stopped

    def reason(self, task=None) -> str:
        if task is None:
            task = asyncio.current_task()
        if task is None:
            return ""
        return self._reasons.get(id(task), "")

    def cancel_all(self, reason=CANCEL_SHUTDOWN, logger=None) -> int:
        stopped = 0
        for chat_id in list(self._slots):
            if self.cancel(chat_id, reason=reason, logger=logger):
                stopped += 1
        return stopped

    async def drain(self, timeout=DRAIN_TIMEOUT) -> None:
        tasks = [task for task in self._draining if not task.done()]
        if not tasks:
            return
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True), timeout
            )

    async def wait_running(self, timeout: float) -> None:
        """Дать активным запросам завершиться самим (мягкое выключение)."""
        tasks = [
            task
            for slot in list(self._slots.values())
            for task in list(slot["tasks"])
            if not task.done()
        ]
        if not tasks or timeout <= 0:
            return
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await asyncio.wait(tasks, timeout=timeout)

    def is_running(self, chat_id) -> bool:
        return bool(self._live(chat_id))

    def running_chats(self) -> int:
        return sum(
            1
            for slot in list(self._slots.values())
            if any(not task.done() for task in slot["tasks"])
        )


class TaskJournal:
    def __init__(self, save=None, limit: int = 40):
        self._save = save
        self._limit = max(1, limit)
        self._lock = threading.Lock()
        self._tasks: dict[int, dict[str, Any]] = {}
        self._seq = 0

    def _persist(self) -> None:
        if self._save is not None:
            self._save()

    def begin(self, chat_id, prompt, model="", autonomous=False, owner=False):
        with self._lock:
            self._seq += 1
            token = self._seq
        record = {
            "token": token,
            "prompt": str(prompt or "")[:TASK_PROMPT_CHARS],
            "model": str(model or "")[:80],
            "autonomous": bool(autonomous),
            "owner": bool(owner),
            "status": TASK_RUNNING,
            "reason": "",
            "rounds": 0,
            "tools": 0,
            "started": time.time(),
            "updated": time.time(),
        }
        with self._lock:
            self._tasks[chat_id] = record
            self._trim()
        self._persist()
        return record

    def progress(self, chat_id, persist: bool = False, token=None, **fields) -> None:
        with self._lock:
            record = self._tasks.get(chat_id)
            if record is None:
                return
            if token is not None and record.get("token") != token:
                return
            for key, value in fields.items():
                if key in record:
                    record[key] = value
            record["updated"] = time.time()
        if persist:
            self._persist()

    def finish(self, chat_id, status, reason="", token=None, **fields):
        with self._lock:
            record = self._tasks.get(chat_id)
            if record is None:
                return None
            if token is not None and record.get("token") != token:
                return None
            record["status"] = status
            record["reason"] = str(reason or "")[:TASK_REASON_CHARS]
            for key, value in fields.items():
                if key in record:
                    record[key] = value
            record["updated"] = time.time()
            snapshot = dict(record)
        self._persist()
        return snapshot

    def get(self, chat_id):
        with self._lock:
            record = self._tasks.get(chat_id)
            return dict(record) if record else None

    def recent(self, limit: int = 5):
        with self._lock:
            items = sorted(
                self._tasks.values(), key=lambda r: r["updated"], reverse=True
            )
        return [dict(item) for item in items[: max(1, limit)]]

    def _trim(self) -> None:
        overflow = len(self._tasks) - self._limit
        if overflow <= 0:
            return
        ordered = sorted(self._tasks.items(), key=lambda kv: kv[1]["updated"])
        for chat_id, record in ordered:
            if len(self._tasks) <= self._limit:
                return
            if record["status"] == TASK_RUNNING:
                continue
            self._tasks.pop(chat_id, None)
        ordered = sorted(self._tasks.items(), key=lambda kv: kv[1]["updated"])
        for chat_id, _record in ordered[: len(self._tasks) - self._limit]:
            self._tasks.pop(chat_id, None)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                str(chat_id): dict(record) for chat_id, record in self._tasks.items()
            }

    def restore(self, data) -> int:
        restored = 0
        now = time.time()
        rows: list[tuple[Any, Any]] = []
        if isinstance(data, dict):
            rows = list(data.items())
        elif isinstance(data, list):
            rows = [(row.get("chat_id"), row) for row in data if isinstance(row, dict)]
        with self._lock:
            self._tasks.clear()
            for chat_id, record in rows:
                clean = _clean_task_record(record)
                if clean is None:
                    continue
                if clean["status"] == TASK_RUNNING:
                    clean["status"] = TASK_INTERRUPTED
                    clean["reason"] = l10n.t("task_reason_restarted")
                    clean["updated"] = now
                try:
                    key = int(chat_id)
                except (TypeError, ValueError):
                    continue
                self._tasks[key] = clean
                restored += 1
            self._seq = max(
                (int(item.get("token") or 0) for item in self._tasks.values()),
                default=0,
            )
            self._trim()
        return restored

    def report(self, chat_id) -> str:
        record = self.get(chat_id)
        if record is None:
            return l10n.t("no_tasks_chat")
        return _task_report(record)


def _safe_int(value, default: int = 0) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _safe_float(value, default: float = 0.0) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(result):
        return default
    return result


def _clean_task_record(record) -> dict[str, Any] | None:
    if not isinstance(record, dict):
        return None
    status = str(record.get("status", ""))[:20]
    if status not in TASK_STATUSES:
        return None
    clean = {
        "token": _safe_int(record.get("token")),
        "prompt": str(record.get("prompt", ""))[:TASK_PROMPT_CHARS],
        "model": str(record.get("model", ""))[:80],
        "autonomous": bool(record.get("autonomous", False)),
        "owner": bool(record.get("owner", False)),
        "status": status,
        "reason": str(record.get("reason", ""))[:TASK_REASON_CHARS],
        "rounds": _safe_int(record.get("rounds")),
        "tools": _safe_int(record.get("tools")),
        "started": _safe_float(record.get("started")),
        "updated": _safe_float(record.get("updated")),
    }
    return clean


def _task_report(record) -> str:
    started = _fmt_time(record["started"])
    updated = _fmt_time(record["updated"])
    flags = "".join(
        (
            f" - {l10n.t('autonomous_label')}" if record.get("autonomous") else "",
            (
                f" - {l10n.t('prompt_owner_only').rstrip('.')}"
                if record.get("owner")
                else ""
            ),
        )
    )
    status = str(record["status"])
    status_label = l10n.t(TASK_LABELS.get(status, status))
    lines = [
        f"{l10n.t('task_prompt_label')}: {status_label}",
        f"{l10n.t('task_model_label')}: {record['model'] or '?'}{flags}",
        f"{l10n.t('task_started_label')}: {started} - {l10n.t('task_updated_label')}: {updated}",
        f"{l10n.t('task_rounds').capitalize()}: {record['rounds']} - {l10n.t('task_calls')}: {record['tools']}",
    ]
    if record["reason"]:
        lines.append(f"{l10n.t('task_reason_label')}: {record['reason']}")
    if record["prompt"]:
        lines.append(f"{l10n.t('task_text_label')}: {record['prompt']}")
    return "\n".join(lines)


def _fmt_time(value) -> str:
    if not value:
        return "?"
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(value))
    except (OSError, OverflowError, ValueError):
        return "?"


async def stream_answer(
    store,
    *,
    event,
    chat_id,
    is_self,
    messages,
    model,
    prefix,
    self_edit_id,
    render_fn,
    edit_fn,
    reply_fn,
    action,
    stream_fn,
    tool_client=None,
    tools=None,
    edit_interval=1.0,
    owner_id=None,
    logger=None,
    stats=None,
    delivery=None,
    progress_fn=None,
    reasoning_effort=None,
    cancel_reason_fn=None,
    background_done_fn=None,
):
    import userbot as userbot_module

    unrestricted = (
        owner_id is not None and owner_id in userbot_module.OWNER_IDS
    )
    jailbreak_on = unrestricted and userbot_module.jailbreak_active(chat_id)
    state, render, on_delta, on_reasoning, on_tool = make_stream_callbacks(
        prefix,
        render_fn,
        edit_fn,
        chat_id,
        edit_interval,
        clean_fn=lambda text: userbot_module.strip_model_echo(text, model),
    )

    def reset_answer():
        state["answer_parts"].clear()
        state["last_edit"] = 0.0

    placeholder_id = None
    if self_edit_id is not None:
        state["edit_id"] = self_edit_id
    error = None
    result = None
    delivered = False
    caught = (*STREAM_ERRORS, userbot_module.OpenAIError, RPCError)

    async def deliver(text) -> bool:
        nonlocal delivered
        if state["edit_id"] is not None:
            edited = await edit_fn(chat_id, state["edit_id"], text, logger=logger)
            delivered = bool(edited)
            if not edited:
                if logger is not None:
                    logger.warning(
                        "финальный edit не удался, отправляю ответ новым сообщением"
                    )
                fallback = text
                if is_self and prefix and fallback.startswith(prefix):
                    fallback = fallback[len(prefix) :].strip()
                delivered = bool(await reply_fn(event, fallback or text))
        elif not is_self:
            delivered = bool(await reply_fn(event, text))
        return delivered

    try:
        try:
            async with action:
                if not is_self:
                    placeholder = await reply_fn(event, "…")
                    if placeholder:
                        placeholder_id = placeholder.id
                        state["edit_id"] = placeholder.id
                        store.recent_reply_ids.add((chat_id, placeholder.id))
                result = await stream_fn(
                    messages,
                    model,
                    chat_id,
                    on_delta,
                    on_reasoning,
                    on_tool,
                    client_override=tool_client,
                    tools=tools,
                    sanitize_tools=userbot_module.SANITIZE_ENABLED,
                    unrestricted=unrestricted,
                    jailbreak_on=jailbreak_on,
                    stats=stats,
                    on_progress=progress_fn,
                    reasoning_effort=reasoning_effort,
                    background_done_fn=background_done_fn,
                    on_reset=reset_answer,
                )
        except caught as exc:
            error = exc
        except asyncio.CancelledError:
            partial = userbot_module.strip_model_echo(
                "".join(state["answer_parts"]), model
            )
            reason = ""
            if cancel_reason_fn is not None:
                with contextlib.suppress(Exception):
                    reason = cancel_reason_fn() or ""
            task = asyncio.current_task()
            requested = task is not None and task.cancelling() > 0
            notice = (
                l10n.t("interrupted_notice")
                if reason == CANCEL_NEW_REQUEST
                else l10n.t("interrupted_stop_notice")
            )
            text = _final_text(state, render, partial, None, prefix=prefix)
            if text.strip() in ("", "…", l10n.t("empty_answer")):
                text = notice
            else:
                text = f"{text}\n\n{notice}"
            if delivery is not None:
                delivery["partial"] = partial
                delivery["notice"] = notice
            if logger is not None:
                if requested or reason:
                    logger.info(
                        "Ответ в чате %s прерван (причина: %s)", chat_id, reason or "?"
                    )
                else:
                    logger.warning(
                        "Ответ в чате %s прерван ложной отменой "
                        "(CancelledError без отмены задачи)",
                        chat_id,
                    )
            with contextlib.suppress(BaseException):
                await asyncio.shield(deliver(text))
            raise
        full_answer = result or "".join(state["answer_parts"])
        full_answer = userbot_module.strip_model_echo(full_answer, model)
        error_detail = (
            _format_error_for_user(error)
            if isinstance(error, userbot_module.OpenAIError)
            else ""
        )
        await deliver(
            _final_text(
                state,
                render,
                full_answer,
                error,
                error_detail=error_detail,
                prefix=prefix,
            )
        )
    finally:
        if placeholder_id is not None:
            store.recent_reply_ids.discard((chat_id, placeholder_id))
    if error is not None:
        if delivery is not None:
            delivery["delivered"] = delivered
        raise error
    return full_answer


def _final_text(state, render, full_answer, error, error_detail="", prefix=""):
    final_text = render()
    stripped = final_text.strip()
    if stripped and stripped not in ("…", prefix.strip()):
        text = final_text
    elif full_answer.strip():
        text = full_answer
    elif error is not None:
        text = l10n.t("error_notice")
    else:
        text = l10n.t("empty_answer")
    if error is not None and text != l10n.t("error_notice"):
        text = f"{text}\n\n{l10n.t('error_notice')}"
    if error_detail:
        text = f"{text}\n\n{error_detail}"
    return text


def _format_error_for_user(error) -> str:
    detail = getattr(error, "message", None) or str(error)
    detail = " ".join(str(detail).split())
    detail = re.sub(r"(?i)\bbearer\s+\S+", "Bearer [redacted]", detail)
    detail = re.sub(
        r"(?i)\b((?:api[_ -]?key|access[_ -]?token|authorization|password|secret)\s*[:=]\s*)[^\s,;]+",
        r"\1[redacted]",
        detail,
    )
    detail = re.sub(
        r"(?i)\b(?:sk|rk|pk|sess|ghp|gho|github_pat|xox[baprs])[-_][A-Za-z0-9_-]{8,}\b",
        "[redacted]",
        detail,
    )
    label = type(error).__name__
    if detail and detail != label:
        detail = f"{label}: {detail}"
    elif not detail:
        detail = label
    return detail[:500]
