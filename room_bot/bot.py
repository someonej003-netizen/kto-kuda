import asyncio
import html
import logging
import os
import re
from pathlib import Path
from datetime import datetime, date, time, timedelta
from zoneinfo import ZoneInfo

import aiosqlite
from aiogram import Bot, Dispatcher, F, BaseMiddleware
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, BotCommand, FSInputFile
from playwright.async_api import async_playwright
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("roombot")
TOKEN = os.environ["BOT_TOKEN"]
TZ = ZoneInfo(os.getenv("TZ", "Asia/Yekaterinburg"))
DB = os.getenv("DB_PATH", "rooms.sqlite3")
PAGE = os.getenv("SCHEDULE_URL", "https://sas.utmn.ru/ru/students/schedule/")
SYNC_MIN = int(os.getenv("SYNC_INTERVAL_MINUTES", "15"))
CONFIRM_MIN = int(os.getenv("CONFIRMATION_TIMEOUT_MINUTES", "5"))
ROOM_INFO = {
    "203": "флипчарт, доска, проектор", "204": "флипчарт, проектор", "206": "6 стульев",
    "207": "флипчарт, проектор", "208": "доска, проектор, флипчарт", "209": "флипчарт, 8 стульев",
    "210": "флипчарт, 5 стульев, 6з", "211": "доска, флипчарт, проектор", "212": "флипчарт, 4 стула, 4з",
    "213": "флипчарт, доска, проектор", "214": "флипчарт, 6 стульев, 6з", "215": "флипчарт, 6 стульев, 6з",
    "306": "флипчарт, 5 стульев", "307": "флипчарт, проектор, доска", "308": "доска, флипчарт",
    "309": "5 стульев", "310": "проектор, доска, флипчарт", "312": "проектор, флипчарт",
    "402": "флипчарт, 2 доски, проектор", "405": "4 стула, флипчарт",
    "409": "4 стула, флипчарт", "501": "лекционная аудитория, много стульев и розеток, флипчарт, большой экран",
}
# Treat the user's provided list as the rooms available for booking; update only if permissions differ.
ROOMS = list(ROOM_INFO)
ADMIN_IDS = {int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()}
DAYS = {"Понедельник": 0, "Вторник": 1, "Среда": 2, "Четверг": 3, "Пятница": 4, "Суббота": 5, "Воскресенье": 6}
TIME_RE = re.compile(r"(\d{1,2}:\d{2})\s*[-–—]\s*(\d{1,2}:\d{2})")


def room_pattern(room: str):
    return re.compile(r"(?<!\d)" + re.escape(room) + r"(?!\d)")


async def db_init():
    async with aiosqlite.connect(DB) as db:
        await db.executescript("""
        CREATE TABLE IF NOT EXISTS schedule(room TEXT, starts TEXT, ends TEXT, label TEXT, PRIMARY KEY(room, starts, ends));
        CREATE TABLE IF NOT EXISTS bookings(id INTEGER PRIMARY KEY AUTOINCREMENT, room TEXT, starts TEXT, ends TEXT, user_id INTEGER, username TEXT, state TEXT DEFAULT 'active', created TEXT);
        CREATE TABLE IF NOT EXISTS reports(id INTEGER PRIMARY KEY AUTOINCREMENT, booking_id INTEGER, reporter_id INTEGER, expires TEXT, state TEXT DEFAULT 'pending');
        CREATE TABLE IF NOT EXISTS bans(user_id INTEGER PRIMARY KEY, admin_id INTEGER, reason TEXT, created TEXT);
        CREATE TABLE IF NOT EXISTS extension_requests(id INTEGER PRIMARY KEY AUTOINCREMENT, booking_id INTEGER, target_end TEXT, expires TEXT, state TEXT DEFAULT 'pending');
        CREATE TABLE IF NOT EXISTS moderation_log(id INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT, target_id INTEGER, admin_id INTEGER, reason TEXT, created TEXT);
        CREATE INDEX IF NOT EXISTS booking_times ON bookings(room, starts, ends, state);
        """)
        await db.commit()


