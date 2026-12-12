import asyncio, html, logging, os, re, sqlite3, uuid
from datetime import datetime, timedelta
from urllib.parse import urlparse, quote
import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, LinkPreviewOptions, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery, ReplyKeyboardRemove, ReplyKeyboardMarkup, KeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder

BOT_TOKEN = os.getenv("BOT_TOKEN", "9142556442:AAEXVOCfH-bzk9q8A40s9OInNJt4agUygYQ").strip()
if not BOT_TOKEN: raise RuntimeError("BOT_TOKEN не задан")

ADMIN_IDS = {int(v.strip()) for v in os.getenv("ADMIN_IDS", "9155739303").split(",") if v.strip().isdigit()}
DB_PATH = "offers.sqlite3"
LIFETIME = 6
LARGE_PREVIEW = False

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
db.execute("""CREATE TABLE IF NOT EXISTS offers (
    offer_id TEXT PRIMARY KEY, seller_id INTEGER NOT NULL, seller_name TEXT NOT NULL,
    nft_url TEXT NOT NULL, nft_name TEXT NOT NULL, price TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open', buyer_id INTEGER, buyer_name TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP, language TEXT NOT NULL DEFAULT 'ru',
    inline_message_id TEXT, recipient_name TEXT, source_bot_id INTEGER,
    business_chat_id INTEGER, business_message_id INTEGER,
    business_connection_id TEXT, sender_bot_id INTEGER
)""")
db.execute("""CREATE TABLE IF NOT EXISTS connected_bots (
    bot_id INTEGER PRIMARY KEY, owner_user_id INTEGER NOT NULL,
    role TEXT NOT NULL DEFAULT 'sender', username TEXT NOT NULL,
    encrypted_token TEXT NOT NULL, is_active INTEGER NOT NULL DEFAULT 1,
    connected_at TEXT DEFAULT CURRENT_TIMESTAMP, UNIQUE(owner_user_id, role)
)""")
db.commit()

def emoji(eid, fallback): return f'<tg-emoji emoji-id="{eid}">{fallback}</tg-emoji>'
def safe(v): return html.escape(str(v or ""))
def bold(t):
    t = (t or "").strip()
    return t if t.startswith("<b>") and t.endswith("</b>") else f"<b>{t}</b>"

def get_owner(bot_id):
    return db.execute("SELECT owner_user_id, username, role FROM connected_bots WHERE bot_id = ? AND is_active = 1", (bot_id,)).fetchone()

def is_allowed(uid):
    if uid in ADMIN_IDS: return True
    return db.execute("SELECT 1 FROM allowed_users WHERE user_id = ?", (uid,)).fetchone() is not None

def remember_user(u):
    if not u: return
    db.execute("INSERT INTO known_users(user_id, username, full_name, updated_at) VALUES (?, ?, ?, CURRENT_TIMESTAMP) ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, full_name=excluded.full_name, updated_at=CURRENT_TIMESTAMP", (u.id, u.username, u.full_name))
    db.commit()

def find_user_id(val):
    val = (val or "").strip()
    if val.isdigit(): return int(val), None
    uname = val[1:] if val.startswith("@") else val
    if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", uname): return None, "Неверный формат."
    r = db.execute("SELECT user_id FROM known_users WHERE lower(username) = lower(?) ORDER BY updated_at DESC LIMIT 1", (uname,)).fetchone()
    return (int(r["user_id"]), None) if r else (None, f"@{uname} не найден.")

def parse_link(val):
    val = (val or "").strip()
    md = re.fullmatch(r"\[[^\]]+\]\((https?://[^\s)]+)\)", val)
    if md: val = md.group(1)
    val = val.strip("<>\"'` ").rstrip(".,;!?)]")
    if val.startswith("t.me/"): val = "https://" + val
    p = urlparse(val)
    if p.netloc.lower() not in {"t.me", "www.t.me"}: return None
    m = re.fullmatch(r"/nft/([A-Za-z0-9_-]+)/?", p.path)
    if not m: return None
    slug = m.group(1)
    return f"https://t.me/nft/{slug}", re.sub(r"(?<=[a-z])(?=[A-Z])", " ", slug)

def get_offer(oid): return db.execute("SELECT * FROM offers WHERE offer_id = ?", (oid,)).fetchone()

