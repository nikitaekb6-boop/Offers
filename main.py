import asyncio, html, logging, os, re, sqlite3, uuid
from datetime import datetime, timedelta
from urllib.parse import urlparse, quote
import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    Message, LinkPreviewOptions, InlineKeyboardMarkup, InlineKeyboardButton,
    CallbackQuery, ReplyKeyboardRemove, ReplyKeyboardMarkup, KeyboardButton
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

BOT_TOKEN = os.getenv("BOT_TOKEN", "9142556442:AAEXVOCfH-bzk9q8A40s9OInNJt4agUygYQ").strip()
if not BOT_TOKEN: raise RuntimeError("BOT_TOKEN не задан")

ADMIN_IDS = {int(v.strip()) for v in os.getenv("ADMIN_IDS", "9155739303").split(",") if v.strip().isdigit()}
DB_PATH = "offers.sqlite3"
LIFETIME = 6

EMOJI_CHECK = "5920052658743283381"
EMOJI_CROSS = "5258226313285607065"
EMOJI_GEM = "5807465992363710697"
EMOJI_BOLT = "5843553939672274145"

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
MAIN_BOT_ID = None
RUNNING_BOTS = [bot]
PERSONAL_BOT_TASKS = {}
PERSONAL_BOT_INSTANCES = {}
PENDING_ADMIN_ACTION = {}

db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row
db.execute("PRAGMA journal_mode=WAL")
db.execute("CREATE TABLE IF NOT EXISTS allowed_users (user_id INTEGER PRIMARY KEY)")
db.execute("CREATE TABLE IF NOT EXISTS known_users (user_id INTEGER PRIMARY KEY, username TEXT, full_name TEXT, updated_at TEXT DEFAULT CURRENT_TIMESTAMP)")
db.execute("CREATE TABLE IF NOT EXISTS user_settings (user_id INTEGER NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY (user_id, key))")
db.execute("""CREATE TABLE IF NOT EXISTS offers (offer_id TEXT PRIMARY KEY, seller_id INTEGER NOT NULL, seller_name TEXT NOT NULL, nft_url TEXT NOT NULL, nft_name TEXT NOT NULL, price TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open', buyer_id INTEGER, buyer_name TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP, language TEXT NOT NULL DEFAULT 'ru', recipient_name TEXT, source_bot_id INTEGER, business_chat_id INTEGER, business_message_id INTEGER, business_connection_id TEXT, sender_bot_id INTEGER)""")
db.execute("""CREATE TABLE IF NOT EXISTS connected_bots (bot_id INTEGER PRIMARY KEY, owner_user_id INTEGER NOT NULL, role TEXT NOT NULL DEFAULT 'sender', username TEXT NOT NULL, encrypted_token TEXT NOT NULL, is_active INTEGER NOT NULL DEFAULT 1, connected_at TEXT DEFAULT CURRENT_TIMESTAMP, UNIQUE(owner_user_id, role))""")
db.commit()

def emoji(eid, fallback): return f'<tg-emoji emoji-id="{eid}">{fallback}</tg-emoji>'
def safe(v): return html.escape(str(v or ""))
def bold(t):
    t = (t or "").strip()
    return t if t.startswith("<b>") and t.endswith("</b>") else f"<b>{t}</b>"

def connected_bot_owner(bot_id: int):
    return db.execute("SELECT owner_user_id, username, role FROM connected_bots WHERE bot_id = ? AND is_active = 1", (bot_id,)).fetchone()

def is_allowed(uid):
    if uid in ADMIN_IDS: return True
    return db.execute("SELECT 1 FROM allowed_users WHERE user_id = ?", (uid,)).fetchone() is not None

def remember_user(u):
    if not u: return
    db.execute("INSERT INTO known_users(user_id, username, full_name, updated_at) VALUES (?, ?, ?, CURRENT_TIMESTAMP) ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, full_name=excluded.full_name, updated_at=CURRENT_TIMESTAMP", (u.id, u.username, u.full_name))
    db.commit()

def resolve_user_id(value: str):
    value = (value or "").strip()
    if value.isdigit(): return int(value), None
    username = value[1:] if value.startswith("@") else value
    if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", username): return None, "Укажите ID или @username."
    row = db.execute("SELECT user_id FROM known_users WHERE lower(username) = lower(?) ORDER BY updated_at DESC LIMIT 1", (username,)).fetchone()
    return (int(row["user_id"]), None) if row else (None, f"@{username} не найден.")