async def fetch_rendered_schedule():
    """Load the public schedule as a browser would; the page fills #schedule via JS."""
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page(locale="ru-RU", timezone_id=str(TZ))
        await page.goto(PAGE, wait_until="domcontentloaded", timeout=60000)
        await page.locator("#schedule .accordion__item").first.wait_for(timeout=45000)
        header = await page.locator("#schedule-header").inner_text()
        # Avoid publishing stale/empty data if page did not render the week header.
        m = re.search(r"(\d{2})\.(\d{2})\s*[–-]\s*(\d{2})\.(\d{2})", header)
        if not m:
            await browser.close()
            raise RuntimeError(f"Cannot parse schedule week header: {header!r}")
        start_day, start_month = int(m.group(1)), int(m.group(2))
        today = datetime.now(TZ).date()
        year = today.year
        # Resolve year boundary against current date, using the closest plausible week.
        start_year = year
        if start_month == 12 and today.month == 1:
            start_year -= 1
        elif start_month == 1 and today.month == 12:
            start_year += 1
        week_start = date(start_year, start_month, start_day)
        rows = await page.locator("#schedule .accordion__item").evaluate_all("items => items.map(item => ({day: item.querySelector('.date')?.innerText.trim(), rows: [...item.querySelectorAll('tr')].map(tr => ({time: tr.querySelector('.time')?.innerText.trim(), classes: [...tr.querySelectorAll('.classes p')].map(p => p.innerText.trim())}))}))")
        await browser.close()

    events = []
    for group in rows:
        dow = DAYS.get(group["day"])
        if dow is None:
            continue
        day_date = week_start + timedelta(days=(dow - week_start.weekday()) % 7)
        for row in group["rows"]:
            mt = TIME_RE.search(row.get("time") or "")
            if not mt:
                continue
            sh, sm = map(int, mt.group(1).split(":"))
            eh, em = map(int, mt.group(2).split(":"))
            start = datetime.combine(day_date, time(sh, sm), TZ)
            end = datetime.combine(day_date, time(eh, em), TZ)
            for text in row.get("classes", []):
                for room in ROOMS:
                    if room_pattern(room).search(text):
                        events.append((room, start.isoformat(), end.isoformat(), text[:500]))
    return events


async def sync_schedule():
    if not ROOMS:
        log.warning("BOOKABLE_ROOMS is empty; add only approved room codes to enable schedule matching/booking")
        return
    events = await fetch_rendered_schedule()
    if not events:
        raise RuntimeError("Rendered page yielded no schedule events for configured rooms; keeping last good data")
    async with aiosqlite.connect(DB) as db:
        await db.execute("DELETE FROM schedule")
        await db.executemany("INSERT OR REPLACE INTO schedule(room, starts, ends, label) VALUES(?,?,?,?)", events)
        await db.commit()
    log.info("Schedule synchronized: %d room events", len(events))


async def sync_loop():
    while True:
        try:
            await sync_schedule()
        except Exception:
            log.exception("Schedule sync failed; preserving last successful snapshot")
        await asyncio.sleep(SYNC_MIN * 60)


def overlap(a0, a1, b0, b1):
    return a0 < b1 and b0 < a1


async def availability(room, start, end):
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("SELECT starts, ends FROM bookings WHERE room=? AND state='active'", (room,))
        for s, e in await cur.fetchall():
            if overlap(start.isoformat(), end.isoformat(), s, e):
                return "booking"
        cur = await db.execute("SELECT starts, ends FROM schedule WHERE room=?", (room,))
        events = await cur.fetchall()
        for s, e in events:
            if overlap(start.isoformat(), end.isoformat(), s, e) and s <= start.isoformat():
                return "schedule"
        for s, e in events:
            if overlap(start.isoformat(), end.isoformat(), s, e):
                return "upcoming"
    return "free"


async def current_class(room, now):
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("SELECT label FROM schedule WHERE room=? AND starts<=? AND ends>? ORDER BY starts LIMIT 1", (room, now.isoformat(), now.isoformat()))
        row = await cur.fetchone()
    if not row:
        return None
    return re.sub(r"\s*\([^()]*\)", "", row[0]).strip()


async def next_class(room, now, until):
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("SELECT starts,label FROM schedule WHERE room=? AND starts>=? AND starts<? ORDER BY starts LIMIT 1", (room, now.isoformat(), until.isoformat()))
        row = await cur.fetchone()
    if not row:
        return None
    title = re.sub(r"\s*\([^()]*\)", "", row[1]).strip()
    return datetime.fromisoformat(row[0]), title