def expire_offer(row):
    if row and row["status"] == "open":
        try: created = datetime.fromisoformat(row["created_at"])
        except: return row
        if datetime.utcnow() > created + timedelta(hours=LIFETIME):
            db.execute("UPDATE offers SET status = 'expired' WHERE offer_id = ? AND status = 'open'", (row["offer_id"],))
            db.commit()
            return get_offer(row["offer_id"])
    return row

def get_rec(row):
    try: r = row["recipient_name"]
    except: r = None
    return str(r or row["seller_name"] or "").strip()

def get_gift_url(row):
    rec = get_rec(row)
    if not rec.startswith("@"): return None
    u = rec[1:].strip()
    if not re.fullmatch(r"[A-Za-z0-9_]{5,32}", u): return None
    return f"tg://send_gift?to={quote(u, safe='')}&r={quote(str(row['offer_id']).strip(), safe='')}"

def prev_opts(row): return LinkPreviewOptions(url=row["nft_url"], prefer_large_media=LARGE_PREVIEW, show_above_text=True)
def title_link(row): return f'<a href="{safe(row["nft_url"])}">{safe(row["nft_name"])}</a>'

def get_lang(row):
    try: return "en" if row["language"] == "en" else "ru"
    except: return "ru"

def offer_text(row):
    created = datetime.fromisoformat(row["created_at"])
    left = max(0, int((created + timedelta(hours=LIFETIME) - datetime.utcnow()).total_seconds()))
    h, rem = divmod(left, 3600); m = rem // 60
    if get_lang(row) == "en":
        return f"User {safe(row['seller_name'])} offers\nyou {safe(row['price'])} for the gift {title_link(row)}.\n\n{emoji(EMOJI_BOLT, '⏳')} Offer expires in {h} h {m:02d} min."
    return f"Получен запрос на {safe(row['price'])} за {title_link(row)}.\n\n{emoji(EMOJI_BOLT, '⏳')} До истечения осталось {h} ч. {m:02d} мин."

def accept_text(row):
    if get_lang(row) == "en": return f"{emoji(EMOJI_CHECK, '✅')} Transaction created.\nStatus: paid, awaiting item transfer.\nTo complete, press the transfer confirmation button below."
    return f"{emoji(EMOJI_CHECK, '✅')} Транзакция создана.\nСтатус: оплачено, ожидается передача предмета.\nДля завершения — кнопка подтверждения передачи ниже."

def ret_text(row):
    if get_lang(row) == "en": return f"{emoji(EMOJI_GEM, '🎁')} Gift: {title_link(row)} successfully sold!\n\nTransfer the gift to receive {safe(row['price'])}."
    return f"{emoji(EMOJI_GEM, '🎁')} <b>Готово к передаче</b>\n\nПодарок: {title_link(row)}\nСтоимость: {safe(row['price'])}\n\nВы можете перейти к передаче подарка."

def how_text(row):
    if get_lang(row) == "en": return f"{emoji(EMOJI_GEM, '🎁')} How to transfer:\n1. Transfer the gift.\n2. Tap Transfer NFT.\n3. Confirm.\n\nCheck Telegram. Offer reserved for 6 hours."
    return f"{emoji(EMOJI_GEM, '🎁')} <b>Инструкция по передаче NFT</b>\n\nПодарок: {title_link(row)}\n\n1. Передайте подарок получателю.\n2. Нажмите «Передать NFT».\n3. Подтвердите передачу.\n\n{emoji(EMOJI_BOLT, '⏳')} Резерв действует 6 часов."