def parse_nft_link(value: str):
    value = (value or "").strip()
    md = re.fullmatch(r"\[[^\]]+\]\((https?://[^\s)]+)\)", value)
    if md: value = md.group(1)
    value = value.strip("<>\"'` ").rstrip(".,;!?)]")
    if value.startswith("t.me/"): value = "https://" + value
    parsed = urlparse(value)
    if parsed.netloc.lower() not in {"t.me", "www.t.me"}: return None
    match = re.fullmatch(r"/nft/([A-Za-z0-9_-]+)/?", parsed.path)
    if not match: return None
    slug = match.group(1)
    return f"https://t.me/nft/{slug}", re.sub(r"(?<=[a-z])(?=[A-Z])", " ", slug)

def get_offer(oid): return db.execute("SELECT * FROM offers WHERE offer_id = ?", (oid,)).fetchone()

def expire_offer_if_needed(row):
    if row and row["status"] == "open":
        try: created = datetime.fromisoformat(row["created_at"])
        except: return row
        if datetime.utcnow() > created + timedelta(hours=LIFETIME):
            db.execute("UPDATE offers SET status = 'expired' WHERE offer_id = ? AND status = 'open'", (row["offer_id"],))
            db.commit()
            return get_offer(row["offer_id"])
    return row

def offer_recipient(row) -> str:
    try: recipient = row["recipient_name"]
    except: recipient = None
    return str(recipient or row["seller_name"] or "").strip()

def transfer_gift_link(row) -> str | None:
    rec = offer_recipient(row)
    if not rec.startswith("@"): return None
    u = rec[1:].strip()
    if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", u): return None
    return f"tg://send_gift?to={quote(u, safe='')}&r={quote(str(row['offer_id']).strip(), safe='')}"

def nft_preview_options(row) -> LinkPreviewOptions:
    return LinkPreviewOptions(url=row["nft_url"], show_above_text=True)

def nft_title_link(row) -> str: return f'<a href="{safe(row["nft_url"])}">{safe(row["nft_name"])}</a>'

def offer_language(row) -> str:
    try: return "en" if row["language"] == "en" else "ru"
    except: return "ru"

def make_offer_text(row) -> str:
    created = datetime.fromisoformat(row["created_at"])
    left = max(0, int((created + timedelta(hours=LIFETIME) - datetime.utcnow()).total_seconds()))
    h, rem = divmod(left, 3600); m = rem // 60
    if offer_language(row) == "en":
        return f"User {safe(row['seller_name'])} offers you {safe(row['price'])} for the gift {nft_title_link(row)}.\n\n{emoji(EMOJI_BOLT, '⚡')} Offer expires in {h} h. {m:02d} m."
    return f"Получен запрос на {safe(row['price'])} за {nft_title_link(row)}.\n\n{emoji(EMOJI_BOLT, '⚡')} До истечения осталось {h} ч. {m:02d} м."

def make_accepted_text(row) -> str:
    if offer_language(row) == "en": return f"{emoji(EMOJI_CHECK, '✅')} Transaction created.\nStatus: paid, awaiting item transfer."
    return f"{emoji(EMOJI_CHECK, '✅')} Транзакция создана.\nСтатус: оплачено, ожидается передача."

def make_accepted_return_text(row) -> str:
    if offer_language(row) == "en": return f"{emoji(EMOJI_GEM, '💎')} Gift: {nft_title_link(row)} successfully sold!"
    return f"{emoji(EMOJI_GEM, '💎')} <b>Готово к передаче</b>\n\nПодарок: {nft_title_link(row)}\nСтоимость: {safe(row['price'])}"

def make_how_to_text(row) -> str:
    if offer_language(row) == "en": return f"{emoji(EMOJI_GEM, '💎')} How to transfer:\n1. Transfer the gift.\n2. Tap Transfer NFT.\n3. Confirm."
    return f"{emoji(EMOJI_GEM, '💎')} <b>Инструкция по передаче NFT</b>\n\n1. Передайте подарок получателю.\n2. Нажмите «Передать NFT».\n3. Подтвердите передачу."

