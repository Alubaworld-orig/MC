"""
MCGuard Bot — защита Minecraft аккаунта через Telegram
"""
import asyncio, logging, random, string, sqlite3, os
from datetime import datetime, timedelta
from aiohttp import web
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, MessageHandler,
    CallbackQueryHandler, ContextTypes, filters
)

# ╔══════════════════════════════════════════════╗
# ║  НАСТРОЙКИ — заполни перед запуском!         ║
# ╚══════════════════════════════════════════════╝
BOT_TOKEN  = os.environ.get("BOT_TOKEN",  "ВСТАВЬ_ТОКЕН")
API_SECRET = os.environ.get("API_SECRET", "ПРИДУМАЙ_СЕКРЕТ")
ADMIN_IDS  = [int(x) for x in os.environ.get("ADMIN_IDS", "123456789").split(",")]
PORT       = int(os.environ.get("PORT", 8080))

# Сколько секунд ждать ответа от владельца при входе (потом авто-кик)
LOGIN_TIMEOUT = 60

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
log = logging.getLogger(__name__)

# ══════════════════════════════════════════════════════════════════
#  БАЗА ДАННЫХ
# ══════════════════════════════════════════════════════════════════

def db():
    con = sqlite3.connect("mcguard.db")
    con.row_factory = sqlite3.Row
    return con