async def slot_status(room, now):
    """Four-color status based on current and next timetable slot, plus active student bookings."""
    day_start = datetime.combine(now.date(), time.min, TZ).isoformat()
    next_day = datetime.combine(now.date() + timedelta(days=1), time.min, TZ).isoformat()
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("SELECT room,starts,ends FROM schedule WHERE starts>=? AND starts<? ORDER BY starts", (day_start, next_day))
        events = [(r, datetime.fromisoformat(s), datetime.fromisoformat(e)) for r,s,e in await cur.fetchall()]
        cur = await db.execute("SELECT starts,ends FROM bookings WHERE room=? AND state='active' AND ends>?", (room, now.isoformat()))
        bookings = [(datetime.fromisoformat(s), datetime.fromisoformat(e)) for s,e in await cur.fetchall()]

    slots = sorted({(s,e) for _,s,e in events})
    current_slot = next(((s,e) for s,e in slots if s <= now < e), None)
    if current_slot:
        following = next(((s,e) for s,e in slots if s >= current_slot[1]), None)
    else:
        following = next(((s,e) for s,e in slots if s > now), None)

    busy_now = any(r == room and s <= now < e for r,s,e in events) or any(s <= now < e for s,e in bookings)
    busy_next = False
    if following:
        fs, fe = following
        busy_next = any(r == room and s < fe and fs < e for r,s,e in events) or any(s < fe and fs < e for s,e in bookings)
    if busy_now and busy_next:
        return "🔴", "Занята сейчас и в следующем слоте", current_slot, following
    if busy_now:
        return "🟣", "Занята сейчас; следующий слот свободен", current_slot, following
    if busy_next:
        return "🟡", "Свободна сейчас; в следующем слоте занятие", current_slot, following
    return "🟢", "Свободна сейчас и в следующем слоте", current_slot, following


async def room_week_schedule(room):
    today = datetime.now(TZ).date()
    day_start = datetime.combine(today, time.min, TZ).isoformat()
    next_day = datetime.combine(today + timedelta(days=1), time.min, TZ).isoformat()
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("SELECT starts,ends,label FROM schedule WHERE room=? AND starts>=? AND starts<? ORDER BY starts", (room, day_start, next_day))
        rows = await cur.fetchall()
    if not rows:
        return "Сегодня занятий в этой аудитории по расписанию нет."
    lines = []
    for s,e,label in rows:
        start, end = datetime.fromisoformat(s), datetime.fromisoformat(e)
        title = re.sub(r"\s*\([^()]*\)", "", label).strip()
        weekday = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"][start.weekday()]
        lines.append(f"{weekday} {start:%d.%m} · {start:%H:%M}–{end:%H:%M} — {title}")
    return "\n".join(lines)


def floor_groups(lines_by_room):
    groups = {}
    for room, line in lines_by_room:
        floor = room[0] if room and room[0].isdigit() else "?"
        groups.setdefault(floor, []).append(line)
    return "\n\n".join(f"{floor} этаж\n" + "\n".join(sorted(lines)) for floor, lines in sorted(groups.items()))


async def user_name(bot, uid, fallback):
    try:
        chat = await bot.get_chat(uid)
        return ("@" + chat.username) if chat.username else html.escape(chat.full_name)
    except Exception:
        return fallback or str(uid)


async def main_keyboard():
    return await room_picker_keyboard()


async def room_picker_keyboard():
    now = datetime.now(TZ).replace(second=0, microsecond=0)
    rows = []
    for floor in sorted({r[0] for r in ROOMS}):
        rows.append([InlineKeyboardButton(text=f"── {floor} этаж ──", callback_data=f"floor:{floor}")])
        floor_rooms = [r for r in ROOMS if r.startswith(floor)]
        for i in range(0, len(floor_rooms), 3):
            row = []
            for room in floor_rooms[i:i+3]:
                icon, _, _, _ = await slot_status(room, now)
                row.append(InlineKeyboardButton(text=f"{icon} {room}", callback_data=f"room:{room}"))
            rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


bot = Bot(TOKEN)
dp = Dispatcher()