def make_keyboard(row) -> InlineKeyboardMarkup | None:
    b = InlineKeyboardBuilder()
    oid = row["offer_id"]; st = row["status"]; en = offer_language(row) == "en"
    if st == "open":
        b.row(InlineKeyboardButton(text="✕ Decline" if en else "✕ Отклонить", callback_data=f"decline:{oid}", icon_custom_emoji_id=EMOJI_CROSS), InlineKeyboardButton(text="✓ Accept" if en else "✓ Принять", callback_data=f"accept:{oid}", icon_custom_emoji_id=EMOJI_CHECK))
    elif st == "accepted":
        b.row(InlineKeyboardButton(text="Confirm transfer" if en else "Подтвердить передачу", callback_data=f"transfer_info:{oid}", icon_custom_emoji_id=EMOJI_CHECK))
    elif st == "how":
        b.row(InlineKeyboardButton(text="Back" if en else "Вернуться", callback_data=f"back:{oid}"))
    elif st == "accepted_return":
        b.row(InlineKeyboardButton(text="Transfer NFT" if en else "Передать NFT", callback_data=f"transfer_info:{oid}", icon_custom_emoji_id=EMOJI_GEM))
    elif st == "transferred":
        b.row(InlineKeyboardButton(text="Confirm receipt" if en else "Подтвердить получение", callback_data=f"received:{oid}", icon_custom_emoji_id=EMOJI_CHECK))
    return b.as_markup() if b.buttons else None

def control_panel_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="🎯 Получатель NFT"), KeyboardButton(text="👤 Текущий")], [KeyboardButton(text="🆔 Мой ID")], [KeyboardButton(text="🤖 Бот-генератор")], [KeyboardButton(text="📨 Бот-отправщик")], [KeyboardButton(text="📋 Мои боты")], [KeyboardButton(text="🔌 Отключить")]], resize_keyboard=True, is_persistent=True)

@dp.message(CommandStart())
async def start(m: Message):
    remember_user(m.from_user)
    if MAIN_BOT_ID is not None and m.bot.id != MAIN_BOT_ID: return await m.answer("Служебный бот.", reply_markup=ReplyKeyboardRemove())
    if not is_allowed(m.from_user.id): return await m.answer("⛔ Доступ заблокирован.")
    await m.answer("🎁 <b>NFT OFFER</b>\n\nВыбери действие:", parse_mode="HTML", reply_markup=control_panel_keyboard())

@dp.message(Command("menu"))
async def menu(m: Message): return await start(m)

@dp.message(F.text.in_({"🎯 Получатель NFT", "👤 Текущий", "🆔 Мой ID", "🤖 Бот-генератор", "📨 Бот-отправщик", "📋 Мои боты", "🔌 Отключить"}))
async def control_panel_button(m: Message):
    if not is_allowed(m.from_user.id): return await m.answer("⛔ Доступ заблокирован.")
    txt = m.text
    if txt == "🆔 Мой ID": await m.answer(f"🆔 ID: <code>{m.from_user.id}</code>", parse_mode="HTML")
    elif txt == "🤖 Бот-генератор": await m.answer("Введи: <code>/connect_creator TOKEN</code>", parse_mode="HTML")
    elif txt == "📨 Бот-отправщик": await m.answer("Введи: <code>/connect_sender TOKEN</code>", parse_mode="HTML")
    elif txt == "🎯 Получатель NFT": await m.answer("Введи: <code>/setrecipient @username</code>", parse_mode="HTML")
    elif txt == "👤 Текущий":
        row = db.execute("SELECT value FROM user_settings WHERE user_id=? AND key='gift_recipient'", (m.from_user.id,)).fetchone()
        await m.answer(f"👤 Получатель: {safe(row['value']) if row else 'не задан'}", parse_mode="HTML")
    elif txt == "📋 Мои боты":
        rows = db.execute("SELECT username, role FROM connected_bots WHERE owner_user_id=? AND is_active=1", (m.from_user.id,)).fetchall()
        await m.answer(f"📋 Генератор: @{next((r['username'] for r in rows if r['role']=='creator'), 'нет')}\nОтправщик: @{next((r['username'] for r in rows if r['role']=='sender'), 'нет')}")
    elif txt == "🔌 Отключить":
        rows = db.execute("SELECT bot_id FROM connected_bots WHERE owner_user_id=? AND is_active=1", (m.from_user.id,)).fetchall()
        for r in rows: await stop_personal_bot(r["bot_id"])
        await m.answer("🔌 Боты отключены." if rows else "Нет ботов.")

