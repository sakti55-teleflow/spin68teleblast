
import os
import time
import re
import asyncio
import secrets
import json
import uuid
from datetime import datetime, timezone, timedelta
import hashlib
import hmac
import csv
import io
from decimal import Decimal, InvalidOperation
from pathlib import Path

import httpx
import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from dotenv import load_dotenv
from fastapi import FastAPI, Request, Form, UploadFile, File
from fastapi.responses import HTMLResponse, RedirectResponse, Response, JSONResponse
from fastapi.encoders import jsonable_encoder
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
from apscheduler.schedulers.asyncio import AsyncIOScheduler

load_dotenv()

BASE = Path(__file__).resolve().parent
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "").strip()
WIDGET_SECRET = os.getenv("WIDGET_SECRET", "").strip()
GTM_ID = os.getenv("GTM_ID", "").strip()
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
UPLOAD_DIR = Path(os.getenv("UPLOAD_DIR", str(BASE / "uploads")))
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

if not ADMIN_PASSWORD:
    raise RuntimeError("ADMIN_PASSWORD belum diisi di environment atau file .env")

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN belum diisi di environment atau file .env")

if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL belum diisi di environment Render")

TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"

BOT_REPLY_DEFAULTS = {
    "bot_reply_welcome": (
        "Halo kak 👋\n"
        "Selamat datang di SPIN68 TELEBLAST.\n\n"
        "Silakan pilih menu di bawah:"
    ),
    "bot_reply_claim_prompt": "Silahkan kirimkan user id di situs kami agar kami cek terlebih dahulu untuk bonusnya.",
    "bot_reply_claim_received": (
        "✅ User ID {user_id} sudah kami terima.\n\n"
        "Mohon tunggu sebentar ya kak, admin sedang melakukan pengecekan bonus untuk akun kakak."
    ),
    "bot_reply_kendala": "Mohon tunggu, pesan anda sedang dalam antrian dan akan kami bantu alihkan ke Admin.",
    "bot_reply_link_gacor": "Link resmi SPIN68 belum tersedia. Silakan hubungi admin untuk informasi lebih lanjut.",
    "bot_reply_scratch_details": (
        "🎁 Klaim Bonus Scratch SPIN68\n\n"
        "Halo kak, detail kupon kakak sudah kami terima.\n"
        "ID member: {username}\nHadiah pada kupon: Rp{nominal}\nNomor klaim: #{claim_id}\n\n{note}"
    ),
    "bot_reply_scratch_matched": "Data kupon cocok. Admin akan mengecek status klaim kakak.",
    "bot_reply_scratch_unmatched": "Admin akan mencocokkan data dari link ini dengan riwayat kupon kakak.",
    "bot_reply_scratch_invalid": "Link klaim belum terbaca lengkap, kak. Buka lagi tombol Klaim dari halaman Gosok Kupon.",
}
BOT_BUTTON_DEFAULTS = {
    "bot_button_claim": "🎁 Claim Bonus",
    "bot_button_kendala": "⚠️ KENDALA DEPO/WD",
    "bot_button_link_gacor": "🔥 Link Gacor",
}
BOT_BUTTON_ALIASES = {
    "bot_button_claim": {"🎁 claim bonus", "claim bonus"},
    "bot_button_kendala": {"⚠️ kendala depo/wd", "kendala depo/wd", "kendala depo wd",
                          "kendala deposit/withdraw", "kendala deposit withdraw"},
    "bot_button_link_gacor": {"🔥 link gacor", "link gacor"},
}
BOT_SETTINGS_DEFAULTS = {**BOT_REPLY_DEFAULTS, **BOT_BUTTON_DEFAULTS}
BOT_REPLY_MAX_LENGTH = 4000
BOT_DYNAMIC_FIELDS = {
    "bot_reply_claim_received": ("user_id",),
    "bot_reply_scratch_details": ("username", "nominal", "claim_id", "note"),
}
BOT_REPLY_LIMITS = {
    "bot_reply_claim_received": 3500,
    "bot_reply_scratch_details": 3000,
    "bot_reply_scratch_matched": 750,
    "bot_reply_scratch_unmatched": 750,
    **{key: 64 for key in BOT_BUTTON_DEFAULTS},
}
BOT_SETTINGS_LABELS = {
    "bot_reply_welcome": "Pesan selamat datang",
    "bot_button_claim": "Nama tombol Claim Bonus",
    "bot_reply_claim_prompt": "Permintaan User ID",
    "bot_reply_claim_received": "Konfirmasi User ID",
    "bot_button_kendala": "Nama tombol Kendala Depo/WD",
    "bot_reply_kendala": "Balasan Kendala Depo/WD",
    "bot_button_link_gacor": "Nama tombol Link Gacor",
    "bot_reply_link_gacor": "Balasan Link Gacor",
    "bot_reply_scratch_details": "Detail klaim kupon",
    "bot_reply_scratch_matched": "Catatan data kupon cocok",
    "bot_reply_scratch_unmatched": "Catatan data kupon belum cocok",
    "bot_reply_scratch_invalid": "Link klaim tidak valid",
}

app = FastAPI(title="Spin68 Teleblast")
templates = Jinja2Templates(directory=str(BASE / "templates"))
templates.env.globals["gtm_id"] = GTM_ID
app.mount("/static", StaticFiles(directory=str(BASE / "static")), name="static")
scheduler = AsyncIOScheduler()

# Reuse connections instead of opening a brand-new PostgreSQL/TLS connection
# and HTTP client for every message.
DB_POOL = ConnectionPool(
    conninfo=DATABASE_URL,
    min_size=1,
    max_size=5,
    timeout=10,
    open=False,
    kwargs={"row_factory": dict_row},
)

HTTP_CLIENT = httpx.AsyncClient(
    timeout=httpx.Timeout(20.0, connect=8.0),
    limits=httpx.Limits(
        max_connections=20,
        max_keepalive_connections=10,
        keepalive_expiry=30.0,
    ),
)


def _sql(sql: str) -> str:
    """
    Compatibility helper so the rest of the old app can keep using
    SQLite-style ? placeholders while PostgreSQL receives %s.
    """
    sql = sql.replace("?", "%s")

    # SQLite: INSERT OR IGNORE -> PostgreSQL: ON CONFLICT DO NOTHING
    if re.search(r"\bINSERT\s+OR\s+IGNORE\b", sql, flags=re.I):
        sql = re.sub(
            r"\bINSERT\s+OR\s+IGNORE\b",
            "INSERT",
            sql,
            flags=re.I
        )
        if "ON CONFLICT" not in sql.upper():
            sql = sql.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"

    return sql


class DBSession:
    def __init__(self):
        self._ctx = None
        self.conn = None

    def __enter__(self):
        self._ctx = DB_POOL.connection()
        self.conn = self._ctx.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.conn is not None:
            try:
                if exc_type is None:
                    self.conn.commit()
                else:
                    self.conn.rollback()
            except Exception:
                pass

        if self._ctx is not None:
            return self._ctx.__exit__(exc_type, exc, tb)

        return False

    def execute(self, sql, params=None):
        return self.conn.execute(_sql(sql), params or ())

    def executemany(self, sql, seq):
        with self.conn.cursor() as cur:
            cur.executemany(_sql(sql), seq)
        return cur

    def executescript(self, script):
        statements = [
            part.strip()
            for part in script.split(";")
            if part.strip()
        ]

        for statement in statements:
            statement = statement.replace(
                "INTEGER PRIMARY KEY AUTOINCREMENT",
                "BIGSERIAL PRIMARY KEY"
            )
            statement = re.sub(
                r"\bchat_id INTEGER\b",
                "chat_id BIGINT",
                statement
            )
            self.conn.execute(statement)

    def cursor(self):
        return self.conn.cursor()


def db():
    return DBSession()


def now():
    return datetime.now().isoformat(timespec="seconds")


