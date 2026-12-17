# SAS room availability Telegram bot (starter)

This bot renders the public SAS schedule in headless Chromium, extracts the configured rooms, synchronizes a SQLite snapshot every 15 minutes, and supports temporary 90-minute student bookings. When a booking ends, it asks whether the student wants to stay for another 90 minutes. Extensions are allowed only if no schedule or booking conflict exists; declining or not answering within the configured timeout releases the room. A report that a booked room is empty also asks the booker to confirm presence.

## Setup

1. Create a bot with Telegram's BotFather and copy its token.
2. Copy `.env.example` to `.env` in this folder and set `BOT_TOKEN` and `ADMIN_IDS` (your Telegram numeric user ID). The bot loads `.env` automatically. Get your ID by sending `/myid` after first launch.
3. The supplied room numbers and descriptions are in `ROOM_INFO` in `bot.py`. Confirm every room is approved for student booking before deployment; remove any that are not.
4. Install Python 3.11+, then:

```sh
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
playwright install chromium
set -a; . ./.env; set +a
python bot.py
```

On Windows PowerShell, run commands using `\.venv\Scripts\python.exe` rather than sourcing `.env`; the application loads `.env` itself.

## Bot actions

- `/start`: open the room picker. Rooms are grouped by floor; 🟢 means free for the next 90 minutes, 🔴 means occupied.
- Tap a room to see its current status, the scheduled class (if any), and actions to book or report.
- Add room photos as `room_images/203.jpg` or `room_images/203.png`, etc. If a photo is absent, the bot shows a text fallback.
- Booking is available only for rooms free for the next 90 minutes and reserves for 90 minutes starting now.
- `/report`: report an active booking of another user; this alerts the booker to confirm.
- `/myid`: show your Telegram numeric ID.
- Admin `/ban <user_id> [reason]` and `/unban <user_id>`: block/unblock use of the bot. Bans, unbans and reasons are recorded in SQLite `moderation_log`.

The user to ban must first interact with the bot so you can obtain their numeric Telegram ID (ask them to send `/myid`). Set one or more admin numeric IDs in `ADMIN_IDS`, comma-separated. Do not expose the bot token or database.

## Caveats before production

- The schedule page is client-rendered. Playwright waits for `#schedule`; if the university changes its markup, sync fails safely and keeps the last good snapshot. Inspect logs after first run.
- The public page currently shows a week only. Verify date parsing and room extraction against live output.
- Status means free by published schedule and bot bookings, not guaranteed physical availability; ad hoc bookings may be absent.
- Any user may book configured rooms in this prototype. Add an access policy if needed.
- A student must start the bot before it can send private notifications. If a booking user doesn't answer a report within the timeout, the booking is released.
- For production, consider PostgreSQL, admin controls, backups, health monitoring, rate limiting, privacy notice, and retention policy. Never commit `.env` or the bot token.