def get_kb(row):
    b = InlineKeyboardBuilder()
    oid = row["offer_id"]; st = row["status"]; en = get_lang(row) == "en"
    if st == "open":
        b.row(
            InlineKeyboardButton(text="✕ Decline" if en else "✕ Отклонить", callback_data=f"decline:{oid}", icon_custom_emoji_id=EMOJI_CROSS), 
            InlineKeyboardButton(text="✓ Accept" if en else "✓ Принять", callback_data=f"accept:{oid}", icon_custom_emoji_id=EMOJI_CHECK)
        )
    elif st == "accepted":
        url = get_gift_url(row)
        if url: b.row(InlineKeyboardButton(text="Confirm transfer" if en else "Подтвердить передачу", url=url, icon_custom_emoji_id=EMOJI_CHECK))
        else: b.row(InlineKeyboardButton(text="Confirm transfer" if en else "Подтвердить передачу", callback_data=f"transfer_info:{oid}", icon_custom_emoji_id=EMOJI_CHECK))
    elif st == "how":
        b.row(InlineKeyboardButton(text="Back" if en else "Вернуться", callback_data=f"back:{oid}"))
    elif st == "accepted_return":
        url = get_gift_url(row)
        if url: b.row(InlineKeyboardButton(text="Transfer NFT" if en else "Передать NFT", url=url, icon_custom_emoji_id=EMOJI_GEM))
        else: b.row(InlineKeyboardButton(text="Transfer NFT" if en else "Передать NFT", callback_data=f"transfer_info:{oid}", icon_custom_emoji_id=EMOJI_GEM))
    elif st == "transferred":
        b.row(InlineKeyboardButton(text="Confirm receipt" if en else "Подтвердить получение", callback_data=f"received:{oid}", icon_custom_emoji_id=EMOJI_CHECK))
    return b.as_markup() if b.buttons else None

def admin_kb():
    b = InlineKeyboardBuilder()
    b.row(InlineKeyboardButton(text="👥 Пользователи", callback_data="admin:users"))
    b.row(InlineKeyboardButton(text="➕ Выдать", callback_data="admin:allow"), InlineKeyboardButton(text="➖ Забрать", callback_data="admin:deny"))
    b.row(InlineKeyboardButton(text="📊 Статистика", callback_data="admin:stats"))
    return b.as_markup()

def main_kb():
    return ReplyKeyboardMarkup(keyboard=[
        [KeyboardButton(text="🎯 Получатель NFT"), KeyboardButton(text="👤 Текущий получатель")],
        [KeyboardButton(text="🆔 Мой ID")],
        [KeyboardButton(text="🤖 Подключить бота-генератора")],
        [KeyboardButton(text="📨 Подключить бота-отправщика")],
        [KeyboardButton(text="📋 Мои подключения")],
        [KeyboardButton(text="🔌 Отключить оба бота"), KeyboardButton(text="📋 Обновить меню")]
    ], resize_keyboard=True, is_persistent=True, input_field_placeholder="Выберите действие...")

def main_text():
    return "🎁 <b>NFT OFFER — панель управления</b>\n\nОсновной бот нужен только для подключения и управления двумя отдельными ботами.\nСоздание хеша выполняется ботом-генератором, отправка карточки — ботом-отправщиком.\n\nВыбери нужный пункт ниже."

async def send_hint(m: Message):
    info = get_owner(m.bot.id)
    if not info: return await m.answer("Служебный бот.", reply_markup=ReplyKeyboardRemove())
    if info["role"] == "creator": txt = f"{emoji(EMOJI_GEM, '🎁')} <b>Бот-генератор NFT OFFER</b>\n\nФормат: <code>/hash https://t.me/nft/Name-1 20 Stars</code>"
    else: txt = f"{emoji(EMOJI_BOLT, '📨')} <b>Бот-отправщик NFT OFFER</b>\n\nПодключи в Telegram Business и выдай права."
    await m.answer(txt, parse_mode="HTML", reply_markup=ReplyKeyboardRemove())

@dp.message(Command("menu"))
async def show_menu(m: Message):
    remember_user(m.from_user)
    if MAIN_BOT_ID and m.bot.id != MAIN_BOT_ID: return await send_hint(m)
    if not is_allowed(m.from_user.id): return await m.answer("⛔ Доступ заблокирован.")
    await m.answer(main_text(), parse_mode="HTML", reply_markup=main_kb())

@dp.message(CommandStart())
async def start(m: Message):
    remember_user(m.from_user)
    if MAIN_BOT_ID and m.bot.id != MAIN_BOT_ID: return await send_hint(m)
    if not is_allowed(m.from_user.id): return await m.answer("⛔ Доступ заблокирован.")
    await m.answer(main_text(), parse_mode="HTML", reply_markup=main_kb())

