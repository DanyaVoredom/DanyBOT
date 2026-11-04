import asyncio
import contextlib
import hashlib
import logging
import re
import socket
import time
from collections import deque
from types import SimpleNamespace
from typing import Any

from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InputMediaDocument,
    InputTextMessageContent,
    Message,
)
from aiogram.utils.token import TokenValidationError
from aiohttp.abc import AbstractResolver, ResolveResult
from aiohttp.resolver import DefaultResolver
from telethon.errors import FloodWaitError, RPCError

import core
import l10n
import proxies
import storage
import tools as tools_module
import userbot

logger = logging.getLogger("danybot.bot")

handle_bot_commands = core.handle_bot_commands

STATE_FILE = "bot_state"
HISTORY_FILE = "bot_history"
CALLBACK_MAX_BYTES = 64
TYPING_INTERVAL = 4.0
TYPING_ATTEMPTS = 3
CONNECT_TIMEOUT = 25
POLL_TIMEOUT = 30
HTTP_TIMEOUT = max(60, userbot._env_int("BOT_HTTP_TIMEOUT", 300))
PROXY_SCHEMES = {"socks5": "socks5", "socks4": "socks4", "http": "http"}

model_overrides: dict[int, str] = {}
autonomous_chats: set[int] = set()
ignored_chats: set[int] = set()
messages_chats: set[int] = set()
reasoning_shown: set[int] = set()
tools_shown: set[int] = set()
reasoning_off: set[int] = set()
reasoning_on: set[int] = set()
jailbreak_disabled: set[int] = set()
jailbreak_on: set[int] = set()
reasoning_efforts: dict[int, str] = {}
business_connections: dict[str, int] = {}
threads: dict[int, dict[int, dict]] = {}
active_threads: dict[int, int] = {}
thread_seq: int = 0

INLINE_MAX_LEN = userbot.INLINE_MAX_LEN
INLINE_CACHE_TIME = userbot.INLINE_CACHE_TIME
INLINE_RESULT_CHARS = 4000

chat_history: dict[int, deque] = {}
ctx_lock = asyncio.Lock()
recent_reply_ids: set[tuple[int, int]] = set()
seen_msg_keys: set[tuple[int, int]] = set()
request_keys: set[tuple[int, int]] = set()
last_chat_activity: dict[int, float] = {}

STORE: core.ModeStore = core.ModeStore(globals())
SESSIONS = core.SessionRegistry()
TASKS = core.TaskJournal(lambda: save_state())

bot_username = ""
bot_id = 0


async def _tg_call(awaitable):
    try:
        return await awaitable
    except TelegramRetryAfter as exc:
        raise FloodWaitError(None, capture=max(1, int(exc.retry_after))) from exc
    except TelegramNetworkError as exc:
        raise OSError(str(exc)) from exc
    except TelegramAPIError as exc:
        raise RPCError(request=None, message=str(exc)) from exc


def _sender_id(message) -> int:
    user = getattr(message, "from_user", None)
    if user is None:
        return 0
    return int(user.id)


async def _sender_is_bot(event) -> bool:
    user = getattr(getattr(event, "message", event), "from_user", None)
    if user is None:
        return False
    return bool(getattr(user, "is_bot", False))


def _chat_ref(key) -> int | str:
    if isinstance(key, int):
        return key
    text = str(key).strip()
    if text.lstrip("-").isdigit():
        return int(text)
    return text


def _entity_view(view) -> SimpleNamespace:
    return SimpleNamespace(
        id=getattr(view, "id", None),
        title=getattr(view, "title", None),
        username=getattr(view, "username", None),
        first_name=getattr(view, "first_name", "") or "",
        last_name=getattr(view, "last_name", "") or "",
    )


def _menu_commands(lang: str | None = None) -> list[BotCommand]:
    return [
        BotCommand(command="help", description=l10n.t("cmd_help", lang)),
        BotCommand(command="settings", description=l10n.t("cmd_settings", lang)),
        BotCommand(command="lang", description=l10n.t("cmd_lang", lang)),
        BotCommand(command="new", description=l10n.t("cmd_new", lang)),
        BotCommand(command="chats", description=l10n.t("cmd_chats", lang)),
        BotCommand(command="switch", description=l10n.t("cmd_switch", lang)),
        BotCommand(command="kill", description=l10n.t("cmd_kill", lang)),
        BotCommand(command="tasks", description=l10n.t("cmd_tasks", lang)),
        BotCommand(command="clear", description=l10n.t("cmd_clear", lang)),
        BotCommand(command="model", description=l10n.t("cmd_model", lang)),
        BotCommand(command="models", description=l10n.t("cmd_models", lang)),
        BotCommand(command="autonomous", description=l10n.t("cmd_autonomous", lang)),
        BotCommand(command="reasoning", description=l10n.t("cmd_reasoning", lang)),
        BotCommand(command="reasoning_api", description=l10n.t("cmd_reasoning_api", lang)),
        BotCommand(command="effort", description=l10n.t("cmd_effort", lang)),
        BotCommand(command="tools", description=l10n.t("cmd_tools", lang)),
        BotCommand(command="prompt", description=l10n.t("cmd_prompt", lang)),
        BotCommand(command="compact", description=l10n.t("cmd_compact", lang)),
        BotCommand(command="jailbreak", description=l10n.t("cmd_jailbreak", lang)),
        BotCommand(command="ignore", description=l10n.t("cmd_ignore", lang)),
        BotCommand(command="unignore", description=l10n.t("cmd_unignore", lang)),
        BotCommand(command="messages", description=l10n.t("cmd_messages", lang)),
    ]


LANG_NAMES = l10n.LANG_NAMES

LANG_MENU_LIMIT = 12


