import asyncio
import html
import json
import logging
import os

import asyncpg
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

from locations import REGIONS

logging.basicConfig(level=logging.INFO)

BOT_TOKEN = os.environ["BOT_TOKEN"]
# Bir nechta admin: ADMIN_ID=123456789,987654321 (vergul bilan)
ADMIN_IDS = {int(x) for x in os.environ["ADMIN_ID"].replace(" ", "").split(",") if x}
DATABASE_URL = os.environ["DATABASE_URL"]
MAX_PHOTOS = 5

pool: asyncpg.Pool
router = Router()
e = html.escape

# ---------- Tugmalar matni ----------
BTN_SEARCH = "🔍 Uy qidirish"
BTN_ADD = "➕ E'lon berish"
BTN_MY = "📋 Mening e'lonlarim"
BTN_ROLE = "🔄 Rolni o'zgartirish"
BTN_STATS = "📊 Statistika"
BTN_CANCEL = "❌ Bekor qilish"
BTN_DONE = "✅ Tayyor"

COMMISSION = (
    "💡 <b>Muhim ma'lumot:</b>\n"
    "Agar sizning uyingizni student ijaraga olsa, uy narxining <b>20%</b> qismi "
    "bizga (xizmat haqi sifatida) to'lanadi."
)
WELCOME = (
    "Assalomu alaykum! 👋\n\n"
    "<b>KvartiraTopamiz24/7</b> botiga xush kelibsiz!\n\n"
    "🎓 Studentlar bu yerda o'ziga mos ijara uy topadi.\n"
    "🏠 Uy egalari uyini e'lon qilib, ijarachi topadi.\n\n"
    "Siz kimsiz?"
)