def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS accounts (
            tg_id      INTEGER PRIMARY KEY,
            tg_name    TEXT,
            mc_nick    TEXT UNIQUE NOT NULL,
            linked_at  TEXT NOT NULL,
            banned     INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS pending_link (
            tg_id      INTEGER PRIMARY KEY,
            tg_name    TEXT,
            mc_nick    TEXT NOT NULL,
            expires_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS login_requests (
            session_id  TEXT PRIMARY KEY,
            mc_nick     TEXT NOT NULL,
            tg_id       INTEGER NOT NULL,
            ip          TEXT,
            joined_at   TEXT NOT NULL,
            expires_at  TEXT NOT NULL,
            status      TEXT DEFAULT 'pending'
        );
        CREATE TABLE IF NOT EXISTS ban_list (
            mc_nick    TEXT PRIMARY KEY,
            tg_id      INTEGER NOT NULL,
            banned_at  TEXT NOT NULL,
            reason     TEXT DEFAULT 'Заблокирован владельцем'
        );
        """)

def valid_nick(n: str) -> bool:
    return 3 <= len(n) <= 16 and all(c.isalnum() or c == "_" for c in n)

def esc(text: str) -> str:
    """Экранирование для MarkdownV2"""
    for ch in r"_*[]()~`>#+-=|{}.!":
        text = text.replace(ch, f"\\{ch}")
    return text

def new_session() -> str:
    return "".join(random.choices(string.ascii_lowercase + string.digits, k=12))

# ══════════════════════════════════════════════════════════════════
#  TELEGRAM — КОМАНДЫ И КНОПКИ
# ══════════════════════════════════════════════════════════════════

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    kb = [
        [InlineKeyboardButton("🔗 Привязать аккаунт",  callback_data="link")],
        [InlineKeyboardButton("📋 Мой статус",         callback_data="status")],
        [InlineKeyboardButton("🔓 Отвязать аккаунт",   callback_data="unlink")],
        [InlineKeyboardButton("🚫 Список банов",        callback_data="banlist")],
    ]
    await update.message.reply_text(
        f"🛡 *MCGuard* — защита Minecraft аккаунта\n\n"
        f"Привяжи свой Telegram к нику\\. Когда кто\\-то зайдёт под твоим аккаунтом, "
        f"бот сразу пришлёт уведомление с кнопками:\n"
        f"*Разрешить / Кикнуть / Забанить*\n\n"
        f"Привязка добровольна — без неё сервер работает как обычно\\.",
        parse_mode="MarkdownV2",
        reply_markup=InlineKeyboardMarkup(kb)
    )

async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await show_status(update.effective_user.id, update.message.reply_text)

async def cmd_unlink(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await do_unlink(update.effective_user.id, update.message.reply_text)

async def cmd_admin(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id not in ADMIN_IDS:
        await update.message.reply_text("⛔ Нет доступа.")
        return
    with db() as c:
        accounts = c.execute(
            "SELECT mc_nick, tg_name, linked_at FROM accounts ORDER BY linked_at DESC LIMIT 20"
        ).fetchall()
        bans = c.execute("SELECT COUNT(*) as n FROM ban_list").fetchone()
    lines = [f"*📊 Статистика MCGuard*\n",
             f"Привязок: {len(accounts)}",
             f"Банов: {bans['n']}\n",
             "*Последние привязки:*"]
    for r in accounts:
        lines.append(f"• `{esc(r['mc_nick'])}` → @{esc(r['tg_name'] or '?')} \\({r['linked_at'][:10]}\\)")
    await update.message.reply_text("\n".join(lines), parse_mode="MarkdownV2")

async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    data = q.data

    if data == "link":
        ctx.user_data["wait_nick"] = True
        await q.message.reply_text(
            "✏️ Введи свой *ник в Minecraft* \\(точно как в игре\\):",
            parse_mode="MarkdownV2"
        )

    elif data == "status":
        await show_status(q.from_user.id, q.message.reply_text)

    elif data == "unlink":
        await do_unlink(q.from_user.id, q.message.reply_text)

    elif data == "banlist":
        with db() as c:
            rows = c.execute(
                "SELECT mc_nick, banned_at FROM ban_list WHERE tg_id=? ORDER BY banned_at DESC",
                (q.from_user.id,)
            ).fetchall()
        if not rows:
            await q.message.reply_text("✅ Список банов пуст\\.", parse_mode="MarkdownV2")
            return
        lines = ["*🚫 Твои баны:*\n"]
        kb = []
        for r in rows:
            lines.append(f"• `{esc(r['mc_nick'])}` — {r['banned_at'][:10]}")
            kb.append([InlineKeyboardButton(
                f"🔓 Разбанить {r['mc_nick']}", callback_data=f"unban:{r['mc_nick']}"
            )])
        await q.message.reply_text(
            "\n".join(lines), parse_mode="MarkdownV2",
            reply_markup=InlineKeyboardMarkup(kb) if kb else None
        )

    elif data.startswith("unban:"):
        nick = data.split(":", 1)[1]
        with db() as c:
            row = c.execute("SELECT tg_id FROM ban_list WHERE mc_nick=?", (nick,)).fetchone()
            if not row or row["tg_id"] != q.from_user.id:
                await q.message.reply_text("❌ Нет такого бана или это не твой ник.")
                return
            c.execute("DELETE FROM ban_list WHERE mc_nick=?", (nick,))
        await q.message.reply_text(
            f"✅ Ник `{esc(nick)}` разбанен\\. Теперь он может зайти на сервер\\.",
            parse_mode="MarkdownV2"
        )

    # ── Кнопки при входе игрока ──────────────────────────────────
    elif data.startswith("allow:"):
        session_id = data.split(":", 1)[1]
        await handle_login_decision(q, session_id, "allowed")

    elif data.startswith("kick:"):
        session_id = data.split(":", 1)[1]
        await handle_login_decision(q, session_id, "kicked")

    elif data.startswith("ban:"):
        session_id = data.split(":", 1)[1]
        await handle_login_decision(q, session_id, "banned")

async def handle_login_decision(q, session_id: str, decision: str):
    with db() as c:
        row = c.execute(
            "SELECT * FROM login_requests WHERE session_id=? AND tg_id=?",
            (session_id, q.from_user.id)
        ).fetchone()
        if not row:
            await q.message.edit_text("⚠️ Сессия устарела или уже обработана.")
            return
        if row["status"] != "pending":
            await q.message.edit_text(f"ℹ️ Уже обработано: *{esc(row['status'])}*", parse_mode="MarkdownV2")
            return

        c.execute("UPDATE login_requests SET status=? WHERE session_id=?", (decision, session_id))

        if decision == "banned":
            c.execute(
                "INSERT OR REPLACE INTO ban_list VALUES (?,?,?,?)",
                (row["mc_nick"], q.from_user.id,
                 datetime.utcnow().isoformat(), "Заблокирован владельцем аккаунта")
            )

    nick = esc(row["mc_nick"])
    ip   = esc(row.get("ip") or "неизвестно")

    if decision == "allowed":
        text = f"✅ Вход *{nick}* разрешён\\."
    elif decision == "kicked":
        text = f"👢 Игрок *{nick}* будет кикнут\\."
    else:
        text = f"🚫 Игрок *{nick}* заблокирован и кикнут\\.\nРазбанить можно через «Список банов»\\."

    await q.message.edit_text(text, parse_mode="MarkdownV2")

async def on_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.user_data.get("wait_nick"):
        return
    ctx.user_data["wait_nick"] = False

    user = update.effective_user
    nick = update.message.text.strip()

    if not valid_nick(nick):
        await update.message.reply_text(
            "❌ Неверный ник\\. Только буквы, цифры, `_`\\. Длина 3–16 символов\\.",
            parse_mode="MarkdownV2"
        )
        return

    with db() as c:
        exists_tg = c.execute("SELECT mc_nick FROM accounts WHERE tg_id=?", (user.id,)).fetchone()
        if exists_tg:
            await update.message.reply_text(
                f"⚠️ Ты уже привязан к нику *{esc(exists_tg['mc_nick'])}*\\.\n"
                "Сначала отвяжи его через меню\\.",
                parse_mode="MarkdownV2"
            )
            return
        exists_nick = c.execute("SELECT tg_id FROM accounts WHERE mc_nick=?", (nick,)).fetchone()
        if exists_nick:
            await update.message.reply_text(
                f"❌ Ник *{esc(nick)}* уже привязан к другому аккаунту\\.",
                parse_mode="MarkdownV2"
            )
            return

        expires = (datetime.utcnow() + timedelta(minutes=10)).isoformat()
        c.execute("INSERT OR REPLACE INTO pending_link VALUES (?,?,?,?)",
                  (user.id, user.username or user.first_name, nick, expires))

    await update.message.reply_text(
        f"✅ Ник *{esc(nick)}* принят\\!\n\n"
        f"Зайди на сервер и напиши в чат:\n"
        f"```\n/mclink\n```\n"
        f"⏳ У тебя *10 минут*\\.",
        parse_mode="MarkdownV2"
    )

# ══════════════════════════════════════════════════════════════════
#  ОБЩИЕ ФУНКЦИИ
# ══════════════════════════════════════════════════════════════════

async def show_status(tg_id: int, reply):
    with db() as c:
        row = c.execute(
            "SELECT mc_nick, linked_at, banned FROM accounts WHERE tg_id=?", (tg_id,)
        ).fetchone()
        bans = c.execute("SELECT COUNT(*) as n FROM ban_list WHERE tg_id=?", (tg_id,)).fetchone()
    if row:
        await reply(
            f"🛡 *Аккаунт защищён\\!*\n\n"
            f"🎮 Ник: *{esc(row['mc_nick'])}*\n"
            f"📅 Привязан: `{row['linked_at'][:10]}`\n"
            f"🚫 Активных банов: `{bans['n']}`\n\n"
            f"При каждом входе на сервер бот будет спрашивать подтверждение\\.",
            parse_mode="MarkdownV2"
        )
    else:
        await reply(
            "❌ Аккаунт не привязан\\.\n\n"
            "Нажми /start и выбери «Привязать аккаунт» чтобы включить защиту\\.",
            parse_mode="MarkdownV2"
        )

async def do_unlink(tg_id: int, reply):
    with db() as c:
        row = c.execute("SELECT mc_nick FROM accounts WHERE tg_id=?", (tg_id,)).fetchone()
        if not row:
            await reply("❌ У тебя нет привязанного аккаунта.")
            return
        c.execute("DELETE FROM accounts WHERE tg_id=?", (tg_id,))
    await reply(
        f"✅ Ник *{esc(row['mc_nick'])}* отвязан\\. Защита отключена\\.",
        parse_mode="MarkdownV2"
    )

# ══════════════════════════════════════════════════════════════════
#  HTTP API — для Skript на Aternos
# ══════════════════════════════════════════════════════════════════

def check_secret(request) -> bool:
    return request.rel_url.query.get("secret") == API_SECRET

async def api_link(request: web.Request) -> web.Response:
    """
    GET /link?nick=Steve&secret=...
    Skript вызывает когда игрок пишет /mclink на сервере.
    Подтверждает привязку.
    """
    if not check_secret(request):
        return web.json_response({"ok": False, "error": "forbidden"}, status=403)

    nick = request.rel_url.query.get("nick", "").strip()
    now  = datetime.utcnow().isoformat()

    with db() as c:
        already = c.execute("SELECT tg_id FROM accounts WHERE mc_nick=?", (nick,)).fetchone()
        if already:
            return web.json_response({"ok": True, "status": "already_linked"})

        row = c.execute(
            "SELECT * FROM pending_link WHERE mc_nick=? AND expires_at > ?", (nick, now)
        ).fetchone()
        if not row:
            return web.json_response({"ok": False, "error": "no_pending",
                                       "msg": "Сначала напиши боту свой ник!"})

        c.execute("INSERT OR REPLACE INTO accounts VALUES (?,?,?,?,0)",
                  (row["tg_id"], row["tg_name"], nick, now))
        c.execute("DELETE FROM pending_link WHERE mc_nick=?", (nick,))
        tg_id = row["tg_id"]

    app: Application = request.app["tg"]
    try:
        await app.bot.send_message(
            chat_id=tg_id,
            text=f"🎉 *Аккаунт привязан\\!*\n\n"
                 f"🎮 Ник *{esc(nick)}* теперь под защитой\\.\n"
                 f"При каждом входе на сервер ты будешь получать уведомление\\.",
            parse_mode="MarkdownV2"
        )
    except Exception as e:
        log.warning(f"Notify failed: {e}")

    return web.json_response({"ok": True, "status": "linked"})


async def api_login(request: web.Request) -> web.Response:
    """
    GET /login?nick=Steve&ip=1.2.3.4&secret=...
    Skript вызывает при входе игрока на сервер.
    
    Ответы:
    - {"ok": true, "action": "allow"}   — ник не привязан, пускать
    - {"ok": true, "action": "pending", "session": "..."} — ждём ответа владельца
    - {"ok": true, "action": "ban"}     — ник забанен владельцем
    """
    if not check_secret(request):
        return web.json_response({"ok": False, "error": "forbidden"}, status=403)

    nick = request.rel_url.query.get("nick", "").strip()
    ip   = request.rel_url.query.get("ip", "неизвестно")

    with db() as c:
        # Забанен?
        ban = c.execute("SELECT reason FROM ban_list WHERE mc_nick=?", (nick,)).fetchone()
        if ban:
            return web.json_response({"ok": True, "action": "ban",
                                       "reason": ban["reason"]})

        # Привязан?
        acc = c.execute("SELECT tg_id FROM accounts WHERE mc_nick=?", (nick,)).fetchone()
        if not acc:
            return web.json_response({"ok": True, "action": "allow"})

        tg_id = acc["tg_id"]

        # Создаём сессию входа
        session_id = new_session()
        now     = datetime.utcnow()
        expires = (now + timedelta(seconds=LOGIN_TIMEOUT)).isoformat()
        c.execute(
            "INSERT OR REPLACE INTO login_requests VALUES (?,?,?,?,?,?,'pending')",
            (session_id, nick, tg_id, ip, now.isoformat(), expires)
        )

    # Отправляем уведомление владельцу
    app: Application = request.app["tg"]
    now_str = datetime.utcnow().strftime("%H:%M:%S UTC")
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Это я, разрешить", callback_data=f"allow:{session_id}"),
        ],
        [
            InlineKeyboardButton("👢 Кикнуть",          callback_data=f"kick:{session_id}"),
            InlineKeyboardButton("🚫 Забанить",         callback_data=f"ban:{session_id}"),
        ]
    ])
    try:
        await app.bot.send_message(
            chat_id=tg_id,
            text=f"⚠️ *Попытка входа на твой аккаунт\\!*\n\n"
                 f"🎮 Ник: *{esc(nick)}*\n"
                 f"🌐 IP: `{esc(ip)}`\n"
                 f"🕐 Время: `{now_str}`\n\n"
                 f"Это ты? У тебя *{LOGIN_TIMEOUT} секунд* чтобы ответить\\.\n"
                 f"Без ответа — игрок будет кикнут автоматически\\.",
            parse_mode="MarkdownV2",
            reply_markup=kb
        )
    except Exception as e:
        log.error(f"Failed to notify owner: {e}")
        return web.json_response({"ok": True, "action": "allow"})

    return web.json_response({
        "ok": True,
        "action": "pending",
        "session": session_id,
        "timeout": LOGIN_TIMEOUT
    })


async def api_check_session(request: web.Request) -> web.Response:
    """
    GET /session?id=xxx&secret=...
    Skript периодически опрашивает этот endpoint пока ждёт решения.
    
    Ответы:
    - {"ok": true, "status": "pending"}  — ещё ждём
    - {"ok": true, "status": "allowed"}  — пускать
    - {"ok": true, "status": "kicked"}   — кикнуть
    - {"ok": true, "status": "banned"}   — кикнуть + забанить
    - {"ok": true, "status": "timeout"}  — время вышло, кикнуть
    """
    if not check_secret(request):
        return web.json_response({"ok": False, "error": "forbidden"}, status=403)

    session_id = request.rel_url.query.get("id", "")
    now = datetime.utcnow().isoformat()

    with db() as c:
        row = c.execute(
            "SELECT status, expires_at FROM login_requests WHERE session_id=?",
            (session_id,)
        ).fetchone()

    if not row:
        return web.json_response({"ok": False, "error": "not_found"})

    if row["status"] == "pending" and row["expires_at"] < now:
        with db() as c:
            c.execute("UPDATE login_requests SET status='timeout' WHERE session_id=?",
                      (session_id,))
        return web.json_response({"ok": True, "status": "timeout"})

    return web.json_response({"ok": True, "status": row["status"]})


async def api_check_ban(request: web.Request) -> web.Response:
    """
    GET /banned?nick=Steve&secret=...
    Быстрая проверка: забанен ли ник (для whitelist-логики в Skript)
    """
    if not check_secret(request):
        return web.json_response({"ok": False, "error": "forbidden"}, status=403)

    nick = request.rel_url.query.get("nick", "")
    with db() as c:
        row = c.execute("SELECT reason FROM ban_list WHERE mc_nick=?", (nick,)).fetchone()
    if row:
        return web.json_response({"ok": True, "banned": True, "reason": row["reason"]})
    return web.json_response({"ok": True, "banned": False})


# ══════════════════════════════════════════════════════════════════
#  ЗАПУСК
# ══════════════════════════════════════════════════════════════════

async def main():
    init_db()

    tg = Application.builder().token(BOT_TOKEN).build()
    tg.add_handler(CommandHandler("start",  cmd_start))
    tg.add_handler(CommandHandler("status", cmd_status))
    tg.add_handler(CommandHandler("unlink", cmd_unlink))
    tg.add_handler(CommandHandler("admin",  cmd_admin))
    tg.add_handler(CallbackQueryHandler(on_button))
    tg.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message))

    http = web.Application()
    http["tg"] = tg
    http.router.add_get("/link",    api_link)
    http.router.add_get("/login",   api_login)
    http.router.add_get("/session", api_check_session)
    http.router.add_get("/banned",  api_check_ban)

    runner = web.AppRunner(http)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    log.info(f"HTTP API запущен на порту {PORT}")

    await tg.initialize()
    await tg.start()
    await tg.updater.start_polling(drop_pending_updates=True)
    log.info("Бот запущен!")

    try:
        await asyncio.Event().wait()
    finally:
        await tg.updater.stop()
        await tg.stop()
        await tg.shutdown()
        await runner.cleanup()

if __name__ == "__main__":
    asyncio.run(main())