def _lang_rows() -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    pair: list[InlineKeyboardButton] = []
    codes = list(LANG_NAMES)[:LANG_MENU_LIMIT]
    for code in codes:
        pair.append(
            InlineKeyboardButton(text=LANG_NAMES[code], callback_data=f"lang:{code}")
        )
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)
    rows.append(
        [InlineKeyboardButton(text=l10n.t("lang_auto"), callback_data="lang:auto")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


class TypingAction:
    def __init__(self, bot, chat_id, action_name, interval=TYPING_INTERVAL):
        self._bot = bot
        self._chat_id = chat_id
        self._action = action_name
        self._interval = interval
        self._task = None

    async def __aenter__(self):
        self._task = asyncio.create_task(self._loop())
        return self

    async def __aexit__(self, *_args) -> bool:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return False

    async def _loop(self) -> None:
        failures = 0
        while True:
            try:
                await _tg_call(self._bot.send_chat_action(self._chat_id, self._action))
                failures = 0
            except (RPCError, OSError, ValueError, TypeError) as exc:
                failures += 1
                logger.debug("Индикатор набора не отправлен: %r", exc)
                if failures >= TYPING_ATTEMPTS:
                    return
            await asyncio.sleep(self._interval)


class SentMessage:
    def __init__(self, message):
        self.id = message.message_id
        self.message = message


class BotMessage:
    def __init__(self, message):
        self._message = message

    @property
    def id(self) -> int:
        return self._message.message_id

    @property
    def message(self) -> str | None:
        return self._message.text

    @property
    def caption(self) -> str:
        return self._message.caption or ""

    @property
    def document(self):
        return self._message.document

    @property
    def out(self) -> bool:
        return False

    @property
    def from_user(self):
        return getattr(self._message, "from_user", None)

    @property
    def sender_id(self) -> int:
        return _sender_id(self._message)

    @property
    def is_reply(self) -> bool:
        return self._message.reply_to_message is not None

    @property
    def business_connection_id(self):
        return getattr(self._message, "business_connection_id", None)

    async def download_document(self) -> bytes | None:
        document = self._message.document
        if document is None:
            return None
        try:
            buffer = await _tg_call(self._message.bot.download(document))
        except (
            TelegramAPIError,
            TelegramNetworkError,
            RPCError,
            OSError,
            ValueError,
            TypeError,
        ):
            return None
        if buffer is None:
            return None
        try:
            return buffer.read()
        finally:
            with contextlib.suppress(Exception):
                buffer.close()

    async def get_reply_message(self):
        replied = self._message.reply_to_message
        if replied is None:
            return None
        return BotMessage(replied)


class BotEvent:
    def __init__(self, message):
        self._message = message
        self.message = BotMessage(message)
        self.chat_id = message.chat.id
        self.sender_id = _sender_id(message)
        self.from_user = getattr(message, "from_user", None)
        self.is_private = getattr(message.chat, "type", "") == "private"

    async def reply(self, text, buttons=None):
        sent = await _tg_call(self._message.answer(text, reply_markup=buttons))
        return SentMessage(sent)

    async def get_sender(self):
        return self._message.from_user


class BotCallbackEvent:
    def __init__(self, query: CallbackQuery):
        self._query = query
        self.data = query.data
        self.from_user = query.from_user
        message = query.message
        self.chat_id = message.chat.id if message is not None else None
        self.is_private = (
            getattr(getattr(message, "chat", None), "type", "") == "private"
            if message is not None
            else False
        )
        self.sender_id = _sender_id(query)

    async def answer(self, text=None, alert=False) -> None:
        await _tg_call(self._query.answer(text=text, show_alert=alert))

    async def edit(self, text, buttons=None) -> None:
        message = self._query.message
        if not isinstance(message, Message):
            return
        await _tg_call(message.edit_text(text=text, reply_markup=buttons))

    async def reply(self, text, buttons=None):
        message = self._query.message
        if not isinstance(message, Message):
            return None
        sent = await _tg_call(message.answer(text, reply_markup=buttons))
        return SentMessage(sent)


class BotInlineEvent:
    def __init__(self, query: InlineQuery):
        self._query = query
        self.id = query.id
        self.query = query.query or ""
        self.from_user = query.from_user
        self.sender_id = _sender_id(query)


class BotBusinessConnection:
    def __init__(self, connection) -> None:
        self.id = getattr(connection, "id", "")
        self.user = getattr(connection, "user", None)
        self.user_chat_id = getattr(connection, "user_chat_id", None)
        self.is_enabled = bool(getattr(connection, "is_enabled", False))


class BotClient:
    def __init__(self, bot):
        self.bot = bot

    async def resolve(self):
        return await self.bot.get_me()

    async def set_commands(self) -> None:
        try:
            for lang in l10n.SUPPORTED_LANGS:
                try:
                    await _tg_call(
                        self.bot.set_my_commands(
                            _menu_commands(lang), language_code=lang
                        )
                    )
                except (RPCError, OSError, ValueError, TypeError):
                    continue
            await _tg_call(self.bot.set_my_commands(_menu_commands()))
        except (RPCError, OSError, ValueError, TypeError) as exc:
            logger.warning("Не удалось задать меню команд: %s", exc)

    async def poll(self) -> None:
        await build_dispatcher().start_polling(
            self.bot,
            polling_timeout=POLL_TIMEOUT,
            handle_signals=False,
            close_bot_session=False,
        )

    async def edit_message(self, chat_id, msg_id, text):
        return await _tg_call(
            self.bot.edit_message_text(text=text, chat_id=chat_id, message_id=msg_id)
        )

    async def answer_inline(self, inline_query_id, results, cache_time=1):
        return await _tg_call(
            self.bot.answer_inline_query(
                inline_query_id=inline_query_id,
                results=results,
                cache_time=cache_time,
                is_personal=True,
            )
        )

    def action(self, chat_id, action_name="typing") -> TypingAction:
        return TypingAction(self.bot, chat_id, action_name)

    async def get_me(self) -> SimpleNamespace:
        me = await _tg_call(self.bot.get_me())
        return _entity_view(me)

    async def get_entity(self, key) -> SimpleNamespace:
        entity = _entity_view(await _tg_call(self.bot.get_chat(_chat_ref(key))))
        try:
            entity.participants_count = await _tg_call(
                self.bot.get_chat_member_count(entity.id)
            )
        except (RPCError, OSError, ValueError, TypeError):
            entity.participants_count = None
        return entity

    async def send_file(self, chat_id, files, caption=None):
        target = _chat_ref(chat_id)
        if isinstance(files, (str, bytes)) or hasattr(files, "read"):
            items = [files]
        else:
            items = list(files)
        if len(items) == 1:
            return await _tg_call(
                self.bot.send_document(
                    chat_id=target,
                    document=FSInputFile(str(items[0])),
                    caption=caption or None,
                )
            )
        media = [
            InputMediaDocument(
                media=FSInputFile(str(item)),
                caption=caption or None if index == 0 else None,
            )
            for index, item in enumerate(items)
        ]
        return await _tg_call(self.bot.send_media_group(chat_id=target, media=media))

    async def close(self) -> None:
        with contextlib.suppress(Exception):
            await self.bot.session.close()


bot_client: BotClient | None = None
START_TIME = time.monotonic()


def _bot_stats(chat_id):
    return {
        "uptime_seconds": round(time.monotonic() - START_TIME, 1),
        "context_messages": len(chat_history.get(chat_id, deque())),
        "model": model_overrides.get(chat_id, userbot.DANYAPI_MODEL),
    }


def get_bot_client() -> BotClient:
    global bot_client
    if bot_client is None:
        bot_client = BotClient(Bot(token=userbot.BOT_TOKEN, session=_session_for(None)))
    return bot_client


def build_dispatcher() -> Dispatcher:
    dispatcher = Dispatcher()

    async def on_message(message: Message) -> None:
        await handler(BotEvent(message))

    async def on_callback(query: CallbackQuery) -> None:
        await callback_handler(BotCallbackEvent(query))

    async def on_inline(query: InlineQuery) -> None:
        await inline_handler(BotInlineEvent(query))

    async def on_business_connection(connection) -> None:
        await business_connection_handler(BotBusinessConnection(connection))

    dispatcher.message.register(on_message)
    dispatcher.callback_query.register(on_callback)
    if userbot.INLINE_MODE:
        dispatcher.inline_query.register(on_inline)
    if userbot.BUSINESS_MODE:
        dispatcher.business_message.register(on_message)
        dispatcher.business_connection.register(on_business_connection)
    return dispatcher


def _proxy_url(proxy) -> str | None:
    item = proxies.telethon_to_item(proxy)
    if item is None:
        return None
    protocol, host, port = item
    return f"{PROXY_SCHEMES.get(protocol.lower(), 'socks5')}://{host}:{port}"


class _PinnedResolver(AbstractResolver):
    def __init__(self, host: str, address: str) -> None:
        self._host = host.strip().lower()
        self._address = address.strip()
        self._default: AbstractResolver | None = None

    def _fallback(self) -> AbstractResolver:
        if self._default is None:
            self._default = DefaultResolver()
        return self._default

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[ResolveResult]:
        if host.rstrip(".").lower() == self._host and family != socket.AF_INET6:
            return [
                {
                    "hostname": host,
                    "host": self._address,
                    "port": port,
                    "family": socket.AF_INET,
                    "proto": socket.IPPROTO_TCP,
                    "flags": socket.AI_NUMERICHOST | socket.AI_NUMERICSERV,
                }
            ]
        return await self._fallback().resolve(host, port, family)

    async def close(self) -> None:
        if self._default is not None:
            await self._default.close()
            self._default = None


def _session_for(proxy, dc=None, address=""):
    url = _proxy_url(proxy)
    kwargs: dict[str, Any] = {"proxy": url} if url else {}
    base = core.dc_api_url(dc)
    if base:
        kwargs["api"] = TelegramAPIServer.from_base(base)
    kwargs["timeout"] = HTTP_TIMEOUT
    session = AiohttpSession(**kwargs)
    pin = address or core.dc_api_pin(dc)
    connector_init = getattr(session, "_connector_init", None)
    if pin and isinstance(connector_init, dict):
        connector_init["resolver"] = _PinnedResolver(core.API_HOST, pin)
    elif pin:
        logger.debug("Сессия aiogram не поддерживает фиксацию адреса ДЦ")
    return session


def _connect(proxy, dc=None, address="") -> BotClient:
    return BotClient(
        Bot(token=userbot.BOT_TOKEN, session=_session_for(proxy, dc, address))
    )


_MENTION_RX = None
_MENTION_USER = ""


def _mention_re():
    global _MENTION_RX, _MENTION_USER
    if not bot_username:
        return None
    if bot_username != _MENTION_USER:
        _MENTION_USER = bot_username
        _MENTION_RX = re.compile(r"@" + re.escape(bot_username) + r"\b", re.IGNORECASE)
    return _MENTION_RX


def _is_mentioned(text):
    rx = _mention_re()
    return bool(rx and rx.search(text))


def _strip_mention(text):
    rx = _mention_re()
    if rx:
        return rx.sub("", text, count=1).strip()
    return text


NO_TEXT_TRIGGER = False


def _strip_trigger(text, triggered):
    return text.strip()


def load_state():
    core.load_state_into(STORE, STATE_FILE, logger, journal=TASKS)


def save_state():
    core.save_state_from(STORE, STATE_FILE, logger, journal=TASKS)


def load_history():
    core.load_history_into(
        STORE,
        HISTORY_FILE,
        userbot.DM_HISTORY_LIMIT,
        userbot.GROUP_HISTORY_LIMIT,
        logger,
    )


def save_history():
    core.save_history_from(STORE, HISTORY_FILE, logger)


HISTORY_SAVER = core.AsyncSaver(save_history, delay=0.5, logger=logger)


def is_autonomous(chat_id):
    return chat_id in autonomous_chats


def _thread_name(chat_id):
    tid = active_threads.get(chat_id, 0)
    if not tid:
        return ""
    return core.thread_label(threads, chat_id, tid)


def _task_key(chat_id):
    tid = active_threads.get(chat_id, 0)
    return core.thread_key(chat_id, tid), tid


def _threads_report(chat_id):
    items = threads.get(chat_id) or {}
    active = active_threads.get(chat_id, 0)
    lines = [l10n.t("thread_list_title")]
    if not items:
        lines.append(l10n.t("thread_list_empty"))
        return "\n".join(lines)
    for tid in sorted(items):
        name = core.thread_label(threads, chat_id, tid)
        mark = l10n.t("thread_active_mark") if tid == active else ""
        lines.append(f"{tid}. {name}{mark}")
    return "\n".join(lines)


def autonomous_active_for(sender_id, chat_id):
    return chat_id > 0 and chat_id in autonomous_chats and sender_id in userbot.OWNER_IDS


async def _toggle(chat_id, target) -> None:
    async with ctx_lock:
        if chat_id in target:
            target.discard(chat_id)
        else:
            target.add(chat_id)


async def safe_reply(event, text):
    return await core.safe_reply(event, text, userbot.REPLY_ATTEMPTS, recent_reply_ids)


async def _send_lang_menu(event) -> None:
    try:
        await event.reply(l10n.t("lang_pick_title"), buttons=_lang_rows())
    except (RPCError, OSError, ValueError, TypeError):
        logger.exception("Бот: не удалось отправить выбор языка")


async def edit_text(chat_id, msg_id, text, logger=None):
    return await core.edit_text(
        get_bot_client(), chat_id, msg_id, text, userbot.REPLY_ATTEMPTS, logger
    )


async def _send_to_chat(chat_id, text):
    return await _tg_call(
        get_bot_client().bot.send_message(chat_id=_chat_ref(chat_id), text=text)
    )


class _ResumeEvent:
    def __init__(self, chat_id):
        self.chat_id = chat_id

    async def reply(self, text):
        return SentMessage(await _send_to_chat(self.chat_id, text))


def _make_background_done(sender_id):
    async def _done(chat_id, text):
        await _background_deliver(chat_id, text, sender_id)

    return _done


async def _background_deliver(chat_id, text, sender_id) -> None:
    try:
        await _send_to_chat(chat_id, text)
    except (RPCError, OSError, ValueError, TypeError) as exc:
        logger.warning(
            "Бот: не удалось отправить уведомление о фоновых задачах в %s: %r",
            chat_id,
            exc,
        )
        return
    autonomous = autonomous_active_for(sender_id, chat_id)
    limit = core.history_limit(
        chat_id,
        True,
        userbot.DM_HISTORY_LIMIT,
        userbot.GROUP_HISTORY_LIMIT,
        unbounded=autonomous,
    )
    async with ctx_lock:
        hist = core.history_for(chat_history, chat_id, limit)
        hist.append({"role": "user", "content": text})
    HISTORY_SAVER.mark_dirty()
    if not userbot.background_chain_take(chat_id):
        logger.warning("Бот: цепочка фоновых задач в чате %s остановлена", chat_id)
        return
    await _resume_after_background(chat_id, sender_id)


async def _resume_after_background(chat_id, sender_id) -> None:
    autonomous = autonomous_active_for(sender_id, chat_id)
    mode = "autonomous" if autonomous else "bot"
    model = model_overrides.get(chat_id, userbot.DANYAPI_MODEL)
    is_owner = sender_id in userbot.OWNER_IDS
    limit_ctx = (
        None
        if autonomous
        else (
            userbot.DM_HISTORY_LIMIT if chat_id > 0 else userbot.GROUP_HISTORY_LIMIT
        )
    )

    def system_fn(_cid):
        return userbot.system_for(
            _cid, mode=mode, with_contract=(mode == "autonomous")
        )

    messages = await core.prepare_messages(
        STORE,
        chat_id,
        userbot.DM_HISTORY_LIMIT,
        userbot.GROUP_HISTORY_LIMIT,
        system_fn,
        is_private=chat_id > 0,
        unbounded=autonomous,
    )
    if autonomous:
        tool_menu = tools_module.AUTONOMOUS_TOOLS
    elif is_owner:
        tool_menu = tools_module.BOT_TOOLS
    else:
        tool_menu = tools_module.PUBLIC_TOOLS
    event = _ResumeEvent(chat_id)
    delivery: dict[str, bool] = {}
    progress: dict[str, str] = {"reason": ""}
    task_token: list[Any] = [None]
    task_key, _thread_id = _task_key(chat_id) if autonomous else (chat_id, 0)

    def on_progress(rounds, calls_made, reason=""):
        if reason:
            progress["reason"] = reason
        TASKS.progress(task_key, rounds=rounds, tools=calls_made, token=task_token[0])

    async def generate():
        prompt = str(messages[-1].get("content", "")) if messages else ""
        record = TASKS.begin(
            task_key, prompt, model=model, autonomous=autonomous, owner=is_owner
        )
        task_token[0] = record.get("token")
        try:
            answer = await core.stream_answer(
                STORE,
                event=event,
                chat_id=chat_id,
                is_self=False,
                messages=messages,
                model=model,
                prefix="",
                self_edit_id=None,
                render_fn=core.make_render(
                    userbot.render_response, reasoning_shown, tools_shown, chat_id
                ),
                edit_fn=edit_text,
                reply_fn=safe_reply,
                action=get_bot_client().action(chat_id, "typing"),
                stream_fn=userbot.stream_with_tools,
                tool_client=get_bot_client(),
                tools=tool_menu,
                edit_interval=userbot.EDIT_INTERVAL,
                owner_id=sender_id,
                logger=logger,
                stats=_bot_stats,
                delivery=delivery,
                progress_fn=on_progress,
                reasoning_effort=_reasoning_effort_for(chat_id),
                cancel_reason_fn=SESSIONS.reason,
                background_done_fn=_make_background_done(sender_id),
            )
        except asyncio.CancelledError:
            TASKS.finish(
                task_key,
                core.TASK_INTERRUPTED,
                reason=l10n.t("task_reason_interrupted"),
                token=record.get("token"),
            )
            raise
        except BaseException as exc:
            TASKS.finish(
                task_key,
                core.TASK_FAILED,
                reason=type(exc).__name__,
                token=record.get("token"),
            )
            raise
        TASKS.finish(
            task_key,
            core.TASK_STOPPED if progress["reason"] else core.TASK_DONE,
            reason=progress["reason"],
            token=record.get("token"),
        )
        if answer.strip():
            async with ctx_lock:
                ahist = core.history_for(chat_history, task_key, limit_ctx)
                ahist.append({"role": "assistant", "content": answer})
            HISTORY_SAVER.mark_dirty()
        return answer

    task = SESSIONS.start(
        task_key, generate(), logger=logger, scope="owner" if is_owner else "other"
    )
    try:
        await task
    except asyncio.CancelledError:
        if core.is_own_cancellation():
            raise
        logger.info("Бот: фоновое продолжение в чате %s прервано", chat_id)
    except userbot.HANDLER_ERRORS:
        logger.exception("Бот: ошибка фонового продолжения в чате %s", chat_id)


async def handler(event: Any):
    user = getattr(getattr(event, "message", None), "from_user", None)
    if user is None:
        user = getattr(event, "from_user", None)
    sender_id = getattr(event, "sender_id", 0) or 0
    token = l10n.set_current_lang(l10n.resolve_user_lang(user, sender_id))
    try:
        await _handler_impl(event)
    finally:
        l10n.reset_current_lang(token)


async def _handler_impl(event: Any):
    message = event.message
    if not message:
        return

    msg_id = message.id
    chat_id = event.chat_id
    if chat_id is None:
        return
    sender_id = event.sender_id
    is_private = event.is_private

    if (chat_id, msg_id) in recent_reply_ids:
        return

    document = message.document
    if document is not None:
        return

    if not message.message:
        return

    text = message.message
    is_self = bool(message.out)
    userbot.reset_background_chain(chat_id)

    if is_private and await _sender_is_bot(event):
        return
    triggered = NO_TEXT_TRIGGER
    mentioned = _is_mentioned(text)
    now = time.monotonic()

    reply_to_bot = False
    replied_text = None
    if message.is_reply and not is_self:
        reply_msg = await core.fetch_replied_message(message)
        if reply_msg is not None:
            if getattr(reply_msg, "out", False) or (
                bot_id and getattr(reply_msg, "sender_id", None) == bot_id
            ):
                reply_to_bot = True
            if reply_msg.message:
                replied_text = reply_msg.message.strip()

    try:
        command = handle_bot_commands(text, bot_username)
    except (KeyError, IndexError, TypeError, AttributeError, ValueError):
        command = None

    is_business = bool(getattr(message, "business_connection_id", None))
    if (
        is_private
        and not is_self
        and not is_business
        and sender_id
        and sender_id not in userbot.OWNER_IDS
        and not storage.was_prompted(sender_id)
    ):
        storage.mark_prompted(sender_id)
        await _send_lang_menu(event)

    if command and command[0] == "lang":
        await _send_lang_menu(event)
        return

    if command and command[0] in ("autonomous", "autonomous_status"):
        if not is_private:
            await safe_reply(event, l10n.t("autonomous_dm_only"))
            return
        if sender_id not in userbot.OWNER_IDS:
            await safe_reply(event, l10n.t("autonomous_owner_only"))
            return
        if command[0] == "autonomous_status":
            state_label = (
                l10n.t("state_on") if is_autonomous(chat_id) else l10n.t("state_off")
            )
            await safe_reply(event, l10n.t("autonomous_mode_status", state=state_label))
            return
        async with ctx_lock:
            if command[1]:
                autonomous_chats.add(chat_id)
            else:
                autonomous_chats.discard(chat_id)
        save_state()
        await userbot.refresh_contract()
        if command[1]:
            names = ", ".join(t["function"]["name"] for t in tools_module.AUTONOMOUS_TOOLS)
            await safe_reply(
                event,
                l10n.t(
                    "autonomous_on_msg",
                    names=names,
                    root=tools_module.AUTONOMOUS_ROOT,
                ),
            )
            return
        SESSIONS.cancel(chat_id, reason=core.CANCEL_MODE_OFF, logger=logger)
        for tid in list(threads.get(chat_id) or {}):
            SESSIONS.cancel(core.thread_key(chat_id, tid), reason=core.CANCEL_MODE_OFF, logger=logger)
        await safe_reply(event, l10n.t("autonomous_off_msg"))
        return

    if command and command[0] in ("new", "chats", "switch", "kill", "tasks"):
        if sender_id not in userbot.OWNER_IDS or not is_private:
            await safe_reply(event, l10n.t("thread_owner_dm_only"))
            return
        if not is_autonomous(chat_id):
            await safe_reply(event, l10n.t("thread_agent_only"))
            return
        arg = command[1] if len(command) > 1 else None
        action = command[0]
        if action == "new":
            tid = core.new_thread(threads, chat_id, arg or "")
            active_threads[chat_id] = tid
            save_state()
            await safe_reply(
                event, l10n.t("thread_new", name=core.thread_label(threads, chat_id, tid))
            )
            return
        if action == "chats":
            await safe_reply(event, _threads_report(chat_id))
            return
        if action == "switch":
            try:
                tid = int(str(arg).strip())
            except (TypeError, ValueError):
                tid = 0
            if tid not in (threads.get(chat_id) or {}):
                await safe_reply(event, l10n.t("thread_unknown"))
                return
            active_threads[chat_id] = tid
            save_state()
            await safe_reply(
                event, l10n.t("thread_switched", name=core.thread_label(threads, chat_id, tid))
            )
            return
        if action == "kill":
            try:
                tid = int(str(arg).strip())
            except (TypeError, ValueError):
                tid = active_threads.get(chat_id, 0)
            if not tid or tid not in (threads.get(chat_id) or {}):
                await safe_reply(event, l10n.t("thread_kill_missing"))
                return
            key = core.thread_key(chat_id, tid)
            SESSIONS.cancel(key, reason=core.CANCEL_MODE_OFF, logger=logger)
            async with ctx_lock:
                chat_history.pop(key, None)
            core.drop_thread(threads, chat_id, tid)
            if active_threads.get(chat_id) == tid:
                active_threads[chat_id] = 0
            save_state()
            HISTORY_SAVER.mark_dirty()
            await safe_reply(event, l10n.t("thread_killed", name=str(tid)))
            return
        if action == "tasks":
            rows = TASKS.recent(20)
            if not rows:
                await safe_reply(event, l10n.t("thread_tasks_empty"))
                return
            lines = [l10n.t("thread_tasks_title")]
            for row in rows:
                status = l10n.t(core.TASK_LABELS.get(row["status"], row["status"]))
                lines.append(
                    f"{row['token']}: {status} r{row['rounds']} t{row['tools']}"
                )
            await safe_reply(event, "\n".join(lines))
            return

    if command and command[0] == "prompt":
        if sender_id not in userbot.OWNER_IDS:
            await safe_reply(event, l10n.t("prompt_owner_only"))
            return
        mode = "autonomous" if autonomous_active_for(sender_id, chat_id) else "bot"
        await safe_reply(
            event,
            userbot.system_prompt_report(
                chat_id, mode=mode, with_contract=(mode == "autonomous")
            ),
        )
        return

    if command and command[0] == "settings":
        if not is_private and sender_id not in userbot.OWNER_IDS:
            await safe_reply(event, l10n.t("settings_owner_only"))
            return
        try:
            await event.reply(
                _settings_text(chat_id, is_private),
                buttons=_settings_rows(
                    chat_id, is_private, sender_id in userbot.OWNER_IDS
                ),
            )
        except (RPCError, OSError, ValueError, TypeError):
            logger.exception("Бот: не удалось отправить меню настроек")
        return

    if command and command[0] in ("jailbreak", "jailbreak_status"):
        if command[0] == "jailbreak":
            if sender_id not in userbot.OWNER_IDS:
                await safe_reply(event, l10n.t("jailbreak_owner_only"))
                return
            if command[1]:
                userbot.jailbreak_disabled.discard(chat_id)
                userbot.jailbreak_on.add(chat_id)
            else:
                userbot.jailbreak_on.discard(chat_id)
                userbot.jailbreak_disabled.add(chat_id)
            userbot.save_state()
        state = (
            l10n.t("state_on")
            if userbot.jailbreak_active(chat_id)
            else l10n.t("state_off")
        )
        await safe_reply(event, l10n.t("jailbreak_status", state=state))
        return

    if command and command[0] == "compact":
        if not is_private and sender_id not in userbot.OWNER_IDS:
            await safe_reply(event, l10n.t("compact_owner_only"))
            return
        climit = core.history_limit(
            chat_id,
            is_private,
            userbot.DM_HISTORY_LIMIT,
            userbot.GROUP_HISTORY_LIMIT,
            unbounded=True,
        )
        async with ctx_lock:
            chist = core.history_for(chat_history, chat_id, climit)
            snapshot = list(chist)
        if not snapshot:
            await safe_reply(event, l10n.t("compact_empty"))
            return
        await safe_reply(event, l10n.t("compact_running"))
        try:
            summary = await userbot.compact_history(
                snapshot, model_overrides.get(chat_id, userbot.DANYAPI_MODEL), chat_id
            )
        except (TimeoutError, userbot.OpenAIError, OSError, ValueError, TypeError, AttributeError) as exc:
            await safe_reply(event, l10n.t("compact_failed", error=type(exc).__name__))
            return
        if not summary:
            await safe_reply(event, l10n.t("compact_empty"))
            return
        user_content = l10n.t("summary_prefix") + summary
        async with ctx_lock:
            chist = core.history_for(chat_history, chat_id, climit)
            chist.clear()
            chist.append({"role": "user", "content": user_content})
        HISTORY_SAVER.mark_dirty()
        await safe_reply(event, l10n.t("compact_done", count=len(snapshot)))
        return

    if command and command[0] in ("reasoning_api", "reasoning_api_status"):
        if not is_private and sender_id not in userbot.OWNER_IDS:
            await safe_reply(event, l10n.t("toggle_owner_only"))
            return
        enabled = reasoning_enabled(chat_id)
        if command[0].endswith("_status"):
            state = l10n.t("state_on") if enabled else l10n.t("state_off")
            await safe_reply(event, f"{l10n.t('reasoning_api_label')}: {state}")
            return
        if command[1]:
            reasoning_off.discard(chat_id)
            reasoning_on.add(chat_id)
        else:
            reasoning_on.discard(chat_id)
            reasoning_off.add(chat_id)
        save_state()
        state = (
            l10n.t("state_on")
            if reasoning_enabled(chat_id)
            else l10n.t("state_off")
        )
        await safe_reply(event, f"{l10n.t('reasoning_api_label')}: {state}")
        return

    if command and command[0] == "effort":
        if not is_private and sender_id not in userbot.OWNER_IDS:
            await safe_reply(event, l10n.t("toggle_owner_only"))
            return
        arg = command[1]
        if not arg:
            current_effort = reasoning_efforts.get(
                chat_id, userbot.DEFAULT_REASONING_EFFORT
            ) or l10n.t("state_off")
            await safe_reply(event, f"{l10n.t('effort_label')}: {current_effort}")
            return
        value = arg.strip().lower()
        if value not in userbot.REASONING_EFFORTS:
            await safe_reply(
                event,
                l10n.t(
                    "effort_invalid", values=", ".join(userbot.REASONING_EFFORTS)
                ),
            )
            return
        reasoning_efforts[chat_id] = value
        save_state()
        await safe_reply(event, l10n.t("effort_set", effort=value))
        return

    if command and command[0] in core.VISIBILITY_COMMANDS:
        if not is_private and sender_id not in userbot.OWNER_IDS:
            await safe_reply(event, l10n.t("toggle_owner_only"))
            return
        text_out, changed = core.apply_visibility_command(
            command, chat_id, reasoning_shown, tools_shown
        )
        if changed:
            save_state()
        await safe_reply(event, text_out)
        return

    if command:
        if (
            command[0] in core.OWNER_COMMANDS
            and sender_id not in userbot.OWNER_IDS
            and not is_private
        ):
            await safe_reply(event, l10n.t("command_owner_only"))
            return
        if command[0] in ("model", "models"):
            await userbot.refresh_models()
        resp = core.handle_command_state(
            command,
            chat_id,
            is_private,
            chat_history,
            model_overrides,
            userbot.DM_HISTORY_LIMIT,
            userbot.GROUP_HISTORY_LIMIT,
            userbot.DANYAPI_MODEL,
            userbot.MODELS,
            l10n.t("help_text"),
        )
        if resp is not None:
            text_out, save_s, save_h = resp
            if save_s:
                save_state()
            if save_h:
                save_history()
                if is_autonomous(chat_id):
                    await userbot.refresh_contract()
                if command and command[0] == "clear":
                    userbot.cancel_background(chat_id)
                    userbot.reset_background_chain(chat_id)
            await safe_reply(event, text_out)
            return

    autonomous_active = autonomous_active_for(sender_id, chat_id)
    task_key, thread_id = _task_key(chat_id) if autonomous_active else (chat_id, 0)
    ctx_key = task_key

    await core.append_message_context(
        STORE,
        ctx_key,
        msg_id,
        is_private,
        text,
        is_self,
        triggered,
        _strip_trigger,
        userbot.strip_role_tag,
        lambda: userbot.get_sender_label(event),
        userbot.DM_HISTORY_LIMIT,
        userbot.GROUP_HISTORY_LIMIT,
        HISTORY_SAVER.mark_dirty,
        unbounded=autonomous_active,
        with_label=not autonomous_active,
    )

    if not (
        triggered
        or autonomous_active
        or mentioned
        or reply_to_bot
        or (is_private and not is_self)
    ):
        return

    if core.request_already_handled(STORE, chat_id, msg_id):
        logger.info(
            "Бот: повторный апдейт сообщения %s в чате %s, пропускаю", msg_id, chat_id
        )
        return

    if (
        userbot.COOLDOWN > 0
        and not is_self
        and core.check_cooldown(chat_id, now, userbot.COOLDOWN, last_chat_activity)
    ):
        logger.info("Кулдаун для чата %s, пропускаю", chat_id)
        return
    if is_self:
        core.check_cooldown(chat_id, now, userbot.COOLDOWN, last_chat_activity)

    logger.info("Бот: запрос из чата %s от %s: %s", chat_id, sender_id, text[:100])

    limit = userbot.MAX_REQUEST_LEN
    prompt = core.compose_prompt(_strip_mention(text.strip()), replied_text, limit)

    if not prompt:
        return

    if len(prompt) > limit:
        prompt = prompt[:limit]

    model = model_overrides.get(chat_id, userbot.DANYAPI_MODEL)
    mode = "autonomous" if autonomous_active else "bot"
    is_owner = sender_id in userbot.OWNER_IDS

    def system_fn(_cid):
        return userbot.system_for(_cid, mode=mode, with_contract=(mode == "autonomous"))

    if is_private:
        messages = await core.prepare_messages(
            STORE,
            task_key,
            userbot.DM_HISTORY_LIMIT,
            userbot.GROUP_HISTORY_LIMIT,
            system_fn,
            is_private=True,
            unbounded=autonomous_active,
        )
    else:
        glabel = None if autonomous_active else await userbot.get_sender_label(event)
        user_content = f"{glabel}: {prompt}" if glabel else prompt
        glimit = core.history_limit(
            chat_id,
            False,
            userbot.DM_HISTORY_LIMIT,
            userbot.GROUP_HISTORY_LIMIT,
            unbounded=autonomous_active,
        )
        async with ctx_lock:
            ghist = core.history_for(chat_history, chat_id, glimit)
            ghist.append({"role": "user", "content": user_content})
        HISTORY_SAVER.mark_dirty()
        messages = await core.prepare_messages(
            STORE,
            chat_id,
            userbot.DM_HISTORY_LIMIT,
            userbot.GROUP_HISTORY_LIMIT,
            system_fn,
            is_private=False,
            unbounded=autonomous_active,
        )

    if is_self:
        prefix = f"{text}\n\n"
        self_edit_id = msg_id
    else:
        prefix = ""
        self_edit_id = None

    delivery: dict[str, bool] = {}
    if autonomous_active:
        tool_menu = tools_module.AUTONOMOUS_TOOLS
    elif is_owner:
        tool_menu = tools_module.BOT_TOOLS
    else:
        tool_menu = tools_module.PUBLIC_TOOLS
    limit_ctx = (
        None
        if autonomous_active
        else (userbot.DM_HISTORY_LIMIT if is_private else userbot.GROUP_HISTORY_LIMIT)
    )
    progress: dict[str, str] = {"reason": ""}
    task_token: list[Any] = [None]
    if autonomous_active and thread_id:
        prefix = f"[{core.thread_label(threads, chat_id, thread_id)}] "

    def on_progress(rounds, calls_made, reason=""):
        if reason:
            progress["reason"] = reason
        TASKS.progress(task_key, rounds=rounds, tools=calls_made, token=task_token[0])

    async def generate():
        record = TASKS.begin(
            task_key, prompt, model=model, autonomous=autonomous_active, owner=is_owner
        )
        task_token[0] = record.get("token")
        try:
            answer = await core.stream_answer(
                STORE,
                event=event,
                chat_id=chat_id,
                is_self=is_self,
                messages=messages,
                model=model,
                prefix=prefix,
                self_edit_id=self_edit_id,
                render_fn=core.make_render(
                    userbot.render_response, reasoning_shown, tools_shown, chat_id
                ),
                edit_fn=edit_text,
                reply_fn=safe_reply,
                action=get_bot_client().action(chat_id, "typing"),
                stream_fn=userbot.stream_with_tools,
                tool_client=get_bot_client(),
                tools=tool_menu,
                edit_interval=userbot.EDIT_INTERVAL,
                owner_id=sender_id,
                logger=logger,
                stats=_bot_stats,
                delivery=delivery,
                progress_fn=on_progress,
                reasoning_effort=_reasoning_effort_for(chat_id),
                cancel_reason_fn=SESSIONS.reason,
                background_done_fn=(
                    _make_background_done(sender_id)
                    if is_private and is_owner
                    else None
                ),
            )
        except asyncio.CancelledError:
            TASKS.finish(
                chat_id,
                core.TASK_INTERRUPTED,
                reason=l10n.t("task_reason_interrupted"),
                token=record.get("token"),
            )
            raise
        except BaseException as exc:
            TASKS.finish(
                chat_id,
                core.TASK_FAILED,
                reason=type(exc).__name__,
                token=record.get("token"),
            )
            raise
        TASKS.finish(
            chat_id,
            core.TASK_STOPPED if progress["reason"] else core.TASK_DONE,
            reason=progress["reason"],
            token=record.get("token"),
        )
        if answer.strip():
            async with ctx_lock:
                ahist = core.history_for(chat_history, task_key, limit_ctx)
                ahist.append({"role": "assistant", "content": answer})
            HISTORY_SAVER.mark_dirty()
        return answer

    task = SESSIONS.start(
        task_key, generate(), logger=logger, scope="owner" if is_owner else "other"
    )
    try:
        await task
    except asyncio.CancelledError:
        if core.is_own_cancellation():
            raise
        logger.info("Бот: запрос в чате %s прерван, жду новый", chat_id)
    except userbot.HANDLER_ERRORS:
        logger.exception("Бот: ошибка генерации ответа")
        if not delivery.get("delivered"):
            await safe_reply(event, l10n.t("error_notice"))


def _settings_rows(chat_id, is_private=None, is_owner=False) -> InlineKeyboardMarkup:
    private = chat_id > 0 if is_private is None else bool(is_private)
    rows = [
        [
            InlineKeyboardButton(
                text=l10n.t("btn_model", model=_current_model_label(chat_id)),
                callback_data="settings:model",
            )
        ],
        [
            InlineKeyboardButton(
                text=l10n.t(
                    "btn_reasoning",
                    state=_state_label(chat_id, reasoning_shown),
                ),
                callback_data="settings:reasoning",
            )
        ],
        [
            InlineKeyboardButton(
                text=l10n.t(
                    "btn_reasoning_api",
                    state=(
                        l10n.t("state_on")
                        if reasoning_enabled(chat_id)
                        else l10n.t("state_off")
                    ),
                ),
                callback_data="settings:reasoning_api",
            )
        ],
        [
            InlineKeyboardButton(
                text=l10n.t("btn_effort", effort=_reasoning_effort_label(chat_id)),
                callback_data="settings:effort",
            )
        ],
        [
            InlineKeyboardButton(
                text=l10n.t("btn_tools", state=_state_label(chat_id, tools_shown)),
                callback_data="settings:tools",
            )
        ],
        [
            InlineKeyboardButton(
                text=l10n.t(
                    "btn_jailbreak",
                    state=(
                        l10n.t("state_on")
                        if userbot.jailbreak_active(chat_id)
                        else l10n.t("state_off")
                    ),
                ),
                callback_data="settings:jailbreak",
            )
        ],
    ]
    if private and is_owner:
        rows.append(
            [
                InlineKeyboardButton(
                    text=l10n.t("btn_autonomous", state=_on_off_label(chat_id, autonomous_chats)),
                    callback_data="settings:autonomous",
                )
            ]
        )
        if chat_id in autonomous_chats:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=l10n.t("btn_thread_new"),
                        callback_data="settings:thread_new",
                    ),
                    InlineKeyboardButton(
                        text=l10n.t("btn_thread_list"),
                        callback_data="settings:thread_chats",
                    ),
                ]
            )
    rows.append(
        [
            InlineKeyboardButton(
                text=l10n.t("btn_compact"), callback_data="settings:compact"
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=l10n.t("btn_clear_context"), callback_data="settings:clear"
            )
        ]
    )
    if is_owner:
        rows.append(
            [
                InlineKeyboardButton(
                    text=l10n.t("btn_system_prompt"), callback_data="settings:prompt"
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


MODEL_MENU_LIMIT = 20


def _model_rows(chat_id) -> InlineKeyboardMarkup:
    current = model_overrides.get(chat_id, userbot.DANYAPI_MODEL)
    rows = []
    for name in userbot.MODELS[:MODEL_MENU_LIMIT]:
        marker = " *" if name == current else ""
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{name}{marker}", callback_data=_pick_data(name)
                )
            ]
        )
    hidden = len(userbot.MODELS) - MODEL_MENU_LIMIT
    if hidden > 0:
        rows.append(
            [
                InlineKeyboardButton(
                    text=l10n.t("btn_more_models", n=hidden),
                    callback_data="settings:models",
                )
            ]
        )
    rows.append(
        [InlineKeyboardButton(text=l10n.t("btn_back"), callback_data="settings:main")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _pick_data(name: str) -> str:
    raw = f"settings:pick:{name}"
    if len(raw.encode("utf-8")) <= CALLBACK_MAX_BYTES:
        return raw
    return f"settings:pick:#{_model_digest(name)}"


def _model_digest(name: str) -> str:
    return hashlib.sha256(name.encode("utf-8")).hexdigest()[:12]


def _resolve_picked_model(arg: str) -> str | None:
    if arg.startswith("#"):
        digest = arg[1:]
        for name in userbot.MODELS:
            if _model_digest(name).startswith(digest):
                return name
        return None
    for name in userbot.MODELS:
        if name == arg:
            return name
    return None


def _current_model_label(chat_id):
    return model_overrides.get(chat_id, userbot.DANYAPI_MODEL)


def _state_label(chat_id, shown) -> str:
    return l10n.t("state_visible") if chat_id in shown else l10n.t("state_hidden")


def _on_off_label(chat_id, active) -> str:
    return l10n.t("state_on") if chat_id in active else l10n.t("state_off")


def reasoning_enabled(chat_id) -> bool:
    if chat_id in reasoning_on:
        return True
    if chat_id in reasoning_off:
        return False
    return userbot.REASONING_ENABLED


def _reasoning_effort_label(chat_id) -> str:
    return (
        reasoning_efforts.get(chat_id, userbot.DEFAULT_REASONING_EFFORT)
        or l10n.t("state_off")
    )


def _reasoning_effort_for(chat_id):
    if not reasoning_enabled(chat_id):
        return userbot.REASONING_OFF_VALUE or None
    return reasoning_efforts.get(chat_id, userbot.DEFAULT_REASONING_EFFORT) or None


def _settings_text(chat_id=None, is_private=None):
    return l10n.t("settings_title")


async def _answer(event, text=None, alert=False) -> None:
    with contextlib.suppress(RPCError, OSError, ValueError, TypeError, OverflowError):
        await event.answer(text, alert=alert)


async def _edit_settings(event, chat_id, text=None, buttons=None) -> None:
    is_owner = getattr(event, "sender_id", 0) in userbot.OWNER_IDS
    try:
        await event.edit(
            text if text is not None else _settings_text(chat_id, event.is_private),
            (
                buttons
                if buttons is not None
                else _settings_rows(chat_id, event.is_private, is_owner)
            ),
        )
    except (RPCError, OSError, ValueError, TypeError, OverflowError) as exc:
        logger.debug("Не удалось обновить меню настроек: %r", exc)


async def callback_handler(event: Any):
    user = getattr(event, "from_user", None)
    if user is None:
        message = getattr(event, "_query", None)
        user = getattr(message, "from_user", None)
    sender_id = getattr(event, "sender_id", 0) or 0
    token = l10n.set_current_lang(l10n.resolve_user_lang(user, sender_id))
    try:
        await _callback_handler_impl(event)
    finally:
        l10n.reset_current_lang(token)


async def _apply_lang(event: Any, arg: str) -> None:
    sender_id = event.sender_id
    if arg == "auto":
        storage.clear_user_lang(sender_id)
        lang = l10n.detect_lang(getattr(event, "from_user", None))
        l10n.set_current_lang(lang)
        text = l10n.t("lang_auto_saved")
    elif arg in l10n.SUPPORTED_LANGS:
        storage.set_user_lang(sender_id, arg)
        l10n.set_current_lang(arg)
        text = l10n.t("lang_saved", name=LANG_NAMES.get(arg, arg))
    else:
        await _answer(event, l10n.t("unknown_action"), alert=True)
        return
    with contextlib.suppress(RPCError, OSError, ValueError, TypeError, OverflowError):
        await event.edit(text)
    await _answer(event, text)


async def _callback_handler_impl(event: Any):
    chat_id = event.chat_id
    if chat_id is None:
        return
    data = event.data
    if isinstance(data, bytes):
        data = data.decode("utf-8", errors="replace")
    raw_data = str(data or "")
    if raw_data.startswith("lang:"):
        await _apply_lang(event, raw_data.split(":", 1)[1].strip())
        return
    parts = raw_data.split(":", 2)
    action = parts[1].strip() if len(parts) > 1 else ""
    arg = parts[2].strip() if len(parts) > 2 else ""
    is_owner = event.sender_id in userbot.OWNER_IDS
    if (
        not is_owner
        and (
            not event.is_private
            or action in ("autonomous", "thread_new", "thread_chats", "prompt", "jailbreak")
        )
    ):
        await _answer(event, l10n.t("settings_owner_only"), alert=True)
        return
    if action == "reasoning":
        await _toggle(chat_id, reasoning_shown)
        save_state()
    elif action == "reasoning_api":
        if reasoning_enabled(chat_id):
            reasoning_on.discard(chat_id)
            reasoning_off.add(chat_id)
        else:
            reasoning_off.discard(chat_id)
            reasoning_on.add(chat_id)
        save_state()
    elif action == "effort":
        async with ctx_lock:
            reasoning_efforts[chat_id] = userbot.next_reasoning_effort(
                _reasoning_effort_label(chat_id)
            )
        save_state()
    elif action == "tools":
        await _toggle(chat_id, tools_shown)
        save_state()
    elif action == "autonomous":
        if not event.is_private:
            await _answer(event, l10n.t("autonomous_dm_only"), alert=True)
            return
        await _toggle(chat_id, autonomous_chats)
        save_state()
        if chat_id not in autonomous_chats:
            SESSIONS.cancel(chat_id, reason=core.CANCEL_MODE_OFF, logger=logger)
        await userbot.refresh_contract()
    elif action == "thread_new":
        if chat_id not in autonomous_chats:
            await _answer(event, l10n.t("thread_agent_only"), alert=True)
            return
        tid = core.new_thread(threads, chat_id, "")
        active_threads[chat_id] = tid
        save_state()
        await _edit_settings(event, chat_id)
        await _answer(
            event, l10n.t("thread_new", name=core.thread_label(threads, chat_id, tid))
        )
        return
    elif action == "thread_chats":
        await _answer(event, _threads_report(chat_id), alert=True)
        return
    elif action == "jailbreak":
        if userbot.jailbreak_active(chat_id):
            userbot.jailbreak_on.discard(chat_id)
            userbot.jailbreak_disabled.add(chat_id)
        else:
            userbot.jailbreak_disabled.discard(chat_id)
            userbot.jailbreak_on.add(chat_id)
        userbot.save_state()
    elif action == "compact":
        climit = core.history_limit(
            chat_id,
            event.is_private,
            userbot.DM_HISTORY_LIMIT,
            userbot.GROUP_HISTORY_LIMIT,
            unbounded=True,
        )
        async with ctx_lock:
            chist = core.history_for(chat_history, chat_id, climit)
            snapshot = list(chist)
        if not snapshot:
            await _answer(event, l10n.t("compact_empty"), alert=True)
            return
        await _answer(event, l10n.t("compact_running"))
        try:
            summary = await userbot.compact_history(
                snapshot,
                model_overrides.get(chat_id, userbot.DANYAPI_MODEL),
                chat_id,
            )
        except (
            TimeoutError,
            userbot.OpenAIError,
            OSError,
            ValueError,
            TypeError,
            AttributeError,
        ) as exc:
            await _answer(
                event, l10n.t("compact_failed", error=type(exc).__name__), alert=True
            )
            return
        if not summary:
            await _answer(event, l10n.t("compact_empty"), alert=True)
            return
        async with ctx_lock:
            chist = core.history_for(chat_history, chat_id, climit)
            chist.clear()
            chist.append(
                {"role": "user", "content": l10n.t("summary_prefix") + summary}
            )
        HISTORY_SAVER.mark_dirty()
        await _answer(event, l10n.t("compact_done", count=len(snapshot)))
        return
    elif action == "clear":
        limit = core.history_limit(
            chat_id,
            event.is_private,
            userbot.DM_HISTORY_LIMIT,
            userbot.GROUP_HISTORY_LIMIT,
        )
        async with ctx_lock:
            core.history_for(chat_history, chat_id, limit).clear()
        save_history()
        if chat_id in autonomous_chats:
            await userbot.refresh_contract()
    elif action == "pick" and arg:
        picked = _resolve_picked_model(arg)
        if picked is None:
            await _answer(event, l10n.t("model_unavailable"), alert=True)
            await _edit_settings(event, chat_id)
            return
        async with ctx_lock:
            model_overrides[chat_id] = picked
        save_state()
        await _answer(event, l10n.t("model_updated"))
        await _edit_settings(event, chat_id)
        return
    elif action == "model":
        await userbot.refresh_models()
        await _answer(event, l10n.t("model_select"))
        await _edit_settings(
            event, chat_id, l10n.t("model_title"), _model_rows(chat_id)
        )
        return
    elif action == "models":
        await userbot.refresh_models()
        await _answer(event)
        await safe_reply(
            event,
            core.models_text(
                model_overrides.get(chat_id, userbot.DANYAPI_MODEL), userbot.MODELS
            ),
        )
        return
    elif action == "main":
        await _answer(event)
        await _edit_settings(event, chat_id)
        return
    elif action == "prompt":
        mode = "autonomous" if autonomous_active_for(event.sender_id, chat_id) else "bot"
        await safe_reply(
            event,
            userbot.system_prompt_report(
                chat_id, mode=mode, with_contract=(mode == "autonomous")
            ),
        )
    else:
        await _answer(event, l10n.t("unknown_action"), alert=True)
        return
    await _answer(event, l10n.t("done"))
    await _edit_settings(event, chat_id)


def _inline_results(query_text: str, answer: str) -> list:
    text = answer.strip() or l10n.t("inline_error")
    first_line = next((line.strip() for line in text.splitlines() if line.strip()), "")
    title = first_line[:96] or l10n.t("inline_description")
    return [
        InlineQueryResultArticle(
            id="answer",
            title=title,
            description=query_text[:120] or l10n.t("inline_description"),
            input_message_content=InputTextMessageContent(
                message_text=text[:INLINE_RESULT_CHARS]
            ),
        )
    ]


async def inline_handler(event: Any):
    user = getattr(event, "from_user", None)
    token = l10n.set_current_lang(l10n.detect_lang(user))
    try:
        await _inline_handler_impl(event)
    finally:
        l10n.reset_current_lang(token)


async def _inline_handler_impl(event: Any):
    if not userbot.INLINE_MODE:
        return
    query_text = (event.query or "").strip()
    client = get_bot_client()
    if not query_text:
        results = [
            InlineQueryResultArticle(
                id="empty",
                title=l10n.t("inline_empty"),
                description=l10n.t("inline_description"),
                input_message_content=InputTextMessageContent(
                    message_text=l10n.t("inline_empty")
                ),
            )
        ]
        with contextlib.suppress(RPCError, OSError, ValueError, TypeError):
            await client.answer_inline(event.id, results, cache_time=1)
        return
    if len(query_text) > INLINE_MAX_LEN:
        query_text = query_text[:INLINE_MAX_LEN]
    chat_id = event.sender_id
    model = model_overrides.get(chat_id, userbot.DANYAPI_MODEL)
    try:
        answer = await userbot.inline_answer(query_text, model)
    except userbot.HANDLER_ERRORS:
        logger.exception("Бот: ошибка inline-запроса")
        answer = l10n.t("inline_error")
    results = _inline_results(query_text, answer)
    with contextlib.suppress(RPCError, OSError, ValueError, TypeError):
        await client.answer_inline(event.id, results, cache_time=INLINE_CACHE_TIME)


async def business_connection_handler(event: Any) -> None:
    user = getattr(event, "user", None)
    token = l10n.set_current_lang(l10n.detect_lang(user))
    try:
        storage.save_business_connection(
            event.id, event.user_chat_id or 0, event.is_enabled
        )
        if event.is_enabled:
            business_connections[event.id] = event.user_chat_id or 0
            logger.info(
                "Бизнес-подключение %s включено (чат %s)", event.id, event.user_chat_id
            )
            if event.user_chat_id:
                with contextlib.suppress(RPCError, OSError, ValueError, TypeError):
                    await get_bot_client().bot.send_message(
                        event.user_chat_id, l10n.t("business_welcome")
                    )
        else:
            business_connections.pop(event.id, None)
            logger.info("Бизнес-подключение %s выключено", event.id)
    finally:
        l10n.reset_current_lang(token)


async def _proxy_candidates():
    try:
        return await proxies.get_proxy_candidates(limit=5)
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        logger.warning("Бот: не удалось получить прокси: %r", exc)
        return []


async def _close_client(client) -> None:
    if client is not None:
        await client.close()


async def _connect_all(dc, candidates):
    for idx, proxy in enumerate(candidates):
        if proxy:
            logger.info(
                "Бот: ДЦ %s, прокси %d/%d: %s",
                dc["address"],
                idx + 1,
                len(candidates),
                proxy,
            )
        attempt = None
        try:
            attempt = _connect(proxy, dc["dc"] or None, dc["address"])
            me = await asyncio.wait_for(attempt.resolve(), timeout=CONNECT_TIMEOUT)
        except (TelegramUnauthorizedError, TokenValidationError) as exc:
            logger.error("Токен бота невалиден: %s", exc)
            await _close_client(attempt)
            return None, True
        except (
            TelegramAPIError,
            TelegramNetworkError,
            RPCError,
            FloodWaitError,
            OSError,
            TimeoutError,
            RuntimeError,
            TypeError,
            ValueError,
        ) as exc:
            logger.warning(
                "Бот: не удалось подключиться через %s (%s): %s",
                proxy,
                dc["address"],
                type(exc).__name__,
            )
            await _close_client(attempt)
            if proxy:
                proxies.mark_bad_proxy(proxies.telethon_to_item(proxy))
            continue
        global bot_username, bot_id
        bot_username = getattr(me, "username", "") or ""
        bot_id = int(getattr(me, "id", 0) or 0)
        return attempt, False
    return None, False


async def start_bot():
    global bot_client
    if not userbot.BOT_TOKEN:
        logger.error("ENABLE_BOT=1, но BOT_TOKEN не задан")
        return

    load_state()
    load_history()
    business_connections.update(storage.load_business_connections())

    candidates = await _proxy_candidates()
    if not candidates:
        logger.warning("Бот: нет прокси, пробую напрямую")
        candidates = [None]

    client = None
    for dc in core.dc_candidates():
        client, fatal = await _connect_all(dc, candidates)
        if fatal:
            return
        if client is not None:
            break
        logger.warning("Бот: ДЦ %s недоступен, пробую следующий", dc["address"])

    if client is None:
        logger.error("Бот: не удалось подключиться ни через один ДЦ и прокси")
        return

    bot_client = client
    await client.set_commands()
    logger.info("Бот запущен как @%s (id %s)", bot_username or "?", bot_id)
    await client.poll()


async def disconnect_quietly(timeout=3):
    SESSIONS.cancel_all(reason=core.CANCEL_SHUTDOWN, logger=logger)
    await SESSIONS.drain(timeout)
    with contextlib.suppress(Exception):
        await HISTORY_SAVER.flush()
    if bot_client is None:
        return
    with contextlib.suppress(Exception):
        await asyncio.wait_for(bot_client.close(), timeout=timeout)
