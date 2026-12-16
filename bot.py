import asyncio
import json
import logging
import os
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramRetryAfter, TelegramBadRequest
from aiogram.filters import CommandStart
from aiogram.types import BusinessConnection, BusinessMessagesDeleted, Message

# ---------- настройки ----------
ENV = Path(__file__).with_name(".env")
if ENV.exists():
    for line in ENV.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.strip().startswith("#"):
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())

TOKEN = os.getenv("BOT_TOKEN")
if not TOKEN:
    raise SystemExit("Впиши BOT_TOKEN в файл .env")

MAX_SPAM = int(os.getenv("MAX_SPAM", "100"))   # защита от слишком больших значений
SPAM_DELAY = float(os.getenv("SPAM_DELAY", "0.5"))
STATE_FILE = Path(__file__).with_name("state.json")

START_TEXT = (
    "Я бот версія 1.0, створений @qwezx67\n"
    "Мої функції:\n"
    "1. .spam (слово) (кількість повідомлень)\n"
    "2. .stopspam — зупиняє спам у поточному чаті\n"
    "3. .mute — мут співрозмовника: бот миттєво видаляє всі його повідомлення "
    "(вимкнути: .unmute)\n"
    "4. .antidelete — якщо хтось видалить повідомлення, бот напише його знову "
    "(вимкнути: .antidelete off)"
)

logging.basicConfig(level=logging.INFO)
bot = Bot(TOKEN)
dp = Dispatcher()

# ---------- состояние ----------
owners: dict[str, int] = {}          # business_connection_id -> id владельца
muted: set[str] = set()              # "conn:chat"
antidelete: set[str] = set()         # connection_id'ы с включённым antidelete
spam_tasks: dict[str, asyncio.Task] = {}
cache: dict[tuple[int, int], dict] = {}   # (chat_id, msg_id) -> данные сообщения
self_deleted: set[tuple[int, int]] = set()  # то, что удалил сам бот
CACHE_LIMIT = 20000


def save_state():
    STATE_FILE.write_text(json.dumps({
        "owners": owners, "muted": list(muted), "antidelete": list(antidelete),
    }), encoding="utf-8")


CACHE_FILE = Path(__file__).with_name("cache.json")
_added = 0


def save_cache():
    try:
        CACHE_FILE.write_text(json.dumps(
            {f"{c}:{m}": v for (c, m), v in cache.items()}), encoding="utf-8")
    except Exception as e:
        logging.warning("cache save failed: %s", e)


def load_state():
    if STATE_FILE.exists():
        d = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        owners.update(d.get("owners", {}))
        muted.update(d.get("muted", []))
        antidelete.update(d.get("antidelete", []))
    if CACHE_FILE.exists():
        try:
            for k, v in json.loads(CACHE_FILE.read_text(encoding="utf-8")).items():
                c, m = k.split(":")
                cache[(int(c), int(m))] = v
        except Exception as e:
            logging.warning("cache load failed: %s", e)
    logging.info("Стан: antidelete=%s, muted=%s, у кеші %d повідомлень",
                 antidelete, muted, len(cache))


def key(conn: str, chat_id: int) -> str:
    return f"{conn}:{chat_id}"


async def get_owner(conn_id: str) -> int | None:
    if conn_id not in owners:
        try:
            c = await bot.get_business_connection(conn_id)
            owners[conn_id] = c.user.id
            save_state()
        except Exception:
            return None
    return owners[conn_id]


async def delete_msg(conn_id: str, chat_id: int, msg_id: int):
    self_deleted.add((chat_id, msg_id))
    try:
        await bot.delete_business_messages(
            business_connection_id=conn_id, message_ids=[msg_id])
    except TelegramBadRequest as e:
        logging.warning("delete failed: %s", e)