# ---------- Baza ----------
async def init_db():
    global pool
    pool = await asyncpg.create_pool(DATABASE_URL)
    await pool.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            id BIGINT PRIMARY KEY,
            full_name TEXT,
            username TEXT,
            role TEXT,
            created_at TIMESTAMPTZ DEFAULT NOW()
        )"""
    )
    await pool.execute(
        """
        CREATE TABLE IF NOT EXISTS listings (
            id SERIAL PRIMARY KEY,
            owner_id BIGINT NOT NULL,
            region INT NOT NULL,
            district INT NOT NULL,
            address TEXT NOT NULL,
            price TEXT NOT NULL,
            capacity INT NOT NULL,
            description TEXT,
            phone TEXT,
            photos TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TIMESTAMPTZ DEFAULT NOW()
        )"""
    )
    await pool.execute(
        """
        CREATE TABLE IF NOT EXISTS requests (
            id SERIAL PRIMARY KEY,
            student_id BIGINT NOT NULL,
            listing_id INT NOT NULL,
            people INT NOT NULL,
            created_at TIMESTAMPTZ DEFAULT NOW()
        )"""
    )
    await pool.execute(
        "ALTER TABLE requests ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'pending'"
    )
    await pool.execute(
        "CREATE INDEX IF NOT EXISTS idx_listings_search ON listings(status, region, district)"
    )


async def get_role(uid: int):
    return await pool.fetchval("SELECT role FROM users WHERE id=$1", uid)


# ---------- Klaviaturalar ----------
def chunk(btns, n=2):
    return [btns[i : i + n] for i in range(0, len(btns), n)]


def ib(text, data):
    return InlineKeyboardButton(text=text, callback_data=data)


def role_kb():
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [ib("🎓 Student", "role:student")],
            [ib("🏠 Odam (uy egasi)", "role:owner")],
        ]
    )


def menu_kb(role: str, uid: int):
    if role == "student":
        rows = [[KeyboardButton(text=BTN_SEARCH)]]
    else:
        rows = [[KeyboardButton(text=BTN_ADD)], [KeyboardButton(text=BTN_MY)]]
        if uid in ADMIN_IDS:
            rows.append([KeyboardButton(text=BTN_SEARCH)])
    rows.append([KeyboardButton(text=BTN_ROLE)])
    if uid in ADMIN_IDS:
        rows.append([KeyboardButton(text=BTN_STATS)])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def cancel_kb():
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=BTN_CANCEL)]], resize_keyboard=True
    )


def photos_kb():
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=BTN_DONE)], [KeyboardButton(text=BTN_CANCEL)]],
        resize_keyboard=True,
    )


def with_count(name: str, counts, key) -> str:
    c = counts.get(key) if counts else 0
    return f"{name} ({c})" if c else name


def regions_kb(prefix: str, back=None, counts=None):
    rows = chunk(
        [ib(with_count(n, counts, i), f"{prefix}:{i}") for i, (n, _) in enumerate(REGIONS)]
    )
    if back:
        rows.append([ib("🔙 Orqaga", back)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def districts_kb(prefix: str, ri: int, back: str, counts=None):
    ds = REGIONS[ri][1]
    rows = chunk(
        [ib(with_count(d, counts, j), f"{prefix}:{ri}:{j}") for j, d in enumerate(ds)]
    )
    rows.append([ib("🔙 Orqaga", back)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ---------- Yordamchilar ----------
def listing_text(r, show_phone: bool = True) -> str:
    t = (
        f"🏠 <b>{e(r['address'])}</b>\n"
        f"📍 {e(REGIONS[r['region']][0])}, {e(REGIONS[r['region']][1][r['district']])}\n"
        f"💰 Narxi: {e(r['price'])}\n"
        f"👥 Sig'imi: {r['capacity']} kishigacha\n"
        f"📝 {e(r['description'] or '-')}"
    )
    if show_phone:
        t += f"\n📞 {e(r['phone'] or '-')}"
    return t


async def to_admins(bot: Bot, text: str, **kw):
    for aid in ADMIN_IDS:
        try:
            await bot.send_message(aid, text, **kw)
        except Exception:
            logging.warning("Adminga yuborib bo'lmadi: %s", aid)


async def send_photos(bot: Bot, chat_id: int, photos: list, caption: str | None = None):
    if len(photos) == 1:
        await bot.send_photo(chat_id, photos[0], caption=caption)
        return
    media = [InputMediaPhoto(media=p) for p in photos]
    if caption:
        media[0] = InputMediaPhoto(
            media=photos[0], caption=caption, parse_mode=ParseMode.HTML
        )
    await bot.send_media_group(chat_id, media)


async def show_text(cb: CallbackQuery, text: str, kb: InlineKeyboardMarkup):
    if cb.message.photo:
        await cb.message.delete()
        await cb.message.answer(text, reply_markup=kb)
    else:
        await cb.message.edit_text(text, reply_markup=kb)


STATUS = {"pending": "⏳ Ko'rib chiqilmoqda", "approved": "✅ Tasdiqlangan", "rejected": "❌ Rad etilgan"}


# ---------- /start va rol ----------
@router.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    u = m.from_user
    await pool.execute(
        """INSERT INTO users(id, full_name, username) VALUES($1,$2,$3)
           ON CONFLICT (id) DO UPDATE SET full_name=$2, username=$3""",
        u.id, u.full_name, u.username,
    )
    role = await get_role(u.id)
    if role:
        await m.answer("Asosiy menyu 👇", reply_markup=menu_kb(role, u.id))
    else:
        await m.answer(WELCOME, reply_markup=role_kb())


@router.message(F.text == BTN_ROLE)
async def change_role(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Siz kimsiz?", reply_markup=role_kb())


@router.callback_query(F.data.startswith("role:"))
async def set_role(cb: CallbackQuery):
    role = cb.data.split(":")[1]
    u = cb.from_user
    await pool.execute(
        """INSERT INTO users(id, full_name, username, role) VALUES($1,$2,$3,$4)
           ON CONFLICT (id) DO UPDATE SET role=$4""",
        u.id, u.full_name, u.username, role,
    )
    await cb.message.delete()
    if role == "student":
        txt = "🎓 Siz Student sifatida kirdingiz.\nUy qidirish uchun tugmani bosing."
    else:
        txt = (
            "🏠 Siz Odam (uy egasi) sifatida kirdingiz.\nE'lon berish uchun tugmani bosing.\n\n"
            + COMMISSION
        )
    await cb.message.answer(txt, reply_markup=menu_kb(role, u.id))
    await cb.answer()


# ---------- Bekor qilish (har qanday holatda) ----------
@router.message(F.text == BTN_CANCEL)
async def cancel(m: Message, state: FSMContext):
    await state.clear()
    role = await get_role(m.from_user.id) or "student"
    await m.answer("Bekor qilindi.", reply_markup=menu_kb(role, m.from_user.id))


# ---------- UY EGASI: e'lon berish ----------
class Add(StatesGroup):
    region = State()
    district = State()
    address = State()
    price = State()
    capacity = State()
    description = State()
    phone = State()
    photos = State()


@router.message(F.text == BTN_ADD)
async def add_start(m: Message, state: FSMContext):
    if await get_role(m.from_user.id) != "owner":
        return await m.answer("Bu funksiya faqat «Odam» roli uchun.")
    await state.clear()
    await state.set_state(Add.region)
    await m.answer(f"E'lon berishni boshlaymiz.\n\n{COMMISSION}", reply_markup=cancel_kb())
    await m.answer("Uy qaysi viloyatda?", reply_markup=regions_kb("nr"))


@router.callback_query(Add.region, F.data.startswith("nr:"))
async def add_region(cb: CallbackQuery, state: FSMContext):
    ri = int(cb.data.split(":")[1])
    await state.update_data(region=ri)
    await state.set_state(Add.district)
    await cb.message.edit_text(
        f"📍 {REGIONS[ri][0]}\nQaysi tuman/shahar?",
        reply_markup=districts_kb("nd", ri, "nback"),
    )
    await cb.answer()


@router.callback_query(Add.district, F.data == "nback")
async def add_back(cb: CallbackQuery, state: FSMContext):
    await state.set_state(Add.region)
    await cb.message.edit_text("Uy qaysi viloyatda?", reply_markup=regions_kb("nr"))
    await cb.answer()


@router.callback_query(Add.district, F.data.startswith("nd:"))
async def add_district(cb: CallbackQuery, state: FSMContext):
    _, ri, dj = cb.data.split(":")
    await state.update_data(region=int(ri), district=int(dj))
    await state.set_state(Add.address)
    await cb.message.edit_text(f"📍 {REGIONS[int(ri)][0]}, {REGIONS[int(ri)][1][int(dj)]}")
    await cb.message.answer("Manzilni yozing (ko'cha, mo'ljal):")
    await cb.answer()


@router.message(Add.address, F.text)
async def add_address(m: Message, state: FSMContext):
    await state.update_data(address=m.text.strip()[:200])
    await state.set_state(Add.price)
    await m.answer("💰 Oylik narxini yozing (masalan: 1 500 000 so'm):")


@router.message(Add.price, F.text)
async def add_price(m: Message, state: FSMContext):
    await state.update_data(price=m.text.strip()[:50])
    await state.set_state(Add.capacity)
    await m.answer("👥 Nechta kishigacha qo'yiladi? (faqat raqam, masalan: 4)")


@router.message(Add.capacity, F.text)
async def add_capacity(m: Message, state: FSMContext):
    if not m.text.strip().isdigit() or not (0 < int(m.text.strip()) < 100):
        return await m.answer("Iltimos, faqat raqam yozing. Masalan: 4")
    await state.update_data(capacity=int(m.text.strip()))
    await state.set_state(Add.description)
    await m.answer("📝 Uy haqida qisqacha ma'lumot (xonalar, qulayliklar, shartlar):")


@router.message(Add.description, F.text)
async def add_description(m: Message, state: FSMContext):
    await state.update_data(description=m.text.strip()[:500])
    await state.set_state(Add.phone)
    await m.answer("📞 Bog'lanish uchun telefon raqamingiz:")


@router.message(Add.phone, F.text)
async def add_phone(m: Message, state: FSMContext):
    await state.update_data(phone=m.text.strip()[:30], photos=[])
    await state.set_state(Add.photos)
    await m.answer(
        f"📷 Uyning rasmlarini yuboring (1 dan {MAX_PHOTOS} tagacha).\n"
        f"Tugagach «{BTN_DONE}» tugmasini bosing.",
        reply_markup=photos_kb(),
    )


@router.message(Add.photos, F.photo)
async def add_photo(m: Message, state: FSMContext):
    data = await state.get_data()
    photos = data.get("photos", [])
    if len(photos) >= MAX_PHOTOS:
        return await m.answer(f"Eng ko'pi bilan {MAX_PHOTOS} ta rasm. «{BTN_DONE}» ni bosing.")
    photos.append(m.photo[-1].file_id)
    await state.update_data(photos=photos)
    if len(photos) == MAX_PHOTOS:
        await m.answer(f"{MAX_PHOTOS} ta rasm qabul qilindi. «{BTN_DONE}» ni bosing.")


@router.message(Add.photos, F.text == BTN_DONE)
async def add_done(m: Message, state: FSMContext, bot: Bot):
    d = await state.get_data()
    if not d.get("photos"):
        return await m.answer("Kamida 1 ta rasm yuboring.")
    lid = await pool.fetchval(
        """INSERT INTO listings(owner_id, region, district, address, price, capacity,
                                description, phone, photos)
           VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9) RETURNING id""",
        m.from_user.id, d["region"], d["district"], d["address"], d["price"],
        d["capacity"], d["description"], d["phone"], json.dumps(d["photos"]),
    )
    await state.clear()
    await m.answer(
        "✅ E'loningiz adminga yuborildi. Tasdiqlangach xabar beramiz.",
        reply_markup=menu_kb("owner", m.from_user.id),
    )
    await notify_admin(bot, lid, m.from_user)


@router.message(Add.photos)
async def add_photos_other(m: Message):
    await m.answer(f"Rasm yuboring yoki «{BTN_DONE}» ni bosing.")


async def notify_admin(bot: Bot, lid: int, owner):
    r = await pool.fetchrow("SELECT * FROM listings WHERE id=$1", lid)
    uname = f"@{owner.username}" if owner.username else "-"
    caption = (
        f"🆕 <b>Yangi e'lon #{lid}</b>\n\n{listing_text(r)}\n\n"
        f"👤 {e(owner.full_name)} ({e(uname)}, ID: {owner.id})"
    )
    photos = json.loads(r["photos"])
    for aid in ADMIN_IDS:
        try:
            await send_photos(bot, aid, photos, caption)
        except Exception:
            logging.warning("Adminga yuborib bo'lmadi: %s", aid)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[ib("✅ Tasdiqlash", f"ap:{lid}"), ib("❌ Rad etish", f"rj:{lid}")]]
    )
    await to_admins(bot, f"E'lon #{lid} bo'yicha qaror:", reply_markup=kb)


# ---------- ADMIN: tasdiqlash / rad etish ----------
@router.callback_query(F.data.regexp(r"^(ap|rj):\d+$"))
async def moderate(cb: CallbackQuery, bot: Bot):
    if cb.from_user.id not in ADMIN_IDS:
        return await cb.answer("Ruxsat yo'q", show_alert=True)
    action, lid = cb.data.split(":")
    lid = int(lid)
    new = "approved" if action == "ap" else "rejected"
    owner_id = await pool.fetchval(
        "UPDATE listings SET status=$1 WHERE id=$2 AND status='pending' RETURNING owner_id",
        new, lid,
    )
    if owner_id is None:
        await cb.message.edit_reply_markup(reply_markup=None)
        return await cb.answer("Bu e'lon allaqachon ko'rib chiqilgan", show_alert=True)
    if new == "approved":
        await cb.message.edit_text(f"E'lon #{lid} — ✅ Tasdiqlandi")
        msg = f"✅ E'loningiz (#{lid}) qabul qilindi va botga joylandi."
    else:
        await cb.message.edit_text(f"E'lon #{lid} — ❌ Rad etildi")
        msg = f"❌ E'loningiz (#{lid}) rad etildi."
    try:
        await bot.send_message(owner_id, msg)
    except Exception:
        logging.warning("Egaga xabar yuborib bo'lmadi: %s", owner_id)
    await cb.answer()


# ---------- UY EGASI: mening e'lonlarim ----------
@router.message(F.text == BTN_MY)
async def my_listings(m: Message):
    rows = await pool.fetch(
        "SELECT * FROM listings WHERE owner_id=$1 ORDER BY id DESC LIMIT 20", m.from_user.id
    )
    if not rows:
        return await m.answer("Sizda hali e'lon yo'q.")
    for r in rows:
        await m.answer(f"#{r['id']} — {STATUS[r['status']]}\n\n{listing_text(r)}")


# ---------- STUDENT: qidirish ----------
async def region_counts() -> dict:
    rows = await pool.fetch(
        "SELECT region, COUNT(*) AS c FROM listings WHERE status='approved' GROUP BY region"
    )
    return {r["region"]: r["c"] for r in rows}


async def district_counts(ri: int) -> dict:
    rows = await pool.fetch(
        "SELECT district, COUNT(*) AS c FROM listings "
        "WHERE status='approved' AND region=$1 GROUP BY district",
        ri,
    )
    return {r["district"]: r["c"] for r in rows}


@router.message(F.text == BTN_SEARCH)
async def search(m: Message, state: FSMContext):
    await state.clear()
    await m.answer(
        "Shahringiz (viloyat)ni tanlang:",
        reply_markup=regions_kb("sr", counts=await region_counts()),
    )


@router.callback_query(F.data.startswith("sr:"))
async def pick_region(cb: CallbackQuery):
    ri = int(cb.data.split(":")[1])
    await show_text(
        cb,
        f"📍 {REGIONS[ri][0]}\nQaysi tumanda?",
        districts_kb("sd", ri, "sback", counts=await district_counts(ri)),
    )
    await cb.answer()


@router.callback_query(F.data == "sback")
async def back_regions(cb: CallbackQuery):
    await show_text(
        cb,
        "Shahringiz (viloyat)ni tanlang:",
        regions_kb("sr", counts=await region_counts()),
    )
    await cb.answer()


@router.callback_query(F.data.startswith("sd:"))
async def pick_district(cb: CallbackQuery):
    _, ri, dj = cb.data.split(":")
    await show_listing(cb, int(ri), int(dj), 0)


@router.callback_query(F.data.startswith("v:"))
async def view(cb: CallbackQuery):
    _, ri, dj, idx = cb.data.split(":")
    await show_listing(cb, int(ri), int(dj), int(idx))


async def show_listing(cb: CallbackQuery, ri: int, dj: int, idx: int):
    where = "status='approved' AND region=$1 AND district=$2"
    count = await pool.fetchval(f"SELECT COUNT(*) FROM listings WHERE {where}", ri, dj)
    if count == 0:
        await show_text(
            cb,
            f"📍 {REGIONS[ri][0]}, {REGIONS[ri][1][dj]}\n\nBu tumanda hozircha e'lon yo'q 😔",
            InlineKeyboardMarkup(inline_keyboard=[[ib("🔙 Tumanlarga qaytish", f"sr:{ri}")]]),
        )
        return await cb.answer()
    idx %= count
    r = await pool.fetchrow(
        f"SELECT * FROM listings WHERE {where} ORDER BY id OFFSET $3 LIMIT 1", ri, dj, idx
    )
    photos = json.loads(r["photos"])
    caption = f"<b>{idx + 1}/{count}</b>\n\n{listing_text(r, show_phone=False)}"
    rows = [[ib("💬 Gaplashish", f"ct:{r['id']}")]]
    if count > 1:
        rows.append(
            [ib("⬅️ Oldingi", f"v:{ri}:{dj}:{idx - 1}"), ib("Keyingisi ➡️", f"v:{ri}:{dj}:{idx + 1}")]
        )
    if len(photos) > 1:
        rows.append([ib(f"📷 Barcha rasmlar ({len(photos)})", f"ph:{r['id']}")])
    if cb.from_user.id in ADMIN_IDS:
        rows.append([ib("🗑 O'chirish (admin)", f"adel:{r['id']}:{ri}:{dj}:{idx}")])
    rows.append([ib("🔙 Tumanlarga qaytish", f"sr:{ri}")])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    try:
        if cb.message.photo:
            await cb.message.edit_media(
                InputMediaPhoto(media=photos[0], caption=caption, parse_mode=ParseMode.HTML),
                reply_markup=kb,
            )
        else:
            await cb.message.delete()
            await cb.message.answer_photo(photos[0], caption=caption, reply_markup=kb)
    except TelegramBadRequest:
        pass
    await cb.answer()


@router.callback_query(F.data.startswith("ph:"))
async def all_photos(cb: CallbackQuery, bot: Bot):
    lid = int(cb.data.split(":")[1])
    raw = await pool.fetchval("SELECT photos FROM listings WHERE id=$1", lid)
    if raw:
        await send_photos(bot, cb.from_user.id, json.loads(raw)[1:])
    await cb.answer()


# ---------- STUDENT: gaplashish ----------
class Contact(StatesGroup):
    people = State()


@router.callback_query(F.data.startswith("ct:"))
async def contact_start(cb: CallbackQuery, state: FSMContext):
    lid = int(cb.data.split(":")[1])
    ok = await pool.fetchval(
        "SELECT 1 FROM listings WHERE id=$1 AND status='approved'", lid
    )
    if not ok:
        return await cb.answer("Bu e'lon endi mavjud emas", show_alert=True)
    await state.clear()
    await state.update_data(lid=lid)
    await state.set_state(Contact.people)
    await cb.message.answer(
        "👥 Uyda nechi kishi yashamoqchisiz?\n(faqat raqam yozing, masalan: 2)",
        reply_markup=cancel_kb(),
    )
    await cb.answer()


@router.message(Contact.people, F.text)
async def contact_people(m: Message, state: FSMContext, bot: Bot):
    txt = m.text.strip()
    if not txt.isdigit() or not (0 < int(txt) < 100):
        return await m.answer("Iltimos, faqat raqam yozing. Masalan: 2")
    people = int(txt)
    d = await state.get_data()
    r = await pool.fetchrow(
        "SELECT * FROM listings WHERE id=$1 AND status='approved'", d["lid"]
    )
    role = await get_role(m.from_user.id) or "student"
    if not r:
        await state.clear()
        return await m.answer(
            "Bu e'lon endi mavjud emas.", reply_markup=menu_kb(role, m.from_user.id)
        )
    if people > r["capacity"]:
        return await m.answer(
            f"Bu uyga ko'pi bilan {r['capacity']} kishi sig'adi.\n"
            f"Qayta yozing yoki «{BTN_CANCEL}» ni bosing."
        )
    rid = await pool.fetchval(
        "INSERT INTO requests(student_id, listing_id, people) VALUES($1,$2,$3) RETURNING id",
        m.from_user.id, r["id"], people,
    )
    await state.clear()
    sent = await notify_owner(bot, m.from_user, r, people, rid)
    if sent:
        msg = (
            "✅ So'rovingiz uy egasiga yuborildi.\n"
            "U rozi bo'lsa, sizga uning telefon raqamini yuboramiz."
        )
    else:
        msg = "😔 Uy egasiga xabar yuborib bo'lmadi. Admin siz bilan bog'lanadi."
    await m.answer(msg, reply_markup=menu_kb(role, m.from_user.id))
    await notify_contact(bot, m.from_user, r, people, sent)


async def notify_contact(bot: Bot, student, r, people: int, sent: bool = True):
    owner = await pool.fetchrow(
        "SELECT full_name, username FROM users WHERE id=$1", r["owner_id"]
    )
    s_un = f"@{student.username}" if student.username else "-"
    o_name = owner["full_name"] if owner else "-"
    o_un = f"@{owner['username']}" if owner and owner["username"] else "-"
    status_line = (
        "⏳ Uy egasiga yuborildi, javob kutilmoqda"
        if sent
        else "⚠️ Uy egasiga yuborib bo'lmadi, o'zingiz bog'laning"
    )
    text = (
        "💬 <b>Yangi so'rov (Gaplashish)</b>\n"
        f"{status_line}\n\n"
        f"🎓 Student: <a href=\"tg://user?id={student.id}\">{e(student.full_name)}</a> "
        f"({e(s_un)}, ID: {student.id})\n"
        f"👥 Yashamoqchi: <b>{people} kishi</b>\n\n"
        f"🏠 <b>E'lon #{r['id']}</b>\n{listing_text(r)}\n\n"
        f"👤 Uy egasi: <a href=\"tg://user?id={r['owner_id']}\">{e(o_name)}</a> "
        f"({e(o_un)}, ID: {r['owner_id']})"
    )
    await to_admins(bot, text)


async def notify_owner(bot: Bot, student, r, people: int, rid: int) -> bool:
    text = (
        "💬 <b>Sizning e'loningizga student qiziqdi!</b>\n\n"
        f"🎓 Student: {e(student.full_name)}\n"
        f"👥 Yashamoqchi: <b>{people} kishi</b>\n\n"
        f"🏠 <b>E'lon #{r['id']}</b>\n{listing_text(r, show_phone=False)}\n\n"
        "Agar rozi bo'lsangiz, studentga telefon raqamingiz yuboriladi."
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[ib("✅ Roziman", f"ok:{rid}"), ib("❌ Rad etaman", f"no:{rid}")]]
    )
    try:
        await bot.send_message(r["owner_id"], text, reply_markup=kb)
        return True
    except Exception:
        logging.warning("Uy egasiga xabar yuborib bo'lmadi: %s", r["owner_id"])
        return False


@router.callback_query(F.data.regexp(r"^(ok|no):\d+$"))
async def owner_reply(cb: CallbackQuery, bot: Bot):
    action, rid = cb.data.split(":")
    rid = int(rid)
    rq = await pool.fetchrow(
        "SELECT student_id, listing_id, people FROM requests WHERE id=$1", rid
    )
    if not rq:
        return await cb.answer("So'rov topilmadi", show_alert=True)
    r = await pool.fetchrow("SELECT * FROM listings WHERE id=$1", rq["listing_id"])
    if not r:
        await cb.message.edit_reply_markup(reply_markup=None)
        return await cb.answer("Bu e'lon o'chirilgan", show_alert=True)
    if r["owner_id"] != cb.from_user.id:
        return await cb.answer("Ruxsat yo'q", show_alert=True)
    upd = await pool.fetchval(
        "UPDATE requests SET status=$1 WHERE id=$2 AND status='pending' RETURNING id",
        "accepted" if action == "ok" else "declined", rid,
    )
    if upd is None:
        await cb.message.edit_reply_markup(reply_markup=None)
        return await cb.answer("Siz allaqachon javob bergansiz", show_alert=True)

    if action == "ok":
        await cb.message.edit_text(
            f"✅ So'rov #{rid} — siz rozi bo'ldingiz.\n"
            "Studentga telefon raqamingiz yuborildi.\n\n"
            "Eslatma: ijara kelishilsa, narxning 20% qismi bizga (xizmat haqi) to'lanadi."
        )
        student_msg = (
            "✅ <b>Uy egasi rozi bo'ldi!</b>\n\n"
            f"{listing_text(r)}\n\n"
            "Uy egasi bilan shu raqam orqali bog'laning."
        )
        admin_msg = f"ℹ️ So'rov #{rid} (E'lon #{r['id']}): uy egasi ✅ rozi bo'ldi, studentga raqam yuborildi."
    else:
        await cb.message.edit_text(f"❌ So'rov #{rid} — siz rad etdingiz.")
        student_msg = (
            "😔 Afsus, uy egasi hozir qabul qila olmaydi.\n"
            "Boshqa uylarni ko'rib chiqing."
        )
        admin_msg = f"ℹ️ So'rov #{rid} (E'lon #{r['id']}): uy egasi ❌ rad etdi."
    try:
        await bot.send_message(rq["student_id"], student_msg)
    except Exception:
        logging.warning("Studentga xabar yuborib bo'lmadi: %s", rq["student_id"])
    try:
        await to_admins(bot, admin_msg)
    except Exception:
        pass
    await cb.answer()


# ---------- ADMIN: e'lonni o'chirish ----------
@router.callback_query(F.data.startswith("adel:"))
async def admin_delete_ask(cb: CallbackQuery):
    if cb.from_user.id not in ADMIN_IDS:
        return await cb.answer("Ruxsat yo'q", show_alert=True)
    _, lid, ri, dj, idx = cb.data.split(":")
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                ib("✅ Ha, o'chirish", f"ady:{lid}:{ri}:{dj}:{idx}"),
                ib("❌ Yo'q", f"v:{ri}:{dj}:{idx}"),
            ]
        ]
    )
    await cb.message.edit_reply_markup(reply_markup=kb)
    await cb.answer(f"E'lon #{lid} ni o'chirishni tasdiqlang")


@router.callback_query(F.data.startswith("ady:"))
async def admin_delete_do(cb: CallbackQuery, bot: Bot):
    if cb.from_user.id not in ADMIN_IDS:
        return await cb.answer("Ruxsat yo'q", show_alert=True)
    _, lid, ri, dj, idx = cb.data.split(":")
    lid, ri, dj, idx = int(lid), int(ri), int(dj), int(idx)
    owner_id = await pool.fetchval(
        "DELETE FROM listings WHERE id=$1 RETURNING owner_id", lid
    )
    if owner_id is not None:
        try:
            await bot.send_message(owner_id, f"🗑 E'loningiz (#{lid}) admin tomonidan o'chirildi.")
        except Exception:
            pass
    await show_listing(cb, ri, dj, idx)


# ---------- ADMIN: statistika ----------
@router.message(F.text == BTN_STATS)
@router.message(Command("stats"))
async def stats(m: Message):
    if m.from_user.id not in ADMIN_IDS:
        return
    u = await pool.fetchrow(
        """SELECT COUNT(*) total,
                  COUNT(*) FILTER (WHERE role='student') students,
                  COUNT(*) FILTER (WHERE role='owner') owners FROM users"""
    )
    l = await pool.fetchrow(
        """SELECT COUNT(*) total,
                  COUNT(*) FILTER (WHERE status='approved') approved,
                  COUNT(*) FILTER (WHERE status='pending') pending,
                  COUNT(*) FILTER (WHERE status='rejected') rejected FROM listings"""
    )
    rq = await pool.fetchval("SELECT COUNT(*) FROM requests")
    await m.answer(
        "📊 <b>Statistika</b>\n\n"
        f"👥 Foydalanuvchilar: <b>{u['total']}</b>\n"
        f"   🎓 Studentlar: {u['students']}\n"
        f"   🏠 Uy egalari: {u['owners']}\n\n"
        f"📢 E'lonlar: <b>{l['total']}</b>\n"
        f"   ✅ Tasdiqlangan: {l['approved']}\n"
        f"   ⏳ Kutilmoqda: {l['pending']}\n"
        f"   ❌ Rad etilgan: {l['rejected']}\n\n"
        f"💬 Gaplashish so'rovlari: <b>{rq}</b>"
    )


async def main():
    await init_db()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