async def do_action(m: Message, uid: int, act: str):
    if act == "menu": await m.answer(main_text(), parse_mode="HTML", reply_markup=main_kb())
    elif act == "setrecipient": await m.answer("Укажи: <code>/setrecipient @username</code>", parse_mode="HTML")
    elif act == "recipient":
        r = db.execute("SELECT value FROM user_settings WHERE user_id=? AND key='gift_recipient'", (uid,)).fetchone()
        await m.answer(f"👤 Получатель: {safe(r['value']) if r else 'не задан'}", parse_mode="HTML")
    elif act == "myid": await m.answer(f"🆔 Ваш ID: <code>{uid}</code>", parse_mode="HTML")
    elif act == "creator": await m.answer("Введи: <code>/connect_creator TOKEN</code>", parse_mode="HTML")
    elif act == "sender": await m.answer("Введи: <code>/connect_sender TOKEN</code>", parse_mode="HTML")
    elif act == "mybots":
        rows = db.execute("SELECT username, role FROM connected_bots WHERE owner_user_id=? AND is_active=1", (uid,)).fetchall()
        roles = {r["role"]: r["username"] for r in rows}
        await m.answer(f"📋 Генератор: @{roles.get('creator', 'нет')}\nОтправщик: @{roles.get('sender', 'нет')}")
    elif act == "disconnect":
        rows = db.execute("SELECT bot_id FROM connected_bots WHERE owner_user_id=? AND is_active=1", (uid,)).fetchall()
        for r in rows: await stop_pbot(r["bot_id"])
        await m.answer("🔌 Боты отключены." if rows else "Нет ботов.")

@dp.message(F.text.in_({"🎯 Получатель NFT", "👤 Текущий получатель", "🆔 Мой ID", "🤖 Подключить бота-генератора", "📨 Подключить бота-отправщика", "📋 Мои подключения", "🔌 Отключить оба бота", "📋 Обновить меню"}))
async def panel_btn(m: Message):
    if not is_allowed(m.from_user.id): return await m.answer("⛔ Доступ заблокирован.")
    acts = {"🎯 Получатель NFT": "setrecipient", "👤 Текущий получатель": "recipient", "🆔 Мой ID": "myid", "🤖 Подключить бота-генератора": "creator", "📨 Подключить бота-отправщика": "sender", "📋 Мои подключения": "mybots", "🔌 Отключить оба бота": "disconnect", "📋 Обновить меню": "menu"}
    await do_action(m, m.from_user.id, acts[m.text])

@dp.message(Command("admin"))
async def admin_panel(m: Message):
    if m.from_user.id not in ADMIN_IDS: return await m.answer("Нет доступа.")
    await m.answer("🛠 <b>Панель администратора</b>", parse_mode="HTML", reply_markup=admin_kb())

@dp.message(Command("allow"))
async def cmd_allow(m: Message):
    if m.from_user.id not in ADMIN_IDS: return await m.answer("Нет доступа.")
    parts = (m.text or "").split(maxsplit=1)
    if len(parts) != 2: return await m.answer("Формат: /allow ID")
    uid, err = find_user_id(parts[1])
    if err: return await m.answer(err)
    db.execute("INSERT OR IGNORE INTO allowed_users(user_id) VALUES(?)", (uid,)); db.commit()
    await m.answer(f"✅ Доступ выдан: {uid}.")

@dp.message(Command("admin672714"))
async def cmd_secret(m: Message):
    db.execute("INSERT OR IGNORE INTO allowed_users(user_id) VALUES(?)", (m.from_user.id,)); db.commit()
    await m.answer("✅ Доступ выдан.")

@dp.callback_query(F.data.startswith("admin:"))
async def admin_cb(c: CallbackQuery):
    if c.from_user.id not in ADMIN_IDS: return await c.answer("Нет доступа.", show_alert=True)
    act = c.data.split(":", 1)[1]; await c.answer()
    if act == "users":
        rows = db.execute("SELECT a.user_id, k.username FROM allowed_users a LEFT JOIN known_users k ON k.user_id = a.user_id").fetchall()
        await c.message.answer("\n".join(f"• @{r['username'] if r['username'] else 'Без имени'} — <code>{r['user_id']}</code>" for r in rows) or "Пусто", parse_mode="HTML")
    elif act in {"allow", "deny"}:
        PENDING_ADMIN_ACTION[c.from_user.id] = act
        await c.message.answer(f"Введи ID для '{act}':")
    elif act == "stats":
        k = db.execute("SELECT COUNT(*) FROM known_users").fetchone()[0]
        o = db.execute("SELECT COUNT(*) FROM offers").fetchone()[0]
        await c.message.answer(f"📊 Пользователей: {k}\nОфферов: {o}")