class BanGuard(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user:
            async with aiosqlite.connect(DB) as db:
                cur = await db.execute("SELECT reason FROM bans WHERE user_id=?", (user.id,))
                row = await cur.fetchone()
            if row:
                msg = getattr(event, "message", None)
                if msg:
                    await msg.answer("Доступ к боту ограничен. Если вы считаете это ошибкой, обратитесь к администратору.")
                elif isinstance(event, CallbackQuery):
                    await event.answer("Доступ к боту ограничен", show_alert=True)
                return None
        return await handler(event, data)


dp.message.middleware(BanGuard())
dp.callback_query.middleware(BanGuard())


@dp.message(Command("myid"))
async def my_id(message: Message):
    await message.answer(f"Ваш Telegram ID: <code>{message.from_user.id}</code>", parse_mode="HTML")


@dp.message(Command("ban"))
async def ban_user(message: Message):
    admin_id = message.from_user.id
    if admin_id not in ADMIN_IDS:
        await message.answer("Эта команда доступна только администраторам."); return
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) < 2 or not parts[1].isdigit():
        await message.answer("Формат: /ban user_id причина"); return
    target = int(parts[1]); reason = parts[2] if len(parts) > 2 else "Нарушение правил"
    if target in ADMIN_IDS:
        await message.answer("Нельзя заблокировать администратора."); return
    async with aiosqlite.connect(DB) as db:
        await db.execute("INSERT OR REPLACE INTO bans(user_id,admin_id,reason,created) VALUES(?,?,?,?)", (target, admin_id, reason[:300], datetime.now(TZ).isoformat()))
        await db.execute("INSERT INTO moderation_log(action,target_id,admin_id,reason,created) VALUES('ban',?,?,?,?)", (target, admin_id, reason[:300], datetime.now(TZ).isoformat()))
        await db.commit()
    await message.answer(f"Пользователь {target} заблокирован. Причина: {html.escape(reason)}")


@dp.message(Command("unban"))
async def unban_user(message: Message):
    admin_id = message.from_user.id
    if admin_id not in ADMIN_IDS:
        await message.answer("Эта команда доступна только администраторам."); return
    parts = (message.text or "").split()
    if len(parts) != 2 or not parts[1].isdigit():
        await message.answer("Формат: /unban user_id"); return
    target = int(parts[1])
    async with aiosqlite.connect(DB) as db:
        await db.execute("DELETE FROM bans WHERE user_id=?", (target,))
        await db.execute("INSERT INTO moderation_log(action,target_id,admin_id,reason,created) VALUES('unban',?,?,?,?)", (target, admin_id, "Разблокировка", datetime.now(TZ).isoformat()))
        await db.commit()
    await message.answer(f"Пользователь {target} разблокирован.")


@dp.message(CommandStart())
async def start(message: Message):
    await message.answer("Проверка и временное занятие аудиторий SAS. Статус отражает расписание и брони бота, но не гарантирует фактическую доступность помещения. Бронирование — на 90 минут.")
    await message.answer("Выберите аудиторию:\n🟢 свободна сейчас и в следующем слоте\n🟡 свободна сейчас, в следующем слоте пара\n🟣 сейчас пара, следующий слот свободен\n🔴 занята сейчас и в следующем слоте", reply_markup=await room_picker_keyboard())


@dp.message(Command("help"))
async def help_cmd(message: Message):
    await start(message)


@dp.callback_query(F.data == "rooms")
async def show_rooms(call: CallbackQuery):
    await call.message.answer("Выберите аудиторию: 🟢 свободна на 90 минут, 🟡 свободна сейчас, но занятие начнётся в ближайшие 90 минут, 🔴 уже занята. Фото появится после выбора комнаты.", reply_markup=await room_picker_keyboard())
    await call.answer()


@dp.callback_query(F.data.startswith("floor:"))
async def floor_header(call: CallbackQuery):
    await call.answer()


@dp.callback_query(F.data.startswith("room:"))
async def room_detail(call: CallbackQuery):
    room = call.data.split(":", 1)[1]
    if room not in ROOMS:
        await call.answer("Неизвестная аудитория", show_alert=True); return
    now = datetime.now(TZ).replace(second=0, microsecond=0)
    icon, indicator_text, current_slot, following_slot = await slot_status(room, now)
    booking_status = await availability(room, now, now + timedelta(minutes=90))
    lesson = await current_class(room, now)
    upcoming = await next_class(room, following_slot[0], following_slot[1]) if following_slot else None
    rows = []
    if booking_status == "free":
        rows.append([InlineKeyboardButton(text="✅ Занять на 1,5 часа", callback_data=f"take:{room}")])
    rows.append([InlineKeyboardButton(text="👀 Тут никого нет", callback_data=f"reportroom:{room}")])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    image_dir = Path(__file__).resolve().parent / "room_images"
    photo = image_dir / f"{room}.jpg"
    if not photo.is_file():
        photo = image_dir / f"{room}.png"
    if booking_status == "booking":
        details = "🔴 Занята студентом."
    elif lesson:
        details = f"🔴 Сейчас идёт занятие: {lesson}"
    elif upcoming:
        details = f"🟡 Сейчас свободна. В следующем слоте ({upcoming[0]:%H:%M}) будет: {upcoming[1]}"
    else:
        details = "🟢 Сейчас свободна; следующий слот свободен."
    caption = f"🏫 Аудитория {room}\n{details}"
    schedule_text = await room_week_schedule(room)
    await call.message.answer(f"📅 Расписание аудитории {room} на сегодня:\n{schedule_text}")
    if photo.is_file():
        await call.message.answer_photo(photo=FSInputFile(photo), caption=caption, reply_markup=kb)
    else:
        await call.message.answer(caption + "\n📷 Фото пока не добавлено.", reply_markup=kb)
    await call.answer()


