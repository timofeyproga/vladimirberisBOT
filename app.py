import asyncio
import json
import logging
import os
import sqlite3
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional
from urllib.parse import parse_qs, parse_qsl, urlparse

from aiogram import Bot, Dispatcher, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message, WebAppInfo
from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
RAW_ADMIN_IDS = os.getenv("ADMIN_IDS", "").strip()
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip().rstrip("/")
PORT = int(os.getenv("PORT", "8000"))

if not BOT_TOKEN:
    raise RuntimeError("Не указан BOT_TOKEN в .env")

ADMIN_IDS: set[int] = {
    int(x.strip()) for x in RAW_ADMIN_IDS.split(",") if x.strip().isdigit()
}
if not ADMIN_IDS:
    raise RuntimeError("Не указан ADMIN_IDS в .env")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "vladimirberries.db")
HTML_PATH = os.path.join(BASE_DIR, "index.html")


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


# ==================== БАЗА ДАННЫХ ====================

def init_db() -> None:
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT,
                joined_at TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                full_name TEXT,
                item_text TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'Открыт',
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                sender_id INTEGER NOT NULL,
                sender_name TEXT NOT NULL,
                is_admin INTEGER NOT NULL,
                text TEXT NOT NULL,
                sent_at TEXT NOT NULL
            )
            """
        )
        conn.commit()


def upsert_user(user_id: int, username: Optional[str], full_name: str) -> None:
    now = datetime.now().strftime("%d.%m %H:%M")
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO users (user_id, username, full_name, joined_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                full_name = excluded.full_name
            """,
            (user_id, username, full_name, now),
        )
        conn.commit()


def parse_tg_user(init_data: str) -> tuple[int, Optional[str], str]:
    params = dict(parse_qsl(init_data or "", keep_blank_values=True))
    raw_user = params.get("user")
    if not raw_user:
        raise ValueError("Нет данных пользователя Telegram")
    u = json.loads(raw_user)
    uid = int(u["id"])
    username = u.get("username")
    first = u.get("first_name") or ""
    last = u.get("last_name") or ""
    full_name = (f"{first} {last}").strip() or username or f"User {uid}"
    upsert_user(uid, username, full_name)
    return uid, username, full_name


# ==================== TELEGRAM БОТ ====================

bot = Bot(
    token=BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)
dp = Dispatcher()
router = Router()
dp.include_router(router)
MAIN_LOOP: Optional[asyncio.AbstractEventLoop] = None


def send_tg_async(chat_id: int, text: str) -> None:
    if not MAIN_LOOP:
        return

    async def _send() -> None:
        try:
            await bot.send_message(chat_id, text)
        except Exception:
            pass

    asyncio.run_coroutine_threadsafe(_send(), MAIN_LOOP)


def broadcast_tg_async(text: str) -> tuple[int, int]:
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute("SELECT user_id FROM users").fetchall()
    user_ids = [int(r[0]) for r in rows]

    if not MAIN_LOOP:
        return 0, len(user_ids)

    async def _run_broadcast() -> tuple[int, int]:
        sent = 0
        failed = 0
        for uid in user_ids:
            try:
                await bot.send_message(uid, f"<b>Владимирбериз</b>\n\n{text}")
                sent += 1
                await asyncio.sleep(0.04)
            except Exception:
                failed += 1
        return sent, failed

    fut = asyncio.run_coroutine_threadsafe(_run_broadcast(), MAIN_LOOP)
    return fut.result(timeout=60)


@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    if not message.from_user:
        return
    u = message.from_user
    full_name = (f"{u.first_name or ''} {u.last_name or ''}").strip() or (u.username or f"User {u.id}")
    upsert_user(u.id, u.username, full_name)

    text = (
        "Привет! Это <b>Владимирбериз</b> — здесь можно заказать для сервера всё, "
        "чего нет в обычном магазине.\n\n"
        "Укажи, что нужно, а детали обсудим в чате заказа."
    )

    if WEBAPP_URL.startswith("https://"):
        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="Открыть Владимирбериз", web_app=WebAppInfo(url=WEBAPP_URL))]
            ]
        )
        await message.answer(text, reply_markup=kb)
    else:
        await message.answer(
            text + "\n\n<i>Укажите HTTPS-ссылку в WEBAPP_URL в .env, чтобы открылось мини-приложение.</i>"
        )