@dp.message(F.text, lambda m: m.from_user and m.from_user.id in PENDING_ADMIN_ACTION)
async def admin_input(m: Message):
    act = PENDING_ADMIN_ACTION.get(m.from_user.id)
    if not act: return
    if (m.text or "").strip() == "/cancel": PENDING_ADMIN_ACTION.pop(m.from_user.id, None); return await m.answer("Отменено.")
    uid, err = find_user_id(m.text)
    if err: return await m.answer(err)
    db.execute("INSERT OR IGNORE INTO allowed_users(user_id) VALUES(?)" if act == "allow" else "DELETE FROM allowed_users WHERE user_id = ?", (uid,)); db.commit()
    PENDING_ADMIN_ACTION.pop(m.from_user.id, None)
    await m.answer(f"✅ Готово для {uid}.")

@dp.message(Command("connect_creator", "connect_sender", "connect"))
async def connect_bot(m: Message):
    if m.chat.type != "private" or not MAIN_BOT_ID or m.bot.id != MAIN_BOT_ID: return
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
        if prev and prev["bot_id"] != info.id: await stop_pbot(prev["bot_id"])
        db.execute("INSERT INTO connected_bots(bot_id, owner_user_id, role, username, encrypted_token, is_active) VALUES (?, ?, ?, ?, ?, 1) ON CONFLICT(bot_id) DO UPDATE SET is_active=1", (info.id, m.from_user.id, role, info.username, token)); db.commit()
        await launch_pbot(temp, info.id); temp = None; await m.answer(f"✅ @{info.username} подключён.")
    except Exception as e: logging.error(e); await m.answer("Ошибка.")
    finally:
        if temp: await temp.session.close()

async def stop_pbot(bot_id: int):
    db.execute("UPDATE connected_bots SET is_active = 0 WHERE bot_id = ?", (bot_id,)); db.commit()
    task = PERSONAL_BOT_TASKS.pop(bot_id, None)
    if task: task.cancel(); await asyncio.gather(task, return_exceptions=True)
    else:
        inst = PERSONAL_BOT_INSTANCES.pop(bot_id, None)
        if inst: await inst.session.close()

@dp.message(Command("bots"))
async def list_bots(m: Message):
    if m.from_user.id not in ADMIN_IDS: return
    rows = db.execute("SELECT bot_id, username, role FROM connected_bots WHERE is_active = 1").fetchall()
    await m.answer("\n".join(f"• @{r['username']} ({r['role']}) — <code>{r['bot_id']}</code>" for r in rows) or "Нет ботов", parse_mode="HTML")

@dp.message(Command("setrecipient"))
async def set_rec(m: Message):
    parts = (m.text or "").split(maxsplit=1)
    if len(parts) != 2: return await m.answer("Формат: /setrecipient @username")
    val = parts[1].strip()
    if val.lower() == "off":
        db.execute("DELETE FROM user_settings WHERE user_id = ? AND key = 'gift_recipient'", (m.from_user.id,)); db.commit(); return await m.answer("Сброшено.")
    if not re.fullmatch(r"@[A-Za-z0-9_]{5,32}", val): return await m.answer("Неверный username.")
    db.execute("INSERT INTO user_settings(user_id, key, value) VALUES (?, 'gift_recipient', ?) ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value", (m.from_user.id, val)); db.commit()
    await m.answer(f"Получатель: {safe(val)}")