def remember(m: Message):
    if len(cache) > CACHE_LIMIT:
        for k in list(cache)[:CACHE_LIMIT // 4]:
            cache.pop(k, None)
    data = {"from_id": m.from_user.id if m.from_user else 0,
            "name": m.from_user.full_name if m.from_user else "?",
            "text": m.text, "caption": m.caption, "kind": None, "file": None}
    for kind in ("photo", "video", "voice", "document", "sticker",
                 "video_note", "animation", "audio"):
        obj = getattr(m, kind, None)
        if obj:
            data["kind"] = kind
            data["file"] = obj[-1].file_id if kind == "photo" else obj.file_id
            break
    cache[(m.chat.id, m.message_id)] = data
    global _added
    _added += 1
    if _added % 3 == 0:
        save_cache()


# ---------- спам ----------
async def spam_worker(conn: str, chat_id: int, word: str, count: int):
    try:
        for _ in range(count):
            while True:
                try:
                    await bot.send_message(chat_id, word, business_connection_id=conn)
                    break
                except TelegramRetryAfter as e:
                    await asyncio.sleep(e.retry_after)
            await asyncio.sleep(SPAM_DELAY)
    except asyncio.CancelledError:
        pass
    finally:
        spam_tasks.pop(key(conn, chat_id), None)


# ---------- хендлеры ----------
@dp.message(CommandStart())
async def start(m: Message):
    await m.answer(START_TEXT)


@dp.business_connection()
async def on_connection(c: BusinessConnection):
    if c.is_enabled:
        owners[c.id] = c.user.id
    else:
        owners.pop(c.id, None)
    save_state()


@dp.business_message()
async def on_business_message(m: Message):
    conn = m.business_connection_id
    owner = await get_owner(conn)
    if owner is None:
        return
    chat_id = m.chat.id
    k = key(conn, chat_id)
    is_owner = m.from_user and m.from_user.id == owner

    # сообщение собеседника
    if not is_owner:
        if k in muted:
            await delete_msg(conn, chat_id, m.message_id)
            return
        remember(m)
        return

    text = (m.text or "").strip()
    low = text.lower()

    if not low.startswith("."):
        remember(m)
        return

    if low.startswith(".spam"):
        parts = text.split()
        if len(parts) < 3 or not parts[-1].isdigit():
            await bot.send_message(chat_id, "Використання: .spam (слово) (кількість)",
                                   business_connection_id=conn)
            return
        count = min(int(parts[-1]), MAX_SPAM)
        word = " ".join(parts[1:-1])
        if k in spam_tasks:
            spam_tasks[k].cancel()
        await delete_msg(conn, chat_id, m.message_id)
        spam_tasks[k] = asyncio.create_task(spam_worker(conn, chat_id, word, count))

    elif low == ".stopspam":
        t = spam_tasks.get(k)
        if t:
            t.cancel()
        await delete_msg(conn, chat_id, m.message_id)

    elif low == ".mute":
        muted.add(k)
        save_state()
        await delete_msg(conn, chat_id, m.message_id)
        name = m.chat.full_name or m.chat.username or str(chat_id)
        await bot.send_message(chat_id, f"🔇 Мут ({name})", business_connection_id=conn)

    elif low == ".unmute":
        muted.discard(k)
        save_state()
        await delete_msg(conn, chat_id, m.message_id)
        name = m.chat.full_name or m.chat.username or str(chat_id)
        await bot.send_message(chat_id, f"🔊 Анмут ({name})", business_connection_id=conn)

    elif low.startswith(".antidelete"):
        off = low.endswith("off")
        if off:
            antidelete.discard(conn)
        else:
            antidelete.add(conn)
        save_state()
        await delete_msg(conn, chat_id, m.message_id)
        await bot.send_message(
            chat_id, "🛡 Antidelete вимкнено" if off else "🛡 Antidelete увімкнено",
            business_connection_id=conn)


@dp.deleted_business_messages()
async def on_deleted(ev: BusinessMessagesDeleted):
    conn = ev.business_connection_id
    logging.info("DELETED подія: conn=%s chat=%s ids=%s antidelete_on=%s",
                 conn, ev.chat.id, ev.message_ids, conn in antidelete)
    if conn not in antidelete:
        return
    owner = await get_owner(conn)
    for mid in ev.message_ids:
        key_ = (ev.chat.id, mid)
        if key_ in self_deleted:
            self_deleted.discard(key_)
            continue
        d = cache.pop(key_, None)
        if not d:
            logging.info("Повідомлення %s немає в кеші (написане до запуску бота?)", mid)
            continue
        prefix = "" if d["from_id"] == owner else f"🗑 {d['name']} видалив(ла):\n"
        try:
            if d["kind"]:
                send = getattr(bot, f"send_{d['kind']}")
                kw = {"caption": prefix + (d["caption"] or "")} if d["kind"] in (
                    "photo", "video", "voice", "document", "animation", "audio") else {}
                sent = await send(ev.chat.id, d["file"], business_connection_id=conn, **kw)
            elif d["text"]:
                sent = await bot.send_message(ev.chat.id, prefix + d["text"],
                                              business_connection_id=conn)
            else:
                continue
            # запоминаем переписанное сообщение, чтобы вернуть его и при повторном удалении
            cache[(ev.chat.id, sent.message_id)] = d
        except Exception as e:
            logging.warning("resend failed: %s", e)


@dp.edited_business_message()
async def on_edit(m: Message):
    # обновляем кэш, чтобы antidelete вернул актуальную версию
    if m.from_user:
        remember(m)


async def main():
    load_state()
    me = await bot.get_me()
    logging.info("Запущено: @%s", me.username)
    logging.info("Типи оновлень: %s", dp.resolve_used_update_types())
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())