def status_text(status):
    return {"free": "свободна", "schedule": "занята по расписанию", "booking": "занята по брони"}.get(status, status)


@dp.callback_query(F.data.startswith("reportroom:"))
async def report_room(call: CallbackQuery):
    room = call.data.split(":", 1)[1]
    if room not in ROOMS:
        await call.answer("Неизвестная аудитория", show_alert=True); return
    now = datetime.now(TZ)
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("SELECT id,user_id FROM bookings WHERE room=? AND state='active' AND starts<=? AND ends>? AND user_id<>? ORDER BY starts LIMIT 1", (room, now.isoformat(), now.isoformat(), call.from_user.id))
        booking = await cur.fetchone()
        cur = await db.execute("SELECT starts,ends,label FROM schedule WHERE room=? AND starts<=? AND ends>? ORDER BY starts LIMIT 1", (room, now.isoformat(), now.isoformat()))
        lesson = await cur.fetchone()
    if booking:
        bid, booker_id = booking
        expires = now + timedelta(minutes=CONFIRM_MIN)
        async with aiosqlite.connect(DB) as db:
            await db.execute("INSERT INTO reports(booking_id,reporter_id,expires) VALUES(?,?,?)", (bid, call.from_user.id, expires.isoformat()))
            cur = await db.execute("SELECT last_insert_rowid()")
            rid = (await cur.fetchone())[0]
            await db.commit()
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Да, я здесь — оставить бронь", callback_data=f"present:{rid}"), InlineKeyboardButton(text="Нет — освободить", callback_data=f"absent:{rid}")]])
        try:
            await bot.send_message(booker_id, f"Поступил репорт: аудитория {room} выглядит свободной. Вы там? Ответьте в течение {CONFIRM_MIN} минут.", reply_markup=kb)
            await call.answer("Бронирующему отправлен запрос подтвердить присутствие")
        except Exception:
            await call.answer("Не удалось написать бронирующему: он должен сначала открыть бота", show_alert=True)
        return
    if lesson:
        text = f"🚩 Репорт: пользователь {call.from_user.id} сообщает, что в аудитории {room} нет занятия по расписанию.\nВ расписании: {lesson[2]}\nВремя события: {lesson[0]}–{lesson[1]}"
        sent = 0
        for aid in ADMIN_IDS:
            try:
                await bot.send_message(aid, text)
                sent += 1
            except Exception:
                pass
        await call.answer("Репорт отправлен администраторам" if sent else "Администраторы не настроены или не открывали чат с ботом", show_alert=True)
        return
    await call.answer("Нет активной брони или занятия для репорта", show_alert=True)


@dp.callback_query(F.data == "check")
async def check_now(call: CallbackQuery):
    now = datetime.now(TZ).replace(second=0, microsecond=0)
    end = now + timedelta(minutes=90)
    lines = [f"Статус на следующие 90 минут (сейчас {now:%H:%M}):"]
    room_lines = []
    for room in ROOMS:
        status = await availability(room, now, end)
        lesson = await current_class(room, now)
        status_text = "свободна по расписанию" if status == "free" else "занята по расписанию" if status == "schedule" else "занята пользователем бота"
        room_lines.append((room, f"{'🟢' if status == 'free' else '🔴'} {room} — {status_text}; сейчас: {lesson}"))
    lines.append(floor_groups(room_lines))
    await call.message.answer("\n".join(lines), reply_markup=await main_keyboard())
    await call.answer()


@dp.callback_query(F.data == "book")
async def choose_room(call: CallbackQuery):
    now = datetime.now(TZ).replace(second=0, microsecond=0)
    end = now + timedelta(minutes=90)
    free = []
    room_lines = []
    for room in ROOMS:
        status = await availability(room, now, end)
        lesson = await current_class(room, now)
        status_text = "свободна" if status == "free" else "занята по расписанию" if status == "schedule" else "уже забронирована"
        room_lines.append((room, f"{'🟢' if status == 'free' else '🔴'} {room} — {status_text}; сейчас: {lesson}"))
        if status == "free":
            free.append([InlineKeyboardButton(text=f"Занять {room}", callback_data=f"take:{room}")])
    kb = InlineKeyboardMarkup(inline_keyboard=free) if free else None
    await call.message.answer("Аудитории на ближайшие 90 минут:\n\n" + floor_groups(room_lines), reply_markup=kb)
    await call.answer()