@dp.message(Command("setrecipient"))
async def set_recipient(m: Message):
    parts = (m.text or "").split(maxsplit=1)
    if len(parts) != 2: return await m.answer("Формат: /setrecipient @username")
    val = parts[1].strip()
    if val.lower() == "off":
        db.execute("DELETE FROM user_settings WHERE user_id = ? AND key = 'gift_recipient'", (m.from_user.id,)); db.commit(); return await m.answer("Сброшено.")
    if not re.fullmatch(r"@[A-Za-z0-9_]{5,32}", val): return await m.answer("Неверный username.")
    db.execute("INSERT INTO user_settings(user_id, key, value) VALUES (?, 'gift_recipient', ?) ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value", (m.from_user.id, val)); db.commit()
    await m.answer(f"Получатель: {safe(val)}")

@dp.message(Command("hash"))
async def create_offer_hash(m: Message):
    if m.chat.type != "private": return
    creator = connected_bot_owner(m.bot.id)
    if not creator or creator["role"] != "creator" or not is_allowed(m.from_user.id): return
    parts = (m.text or "").split(maxsplit=2)
    if len(parts) != 3: return await m.answer("Формат: /hash <link> <price>")
    parsed = parse_nft_link(parts[1])
    pm = re.fullmatch(r"(\d+)\s*(⭐|stars?|gram|grams|g)?", parts[2].strip(), re.I)
    if not parsed or not pm or int(pm.group(1)) <= 0: return await m.answer("Ошибка ссылки или цены.")
    amount = int(pm.group(1)); cur = (pm.group(2) or "stars").lower()
    price = f"{amount} Gram 💎" if cur in {"gram","grams","g"} else f"{amount} ⭐"
    uid = uuid.uuid4().hex[:8]
    seller = f"@{m.from_user.username}" if m.from_user.username else m.from_user.full_name
    rec = db.execute("SELECT value FROM user_settings WHERE user_id = ? AND key = 'gift_recipient'", (m.from_user.id,)).fetchone()
    db.execute("INSERT INTO offers (offer_id, seller_id, seller_name, nft_url, nft_name, price, language, recipient_name, source_bot_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (uid, m.from_user.id, seller, parsed[0], parsed[1], price, "ru", rec["value"] if rec else seller, m.bot.id)); db.commit()
    await m.answer(f"<b>Оффер создан.</b>\n\nХеш:\n<code>{uid}</code>", parse_mode="HTML")

@dp.business_message(F.text)
async def handle_business_hash(m: Message):
    if not m.business_connection_id or not m.text or (MAIN_BOT_ID is not None and m.bot.id == MAIN_BOT_ID) or m.chat.type != "private": return
    owner = connected_bot_owner(m.bot.id)
    if not owner or owner["role"] != "sender" or not m.from_user or m.from_user.id != owner["owner_user_id"]: return
    code = m.text.strip().lower()
    if not re.fullmatch(r"[a-f0-9]{7,12}", code): return
    row = get_offer(code)
    if not row or row["seller_id"] != owner["owner_user_id"]: return
    row = expire_offer_if_needed(row)
    if row["status"] != "open" or row["business_message_id"]: return
    try:
        sent = await m.bot.send_message(chat_id=m.chat.id, text=bold(make_offer_text(row)), parse_mode="HTML", link_preview_options=nft_preview_options(row), reply_markup=make_keyboard(row), business_connection_id=m.business_connection_id)
        db.execute("UPDATE offers SET business_chat_id=?, business_message_id=?, business_connection_id=?, sender_bot_id=? WHERE offer_id=?", (m.chat.id, sent.message_id, m.business_connection_id, m.bot.id, code)); db.commit()
    except Exception as e: logging.error(e)

async def update_offer_message(c: CallbackQuery, row, text: str = None):
    bm = c.message if c.message and getattr(c.message, "business_connection_id", None) else None
    if not bm: return
    if text is None:
        if row["status"] == "open": text = make_offer_text(row)
        elif row["status"] == "accepted": text = make_accepted_text(row)
        elif row["status"] == "accepted_return": text = make_accepted_return_text(row)
        elif row["status"] == "how": text = make_how_to_text(row)
        elif row["status"] == "declined": text = "❌ Предложение отклонено."
        elif row["status"] == "expired": text = "⌛ Срок действия истёк."
        elif row["status"] == "transferred": text = "🎁 Подарок передан."
        elif row["status"] == "completed": text = "✅ Сделка завершена."
    try:
        if row["sender_bot_id"] and c.bot.id != row["sender_bot_id"]: return
        await c.bot.edit_message_text(chat_id=bm.chat.id, message_id=bm.message_id, business_connection_id=bm.business_connection_id, text=bold(text), parse_mode="HTML", link_preview_options=nft_preview_options(row), reply_markup=make_keyboard(row))
    except Exception as e: logging.error(e)

@dp.callback_query(F.data.startswith(("accept:", "decline:", "how:", "back:", "transfer_info:", "received:")))
async def handle_offer_button(c: CallbackQuery):
    action, oid = c.data.split(":", 1)
    row = get_offer(oid)
    if not row: return await c.answer("Не найдено.", show_alert=True)
    row = expire_offer_if_needed(row)
    if row["status"] == "expired": await update_offer_message(c, row); return await c.answer("Истекло.", show_alert=True)
    uid = c.from_user.id
    if action == "accept":
        if row["status"] != "open" or uid == row["seller_id"]: return await c.answer("Ошибка.", show_alert=True)
        bname = f"@{c.from_user.username}" if c.from_user.username else c.from_user.full_name
        if db.execute("UPDATE offers SET status = 'accepted', buyer_id = ?, buyer_name = ? WHERE offer_id = ? AND status = 'open'", (uid, bname, oid)).rowcount != 1: return await c.answer("Уже принято.", show_alert=True)
        db.commit(); await update_offer_message(c, get_offer(oid)); await c.answer("Принято.")
    elif action == "decline":
        if row["status"] != "open": return await c.answer("Ошибка.", show_alert=True)
        db.execute("UPDATE offers SET status = 'declined' WHERE offer_id = ? AND status = 'open'", (oid,)); db.commit(); await update_offer_message(c, get_offer(oid)); await c.answer("Отклонено.")
    elif action in {"how", "transfer_info"}:
        if uid != row["buyer_id"] or row["status"] not in {"accepted", "accepted_return", "how"}: return await c.answer("Ошибка.", show_alert=True)
        db.execute("UPDATE offers SET status = 'how' WHERE offer_id = ?", (oid,)); db.commit(); await update_offer_message(c, get_offer(oid)); await c.answer()
    elif action == "back":
        if uid != row["buyer_id"] or row["status"] != "how": return await c.answer("Ошибка.", show_alert=True)
        db.execute("UPDATE offers SET status = 'accepted_return' WHERE offer_id = ?", (oid,)); db.commit(); await update_offer_message(c, get_offer(oid)); await c.answer()
    elif action == "received":
        if uid != row["buyer_id"] or row["status"] != "transferred": return await c.answer("Ошибка.", show_alert=True)
        db.execute("UPDATE offers SET status = 'completed' WHERE offer_id = ?", (oid,)); db.commit(); await update_offer_message(c, get_offer(oid)); await c.answer("Получено.")

@dp.message(Command("connect_creator", "connect_sender", "connect"))
async def connect_personal_bot(m: Message):
    if m.chat.type != "private" or MAIN_BOT_ID is None or m.bot.id != MAIN_BOT_ID: return
    cmd = (m.text or "").split(maxsplit=1)[0].split("@")[0].lower()
    role = "creator" if cmd == "/connect_creator" else "sender"
    parts = (m.text or "").split(maxsplit=1)
    if len(parts) != 2: return await m.answer("Формат: /connect_creator TOKEN")
    token = parts[1].strip(); temp = None
    try:
        temp = Bot(token=token); info = await temp.get_me()
        if not info.is_bot or info.id == MAIN_BOT_ID: return await m.answer("Нужен отдельный бот.")
        if db.execute("SELECT 1 FROM connected_bots WHERE bot_id=? AND is_active=1 AND owner_user_id!=?", (info.id, m.from_user.id)).fetchone(): return await m.answer("Бот занят.")
        prev = db.execute("SELECT bot_id FROM connected_bots WHERE owner_user_id=? AND role=? AND is_active=1", (m.from_user.id, role)).fetchone()
        if prev and prev["bot_id"] != info.id: await stop_personal_bot(prev["bot_id"])
        db.execute("INSERT INTO connected_bots(bot_id, owner_user_id, role, username, encrypted_token, is_active) VALUES (?, ?, ?, ?, ?, 1) ON CONFLICT(bot_id) DO UPDATE SET is_active=1", (info.id, m.from_user.id, role, info.username, token)); db.commit()
        await launch_personal_bot(temp, info.id); temp = None; await m.answer(f"✅ @{info.username} подключён.")
    except Exception as e: logging.error(e); await m.answer("Ошибка.")
    finally:
        if temp: await temp.session.close()

async def stop_personal_bot(bot_id: int):
    db.execute("UPDATE connected_bots SET is_active = 0 WHERE bot_id = ?", (bot_id,)); db.commit()
    task = PERSONAL_BOT_TASKS.pop(bot_id, None)
    if task: task.cancel(); await asyncio.gather(task, return_exceptions=True)
    else:
        inst = PERSONAL_BOT_INSTANCES.pop(bot_id, None)
        if inst: await inst.session.close()

async def _personal_bot_polling(personal_bot: Bot):
    bot_id = None
    try:
        bot_id = (await personal_bot.get_me()).id; offset = None; allowed = dp.resolve_used_update_types()
        while True:
            try:
                updates = await personal_bot.get_updates(offset=offset, timeout=30, allowed_updates=allowed)
                for update in updates: offset = update.update_id + 1; await dp.feed_update(personal_bot, update)
            except asyncio.CancelledError: raise
            except Exception: await asyncio.sleep(5)
    except asyncio.CancelledError: raise
    finally:
        if bot_id is not None:
            PERSONAL_BOT_TASKS.pop(bot_id, None); PERSONAL_BOT_INSTANCES.pop(bot_id, None)
            global RUNNING_BOTS; RUNNING_BOTS = [bot, *PERSONAL_BOT_INSTANCES.values()]
        await personal_bot.session.close()

async def launch_personal_bot(personal_bot: Bot, expected_bot_id: int):
    info = await personal_bot.get_me()
    if info.id != expected_bot_id or (MAIN_BOT_ID is not None and info.id == MAIN_BOT_ID): raise RuntimeError("Bot mismatch")
    old_task = PERSONAL_BOT_TASKS.get(info.id)
    if old_task and not old_task.done(): old_task.cancel(); await asyncio.gather(old_task, return_exceptions=True)
    await personal_bot.delete_webhook(drop_pending_updates=True)
    PERSONAL_BOT_INSTANCES[info.id] = personal_bot
    global RUNNING_BOTS; RUNNING_BOTS = [bot, *PERSONAL_BOT_INSTANCES.values()]
    PERSONAL_BOT_TASKS[info.id] = asyncio.create_task(_personal_bot_polling(personal_bot), name=f"pb-{info.id}")

async def main():
    global MAIN_BOT_ID, RUNNING_BOTS
    me = await bot.get_me(); MAIN_BOT_ID = me.id
    db.execute("UPDATE offers SET source_bot_id = ? WHERE source_bot_id IS NULL", (MAIN_BOT_ID,)); db.commit()
    db.execute("UPDATE connected_bots SET is_active = 0 WHERE bot_id = ?", (MAIN_BOT_ID,)); db.commit()
    for item in db.execute("SELECT bot_id, encrypted_token FROM connected_bots WHERE is_active = 1 AND bot_id != ?", (MAIN_BOT_ID,)).fetchall():
        pb = None
        try: pb = Bot(token=item["encrypted_token"]); await launch_personal_bot(pb, item["bot_id"]); pb = None
        except Exception as e: logging.error(e)
        finally:
            if pb: await pb.session.close()
    RUNNING_BOTS = [bot, *PERSONAL_BOT_INSTANCES.values()]
    logging.info("Bot @%s started", me.username)
    await bot.delete_webhook(drop_pending_updates=True)
    try: await dp.start_polling(bot)
    finally:
        tasks = list(PERSONAL_BOT_TASKS.values())
        for t in tasks: t.cancel()
        if tasks: await asyncio.gather(*tasks, return_exceptions=True)
        await bot.session.close(); db.close()

if __name__ == "__main__": asyncio.run(main())