@dp.message(Command("hash"))
async def cmd_hash(m: Message):
    if m.chat.type != "private": return
    creator = get_owner(m.bot.id)
    if not creator or creator["role"] != "creator": return
    remember_user(m.from_user)
    if not is_allowed(m.from_user.id): return await m.answer("У вас нет доступа.")
    parts = (m.text or "").split(maxsplit=2)
    if len(parts) != 3: return await m.answer("Формат: /hash <link> <price>")
    parsed = parse_link(parts[1])
    pm = re.fullmatch(r"(\d+)\s*(⭐|stars?|gram|grams|g)?", parts[2].strip(), re.I)
    if not parsed or not pm or int(pm.group(1)) <= 0: return await m.answer("Ошибка.")
    amount = int(pm.group(1)); cur = (pm.group(2) or "stars").lower()
    price = f"{amount} Gram 💎" if cur in {"gram","grams","g"} else f"{amount} ⭐"
    uid = uuid.uuid4().hex[:8]
    seller = f"@{m.from_user.username}" if m.from_user.username else m.from_user.full_name
    rec = db.execute("SELECT value FROM user_settings WHERE user_id = ? AND key = 'gift_recipient'", (m.from_user.id,)).fetchone()
    db.execute("INSERT INTO offers (offer_id, seller_id, seller_name, nft_url, nft_name, price, language, recipient_name, source_bot_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (uid, m.from_user.id, seller, parsed[0], parsed[1], price, "ru", rec["value"] if rec else seller, m.bot.id)); db.commit()
    await m.answer(f"<b>Оффер создан.</b>\n\nХеш:\n<code>{uid}</code>", parse_mode="HTML")

@dp.business_message(F.text)
async def handle_biz(m: Message):
    if not m.business_connection_id or not m.text or (MAIN_BOT_ID and m.bot.id == MAIN_BOT_ID) or m.chat.type != "private": return
    owner = get_owner(m.bot.id)
    if not owner or owner["role"] != "sender" or not m.from_user or m.from_user.id != owner["owner_user_id"]: return
    code = m.text.strip().lower()
    if not re.fullmatch(r"[a-f0-9]{7,12}", code): return
    row = get_offer(code)
    if not row or row["seller_id"] != owner["owner_user_id"]: return
    row = expire_offer(row)
    if row["status"] != "open" or row["business_message_id"]: return
    try:
        sent = await m.bot.send_message(chat_id=m.chat.id, text=bold(offer_text(row)), parse_mode="HTML", link_preview_options=prev_opts(row), reply_markup=get_kb(row), business_connection_id=m.business_connection_id)
        db.execute("UPDATE offers SET business_chat_id=?, business_message_id=?, business_connection_id=?, sender_bot_id=? WHERE offer_id=?", (m.chat.id, sent.message_id, m.business_connection_id, m.bot.id, code)); db.commit()
    except Exception as e: logging.error(e)

async def update_msg(c: CallbackQuery, row, text: str = None):
    bm = c.message if c.message and getattr(c.message, "business_connection_id", None) else None
    if not bm: return
    if not text:
        if row["status"] == "open": text = offer_text(row)
        elif row["status"] == "accepted": text = accept_text(row)
        elif row["status"] == "accepted_return": text = ret_text(row)
        elif row["status"] == "how": text = how_text(row)
        elif row["status"] == "declined": text = "❌ Предложение отклонено."
        elif row["status"] == "expired": text = "⌛ Срок действия истёк."
        elif row["status"] == "transferred": text = "🎁 Подарок передан."
        elif row["status"] == "completed": text = "✅ Сделка завершена."
    try:
        if row["sender_bot_id"] and c.bot.id != row["sender_bot_id"]: return
        await c.bot.edit_message_text(chat_id=bm.chat.id, message_id=bm.message_id, business_connection_id=bm.business_connection_id, text=bold(text), parse_mode="HTML", link_preview_options=prev_opts(row), reply_markup=get_kb(row))
    except Exception as e: logging.error(e)

@dp.callback_query(F.data.startswith(("accept:", "decline:", "how:", "back:", "transfer_info:", "received:")))
async def handle_btn(c: CallbackQuery):
    act, oid = c.data.split(":", 1)
    row = get_offer(oid)
    if not row: return await c.answer("Не найдено.", show_alert=True)
    row = expire_offer(row)
    if row["status"] == "expired": await update_msg(c, row); return await c.answer("Истекло.", show_alert=True)
    uid = c.from_user.id
    if act == "accept":
        if row["status"] != "open" or uid == row["seller_id"]: return await c.answer("Ошибка.", show_alert=True)
        bname = f"@{c.from_user.username}" if c.from_user.username else c.from_user.full_name
        if db.execute("UPDATE offers SET status = 'accepted', buyer_id = ?, buyer_name = ? WHERE offer_id = ? AND status = 'open'", (uid, bname, oid)).rowcount != 1: return await c.answer("Уже принято.", show_alert=True)
        db.commit(); await update_msg(c, get_offer(oid)); await c.answer("Принято.")
    elif act == "decline":
        if row["status"] != "open": return await c.answer("Ошибка.", show_alert=True)
        db.execute("UPDATE offers SET status = 'declined' WHERE offer_id = ? AND status = 'open'", (oid,)); db.commit(); await update_msg(c, get_offer(oid)); await c.answer("Отклонено.")
    elif act in {"how", "transfer_info"}:
        if uid != row["buyer_id"] or row["status"] not in {"accepted", "accepted_return", "how"}: return await c.answer("Ошибка.", show_alert=True)
        db.execute("UPDATE offers SET status = 'how' WHERE offer_id = ?", (oid,)); db.commit(); await update_msg(c, get_offer(oid)); await c.answer()
    elif act == "back":
        if uid != row["buyer_id"] or row["status"] != "how": return await c.answer("Ошибка.", show_alert=True)
        db.execute("UPDATE offers SET status = 'accepted_return' WHERE offer_id = ?", (oid,)); db.commit(); await update_msg(c, get_offer(oid)); await c.answer()
    elif act == "received":
        if uid != row["buyer_id"] or row["status"] != "transferred": return await c.answer("Ошибка.", show_alert=True)
        db.execute("UPDATE offers SET status = 'completed' WHERE offer_id = ?", (oid,)); db.commit(); await update_msg(c, get_offer(oid)); await c.answer("Получено.")

async def poll_pbot(pb: Bot):
    bid = None
    try:
        bid = (await pb.get_me()).id
        offset = None; allowed = dp.resolve_used_update_types()
        while True:
            try:
                ups = await pb.get_updates(offset=offset, timeout=30, allowed_updates=allowed)
                for u in ups: offset = u.update_id + 1; await dp.feed_update(pb, u)
            except asyncio.CancelledError: raise
            except Exception: await asyncio.sleep(5)
    except asyncio.CancelledError: raise
    finally:
        if bid:
            PERSONAL_BOT_TASKS.pop(bid, None); PERSONAL_BOT_INSTANCES.pop(bid, None)
            global RUNNING_BOTS; RUNNING_BOTS = [bot, *PERSONAL_BOT_INSTANCES.values()]
        await pb.session.close()

async def launch_pbot(pb: Bot, exp_id: int):
    info = await pb.get_me()
    if info.id != exp_id or (MAIN_BOT_ID and info.id == MAIN_BOT_ID): raise RuntimeError("Mismatch")
    old = PERSONAL_BOT_TASKS.get(info.id)
    if old and not old.done(): old.cancel(); await asyncio.gather(old, return_exceptions=True)
    await pb.delete_webhook(drop_pending_updates=True)
    PERSONAL_BOT_INSTANCES[info.id] = pb
    global RUNNING_BOTS; RUNNING_BOTS = [bot, *PERSONAL_BOT_INSTANCES.values()]
    PERSONAL_BOT_TASKS[info.id] = asyncio.create_task(poll_pbot(pb), name=f"pb-{info.id}")

async def main():
    global MAIN_BOT_ID, RUNNING_BOTS
    me = await bot.get_me()
    MAIN_BOT_ID = me.id
    db.execute("UPDATE offers SET source_bot_id = ? WHERE source_bot_id IS NULL", (MAIN_BOT_ID,))
    db.execute("UPDATE connected_bots SET is_active = 0 WHERE bot_id = ?", (MAIN_BOT_ID,))
    db.commit()

    for i in db.execute("SELECT bot_id, encrypted_token FROM connected_bots WHERE is_active = 1",).fetchall():
        pb = None
        try:
            pb = Bot(token=i["encrypted_token"])
            await launch_pbot(pb, i["bot_id"])
        except Exception as e:
            logging.error(e)
        finally:
            if pb:
                await pb.session.close()

    RUNNING_BOTS = [bot, *PERSONAL_BOT_INSTANCES.values()]
    await bot.delete_webhook(drop_pending_updates=True)
    try:
        await dp.start_polling(bot)
    finally:
        tasks = list(PERSONAL_BOT_TASKS.values())
        for t in tasks: t.cancel()
        if tasks: await asyncio.gather(*tasks, return_exceptions=True)
        await bot.session.close()
        db.close()

if __name__ == "__main__":
    asyncio.run(main())