@dp.callback_query(F.data.startswith("cancelbooking:"))
async def cancel_booking(call: CallbackQuery):
    try:
        booking_id = int(call.data.split(":", 1)[1])
    except ValueError:
        await call.answer("Некорректная бронь", show_alert=True); return
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("SELECT room,user_id,state FROM bookings WHERE id=?", (booking_id,))
        booking = await cur.fetchone()
        if not booking or booking[1] != call.from_user.id:
            await call.answer("Эту бронь нельзя отменить", show_alert=True); return
        if booking[2] != "active":
            await call.answer("Бронь уже завершена или отменена", show_alert=True); return
        await db.execute("UPDATE bookings SET state='released' WHERE id=?", (booking_id,))
        await db.execute("UPDATE extension_requests SET state='cancelled' WHERE booking_id=? AND state='pending'", (booking_id,))
        await db.commit()
    await call.message.edit_text(f"Бронь аудитории {booking[0]} отменена. Помещение освобождено.")
    await call.answer("Бронь отменена")


@dp.callback_query(F.data.startswith("take:"))
async def take_room(call: CallbackQuery):
    room = call.data.split(":", 1)[1]
    if room not in ROOMS:
        await call.answer("Неизвестная аудитория", show_alert=True); return
    now = datetime.now(TZ).replace(second=0, microsecond=0)
    end = now + timedelta(minutes=90)
    async with aiosqlite.connect(DB) as db:
        # Serialize the final check/insert to avoid simultaneous double booking.
        await db.execute("BEGIN IMMEDIATE")
        status = await availability(room, now, end)
        if status != "free":
            await db.rollback()
            await call.answer("Аудитория уже занята или забронирована", show_alert=True); return
        u = call.from_user
        uname = "@" + u.username if u.username else (u.full_name or str(u.id))
        await db.execute("INSERT INTO bookings(room,starts,ends,user_id,username,state,created) VALUES(?,?,?,?,?,'active',?)", (room, now.isoformat(), end.isoformat(), u.id, uname, now.isoformat()))
        cur = await db.execute("SELECT last_insert_rowid()")
        booking_id = (await cur.fetchone())[0]
        await db.commit()
    cancel_kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ Отменить бронь", callback_data=f"cancelbooking:{booking_id}")]])
    await call.message.answer(f"✅ Аудитория {room} забронирована за вами на 90 минут — до {end:%H:%M}. Если вас там нет, другой студент может сообщить об этом боту.", reply_markup=cancel_kb)
    await call.answer("Забронировано")


@dp.callback_query(F.data.startswith("report:"))
async def report_empty(call: CallbackQuery):
    try:
        booking_id = int(call.data.split(":", 1)[1])
    except ValueError:
        await call.answer("Некорректная бронь", show_alert=True); return
    expires = datetime.now(TZ) + timedelta(minutes=CONFIRM_MIN)
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("SELECT room,user_id,starts,ends,state FROM bookings WHERE id=?", (booking_id,))
        b = await cur.fetchone()
        if not b or b[4] != "active" or b[1] == call.from_user.id:
            await call.answer("На эту бронь нельзя отправить репорт", show_alert=True); return
        await db.execute("INSERT INTO reports(booking_id,reporter_id,expires) VALUES(?,?,?)", (booking_id, call.from_user.id, expires.isoformat()))
        cur = await db.execute("SELECT last_insert_rowid()")
        rid = (await cur.fetchone())[0]
        await db.commit()
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Да, я здесь — оставить бронь", callback_data=f"present:{rid}"), InlineKeyboardButton(text="Нет — освободить", callback_data=f"absent:{rid}")]])
    try:
        await bot.send_message(b[1], f"Поступил репорт: студент сообщил, что аудитория {b[0]} сейчас выглядит свободной. Вы там? Ответьте в течение {CONFIRM_MIN} минут, иначе бронь автоматически снимется.", reply_markup=kb)
    except Exception:
        # A user must have started the bot before it can message them. Keep booking, tell reporter.
        await call.message.answer("Не удалось уведомить бронирующего (он должен сначала открыть бота). Бронь пока сохранена.")
    await call.answer("Сообщение отправлено бронирующему")