# ==================== ЛОКАЛЬНЫЙ HTTP-СЕРВЕР ДЛЯ MINI APP ====================

class AppHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:
        logging.info("HTTP: " + format, *args)

    def _send_json(self, code: int, payload: dict | list) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8") if length else "{}"
        return json.loads(raw or "{}")

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            try:
                with open(HTML_PATH, "rb") as f:
                    content = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
            except FileNotFoundError:
                self._send_json(404, {"detail": "index.html не найден"})
            return

        init_data = qs.get("init_data", [""])[0]
        try:
            uid, username, full_name = parse_tg_user(init_data)
        except Exception as e:
            self._send_json(401, {"detail": str(e)})
            return

        if path == "/api/me":
            self._send_json(
                200,
                {
                    "user_id": uid,
                    "username": username,
                    "full_name": full_name,
                    "is_admin": is_admin(uid),
                },
            )
            return

        if path == "/api/orders":
            with sqlite3.connect(DB_PATH) as conn:
                conn.row_factory = sqlite3.Row
                if is_admin(uid):
                    rows = conn.execute("SELECT * FROM orders ORDER BY id DESC").fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM orders WHERE user_id = ? ORDER BY id DESC", (uid,)
                    ).fetchall()
            self._send_json(200, [dict(r) for r in rows])
            return

        if path.startswith("/api/orders/") and path.endswith("/messages"):
            parts = path.strip("/").split("/")
            order_id = int(parts[2])
            with sqlite3.connect(DB_PATH) as conn:
                conn.row_factory = sqlite3.Row
                order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
                if not order:
                    self._send_json(404, {"detail": "Заказ не найден"})
                    return
                if int(order["user_id"]) != uid and not is_admin(uid):
                    self._send_json(403, {"detail": "Нет доступа"})
                    return
                msgs = conn.execute(
                    "SELECT * FROM messages WHERE order_id = ? ORDER BY id ASC", (order_id,)
                ).fetchall()
            self._send_json(200, [dict(m) for m in msgs])
            return

        self._send_json(404, {"detail": "Не найдено"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        data = self._read_json()
        init_data = data.get("init_data", "")

        try:
            uid, username, full_name = parse_tg_user(init_data)
        except Exception as e:
            self._send_json(401, {"detail": str(e)})
            return

        if path == "/api/orders":
            item_text = (data.get("item_text") or "").strip()
            if len(item_text) < 2:
                self._send_json(400, {"detail": "Напишите, что вы заказываете"})
                return
            now = datetime.now().strftime("%d.%m %H:%M")
            with sqlite3.connect(DB_PATH) as conn:
                cur = conn.execute(
                    """
                    INSERT INTO orders (user_id, username, full_name, item_text, status, created_at)
                    VALUES (?, ?, ?, ?, 'Открыт', ?)
                    """,
                    (uid, username, full_name, item_text, now),
                )
                conn.commit()
                order_id = int(cur.lastrowid)

            for admin_id in ADMIN_IDS:
                send_tg_async(
                    admin_id,
                    f"Новый заказ <b>#{order_id}</b> от <b>{full_name}</b>:\n{item_text}",
                )
            self._send_json(200, {"id": order_id})
            return

        if path.startswith("/api/orders/") and path.endswith("/messages"):
            parts = path.strip("/").split("/")
            order_id = int(parts[2])
            text = (data.get("text") or "").strip()
            if not text:
                self._send_json(400, {"detail": "Пустое сообщение"})
                return

            with sqlite3.connect(DB_PATH) as conn:
                conn.row_factory = sqlite3.Row
                order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
                if not order:
                    self._send_json(404, {"detail": "Заказ не найден"})
                    return
                if int(order["user_id"]) != uid and not is_admin(uid):
                    self._send_json(403, {"detail": "Нет доступа"})
                    return
                sender_is_admin = 1 if is_admin(uid) else 0
                now = datetime.now().strftime("%d.%m %H:%M")
                conn.execute(
                    """
                    INSERT INTO messages (order_id, sender_id, sender_name, is_admin, text, sent_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (order_id, uid, full_name, sender_is_admin, text, now),
                )
                conn.commit()

            if sender_is_admin:
                send_tg_async(
                    int(order["user_id"]),
                    f"Новое сообщение по заказу <b>#{order_id}</b> от админа:\n{text}",
                )
            else:
                for admin_id in ADMIN_IDS:
                    send_tg_async(
                        admin_id,
                        f"Сообщение по заказу <b>#{order_id}</b> от <b>{full_name}</b>:\n{text}",
                    )
            self._send_json(200, {"ok": True})
            return

        if path == "/api/broadcast":
            if not is_admin(uid):
                self._send_json(403, {"detail": "Только для админа"})
                return
            text = (data.get("text") or "").strip()
            if not text:
                self._send_json(400, {"detail": "Введите текст рассылки"})
                return
            sent, failed = broadcast_tg_async(text)
            self._send_json(200, {"sent": sent, "failed": failed})
            return

        self._send_json(404, {"detail": "Не найдено"})

    def do_PATCH(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        data = self._read_json()

        try:
            uid, _, _ = parse_tg_user(data.get("init_data", ""))
        except Exception as e:
            self._send_json(401, {"detail": str(e)})
            return

        if not is_admin(uid):
            self._send_json(403, {"detail": "Только для админа"})
            return

        if path.startswith("/api/orders/"):
            order_id = int(path.strip("/").split("/")[2])
            with sqlite3.connect(DB_PATH) as conn:
                conn.row_factory = sqlite3.Row
                row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
                if not row:
                    self._send_json(404, {"detail": "Заказ не найден"})
                    return
                new_text = (data.get("item_text") if data.get("item_text") is not None else row["item_text"]).strip()
                new_status = (data.get("status") if data.get("status") is not None else row["status"]).strip()
                if not new_text:
                    self._send_json(400, {"detail": "Текст заказа не может быть пустым"})
                    return
                conn.execute(
                    "UPDATE orders SET item_text = ?, status = ? WHERE id = ?",
                    (new_text, new_status, order_id),
                )
                conn.commit()

            send_tg_async(
                int(row["user_id"]),
                f"Заказ <b>#{order_id}</b> обновлён. Статус: <b>{new_status}</b>\nЗаказано: {new_text}",
            )
            self._send_json(200, {"ok": True})
            return

        self._send_json(404, {"detail": "Не найдено"})

    def do_DELETE(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        try:
            uid, _, _ = parse_tg_user(qs.get("init_data", [""])[0])
        except Exception as e:
            self._send_json(401, {"detail": str(e)})
            return

        if not is_admin(uid):
            self._send_json(403, {"detail": "Только для админа"})
            return

        if path.startswith("/api/orders/"):
            order_id = int(path.strip("/").split("/")[2])
            with sqlite3.connect(DB_PATH) as conn:
                row = conn.execute("SELECT user_id FROM orders WHERE id = ?", (order_id,)).fetchone()
                if not row:
                    self._send_json(404, {"detail": "Заказ не найден"})
                    return
                conn.execute("DELETE FROM messages WHERE order_id = ?", (order_id,))
                conn.execute("DELETE FROM orders WHERE id = ?", (order_id,))
                conn.commit()

            send_tg_async(int(row[0]), f"Заказ <b>#{order_id}</b> удалён.")
            self._send_json(200, {"ok": True})
            return

        self._send_json(404, {"detail": "Не найдено"})


def start_http_thread() -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("0.0.0.0", PORT), AppHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    return server


async def main() -> None:
    global MAIN_LOOP
    logging.basicConfig(level=logging.INFO)
    init_db()
    MAIN_LOOP = asyncio.get_running_loop()
    server = start_http_thread()
    logging.info("Локальный сервер запущен на порту %s", PORT)

    try:
        await dp.start_polling(bot)
    finally:
        server.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