def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS members(
            chat_id BIGINT PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            last_name TEXT,
            is_active INTEGER DEFAULT 1,
            joined_at TEXT NOT NULL,
            last_seen TEXT NOT NULL,
            blocked_at TEXT
        );

        CREATE TABLE IF NOT EXISTS messages(
            id BIGSERIAL PRIMARY KEY,
            chat_id BIGINT NOT NULL,
            direction TEXT NOT NULL,
            text TEXT,
            created_at TEXT NOT NULL,
            media_type TEXT,
            telegram_file_id TEXT,
            telegram_file_unique_id TEXT
        );

        CREATE TABLE IF NOT EXISTS broadcasts(
            id BIGSERIAL PRIMARY KEY,
            text TEXT NOT NULL,
            target_count INTEGER DEFAULT 0,
            sent_count INTEGER DEFAULT 0,
            failed_count INTEGER DEFAULT 0,
            created_at TEXT NOT NULL,
            media_type TEXT,
            buttons_json TEXT,
            scheduled_for TEXT
        );

        CREATE TABLE IF NOT EXISTS scheduled_broadcasts(
            id BIGSERIAL PRIMARY KEY,
            text TEXT NOT NULL,
            media_path TEXT,
            media_type TEXT,
            buttons_json TEXT,
            run_at TEXT NOT NULL,
            sent INTEGER DEFAULT 0,
            target_count INTEGER DEFAULT 0,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS followups(
            id BIGSERIAL PRIMARY KEY,
            chat_id BIGINT NOT NULL,
            text TEXT NOT NULL,
            run_at TEXT NOT NULL,
            sent INTEGER DEFAULT 0,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS flows(
            id BIGSERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            trigger_text TEXT NOT NULL,
            reply_text TEXT NOT NULL,
            enabled INTEGER DEFAULT 1,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS pending_claims(
            chat_id BIGINT PRIMARY KEY,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS conversation_states(
            chat_id BIGINT PRIMARY KEY,
            status TEXT NOT NULL DEFAULT 'unread',
            handled_by TEXT,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS quick_replies(
            id BIGSERIAL PRIMARY KEY,
            label TEXT UNIQUE NOT NULL,
            text TEXT NOT NULL,
            enabled INTEGER DEFAULT 1,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS admins(
            token TEXT PRIMARY KEY,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS member_events(
            id BIGSERIAL PRIMARY KEY,
            chat_id BIGINT NOT NULL,
            event_type TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS link_clicks(
            id BIGSERIAL PRIMARY KEY,
            broadcast_id INTEGER,
            target_url TEXT,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS tracking_links(
            id BIGSERIAL PRIMARY KEY,
            token TEXT UNIQUE NOT NULL,
            label TEXT,
            target_url TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS member_labels(
            id BIGSERIAL PRIMARY KEY,
            name TEXT UNIQUE NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS member_label_links(
            chat_id BIGINT NOT NULL,
            label_id INTEGER NOT NULL,
            PRIMARY KEY(chat_id, label_id)
        );

        CREATE TABLE IF NOT EXISTS agents(
            id BIGSERIAL PRIMARY KEY,
            name TEXT UNIQUE NOT NULL,
            enabled INTEGER DEFAULT 1,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS app_settings(
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS bonus_rewards(
            id BIGSERIAL PRIMARY KEY,
            amount BIGINT NOT NULL CHECK(amount >= 0),
            probability_bps INTEGER NOT NULL CHECK(probability_bps >= 0 AND probability_bps <= 10000),
            enabled INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS bonus_claims(
            id BIGSERIAL PRIMARY KEY,
            username TEXT NOT NULL,
            reward_amount BIGINT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            coupon_number INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            processed_at TEXT,
            processed_by TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_bonus_claims_username_created
            ON bonus_claims(username, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_bonus_claims_status_created
            ON bonus_claims(status, created_at DESC);
        """)

        # Default odds mirror the values shown in the user's admin reference.
        if not c.execute("SELECT 1 FROM bonus_rewards LIMIT 1").fetchone():
            c.executemany(
                "INSERT INTO bonus_rewards(amount,probability_bps,enabled,created_at) VALUES (?,?,1,?)",
                [(5000,8500,now()),(10000,1000,now()),(25000,300,now()),(50000,100,now()),(100000,100,now())]
            )
        defaults = {
            "bonus_enabled": "0",
            "bonus_cooldown_hours": "24",
            "bonus_title": "Gosok Kupon Berhadiah",
            "bonus_subtitle": "Pilih 1 kupon, lalu gosok",
            "bonus_brand": "SPIN68",
            "bonus_logo_url": "",
            "bonus_claim_url": "",
            "bonus_claim_new_tab": "1",
            "bonus_theme": "red",
            **BOT_SETTINGS_DEFAULTS,
        }
        for key, value in defaults.items():
            c.execute(
                "INSERT INTO app_settings(key,value,updated_at) VALUES (?,?,?) ON CONFLICT(key) DO NOTHING",
                (key, value, now())
            )

        if not c.execute("SELECT 1 FROM quick_replies LIMIT 1").fetchone():
            defaults = [
                ("CEK", "Mohon tunggu kak, kami cek terlebih dahulu ya."),
                ("BELUMDP", "Baik kak, untuk saat ini deposit belum terdeteksi. Mohon cek kembali beberapa saat lagi."),
                ("CAIR", "Baik kak, proses pencairan sudah berhasil. Silakan cek kembali saldo atau rekening tujuan."),
                ("MINDP", "Mohon lakukan minimal deposit sesuai ketentuan terlebih dahulu ya kak."),
                ("ON", "Halo kak, admin online. Ada yang bisa kami bantu?")
            ]
            c.executemany(
                "INSERT INTO quick_replies(label,text,enabled,created_at) VALUES (?,?,1,?)",
                [(label, text, now()) for label, text in defaults]
            )

        if not c.execute("SELECT 1 FROM agents LIMIT 1").fetchone():
            c.execute(
                "INSERT INTO agents(name,enabled,created_at) VALUES (?,1,?)",
                ("Admin", now())
            )

        c.execute(
            "INSERT OR IGNORE INTO conversation_states(chat_id,status,updated_at) "
            "SELECT chat_id,'unread',? FROM members",
            (now(),)
        )


def logged_in(request):
    token = request.cookies.get("spin68_admin_session")
    if not token:
        return False
    with db() as c:
        return bool(c.execute("SELECT 1 FROM admins WHERE token=?", (token,)).fetchone())


def need_login(request):
    if not logged_in(request):
        return RedirectResponse("/login", status_code=303)


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    return templates.TemplateResponse(request=request, name="login.html", context={"request": request, "error": None})


@app.post("/login")
async def login(request: Request, password: str = Form(...)):
    if password != ADMIN_PASSWORD:
        return templates.TemplateResponse(request=request, name="login.html", context={"request": request, "error": "Password salah."})

    token = secrets.token_urlsafe(32)
    with db() as c:
        c.execute("INSERT INTO admins(token,created_at) VALUES (?,?)", (token, now()))

    r = RedirectResponse("/", status_code=303)
    r.set_cookie("spin68_admin_session", token, httponly=True, samesite="lax")
    return r


@app.get("/logout")
async def logout(request: Request):
    token = request.cookies.get("spin68_admin_session")
    if token:
        with db() as c:
            c.execute("DELETE FROM admins WHERE token=?", (token,))
    r = RedirectResponse("/login", status_code=303)
    r.delete_cookie("spin68_admin_session")
    return r


def save_outgoing(chat_id, text):
    with db() as c:
        c.execute(
            "INSERT INTO messages(chat_id,direction,text,created_at) VALUES (?, 'out', ?, ?)",
            (chat_id, text, now())
        )


def update_member_status(c, chat_id, active):
    """Record each actual state transition once, within the same transaction."""
    stamp = now()
    row = c.execute("""
        UPDATE members SET is_active=?, blocked_at=?
        WHERE chat_id=? AND is_active<>?
        RETURNING chat_id
    """, (int(active), None if active else stamp, chat_id, int(active))).fetchone()
    if row:
        c.execute(
            "INSERT INTO member_events(chat_id,event_type,created_at) VALUES (?,?,?)",
            (chat_id, "unblocked" if active else "blocked", stamp)
        )


def mark_member_blocked(chat_id):
    with db() as c:
        update_member_status(c, chat_id, False)


def mark_member_active(chat_id):
    with db() as c:
        update_member_status(c, chat_id, True)


def record_telegram_block(response, chat_id):
    # A permission error, e.g. a bot removed from a group, does not prove
    # that a private user blocked the bot.
    if response.status_code != 403:
        return
    try:
        description = str(response.json().get("description", "")).lower()
    except (ValueError, AttributeError):
        return
    if "bot was blocked by the user" in description:
        mark_member_blocked(chat_id)


def handle_membership_update(update):
    """Telegram emits my_chat_member for block/unblock in private chats."""
    chat = update.get("chat") or {}
    if chat.get("type") != "private" or not chat.get("id"):
        return
    state = (update.get("new_chat_member") or {}).get("status")
    if state == "kicked":
        mark_member_blocked(chat["id"])
    elif state == "member":
        mark_member_active(chat["id"])


async def tg_send(chat_id, text, reply_markup=None, parse_mode=None):
    payload = {"chat_id": chat_id, "text": text}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    if parse_mode:
        payload["parse_mode"] = parse_mode

    r = await HTTP_CLIENT.post(f"{TG_API}/sendMessage", json=payload)
    record_telegram_block(r, chat_id)
    r.raise_for_status()
    return r.json()


async def tg_send_media(chat_id, media_path, media_type, caption="", reply_markup=None):
    path = Path(media_path)
    if not path.exists():
        raise FileNotFoundError(str(path))

    method = "sendVideo" if media_type == "video" else "sendPhoto"
    field = "video" if media_type == "video" else "photo"
    data = {"chat_id": str(chat_id), "parse_mode": "HTML"}

    if caption:
        data["caption"] = caption

    if reply_markup is not None:
        data["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)

    content_type = "video/mp4" if media_type == "video" else "image/jpeg"

    with path.open("rb") as fh:
        files = {field: (path.name, fh, content_type)}
        r = await HTTP_CLIENT.post(
            f"{TG_API}/{method}",
            data=data,
            files=files,
            timeout=90
        )
        record_telegram_block(r, chat_id)
        r.raise_for_status()
        return r.json()


def normalize_bot_reply(value):
    return value.replace("\r\n", "\n").replace("\r", "\n").strip()


def bot_setting_limit(key):
    return BOT_REPLY_LIMITS.get(key, BOT_REPLY_MAX_LENGTH)


def valid_bot_setting(key, value):
    if not value or "\x00" in value or len(value.encode("utf-16-le")) // 2 > bot_setting_limit(key):
        return False
    if key in BOT_BUTTON_DEFAULTS:
        return "\n" not in value and not value.startswith("/") and value.lower() != "start"
    if key in BOT_DYNAMIC_FIELDS:
        tokens = re.findall(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", value)
        # Every required data field must appear exactly once. No Python format
        # expressions, attribute lookups or evaluation of an admin's text.
        return sorted(tokens) == sorted(BOT_DYNAMIC_FIELDS[key])
    return True


def load_bot_settings():
    with db() as c:
        rows = {r["key"]: r["value"] for r in c.execute(
            "SELECT key,value FROM app_settings WHERE key = ANY(?)",
            (list(BOT_SETTINGS_DEFAULTS),)
        ).fetchall()}
    result = {}
    for key, default in BOT_SETTINGS_DEFAULTS.items():
        value = normalize_bot_reply(str(rows.get(key, "")))
        result[key] = value if valid_bot_setting(key, value) else default
    # Defensive fallback for malformed settings inserted outside the editor.
    if button_conflicts(result):
        result.update(BOT_BUTTON_DEFAULTS)
    return result


def button_conflicts(values):
    owners = {}
    for key, aliases in BOT_BUTTON_ALIASES.items():
        for alias in aliases | {BOT_BUTTON_DEFAULTS[key].lower()}:
            owners[alias] = key
    conflicts = []
    for key in BOT_BUTTON_DEFAULTS:
        label = values[key].lower()
        if label in owners and owners[label] != key:
            conflicts.append(BOT_SETTINGS_LABELS[key] + " bentrok dengan tombol lain.")
        else:
            owners[label] = key
    return conflicts


def render_bot_message(values, key, **fields):
    text = values[key]
    return re.sub(r"\{([A-Za-z_][A-Za-z0-9_]*)\}",
                  lambda match: str(fields.get(match.group(1), match.group(0))), text)


def bot_button_selected(normalized, values, key):
    return normalized == values[key].lower() or normalized in BOT_BUTTON_ALIASES[key]


def main_bot_keyboard(values=None):
    values = load_bot_settings() if values is None else values
    return {
        "keyboard": [[{"text": values[key]} for key in BOT_BUTTON_DEFAULTS]],
        "resize_keyboard": True,
        "one_time_keyboard": False
    }


async def send_start_menu(chat_id, values=None):
    values = load_bot_settings() if values is None else values
    text = values["bot_reply_welcome"]
    await tg_send(chat_id, text, reply_markup=main_bot_keyboard(values))
    save_outgoing(chat_id, text)


async def handle_bot_menu(chat_id, text):
    normalized = text.strip().lower()
    # Read one consistent snapshot per incoming message. Changes saved by
    # admin are available immediately to all subsequent messages.
    values = load_bot_settings()
    keyboard = main_bot_keyboard(values)

    if text.strip().startswith("/start claim_"):
        payload = text.strip().split(maxsplit=1)[1]
        claim = re.fullmatch(r"claim_([A-Za-z0-9_.-]{1,64})_([0-9]{1,10})_([1-9][0-9]{0,17})", payload)
        if claim:
            username, amount, claim_id = claim.groups()
            with db() as c:
                row = c.execute(
                    "SELECT 1 FROM bonus_claims WHERE id=? AND lower(username)=lower(?) AND reward_amount=?",
                    (int(claim_id), username, int(amount)),
                ).fetchone()
                c.execute("DELETE FROM pending_claims WHERE chat_id=?", (chat_id,))
            nominal = f"{int(amount):,}".replace(",", ".")
            note = values["bot_reply_scratch_matched" if row else "bot_reply_scratch_unmatched"]
            reply = render_bot_message(values, "bot_reply_scratch_details",
                username=username, nominal=nominal, claim_id=claim_id, note=note)
        else:
            reply = values["bot_reply_scratch_invalid"]
        await tg_send(chat_id, reply, reply_markup=keyboard)
        save_outgoing(chat_id, reply)
        return True

    if normalized in {"/start", "start"}:
        with db() as c:
            c.execute("DELETE FROM pending_claims WHERE chat_id=?", (chat_id,))
        await send_start_menu(chat_id, values)
        return True

    if bot_button_selected(normalized, values, "bot_button_claim"):
        reply = values["bot_reply_claim_prompt"]
        await tg_send(chat_id, reply, reply_markup=keyboard)
        save_outgoing(chat_id, reply)
        with db() as c:
            c.execute(
                "INSERT INTO pending_claims(chat_id,created_at) VALUES (?,?) "
                "ON CONFLICT(chat_id) DO UPDATE SET created_at=excluded.created_at",
                (chat_id, now())
            )
        return True

    for button, reply_key in (("bot_button_kendala", "bot_reply_kendala"),
                              ("bot_button_link_gacor", "bot_reply_link_gacor")):
        if bot_button_selected(normalized, values, button):
            with db() as c:
                c.execute("DELETE FROM pending_claims WHERE chat_id=?", (chat_id,))
            reply = values[reply_key]
            await tg_send(chat_id, reply, reply_markup=keyboard)
            save_outgoing(chat_id, reply)
            return True

    with db() as c:
        pending = c.execute(
            "SELECT 1 FROM pending_claims WHERE chat_id=?",
            (chat_id,)
        ).fetchone()

    if pending and text.strip():
        # A username is normally short. Bound its display length so that a
        # long pasted message cannot make the Telegram reply exceed its limit.
        member_id = text.strip()
        displayed_id = member_id.encode("utf-16-le")[:512].decode("utf-16-le", errors="ignore")
        reply = render_bot_message(values, "bot_reply_claim_received", user_id=displayed_id)
        await tg_send(chat_id, reply, reply_markup=keyboard)
        save_outgoing(chat_id, reply)
        with db() as c:
            c.execute("DELETE FROM pending_claims WHERE chat_id=?", (chat_id,))
        return True

    return False


@app.post("/telegram/webhook")
async def webhook(request: Request):
    data = await request.json()
    if data.get("my_chat_member"):
        handle_membership_update(data["my_chat_member"])
        return {"ok": True}

    msg = data.get("message") or data.get("edited_message")

    if not msg:
        return {"ok": True}

    chat = msg.get("chat") or {}
    user = msg.get("from") or {}
    chat_id = chat.get("id")
    text = msg.get("text") or msg.get("caption") or ""

    media_type = None
    telegram_file_id = None
    telegram_file_unique_id = None

    photos = msg.get("photo") or []
    if photos:
        photo = photos[-1]
        media_type = "photo"
        telegram_file_id = photo.get("file_id")
        telegram_file_unique_id = photo.get("file_unique_id")

    if not chat_id:
        return {"ok": True}

    with db() as c:
        # An incoming message also confirms the user can reach the bot again.
        update_member_status(c, chat_id, True)
        c.execute("""
            INSERT INTO members(chat_id,username,first_name,last_name,joined_at,last_seen,is_active)
            VALUES (?,?,?,?,?,?,1)
            ON CONFLICT(chat_id) DO UPDATE SET
                username=excluded.username,
                first_name=excluded.first_name,
                last_name=excluded.last_name,
                last_seen=excluded.last_seen,
                is_active=1,
                blocked_at=NULL
        """, (
            chat_id,
            user.get("username"),
            user.get("first_name"),
            user.get("last_name"),
            now(),
            now()
        ))

        display_text = text or ("[PHOTO]" if media_type == "photo" else "")

        c.execute("""
            INSERT INTO messages(
                chat_id,direction,text,created_at,
                media_type,telegram_file_id,telegram_file_unique_id
            )
            VALUES (?, 'in', ?, ?, ?, ?, ?)
        """, (
            chat_id,
            display_text,
            now(),
            media_type,
            telegram_file_id,
            telegram_file_unique_id
        ))

        # Setiap pesan baru dari member selalu kembali menjadi UNREAD.
        # Jadi walaupun sebelumnya sedang HANDLING/RESOLVED,
        # pesan baru akan muncul lagi sebagai percakapan yang perlu dibaca.
        c.execute("""
            INSERT INTO conversation_states(chat_id,status,handled_by,updated_at)
            VALUES (?, 'unread', NULL, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                status='unread',
                handled_by=NULL,
                updated_at=excluded.updated_at
        """, (chat_id, now()))

        flows = c.execute(
            "SELECT * FROM flows WHERE enabled=1 ORDER BY id"
        ).fetchall()

    if await handle_bot_menu(chat_id, text):
        return {"ok": True}

    for f in flows:
        trigger = (f["trigger_text"] or "").strip().lower()
        if trigger and trigger in text.lower():
            try:
                await tg_send(chat_id, f["reply_text"])
                save_outgoing(chat_id, f["reply_text"])
            except Exception:
                pass
            break

    return {"ok": True}


@app.get("/telegram/media/{message_id}")
async def telegram_media(message_id: int, request: Request):
    if (r := need_login(request)):
        return r

    with db() as c:
        row = c.execute(
            "SELECT media_type,telegram_file_id FROM messages WHERE id=?",
            (message_id,)
        ).fetchone()

    if not row or row["media_type"] != "photo" or not row["telegram_file_id"]:
        return Response(status_code=404)

    meta = await HTTP_CLIENT.get(
        f"{TG_API}/getFile",
        params={"file_id": row["telegram_file_id"]}
    )
    if meta.status_code != 200:
        return Response(status_code=502)

    payload = meta.json()
    if not payload.get("ok"):
        return Response(status_code=502)

    file_path = (payload.get("result") or {}).get("file_path")
    if not file_path:
        return Response(status_code=404)

    media = await HTTP_CLIENT.get(
        f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}",
        follow_redirects=True
    )
    if media.status_code != 200:
        return Response(status_code=502)

    return Response(
        content=media.content,
        media_type=media.headers.get("content-type", "image/jpeg"),
        headers={"Cache-Control": "private, max-age=300"}
    )


def dashboard_payload():
    with db() as c:
        counts = c.execute("""
            SELECT COUNT(*) AS members,
                   COUNT(*) FILTER (WHERE is_active=1) AS active_members,
                   COUNT(*) FILTER (WHERE is_active=0) AS blocked_members,
                   COUNT(*) FILTER (WHERE CAST(joined_at AS timestamp)::date=CURRENT_DATE) AS new_today
            FROM members
        """).fetchone()
        total_members = counts["members"]
        active_members = counts["active_members"]
        blocked_members = counts["blocked_members"]
        new_today = counts["new_today"]
        campaign_counts = c.execute("""
            SELECT COUNT(*) AS broadcasts,
                   COALESCE(SUM(sent_count),0) AS total_sent,
                   COALESCE(SUM(failed_count),0) AS total_failed
            FROM broadcasts
        """).fetchone()
        broadcasts = campaign_counts["broadcasts"]
        recent_broadcasts = c.execute("""
            SELECT id, text, target_count, sent_count, failed_count,
                   created_at, media_type, scheduled_for
            FROM broadcasts ORDER BY id DESC LIMIT 10
        """).fetchall()
        total_clicks = c.execute("SELECT COUNT(*) c FROM link_clicks").fetchone()["c"]
        unread = c.execute("SELECT COUNT(*) c FROM conversation_states WHERE status='unread'").fetchone()["c"]

        # Aggregate separately before joining: prevents an expensive
        # many-to-many product on dates with many joins and block events.
        daily_db = c.execute("""
            WITH dates AS (
                SELECT generate_series(
                    CURRENT_DATE - INTERVAL '29 days',
                    CURRENT_DATE,
                    INTERVAL '1 day'
                )::date AS d
            ), joins AS (
                SELECT CAST(joined_at AS timestamp)::date AS d, COUNT(*) AS n
                FROM members
                WHERE CAST(joined_at AS timestamp)::date >= CURRENT_DATE - 29
                GROUP BY 1
            ), blocks AS (
                SELECT CAST(created_at AS timestamp)::date AS d, COUNT(*) AS n
                FROM member_events
                WHERE event_type='blocked'
                  AND CAST(created_at AS timestamp)::date >= CURRENT_DATE - 29
                GROUP BY 1
            )
            SELECT dates.d::text AS day,
                   COALESCE(joins.n,0) AS new_members,
                   COALESCE(blocks.n,0) AS blocked
            FROM dates
            LEFT JOIN joins ON joins.d=dates.d
            LEFT JOIN blocks ON blocks.d=dates.d
            ORDER BY dates.d
        """).fetchall()

        daily_rows = [{
            "day": r["day"],
            "new_members": int(r["new_members"] or 0),
            "blocked": int(r["blocked"] or 0)
        } for r in daily_db]

    total_new_30d = sum(r["new_members"] for r in daily_rows)
    total_blocked_30d = sum(r["blocked"] for r in daily_rows)
    max_row = max(daily_rows, key=lambda r: r["new_members"], default={"day": "-", "new_members": 0})

    return {
        "members": total_members,
        "active_members": active_members,
        "blocked_members": blocked_members,
        "broadcasts": broadcasts,
        "total_sent": int(campaign_counts["total_sent"]),
        "total_failed": int(campaign_counts["total_failed"]),
        "recent_broadcasts": recent_broadcasts,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "total_clicks": total_clicks,
        "unread_inbox": unread,
        "new_today": new_today,
        "total_new_30d": total_new_30d,
        "total_blocked_30d": total_blocked_30d,
        "avg_per_day": round(total_new_30d / 30, 1),
        "max_day_count": max_row["new_members"],
        "max_day_date": max_row["day"],
        "chart": {
            "labels": [r["day"] for r in daily_rows],
            "values": [r["new_members"] for r in daily_rows],
            "blocked_values": [r["blocked"] for r in daily_rows]
        },
        "daily_rows": list(reversed(daily_rows))
    }


@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    if (r := need_login(request)):
        return r
    p = dashboard_payload()
    with db() as c:
        bonus_stats = c.execute("""
            SELECT COUNT(*) AS total,
                   COUNT(*) FILTER (WHERE created_at::timestamptz::date=CURRENT_DATE) AS today,
                   COUNT(*) FILTER (WHERE status='pending') AS pending,
                   COALESCE(AVG(reward_amount),0) AS average_reward,
                   COALESCE(SUM(reward_amount),0) AS total_reward
            FROM bonus_claims
        """).fetchone()
        recent_claims = c.execute("SELECT * FROM bonus_claims ORDER BY id DESC LIMIT 6").fetchall()
    return templates.TemplateResponse(request=request, name="dashboard.html", context={
        "request": request, "active": "dashboard", "stats": p,
        "bonus": bonus_stats, "recent_claims": recent_claims,
        "pending_bonus_count": bonus_stats["pending"],
        "bonus_enabled": app_setting("bonus_enabled", "0") == "1",
        "cooldown": app_setting("bonus_cooldown_hours", "24"),
        "secret_ready": bool(WIDGET_SECRET)
    })


@app.get("/api/dashboard-stats")
async def dashboard_stats(request: Request):
    try:
        if not logged_in(request):
            return JSONResponse({"ok": False, "error": "login_required"}, status_code=401,
                                headers={"Cache-Control": "no-store"})
        p = dashboard_payload()
    except Exception:
        # Keep dashboard's last good snapshot; do not expose credentials or SQL.
        return JSONResponse({"ok": False, "error": "database_unavailable"}, status_code=503,
                            headers={"Cache-Control": "no-store"})
    return JSONResponse(jsonable_encoder({"ok": True, **p}), headers={"Cache-Control": "no-store"})


@app.get("/api/nav-stats")
async def nav_stats(request: Request):
    if not logged_in(request):
        return {"ok": False, "unread": 0}
    with db() as c:
        unread = c.execute(
            "SELECT COUNT(*) c FROM conversation_states WHERE status='unread'"
        ).fetchone()["c"]
    return {"ok": True, "unread": unread}


@app.get("/inbox", response_class=HTMLResponse)
async def inbox(request: Request, chat_id: int | None = None):
    if (r := need_login(request)):
        return r

    with db() as c:
        c.execute(
            "INSERT OR IGNORE INTO conversation_states(chat_id,status,updated_at) "
            "SELECT chat_id,'unread',? FROM members",
            (now(),)
        )

        chats = c.execute("""
            SELECT
                mb.*,
                COALESCE(cs.status,'unread') AS conversation_status,
                cs.handled_by,
                cs.updated_at AS status_updated_at,
                (
                    SELECT text FROM messages m
                    WHERE m.chat_id=mb.chat_id
                    ORDER BY id DESC LIMIT 1
                ) AS last_message,
                (
                    SELECT created_at FROM messages m
                    WHERE m.chat_id=mb.chat_id
                    ORDER BY id DESC LIMIT 1
                ) AS last_message_at
            FROM members mb
            LEFT JOIN conversation_states cs ON cs.chat_id=mb.chat_id
            ORDER BY
                CASE COALESCE(cs.status,'unread')
                    WHEN 'unread' THEN 0
                    WHEN 'handling' THEN 1
                    ELSE 2
                END,
                last_message_at DESC
        """).fetchall()

        selected = None
        messages = []

        if chat_id:
            selected = c.execute("""
                SELECT
                    mb.*,
                    COALESCE(cs.status,'unread') AS conversation_status,
                    cs.handled_by
                FROM members mb
                LEFT JOIN conversation_states cs ON cs.chat_id=mb.chat_id
                WHERE mb.chat_id=?
            """, (chat_id,)).fetchone()

            messages = c.execute(
                "SELECT * FROM messages WHERE chat_id=? ORDER BY id",
                (chat_id,)
            ).fetchall()

        quick_replies = c.execute(
            "SELECT * FROM quick_replies WHERE enabled=1 ORDER BY id"
        ).fetchall()

        counts = {
            "unread": c.execute("SELECT COUNT(*) c FROM conversation_states WHERE status='unread'").fetchone()["c"],
            "handling": c.execute("SELECT COUNT(*) c FROM conversation_states WHERE status='handling'").fetchone()["c"],
            "resolved": c.execute("SELECT COUNT(*) c FROM conversation_states WHERE status='resolved'").fetchone()["c"]
        }
        counts["open"] = counts["unread"] + counts["handling"]

        agents = [
            r["name"]
            for r in c.execute(
                "SELECT name FROM agents WHERE enabled=1 ORDER BY name"
            ).fetchall()
        ]

    return templates.TemplateResponse(request=request, name="inbox.html", context={
            "request": request,
            "active": "inbox",
            "chats": chats,
            "selected": selected,
            "messages": messages,
            "quick_replies": quick_replies,
            "counts": counts,
            "agents": agents
        })


@app.post("/inbox/reply")
async def inbox_reply(request: Request, chat_id: int = Form(...), text: str = Form(...)):
    if (r := need_login(request)):
        return r

    text = text.strip()
    if text:
        await tg_send(chat_id, text)
        save_outgoing(chat_id, text)

        # Setelah admin membalas, percakapan otomatis menjadi HANDLING.
        # Jika member mengirim pesan baru setelah ini, webhook di atas
        # akan mengubah statusnya kembali menjadi UNREAD.
        with db() as c:
            c.execute("""
                INSERT INTO conversation_states(chat_id,status,handled_by,updated_at)
                VALUES (?, 'handling', 'Admin', ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    status='handling',
                    handled_by='Admin',
                    updated_at=excluded.updated_at
            """, (chat_id, now()))

    return RedirectResponse(f"/inbox?chat_id={chat_id}", status_code=303)


@app.post("/inbox/handle")
async def inbox_handle(request: Request, chat_id: int = Form(...), agent: str = Form("Admin")):
    if (r := need_login(request)):
        return r
    with db() as c:
        c.execute("""
            INSERT INTO conversation_states(chat_id,status,handled_by,updated_at)
            VALUES (?, 'handling', ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                status='handling',
                handled_by=excluded.handled_by,
                updated_at=excluded.updated_at
        """, (chat_id, agent[:50], now()))
    return RedirectResponse(f"/inbox?chat_id={chat_id}", status_code=303)


@app.post("/inbox/resolve")
async def inbox_resolve(request: Request, chat_id: int = Form(...)):
    if (r := need_login(request)):
        return r
    with db() as c:
        c.execute(
            "UPDATE conversation_states SET status='resolved', updated_at=? WHERE chat_id=?",
            (now(), chat_id)
        )
    return RedirectResponse(f"/inbox?chat_id={chat_id}", status_code=303)


@app.post("/inbox/unread")
async def inbox_unread(request: Request, chat_id: int = Form(...)):
    if (r := need_login(request)):
        return r
    with db() as c:
        c.execute(
            "UPDATE conversation_states SET status='unread', handled_by=NULL, updated_at=? WHERE chat_id=?",
            (now(), chat_id)
        )
    return RedirectResponse(f"/inbox?chat_id={chat_id}", status_code=303)


@app.get("/members", response_class=HTMLResponse)
async def members(request: Request, q: str = "", status: str = "all"):
    if (r := need_login(request)):
        return r
    status = status if status in ("all", "active", "blocked") else "all"
    conditions, params = [], []
    if status != "all":
        conditions.append("is_active=?")
        params.append(1 if status == "active" else 0)
    if q:
        term = f"%{q}%"
        conditions.append("(CAST(chat_id AS TEXT) LIKE ? OR COALESCE(username,'') LIKE ? OR COALESCE(first_name,'') LIKE ?)")
        params.extend([term, term, term])
    # Only fixed SQL clauses are combined; all user values remain parameters.
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    with db() as c:
        rows = c.execute("SELECT * FROM members" + where + " ORDER BY last_seen DESC", params).fetchall()
    return templates.TemplateResponse(request=request, name="members.html", context={
        "request": request, "active": "members", "members": rows, "q": q, "status": status
    })


def build_inline_keyboard(button_texts, button_urls):
    rows = []
    for text, url in zip(button_texts, button_urls):
        text = (text or "").strip()
        url = (url or "").strip()
        if text and url and (url.startswith("https://") or url.startswith("http://")):
            rows.append([{"text": text[:64], "url": url}])
    return {"inline_keyboard": rows[:4]} if rows else None


async def save_upload(media: UploadFile | None):
    if not media or not media.filename:
        return None, None

    allowed_images = {"image/jpeg", "image/png", "image/webp"}
    allowed_videos = {"video/mp4", "video/quicktime", "video/x-matroska", "video/webm"}
    ctype = (media.content_type or "").lower()

    if ctype not in allowed_images | allowed_videos:
        return None, None

    data = await media.read()
    if len(data) > 45 * 1024 * 1024:
        return None, None

    suffix = Path(media.filename).suffix.lower() or (".mp4" if ctype in allowed_videos else ".jpg")
    filename = f"{uuid.uuid4().hex}{suffix}"
    path = UPLOAD_DIR / filename
    path.write_bytes(data)
    return str(path), ("video" if ctype in allowed_videos else "photo")


async def send_campaign_to_members(text, member_ids, media_path=None, media_type=None, reply_markup=None, broadcast_id=None):
    sent = 0
    failed = 0

    for chat_id in member_ids:
        try:
            if media_path:
                await tg_send_media(
                    chat_id,
                    media_path,
                    media_type or "photo",
                    caption=text,
                    reply_markup=reply_markup
                )
                log_text = f"[{(media_type or 'photo').upper()}] {text}".strip()
            else:
                await tg_send(
                    chat_id,
                    text,
                    reply_markup=reply_markup,
                    parse_mode="HTML"
                )
                log_text = text

        except Exception:
            failed += 1
        else:
            # Telegram accepted the message. An inbox logging failure must
            # not count the delivery as failed or cause a duplicate resend.
            sent += 1
            try:
                save_outgoing(chat_id, log_text)
            except Exception:
                pass

        if broadcast_id is not None and (sent + failed) % 25 == 0:
            try:
                with db() as c:
                    c.execute(
                        "UPDATE broadcasts SET sent_count=?,failed_count=? WHERE id=?",
                        (sent, failed, broadcast_id)
                    )
            except Exception:
                # A temporary history-write failure must not interrupt delivery.
                pass

        await asyncio.sleep(0.15)

    return sent, failed


@app.get("/broadcast", response_class=HTMLResponse)
async def broadcast_page(request: Request):
    if (r := need_login(request)):
        return r
    with db() as c:
        active_count = c.execute("SELECT COUNT(*) c FROM members WHERE is_active=1").fetchone()["c"]
        history = c.execute("SELECT * FROM broadcasts ORDER BY id DESC LIMIT 10").fetchall()
        scheduled = c.execute("SELECT * FROM scheduled_broadcasts WHERE sent=0 ORDER BY run_at LIMIT 10").fetchall()
    return templates.TemplateResponse(request=request, name="broadcast.html", context={
            "request": request,
            "active": "broadcast",
            "active_count": active_count,
            "history": history,
            "scheduled": scheduled
        })


@app.post("/broadcast/send")
async def broadcast_send(
    request: Request,
    text: str = Form(""),
    media: UploadFile | None = File(None),
    button_text: list[str] = Form([]),
    button_url: list[str] = Form([]),
    schedule_enabled: str = Form("0"),
    run_at: str = Form("")
):
    if (r := need_login(request)):
        return r

    text = text.strip()
    media_path, media_type = await save_upload(media)
    keyboard = build_inline_keyboard(button_text, button_url)

    if not text and not media_path:
        return RedirectResponse("/broadcast?error=empty", status_code=303)

    with db() as c:
        recipients = [
            r["chat_id"]
            for r in c.execute("SELECT chat_id FROM members WHERE is_active=1").fetchall()
        ]

    if not recipients:
        return RedirectResponse("/broadcast?error=no_members", status_code=303)

    if schedule_enabled == "1" and run_at.strip():
        try:
            scheduled_dt = datetime.fromisoformat(run_at.strip())
        except ValueError:
            return RedirectResponse("/broadcast?error=bad_schedule", status_code=303)

        with db() as c:
            c.execute("""
                INSERT INTO scheduled_broadcasts(
                    text,media_path,media_type,buttons_json,run_at,target_count,created_at
                )
                VALUES (?,?,?,?,?,?,?)
            """, (
                text,
                media_path,
                media_type,
                json.dumps(keyboard, ensure_ascii=False) if keyboard else None,
                scheduled_dt.isoformat(timespec="minutes"),
                len(recipients),
                now()
            ))

        return RedirectResponse("/broadcast?scheduled=1", status_code=303)

    with db() as c:
        cur = c.execute("""
            INSERT INTO broadcasts(text,target_count,created_at,media_type,buttons_json)
            VALUES (?,?,?,?,?)
            RETURNING id
        """, (
            text or f"[{(media_type or 'MEDIA').upper()}]",
            len(recipients),
            now(),
            media_type,
            json.dumps(keyboard, ensure_ascii=False) if keyboard else None
        ))
        broadcast_id = cur.fetchone()["id"]

    sent, failed = await send_campaign_to_members(
        text,
        recipients,
        media_path,
        media_type,
        keyboard,
        broadcast_id=broadcast_id
    )

    with db() as c:
        c.execute(
            "UPDATE broadcasts SET sent_count=?,failed_count=? WHERE id=?",
            (sent, failed, broadcast_id)
        )

    return RedirectResponse("/broadcast?sent=1", status_code=303)


@app.get("/followups", response_class=HTMLResponse)
async def followups(request: Request):
    if (r := need_login(request)):
        return r
    with db() as c:
        members = c.execute("SELECT * FROM members ORDER BY first_name").fetchall()
        rows = c.execute("""
            SELECT f.*,m.first_name,m.username
            FROM followups f
            LEFT JOIN members m ON m.chat_id=f.chat_id
            ORDER BY f.run_at
        """).fetchall()
    return templates.TemplateResponse(request=request, name="followups.html", context={"request": request, "active": "followups", "members": members, "rows": rows})


@app.post("/followups/create")
async def create_followup(
    request: Request,
    chat_id: int = Form(...),
    text: str = Form(...),
    run_at: str = Form(...)
):
    if (r := need_login(request)):
        return r
    with db() as c:
        c.execute(
            "INSERT INTO followups(chat_id,text,run_at,created_at) VALUES (?,?,?,?)",
            (chat_id, text, run_at, now())
        )
    return RedirectResponse("/followups", status_code=303)


@app.get("/flows", response_class=HTMLResponse)
async def flows(request: Request):
    if (r := need_login(request)):
        return r
    with db() as c:
        rows = c.execute("SELECT * FROM flows ORDER BY id DESC").fetchall()
    return templates.TemplateResponse(request=request, name="flows.html", context={"request": request, "active": "flows", "rows": rows})


@app.post("/flows/create")
async def create_flow(
    request: Request,
    name: str = Form(...),
    trigger_text: str = Form(...),
    reply_text: str = Form(...)
):
    if (r := need_login(request)):
        return r
    with db() as c:
        c.execute(
            "INSERT INTO flows(name,trigger_text,reply_text,created_at) VALUES (?,?,?,?)",
            (name, trigger_text, reply_text, now())
        )
    return RedirectResponse("/flows", status_code=303)


@app.post("/flows/toggle")
async def toggle_flow(request: Request, flow_id: int = Form(...)):
    if (r := need_login(request)):
        return r
    with db() as c:
        row = c.execute("SELECT enabled FROM flows WHERE id=?", (flow_id,)).fetchone()
        if row:
            c.execute(
                "UPDATE flows SET enabled=? WHERE id=?",
                (0 if row["enabled"] else 1, flow_id)
            )
    return RedirectResponse("/flows", status_code=303)


@app.get("/quick-replies", response_class=HTMLResponse)
async def quick_replies_page(request: Request):
    if (r := need_login(request)):
        return r
    with db() as c:
        rows = c.execute("SELECT * FROM quick_replies ORDER BY id").fetchall()
    return templates.TemplateResponse(request=request, name="quick_replies.html", context={"request": request, "active": "quick_replies", "rows": rows})


@app.post("/quick-replies/add")
async def quick_replies_add(
    request: Request,
    label: str = Form(...),
    text: str = Form(...)
):
    if (r := need_login(request)):
        return r
    try:
        with db() as c:
            c.execute(
                "INSERT INTO quick_replies(label,text,enabled,created_at) VALUES (?,?,1,?)",
                (label.strip()[:40], text.strip()[:4096], now())
            )
    except psycopg.IntegrityError:
        pass
    return RedirectResponse("/quick-replies", status_code=303)


@app.post("/quick-replies/toggle")
async def quick_replies_toggle(request: Request, quick_id: int = Form(...)):
    if (r := need_login(request)):
        return r
    with db() as c:
        row = c.execute("SELECT enabled FROM quick_replies WHERE id=?", (quick_id,)).fetchone()
        if row:
            c.execute(
                "UPDATE quick_replies SET enabled=? WHERE id=?",
                (0 if row["enabled"] else 1, quick_id)
            )
    return RedirectResponse("/quick-replies", status_code=303)


@app.post("/quick-replies/delete")
async def quick_replies_delete(request: Request, quick_id: int = Form(...)):
    if (r := need_login(request)):
        return r
    with db() as c:
        c.execute("DELETE FROM quick_replies WHERE id=?", (quick_id,))
    return RedirectResponse("/quick-replies", status_code=303)


@app.get("/schedule", response_class=HTMLResponse)
async def schedule_page(request: Request):
    if (r := need_login(request)):
        return r
    with db() as c:
        rows = c.execute(
            "SELECT * FROM scheduled_broadcasts ORDER BY sent,run_at DESC,id DESC"
        ).fetchall()
    return templates.TemplateResponse(request=request, name="schedule.html", context={"request": request, "active": "schedule", "rows": rows})


@app.post("/schedule/cancel")
async def schedule_cancel(request: Request, schedule_id: int = Form(...)):
    if (r := need_login(request)):
        return r
    with db() as c:
        c.execute(
            "DELETE FROM scheduled_broadcasts WHERE id=? AND sent=0",
            (schedule_id,)
        )
    return RedirectResponse("/schedule", status_code=303)


@app.get("/tracking", response_class=HTMLResponse)
async def tracking_page(request: Request):
    if (r := need_login(request)):
        return r
    with db() as c:
        links = c.execute("""
            SELECT tl.*,
                (
                    SELECT COUNT(*) FROM link_clicks lc
                    WHERE lc.target_url=tl.target_url
                ) AS clicks
            FROM tracking_links tl
            ORDER BY tl.id DESC
        """).fetchall()
        total = c.execute("SELECT COUNT(*) c FROM link_clicks").fetchone()["c"]
    return templates.TemplateResponse(request=request, name="tracking.html", context={"request": request, "active": "tracking", "links": links, "total": total})


@app.post("/tracking/create")
async def tracking_create(
    request: Request,
    label: str = Form(""),
    target_url: str = Form(...)
):
    if (r := need_login(request)):
        return r

    target_url = target_url.strip()
    if not (target_url.startswith("https://") or target_url.startswith("http://")):
        return RedirectResponse("/tracking?error=url", status_code=303)

    token = secrets.token_urlsafe(8)
    with db() as c:
        c.execute(
            "INSERT INTO tracking_links(token,label,target_url,created_at) VALUES (?,?,?,?)",
            (token, label.strip()[:80], target_url, now())
        )
    return RedirectResponse("/tracking", status_code=303)


@app.get("/t/{token}")
async def tracking_redirect(token: str):
    with db() as c:
        row = c.execute(
            "SELECT target_url FROM tracking_links WHERE token=?",
            (token,)
        ).fetchone()
        if not row:
            return RedirectResponse("/", status_code=302)

        c.execute(
            "INSERT INTO link_clicks(broadcast_id,target_url,created_at) VALUES (NULL,?,?)",
            (row["target_url"], now())
        )
    return RedirectResponse(row["target_url"], status_code=302)


@app.get("/campaign-history", response_class=HTMLResponse)
async def campaign_history(request: Request):
    if (r := need_login(request)):
        return r
    with db() as c:
        rows = c.execute("SELECT * FROM broadcasts ORDER BY id DESC LIMIT 250").fetchall()
    return templates.TemplateResponse(request=request, name="campaign_history.html", context={"request": request, "active": "campaign_history", "rows": rows})


@app.get("/bot-management", response_class=HTMLResponse)
async def bot_management(request: Request):
    if (r := need_login(request)):
        return r

    bot_info = {}
    webhook_info = {}

    try:
        a = await HTTP_CLIENT.get(f"{TG_API}/getMe")
        if a.status_code == 200:
            bot_info = a.json().get("result") or {}

        b = await HTTP_CLIENT.get(f"{TG_API}/getWebhookInfo")
        if b.status_code == 200:
            webhook_info = b.json().get("result") or {}
    except Exception:
        webhook_info = {"last_error_message": "Gagal mengecek koneksi ke Telegram. Periksa BOT_TOKEN dan koneksi server."}

    return templates.TemplateResponse(request=request, name="bot_management.html", context={
            "request": request,
            "active": "bot_management",
            "bot_info": bot_info,
            "webhook_info": webhook_info
        })


@app.get("/jam-ramai", response_class=HTMLResponse)
async def jam_ramai(request: Request):
    if (r := need_login(request)):
        return r

    by_hour = {str(i).zfill(2): 0 for i in range(24)}

    with db() as c:
        rows = c.execute("""
            SELECT substr(created_at,12,2) AS hour, COUNT(*) AS total
            FROM messages
            WHERE direction='in'
            GROUP BY substr(created_at,12,2)
        """).fetchall()

    for row in rows:
        if row["hour"] in by_hour:
            by_hour[row["hour"]] = row["total"]

    top_hour = max(by_hour, key=by_hour.get) if by_hour else "00"

    return templates.TemplateResponse(request=request, name="jam_ramai.html", context={
            "request": request,
            "active": "jam_ramai",
            "by_hour": by_hour,
            "top_hour": top_hour,
            "top_total": by_hour.get(top_hour, 0)
        })


@app.get("/labels", response_class=HTMLResponse)
async def labels_page(request: Request):
    if (r := need_login(request)):
        return r
    with db() as c:
        labels = c.execute("SELECT * FROM member_labels ORDER BY name").fetchall()
        members = c.execute("SELECT * FROM members ORDER BY first_name,chat_id").fetchall()
        assigned = c.execute("""
            SELECT l.id AS label_id,l.name,ml.chat_id,m.first_name,m.username
            FROM member_label_links ml
            JOIN member_labels l ON l.id=ml.label_id
            LEFT JOIN members m ON m.chat_id=ml.chat_id
            ORDER BY l.name,m.first_name,ml.chat_id
        """).fetchall()

    return templates.TemplateResponse(request=request, name="labels.html", context={
            "request": request,
            "active": "labels",
            "labels": labels,
            "members": members,
            "assigned": assigned
        })


@app.post("/labels/create")
async def labels_create(request: Request, name: str = Form(...)):
    if (r := need_login(request)):
        return r
    try:
        with db() as c:
            c.execute(
                "INSERT INTO member_labels(name,created_at) VALUES (?,?)",
                (name.strip()[:40], now())
            )
    except psycopg.IntegrityError:
        pass
    return RedirectResponse("/labels", status_code=303)


@app.post("/labels/assign")
async def labels_assign(
    request: Request,
    chat_id: int = Form(...),
    label_id: int = Form(...)
):
    if (r := need_login(request)):
        return r
    with db() as c:
        c.execute(
            "INSERT OR IGNORE INTO member_label_links(chat_id,label_id) VALUES (?,?)",
            (chat_id, label_id)
        )
    return RedirectResponse("/labels", status_code=303)


@app.post("/labels/remove")
async def labels_remove(
    request: Request,
    chat_id: int = Form(...),
    label_id: int = Form(...)
):
    if (r := need_login(request)):
        return r
    with db() as c:
        c.execute(
            "DELETE FROM member_label_links WHERE chat_id=? AND label_id=?",
            (chat_id, label_id)
        )
    return RedirectResponse("/labels", status_code=303)


@app.get("/agents", response_class=HTMLResponse)
async def agents_page(request: Request):
    if (r := need_login(request)):
        return r
    with db() as c:
        rows = c.execute("SELECT * FROM agents ORDER BY id").fetchall()
    return templates.TemplateResponse(request=request, name="agents.html", context={"request": request, "active": "agents", "rows": rows})


@app.post("/agents/create")
async def agents_create(request: Request, name: str = Form(...)):
    if (r := need_login(request)):
        return r
    try:
        with db() as c:
            c.execute(
                "INSERT INTO agents(name,enabled,created_at) VALUES (?,1,?)",
                (name.strip()[:50], now())
            )
    except psycopg.IntegrityError:
        pass
    return RedirectResponse("/agents", status_code=303)


@app.post("/agents/toggle")
async def agents_toggle(request: Request, agent_id: int = Form(...)):
    if (r := need_login(request)):
        return r
    with db() as c:
        row = c.execute("SELECT enabled FROM agents WHERE id=?", (agent_id,)).fetchone()
        if row:
            c.execute(
                "UPDATE agents SET enabled=? WHERE id=?",
                (0 if row["enabled"] else 1, agent_id)
            )
    return RedirectResponse("/agents", status_code=303)


def bot_reply_csrf_token(request):
    session = request.cookies.get("spin68_admin_session", "")
    return hmac.new(session.encode("utf-8"), b"bot-reply-settings-v1", hashlib.sha256).hexdigest()


def render_bot_reply_settings(request, values, saved=False, errors=None, status_code=200):
    return templates.TemplateResponse(
        request=request,
        name="bot_reply_settings.html",
        context={
            "request": request,
            "active": "bot_reply_settings",
            "values": values,
            "saved": saved,
            "errors": errors or [],
            "limits": {key: bot_setting_limit(key) for key in BOT_SETTINGS_DEFAULTS},
            "csrf_token": bot_reply_csrf_token(request),
        },
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


@app.get("/bot-replies", response_class=HTMLResponse)
async def bot_reply_settings_page(request: Request, saved: int = 0):
    if (r := need_login(request)):
        return r
    return render_bot_reply_settings(request, load_bot_settings(), saved=(saved == 1))


@app.post("/bot-replies/save")
async def bot_reply_settings_save(request: Request):
    if (r := need_login(request)):
        return r
    form = await request.form()
    csrf_token = str(form.get("csrf_token", ""))
    if not hmac.compare_digest(csrf_token.encode("utf-8"), bot_reply_csrf_token(request).encode("utf-8")):
        return HTMLResponse("Sesi formulir tidak valid. Buka kembali Bot Reply Settings.", status_code=403)

    # Accept only the predefined fields; preserve fields from earlier versions
    # of the editor if an already-open old form is submitted after deployment.
    values = load_bot_settings()
    for key in BOT_SETTINGS_DEFAULTS:
        if key in form:
            values[key] = normalize_bot_reply(str(form[key]))
    for old_name, key in (("kendala", "bot_reply_kendala"), ("link_gacor", "bot_reply_link_gacor")):
        if old_name in form and key not in form:
            values[key] = normalize_bot_reply(str(form[old_name]))

    errors = []
    for key, value in values.items():
        if not valid_bot_setting(key, value):
            message = f"{BOT_SETTINGS_LABELS[key]} wajib diisi dan maksimal {bot_setting_limit(key)} karakter."
            if key in BOT_BUTTON_DEFAULTS:
                message += " Gunakan satu baris; jangan gunakan perintah /start atau start."
            if key in BOT_DYNAMIC_FIELDS:
                tokens = ", ".join("{" + name + "}" for name in BOT_DYNAMIC_FIELDS[key])
                message += " Pertahankan masing-masing variabel tepat satu kali: " + tokens + "."
            errors.append(message)
    errors.extend(button_conflicts(values))
    if errors:
        return render_bot_reply_settings(request, values, errors=errors, status_code=422)

    with db() as c:
        c.executemany(
            """INSERT INTO app_settings(key,value,updated_at) VALUES (?,?,?)
               ON CONFLICT(key) DO UPDATE SET
                   value=excluded.value,
                   updated_at=excluded.updated_at""",
            [(key, value, now()) for key, value in values.items()],
        )
    return RedirectResponse("/bot-replies?saved=1", status_code=303)


@app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    if (r := need_login(request)):
        return r
    with db() as c:
        rows = c.execute("SELECT * FROM app_settings ORDER BY key").fetchall()
    return templates.TemplateResponse(request=request, name="settings.html", context={"request": request, "active": "settings", "rows": rows})


@app.post("/settings/save")
async def settings_save(
    request: Request,
    key: str = Form(...),
    value: str = Form("")
):
    if (r := need_login(request)):
        return r
    if key.strip()[:100] in BOT_SETTINGS_DEFAULTS:
        return RedirectResponse("/bot-replies", status_code=303)
    with db() as c:
        c.execute("""
            INSERT INTO app_settings(key,value,updated_at)
            VALUES (?,?,?)
            ON CONFLICT(key) DO UPDATE SET
                value=excluded.value,
                updated_at=excluded.updated_at
        """, (key.strip()[:100], value.strip()[:2000], now()))
    return RedirectResponse("/settings", status_code=303)


async def run_due_followups():
    current = now()
    with db() as c:
        rows = c.execute(
            "SELECT * FROM followups WHERE sent=0 AND run_at<=?",
            (current,)
        ).fetchall()

    for row in rows:
        try:
            await tg_send(row["chat_id"], row["text"])
            save_outgoing(row["chat_id"], row["text"])
            with db() as c:
                c.execute("UPDATE followups SET sent=1 WHERE id=?", (row["id"],))
        except Exception:
            pass


async def run_due_broadcasts():
    current = now()
    with db() as c:
        rows = c.execute(
            "SELECT * FROM scheduled_broadcasts WHERE sent=0 AND run_at<=? ORDER BY id",
            (current,)
        ).fetchall()

    for row in rows:
        with db() as c:
            recipients = [
                r["chat_id"]
                for r in c.execute("SELECT chat_id FROM members WHERE is_active=1").fetchall()
            ]

        keyboard = json.loads(row["buttons_json"]) if row["buttons_json"] else None

        sent, failed = await send_campaign_to_members(
            row["text"],
            recipients,
            row["media_path"],
            row["media_type"],
            keyboard
        )

        with db() as c:
            c.execute(
                "UPDATE scheduled_broadcasts SET sent=1 WHERE id=?",
                (row["id"],)
            )
            c.execute("""
                INSERT INTO broadcasts(
                    text,target_count,sent_count,failed_count,
                    created_at,media_type,buttons_json,scheduled_for
                )
                VALUES (?,?,?,?,?,?,?,?)
            """, (
                row["text"] or f"[{(row['media_type'] or 'MEDIA').upper()}]",
                len(recipients),
                sent,
                failed,
                now(),
                row["media_type"],
                row["buttons_json"],
                row["run_at"]
            ))


@app.on_event("startup")
async def startup():
    # Open the pool once. Subsequent DB operations reuse warm connections.
    DB_POOL.open(wait=True)
    init_db()

    scheduler.add_job(
        run_due_followups,
        "interval",
        seconds=20,
        id="followups",
        replace_existing=True
    )

    scheduler.add_job(
        run_due_broadcasts,
        "interval",
        seconds=20,
        id="scheduled_broadcasts",
        replace_existing=True
    )

    if not scheduler.running:
        scheduler.start()


@app.on_event("shutdown")
async def shutdown():
    if scheduler.running:
        scheduler.shutdown(wait=False)

    try:
        await HTTP_CLIENT.aclose()
    except Exception:
        pass

    try:
        DB_POOL.close()
    except Exception:
        pass


@app.get("/health")
async def health():
    try:
        with db() as c:
            value = c.execute("SELECT 1 AS ok").fetchone()["ok"]
        return {
            "ok": bool(value),
            "name": "Spin68 Teleblast",
            "database": "postgresql",
            "db_pool": "enabled",
            "http_keepalive": "enabled"
        }
    except Exception as exc:
        return {
            "ok": False,
            "name": "Spin68 Teleblast",
            "database": "postgresql",
            "error": str(exc)
        }

@app.get("/security", response_class=HTMLResponse)
async def security_page(request: Request):
    if (r := need_login(request)):
        return r
    with db() as c:
        pending = c.execute("SELECT COUNT(*) AS n FROM bonus_claims WHERE status='pending'").fetchone()["n"]
    return templates.TemplateResponse(request=request, name="security.html", context={
        "request": request, "active": "security", "pending_bonus_count": pending,
        "secret_ready": bool(WIDGET_SECRET),
    })


# ---------------------------------------------------------------------------
# Website bonus scratch-card feature
# Public entry point: /bonus?username=...&expires=...&sig=...
# The Spin68 website must sign username|expires with WIDGET_SECRET (HMAC-SHA256).
# ---------------------------------------------------------------------------

def utc_now():
    return datetime.now(timezone.utc)


def bonus_signature(username: str, expires: str) -> str:
    payload = f"{username.strip().lower()}|{expires}".encode("utf-8")
    return hmac.new(WIDGET_SECRET.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def verify_bonus_identity(username: str, expires: str, signature: str) -> bool:
    if not WIDGET_SECRET or not username or not expires or not signature:
        return False
    if len(username) > 64 or not re.fullmatch(r"[A-Za-z0-9_.-]+", username):
        return False
    try:
        exp = int(expires)
    except (TypeError, ValueError):
        return False
    current = int(utc_now().timestamp())
    # Signed link may be valid for at most 15 minutes.
    if exp < current or exp > current + 900:
        return False
    expected = bonus_signature(username, expires)
    return hmac.compare_digest(expected, signature)


def app_setting(key: str, default: str = "") -> str:
    with db() as c:
        row = c.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
    return str(row["value"]) if row else default


def choose_bonus_reward(rows):
    draw = secrets.randbelow(10000)
    cursor = 0
    for row in rows:
        cursor += int(row["probability_bps"])
        if draw < cursor:
            return row
    return rows[-1]


@app.get("/bonus-admin/widget-preview")
async def bonus_widget_preview(request: Request):
    """Create a short-lived, admin-only preview URL for GTM and widget QA.

    Preview interactions emit dataLayer events but never create real bonus claims.
    """
    if (r := need_login(request)):
        return r
    if not WIDGET_SECRET:
        return HTMLResponse(
            "<main style='font-family:Arial;padding:32px'><h2>Preview belum siap</h2>"
            "<p>Atur WIDGET_SECRET pada Environment Render terlebih dahulu.</p>"
            "<p>Setelah itu restart/deploy service dan coba lagi.</p></main>",
            status_code=503
        )
    username = "gtm_preview"
    expires = str(int(utc_now().timestamp()) + 600)
    signature = bonus_signature(username, expires)
    preview_url = f"/bonus?username={username}&expires={expires}&sig={signature}&preview=1"
    return RedirectResponse(preview_url, status_code=303)


@app.get("/bonus", response_class=HTMLResponse)
async def public_bonus_page(
    request: Request,
    username: str = "",
    expires: str = "",
    sig: str = "",
    preview: str = ""
):
    if not verify_bonus_identity(username, expires, sig):
        return HTMLResponse(
            "<main style='font-family:Arial;background:#100d19;color:white;min-height:100vh;padding:40px;text-align:center'><h2>Link bonus tidak valid</h2><p>Silakan buka bonus melalui website Spin68 setelah login.</p></main>",
            status_code=403
        )
    preview_only = preview == "1"
    enabled = preview_only or app_setting("bonus_enabled", "0") == "1"
    return templates.TemplateResponse(request=request, name="bonus_game.html", context={
        "request": request,
        "username": username,
        "expires": expires,
        "sig": sig,
        "enabled": enabled,
        "preview_only": preview_only,
        "title": app_setting("bonus_title", "Gosok Kupon Berhadiah"),
        "subtitle": app_setting("bonus_subtitle", "Pilih 1 kupon, lalu gosok"),
        "brand": app_setting("bonus_brand", "SPIN68"),
        "logo_url": app_setting("bonus_logo_url", ""),
        "claim_url": app_setting("bonus_claim_url", ""),
        "claim_new_tab": app_setting("bonus_claim_new_tab", "1") == "1",
        "theme": app_setting("bonus_theme", "red"),
    })


@app.post("/bonus/play")
async def public_bonus_play(request: Request):
    form = await request.form()
    username = str(form.get("username", "")).strip()
    expires = str(form.get("expires", "")).strip()
    signature = str(form.get("sig", "")).strip()
    try:
        coupon_number = int(form.get("coupon", "0"))
    except (TypeError, ValueError):
        coupon_number = 0

    if not verify_bonus_identity(username, expires, signature):
        return JSONResponse({"ok": False, "message": "Identitas member tidak valid. Silakan login ulang di website."}, status_code=403)
    if coupon_number < 1 or coupon_number > 9:
        return JSONResponse({"ok": False, "message": "Pilihan kupon tidak valid."}, status_code=400)
    if app_setting("bonus_enabled", "0") != "1":
        return JSONResponse({"ok": False, "message": "Bonus sedang tidak tersedia."}, status_code=403)

    try:
        cooldown_hours = max(1, min(720, int(app_setting("bonus_cooldown_hours", "24"))))
    except ValueError:
        cooldown_hours = 24

    username_key = username.lower()
    try:
        with db() as c:
            # Serialise simultaneous requests for the same member to prevent double claims.
            c.execute("SELECT pg_advisory_xact_lock(hashtextextended(?, 0))", (username_key,))
            last = c.execute(
                "SELECT created_at FROM bonus_claims WHERE lower(username)=? ORDER BY id DESC LIMIT 1",
                (username_key,)
            ).fetchone()
            reset_value = app_setting("bonus_cooldown_reset:" + username_key, "")
            if last:
                try:
                    last_time = datetime.fromisoformat(last["created_at"])
                    if last_time.tzinfo is None:
                        last_time = last_time.replace(tzinfo=timezone.utc)
                    if reset_value:
                        reset_time = datetime.fromisoformat(reset_value)
                        if reset_time.tzinfo is None:
                            reset_time = reset_time.replace(tzinfo=timezone.utc)
                        if reset_time >= last_time:
                            last_time = reset_time - timedelta(hours=cooldown_hours)
                    next_time = last_time.timestamp() + cooldown_hours * 3600
                    remaining = int(next_time - utc_now().timestamp())
                    if remaining > 0:
                        return JSONResponse({"ok": False, "message": "Kesempatan bermain belum tersedia.", "remaining_seconds": remaining}, status_code=409)
                except ValueError:
                    pass

            rewards = c.execute(
                "SELECT id,amount,probability_bps FROM bonus_rewards WHERE enabled=1 ORDER BY id"
            ).fetchall()
            if not rewards or sum(int(r["probability_bps"]) for r in rewards) != 10000:
                return JSONResponse({"ok": False, "message": "Pengaturan peluang hadiah belum valid. Hubungi admin."}, status_code=503)
            reward = choose_bonus_reward(rewards)
            created = utc_now().isoformat(timespec="seconds")
            row = c.execute("""
                INSERT INTO bonus_claims(username,reward_amount,status,coupon_number,created_at)
                VALUES (?,?, 'pending', ?,?) RETURNING id
            """, (username, int(reward["amount"]), coupon_number, created)).fetchone()
            claim_id = int(row["id"])
        return {"ok": True, "claim_id": claim_id, "prize": int(reward["amount"]), "message": "Gosok kupon untuk melihat hadiahmu!"}
    except Exception as exc:
        return JSONResponse({"ok": False, "message": "Terjadi kendala saat memproses kupon. Silakan coba kembali."}, status_code=500)



@app.get("/bonus-admin", response_class=HTMLResponse)
async def bonus_admin_page(request: Request, q: str = "", mode: str = "transaction", status: str = "all"):
    if (r := need_login(request)):
        return r
    mode = mode if mode in {"transaction", "username"} else "transaction"
    status = status if status in {"all", "pending", "sent", "rejected"} else "all"
    try:
        cooldown_hours = max(1, min(720, int(app_setting("bonus_cooldown_hours", "24") or "24")))
    except ValueError:
        cooldown_hours = 24
    clauses, params = [], []
    if q.strip():
        clauses.append("lower(username) LIKE ?")
        params.append("%" + q.strip().lower() + "%")
    if status != "all":
        clauses.append("status=?")
        params.append(status)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    with db() as c:
        rows = c.execute("SELECT * FROM bonus_claims" + where + " ORDER BY id DESC LIMIT 1000", tuple(params)).fetchall()
        stats = c.execute("""SELECT COUNT(*) AS total,
            COUNT(*) FILTER (WHERE status='pending') AS pending,
            COUNT(*) FILTER (WHERE status='sent') AS sent,
            COALESCE(SUM(reward_amount),0) AS total_amount FROM bonus_claims""").fetchone()
    latest_by_user = {}
    for row in rows:
        latest_by_user.setdefault(row["username"].lower(), row)
    if mode == "username":
        rows = list(latest_by_user.values())
    claim_rows = []
    current = utc_now()
    for row in rows:
        latest = latest_by_user.get(row["username"].lower())
        label = "—"
        if latest:
            try:
                last_time = datetime.fromisoformat(latest["created_at"])
                if last_time.tzinfo is None:
                    last_time = last_time.replace(tzinfo=timezone.utc)
                reset = app_setting("bonus_cooldown_reset:" + row["username"].lower(), "")
                if reset:
                    reset_time = datetime.fromisoformat(reset)
                    if reset_time.tzinfo is None:
                        reset_time = reset_time.replace(tzinfo=timezone.utc)
                    if reset_time >= last_time:
                        last_time = reset_time - timedelta(hours=cooldown_hours)
                remaining = int(last_time.timestamp() + cooldown_hours * 3600 - current.timestamp())
                if remaining > 0:
                    hh, rem = divmod(remaining, 3600)
                    mm, ss = divmod(rem, 60)
                    label = f"{hh:02d}:{mm:02d}:{ss:02d}"
                else:
                    label = "Bisa main lagi"
            except Exception:
                pass
        claim_rows.append({"claim": row, "cooldown": label})
    return templates.TemplateResponse(request=request, name="bonus_claims.html", context={
        "request": request, "active": "bonus_admin", "claim_rows": claim_rows, "stats": stats,
        "enabled": app_setting("bonus_enabled", "0") == "1", "pending_bonus_count": stats["pending"],
        "q": q, "mode": mode, "status": status,
    })


@app.get("/bonus-admin/rewards", response_class=HTMLResponse)
@app.get("/bonus-rewards", response_class=HTMLResponse)
async def bonus_rewards_page(request: Request):
    if (r := need_login(request)):
        return r
    with db() as c:
        rewards = c.execute("SELECT * FROM bonus_rewards ORDER BY id").fetchall()
    return templates.TemplateResponse(request=request, name="bonus_rewards.html", context={
        "request": request, "active": "bonus_rewards", "rewards": rewards,
        "odds_total": sum(int(r["probability_bps"]) for r in rewards if r["enabled"]),
        "pending_bonus_count": pending_bonus_count(),
    })


@app.get("/bonus-admin/widget-settings", response_class=HTMLResponse)
@app.get("/widget-settings", response_class=HTMLResponse)
async def widget_settings_page(request: Request):
    if (r := need_login(request)):
        return r
    return templates.TemplateResponse(request=request, name="bonus_widget_settings.html", context={
        "request": request, "active": "widget_settings", "enabled": app_setting("bonus_enabled", "0") == "1",
        "cooldown": app_setting("bonus_cooldown_hours", "24"),
        "brand": app_setting("bonus_brand", "SPIN68"),
        "title": app_setting("bonus_title", "Gosok Kupon Berhadiah"),
        "subtitle": app_setting("bonus_subtitle", "Pilih 1 kupon, lalu gosok"),
        "logo_url": app_setting("bonus_logo_url", ""),
        "claim_url": app_setting("bonus_claim_url", ""),
        "claim_new_tab": app_setting("bonus_claim_new_tab", "1") == "1",
        "theme": app_setting("bonus_theme", "red"),
        "pending_bonus_count": pending_bonus_count(),
        "secret_ready": bool(WIDGET_SECRET),
    })


def pending_bonus_count():
    try:
        with db() as c:
            row = c.execute("SELECT COUNT(*) AS n FROM bonus_claims WHERE status='pending'").fetchone()
        return int(row["n"] or 0)
    except Exception:
        return 0


@app.post("/bonus-admin/settings")
async def bonus_admin_settings(request: Request):
    if (r := need_login(request)):
        return r
    form = await request.form()
    enabled = "1" if form.get("enabled") == "1" else "0"
    try:
        cooldown = max(1, min(720, int(form.get("cooldown", "24"))))
    except ValueError:
        cooldown = 24
    title = str(form.get("title", "Gosok Kupon Berhadiah")).strip()[:80]
    subtitle = str(form.get("subtitle", "Pilih 1 kupon, lalu gosok")).strip()[:120]
    brand = str(form.get("brand", "SPIN68")).strip()[:60] or "SPIN68"
    logo_url = str(form.get("logo_url", "")).strip()[:1000]
    if logo_url and not re.match(r"^https?://", logo_url, re.IGNORECASE):
        logo_url = ""
    claim_url = str(form.get("claim_url", "")).strip()[:1000]
    claim_new_tab = "1" if form.get("claim_new_tab") == "1" else "0"
    theme = str(form.get("theme", "red")).strip().lower()
    if theme not in {"gold", "red", "blue", "green"}:
        theme = "red"
    with db() as c:
        for key, value in [
            ("bonus_enabled", enabled), ("bonus_cooldown_hours", str(cooldown)),
            ("bonus_title", title), ("bonus_subtitle", subtitle),
            ("bonus_brand", brand), ("bonus_logo_url", logo_url),
            ("bonus_claim_url", claim_url), ("bonus_claim_new_tab", claim_new_tab),
            ("bonus_theme", theme),
        ]:
            c.execute("""INSERT INTO app_settings(key,value,updated_at) VALUES (?,?,?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at""", (key, value, now()))
    return RedirectResponse("/widget-settings?saved=1", status_code=303)


@app.post("/bonus-admin/rewards/save")
async def bonus_admin_rewards_save(request: Request):
    if (r := need_login(request)):
        return r
    form = await request.form()
    with db() as c:
        rows = c.execute("SELECT id FROM bonus_rewards ORDER BY id").fetchall()
        updates = []
        total = 0
        try:
            for row in rows:
                rid = int(row["id"])
                amount = int(form.get(f"amount_{rid}", "0"))
                probability_pct = Decimal(str(form.get(f"probability_{rid}", "0")))
                probability = int(probability_pct * 100)
                enabled = 1 if form.get(f"enabled_{rid}") == "1" else 0
                if amount < 0 or amount > 1000000000 or probability < 0 or probability > 10000 or probability_pct * 100 != probability:
                    raise ValueError
                if enabled:
                    total += probability
                updates.append((amount, probability, enabled, rid))
        except (TypeError, ValueError, InvalidOperation):
            return RedirectResponse("/bonus-rewards?error=invalid", status_code=303)
        if total != 10000:
            return RedirectResponse("/bonus-rewards?error=odds", status_code=303)
        for amount, probability, enabled, rid in updates:
            c.execute("UPDATE bonus_rewards SET amount=?,probability_bps=?,enabled=? WHERE id=?", (amount, probability, enabled, rid))
    return RedirectResponse("/bonus-rewards?saved=1", status_code=303)


@app.post("/bonus-admin/rewards/add")
async def bonus_admin_rewards_add(request: Request, amount: int = Form(...)):
    if (r := need_login(request)):
        return r
    if amount < 0 or amount > 1000000000:
        return RedirectResponse("/bonus-admin?error=invalid", status_code=303)
    with db() as c:
        c.execute("INSERT INTO bonus_rewards(amount,probability_bps,enabled,created_at) VALUES (?,0,0,?)", (amount, now()))
    return RedirectResponse("/bonus-rewards", status_code=303)


@app.post("/bonus-admin/claims/{claim_id}/status")
async def bonus_admin_claim_status(request: Request, claim_id: int, status: str = Form(...)):
    if (r := need_login(request)):
        return r
    if status not in {"sent", "rejected"}:
        return RedirectResponse("/bonus-admin", status_code=303)
    with db() as c:
        c.execute("""UPDATE bonus_claims SET status=?,processed_at=?,processed_by='admin'
            WHERE id=? AND status='pending'""", (status, now(), claim_id))
    return RedirectResponse("/bonus-admin", status_code=303)



@app.post("/bonus-admin/claims/{claim_id}/reset")
async def bonus_admin_claim_reset(request: Request, claim_id: int):
    if (r := need_login(request)):
        return r
    with db() as c:
        row = c.execute("SELECT username FROM bonus_claims WHERE id=?", (claim_id,)).fetchone()
        if row:
            key = "bonus_cooldown_reset:" + row["username"].lower()
            c.execute("""INSERT INTO app_settings(key,value,updated_at) VALUES (?,?,?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at""",
                (key, utc_now().isoformat(timespec="seconds"), now()))
    return RedirectResponse("/bonus-admin", status_code=303)


@app.get("/bonus-admin/export.csv")
async def bonus_admin_export(request: Request):
    if (r := need_login(request)):
        return r
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["ID", "Username", "Hadiah", "Status", "Kupon", "Waktu", "Diproses"])
    with db() as c:
        rows = c.execute("SELECT * FROM bonus_claims ORDER BY id DESC").fetchall()
    for row in rows:
        writer.writerow([row["id"], row["username"], row["reward_amount"], row["status"], row["coupon_number"], row["created_at"], row["processed_at"] or ""])
    return Response(output.getvalue(), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": "attachment; filename=bonus-claims.csv"})