@dp.callback_query(F.data.startswith("present:") | F.data.startswith("absent:"))
async def answer_report(call: CallbackQuery):
    action, rawid = call.data.split(":", 1)
    try: rid = int(rawid)
    except ValueError:
        await call.answer("Ошибка", show_alert=True); return
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("SELECT r.booking_id,r.state,r.expires,b.user_id,b.room,r.reporter_id FROM reports r JOIN bookings b ON b.id=r.booking_id WHERE r.id=?", (rid,))
        r = await cur.fetchone()
        if not r or r[1] != "pending" or r[3] != call.from_user.id:
            await call.answer("Запрос уже закрыт или он не ваш", show_alert=True); return
        if datetime.fromisoformat(r[2]) < datetime.now(TZ):
            await db.execute("UPDATE reports SET state='expired' WHERE id=?", (rid,)); await db.execute("UPDATE bookings SET state='released' WHERE id=?", (r[0],)); await db.commit()
            try:
                await bot.send_message(r[5], f"Бронирующий не ответил вовремя. Бронь аудитории {r[4]} снята.")
            except Exception:
                pass
            await call.answer("Время ответа истекло; бронь снята", show_alert=True); return
        if action == "present":
            await db.execute("UPDATE reports SET state='confirmed' WHERE id=?", (rid,))
            text = f"Вы подтвердили присутствие в аудитории {r[4]}; бронь остаётся до своего времени окончания."
        else:
            await db.execute("UPDATE reports SET state='cleared' WHERE id=?", (rid,)); await db.execute("UPDATE bookings SET state='released' WHERE id=?", (r[0],))
            text = f"Бронь аудитории {r[4]} снята; помещение отмечено свободным."
        await db.commit()
    await call.message.edit_text(text)
    reporter_text = (f"Студент сообщил, что планирует занимать аудиторию {r[4]}. Бронь остаётся активной." if action == "present" else f"Студент сообщил, что в аудитории {r[4]} никого нет. Бронь отменена, помещение свободно.")
    try:
        await bot.send_message(r[5], reporter_text)
    except Exception:
        log.exception("Could not notify reporter %s", r[5])
    await call.answer()


@dp.callback_query(F.data.startswith("report:"))
async def report_button_unused(call: CallbackQuery):
    await call.answer()


@dp.callback_query(F.data.startswith("extend_yes:") | F.data.startswith("extend_no:"))
async def answer_extension(call: CallbackQuery):
    action, raw_id = call.data.split(":", 1)
    try:
        request_id = int(raw_id)
    except ValueError:
        await call.answer("Некорректный запрос", show_alert=True); return
    now = datetime.now(TZ)
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("SELECT x.booking_id,x.target_end,x.expires,x.state,b.user_id,b.room FROM extension_requests x JOIN bookings b ON b.id=x.booking_id WHERE x.id=?", (request_id,))
        req = await cur.fetchone()
        if not req or req[3] != "pending" or req[4] != call.from_user.id:
            await call.answer("Запрос уже закрыт или он не ваш", show_alert=True); return
        if datetime.fromisoformat(req[2]) < now:
            await db.execute("UPDATE extension_requests SET state='expired' WHERE id=?", (request_id,))
            await db.execute("UPDATE bookings SET state='released' WHERE id=?", (req[0],))
            await db.commit()
            await call.message.edit_text("Время ответа истекло — бронь снята.")
            await call.answer(); return

    target_end = datetime.fromisoformat(req[1])
    if action == "extend_no":
        async with aiosqlite.connect(DB) as db:
            await db.execute("UPDATE extension_requests SET state='declined' WHERE id=?", (request_id,))
            await db.execute("UPDATE bookings SET state='released' WHERE id=?", (req[0],))
            await db.commit()
        await call.message.edit_text(f"Понял, аудитория {req[5]} освобождена. Спасибо!")
        await call.answer(); return

    new_end = target_end + timedelta(minutes=90)
    conflict = await availability(req[5], target_end, new_end)
    if conflict != "free":
        async with aiosqlite.connect(DB) as db:
            await db.execute("UPDATE extension_requests SET state='conflict' WHERE id=?", (request_id,))
            await db.execute("UPDATE bookings SET state='released' WHERE id=?", (req[0],))
            await db.commit()
        await call.message.edit_text(f"Продлить нельзя: аудитория {req[5]} нужна по расписанию или уже забронирована. Бронь снята.")
        await call.answer(); return
    async with aiosqlite.connect(DB) as db:
        await db.execute("UPDATE bookings SET ends=? WHERE id=? AND state='active'", (new_end.isoformat(), req[0]))
        await db.execute("UPDATE extension_requests SET state='extended' WHERE id=?", (request_id,))
        await db.commit()
    await call.message.edit_text(f"✅ Бронь аудитории {req[5]} продлена ещё на 1,5 часа — до {new_end:%H:%M}.")
    await call.answer()


async def booking_watchdog():
    while True:
        now = datetime.now(TZ)
        async with aiosqlite.connect(DB) as db:
            cur = await db.execute("SELECT r.id,r.booking_id,r.reporter_id,b.user_id,b.room FROM reports r JOIN bookings b ON b.id=r.booking_id WHERE r.state='pending' AND r.expires < ?", (now.isoformat(),))
            rows = await cur.fetchall()
            for rid, bid, reporter_id, booker_id, room in rows:
                await db.execute("UPDATE reports SET state='expired' WHERE id=?", (rid,))
                await db.execute("UPDATE bookings SET state='released' WHERE id=?", (bid,))
                try: await bot.send_message(booker_id, f"Бронь аудитории {room} снята: не было ответа на репорт за {CONFIRM_MIN} минут.")
                except Exception: pass
                try: await bot.send_message(reporter_id, f"Бронирующий не ответил вовремя. Бронь аудитории {room} снята.")
                except Exception: pass

            cur = await db.execute("SELECT x.id,x.booking_id,b.user_id,b.room FROM extension_requests x JOIN bookings b ON b.id=x.booking_id WHERE x.state='pending' AND x.expires<?", (now.isoformat(),))
            expired_extensions = await cur.fetchall()
            for rid,bid,uid,room in expired_extensions:
                await db.execute("UPDATE extension_requests SET state='expired' WHERE id=?", (rid,))
                await db.execute("UPDATE bookings SET state='released' WHERE id=?", (bid,))
                try: await bot.send_message(uid, f"Время ответа истекло — аудитория {room} освобождена.")
                except Exception: pass

            cur = await db.execute("SELECT b.id,b.room,b.user_id,b.ends FROM bookings b WHERE b.state='active' AND b.ends<=? AND NOT EXISTS (SELECT 1 FROM extension_requests x WHERE x.booking_id=b.id AND x.target_end=b.ends)", (now.isoformat(),))
            due_bookings = await cur.fetchall()
            for bid,room,uid,target_end in due_bookings:
                expires = now + timedelta(minutes=CONFIRM_MIN)
                await db.execute("INSERT INTO extension_requests(booking_id,target_end,expires,state) VALUES(?,?,?,'pending')", (bid,target_end,expires.isoformat()))
                cur2 = await db.execute("SELECT last_insert_rowid()")
                request_id = (await cur2.fetchone())[0]
                kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✅ Да, ещё на 1,5 часа", callback_data=f"extend_yes:{request_id}")],[InlineKeyboardButton(text="🚪 Нет, освобождаю", callback_data=f"extend_no:{request_id}")]])
                try:
                    await bot.send_message(uid, f"⏰ Время брони аудитории {room} истекло. Хочешь остаться в коробке ещё на 1,5 часа? Ответь в течение {CONFIRM_MIN} минут — иначе аудитория освободится.", reply_markup=kb)
                except Exception:
                    log.exception("Could not send extension prompt to user %s", uid)
            await db.commit()
        await asyncio.sleep(20)


@dp.message(Command("report"))
async def report_cmd(message: Message):
    now = datetime.now(TZ)
    async with aiosqlite.connect(DB) as db:
        cur = await db.execute("SELECT id,room,ends FROM bookings WHERE state='active' AND starts<=? AND ends>? AND user_id<>?", (now.isoformat(), now.isoformat(), message.from_user.id))
        rows = await cur.fetchall()
    if not rows:
        await message.answer("Сейчас нет активных броней других пользователей для репорта."); return
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=f"Аудитория {room} — тут никого нет", callback_data=f"report:{bid}")] for bid, room, _ in rows])
    await message.answer("Выберите аудиторию. Репорт отправит бронирующему запрос подтвердить присутствие.", reply_markup=kb)


async def main():
    await db_init()
    await bot.set_my_commands([
        BotCommand(command="start", description="Открыть список аудиторий"),
        BotCommand(command="report", description="Сообщить, что занятая аудитория пустая"),
        BotCommand(command="help", description="Помощь"),
    ])
    asyncio.create_task(sync_loop())
    asyncio.create_task(booking_watchdog())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
