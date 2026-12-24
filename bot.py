"""
Telegram-бот MAISON ÉLAN для записи клиентов к частному мастеру.
Стек: Python 3.11+, pyTelegramBotAPI (telebot), PostgreSQL.
Запуск: python bot.py (переменные окружения или файл .env в рабочем каталоге).
"""

import io
import os
import re
import html
import time
import logging
import threading
from types import SimpleNamespace
import schedule
import pytz
import urllib.parse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import psycopg2
import psycopg2.extras

import telebot
from telebot import types

try:
    from PIL import Image, ImageDraw, ImageFont
    PIL_OK = True
except Exception:
    PIL_OK = False

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FONT_DIR = os.path.join(BASE_DIR, "fonts")
last_portfolio_msg = {}

# ==========================================================
#                    0. ЗАГРУЗКА НАСТРОЕК
# ==========================================================

def load_env_file(path: str = ".env") -> None:
    if not os.path.exists(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = value
    except Exception as exc:
        print(f"[WARN] Не удалось прочитать {path}: {exc}")


load_env_file()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("booking-bot")

try:
    from logging.handlers import RotatingFileHandler

    LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bot.log")
    _file_handler = RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=3,
                                        encoding="utf-8")
    _file_handler.setFormatter(logging.Formatter(
        "%(asctime)s | %(levelname)-8s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    logger.addHandler(_file_handler)
except Exception as exc:
    LOG_FILE = ""
    print(f"[WARN] Файловый лог недоступен: {exc}")


def env_int(name: str, default: int = 0) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("Переменная %s не является числом, использую %s", name, default)
        return default


DEFAULT_TIMEZONE = "Europe/Moscow"
SALON_TZ_KEY = "salon_timezone"
CONFIG_ERRORS = []


def _required_text(name: str) -> str:
    value = (os.getenv(name) or "").strip()
    if not value:
        CONFIG_ERRORS.append(f"не задана обязательная переменная {name}")
    return value


TOKEN = (os.getenv("TOKEN") or "").strip()
if not TOKEN or TOKEN.upper() in {"ВАШ_ТОКЕН", "ТВОЙ_ТОКЕН_ОТ_BOTFATHER"}:
    CONFIG_ERRORS.append("не задана переменная TOKEN (токен Telegram-бота)")

DATABASE_URL = (os.getenv("DATABASE_URL") or "").strip()
if not DATABASE_URL:
    CONFIG_ERRORS.append("не задана переменная DATABASE_URL")
elif not DATABASE_URL.lower().startswith(("postgres://", "postgresql://")):
    CONFIG_ERRORS.append(
        "DATABASE_URL должен быть строкой подключения PostgreSQL "
        "(postgres:// или postgresql://)"
    )

admin_raw = (os.getenv("ADMIN_ID") or "").strip()
ADMIN_ID = 0
if not admin_raw:
    CONFIG_ERRORS.append("не задана переменная ADMIN_ID")
else:
    try:
        ADMIN_ID = int(admin_raw)
        if ADMIN_ID <= 0 or ADMIN_ID > 9223372036854775807:
            raise ValueError
    except (TypeError, ValueError):
        ADMIN_ID = 0
        CONFIG_ERRORS.append("ADMIN_ID должен быть положительным числовым Telegram ID")

MASTER_NAME = _required_text("MASTER_NAME")
MASTER_CONTACT = (os.getenv("MASTER_CONTACT") or "").strip()
STUDIO_NAME = _required_text("STUDIO_NAME")
STUDIO_ADDRESS = _required_text("STUDIO_ADDRESS")
STUDIO_HOURS = _required_text("STUDIO_HOURS")
STUDIO_CONTACT = _required_text("STUDIO_CONTACT")

timezone_raw = (os.getenv("BOT_TIMEZONE") or "").strip() or DEFAULT_TIMEZONE
try:
    ZoneInfo(timezone_raw)
except (ZoneInfoNotFoundError, TypeError, ValueError):
    CONFIG_ERRORS.append(
        "BOT_TIMEZONE должен быть корректной IANA-зоной, например Europe/Moscow"
    )
    timezone_raw = DEFAULT_TIMEZONE


def _initial_timezone_name() -> str:
    return timezone_raw


if CONFIG_ERRORS:
    raise SystemExit(
        "\n❌ ОШИБКА КОНФИГУРАЦИИ MAISON ÉLAN:\n  - "
        + "\n  - ".join(CONFIG_ERRORS)
        + "\n\nЗаполните .env по .env.example или задайте переменные окружения.\n"
    )

TZ_NAME = _initial_timezone_name()
BOT_TIMEZONE = TZ_NAME
LOCAL_TZ = ZoneInfo(TZ_NAME)
_ACTIVE_TZ_NAME = TZ_NAME
_ACTIVE_TZ = LOCAL_TZ
_SALON_TZ_LOCK = threading.Lock()

DB_CONNECT_TIMEOUT = max(1, env_int("DB_CONNECT_TIMEOUT", 10))
DB_STATEMENT_TIMEOUT_MS = max(1000, env_int("DB_STATEMENT_TIMEOUT_MS", 15000))

# Единственный источник данных для защищённого вопроса FAQ «📍 Как добраться?».
# Заполняет владелец конкретной копии бота вручную в коде; через Telegram
# мастер эти данные не редактирует. Фото необязательно: укажите путь к файлу
# (относительно папки бота или абсолютный) либо Telegram file_id; пусто — без фото.
FAQ_HOWTO_CONFIG = {
    "question": "📍 Как добраться?",
    "address": "Укажите адрес салона (заглушка)",
    "description": "Укажите подробное описание, как найти салон (заглушка).",
    "landmarks": "Укажите ориентиры рядом со входом (заглушка).",
    "photo": "",
}

bot = telebot.TeleBot(TOKEN, parse_mode="HTML", threaded=True)

BTN_BOOK = "📅 Записаться"
BTN_MY = "📋 Мои записи"
BTN_CANCEL = "❌ Отменить запись"
BTN_ADMIN = "⚙️ Админ-панель"
BTN_PORTFOLIO = "📁 Портфолио"
BTN_FAQ = "💬 Вопросы и связь"

MASTER_COMMANDS = (
    ("add_photo", "добавить фото в портфолио"),
    ("del_photo", "удалить фото из портфолио"),
    ("broadcast", "рассылка клиентам"),
    ("myid", "узнать свой Telegram ID"),
    ("my_q", "посмотреть вопросы клиентов"),
    ("edit_faq", "изменить текст вопросы и связь"),
)


def master_commands_text() -> str:
    return "\n".join(
        f"🔹 <b>/{name}</b> - {description}"
        for name, description in MASTER_COMMANDS
    )

WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
MAX_MSG_LEN = 3500
TELEGRAM_PHOTO_CAPTION_LIMIT = 1024

COVER_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cover.jpg")


# ==========================================================
#                    1. РАБОТА С БАЗОЙ PostgreSQL
# ==========================================================

def _connect_db():
    conn = psycopg2.connect(DATABASE_URL, connect_timeout=DB_CONNECT_TIMEOUT)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT set_config('statement_timeout', %s, false)",
                (f"{DB_STATEMENT_TIMEOUT_MS}ms",),
            )
        conn.commit()
        return conn
    except Exception:
        try:
            conn.close()
        finally:
            raise


@contextmanager
def get_conn():
    conn = _connect_db()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def q_all(sql: str, params: tuple = ()) -> list:
    try:
        with get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(sql, params)
                return cur.fetchall()
    except Exception as exc:
        logger.exception("Ошибка q_all: %s | SQL=%s", exc, sql)
        return []


def q_one(sql: str, params: tuple = ()):
    try:
        with get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(sql, params)
                return cur.fetchone()
    except Exception as exc:
        logger.exception("Ошибка q_one: %s | SQL=%s", exc, sql)
        return None


def q_exec(sql: str, params: tuple = ()) -> int:
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return cur.rowcount
    except Exception as exc:
        logger.exception("Ошибка q_exec: %s | SQL=%s", exc, sql)
        return -1


class DatabaseError(RuntimeError):
    """Критичная ошибка SQL-операции, которую нельзя выдавать за успех."""


def q_exec_checked(sql: str, params: tuple = (), min_rows: int = 0):
    """Выполняет write-запрос и отличает ошибку БД от обычного rowcount."""
    try:
        result = q_exec(sql, params)
    except Exception as exc:
        logger.exception("Ошибка q_exec_checked: %s | SQL=%s", exc, sql)
        raise DatabaseError(f"Ошибка базы данных: {exc}") from exc
    if result is None:
        raise DatabaseError("Запрос не вернул результат SQL")
    if isinstance(result, int):
        if result < 0:
            raise DatabaseError("Ошибка выполнения SQL-запроса")
        if result < min_rows:
            raise DatabaseError(
                f"SQL-запрос затронул {result} строк вместо минимум {min_rows}"
            )
    return result


def q_one_checked(sql: str, params: tuple = ()):
    """Строгое чтение одной строки: ошибка БД поднимается, отсутствие строки — нет."""
    try:
        with get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(sql, params)
                return cur.fetchone()
    except Exception as exc:
        logger.exception("Ошибка q_one_checked: %s | SQL=%s", exc, sql)
        raise DatabaseError(f"Ошибка базы данных: {exc}") from exc


def q_all_checked(sql: str, params: tuple = ()):
    """Строгое чтение списка: ошибка БД поднимается, пустой список — норма."""
    try:
        with get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(sql, params)
                return cur.fetchall()
    except Exception as exc:
        logger.exception("Ошибка q_all_checked: %s | SQL=%s", exc, sql)
        raise DatabaseError(f"Ошибка базы данных: {exc}") from exc


def _ensure_slots_unique_index(cur) -> bool:
    """Create the slot uniqueness index without poisoning init_db's transaction."""
    cur.execute("SAVEPOINT slots_unique_index")
    try:
        cur.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_slots_unique "
            "ON slots (service_id, date, time)"
        )
        cur.execute("RELEASE SAVEPOINT slots_unique_index")
        return True
    except Exception as exc:
        cur.execute("ROLLBACK TO SAVEPOINT slots_unique_index")
        cur.execute("RELEASE SAVEPOINT slots_unique_index")
        logger.warning(
            "Не удалось создать уникальный индекс слотов. "
            "Проверь дубликаты (service_id, date, time); записи автоматически не удалялись: %s",
            exc,
        )
        return False


def init_db() -> None:
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS services (
                        id       SERIAL PRIMARY KEY,
                        name     TEXT    NOT NULL,
                        duration INTEGER NOT NULL DEFAULT 60,
                        price    INTEGER NOT NULL DEFAULT 0,
                        break_min INTEGER NOT NULL DEFAULT 0
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS slots (
                        id          SERIAL PRIMARY KEY,
                        service_id  INTEGER NOT NULL,
                        date        TEXT    NOT NULL,
                        time        TEXT    NOT NULL,
                        is_booked   INTEGER NOT NULL DEFAULT 0,
                        client_id   BIGINT,
                        client_name TEXT,
                        client_confirmed INTEGER NOT NULL DEFAULT 0
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS clients (
                        user_id  BIGINT PRIMARY KEY,
                        name     TEXT,
                        username TEXT,
                        notes    TEXT NOT NULL DEFAULT '',
                        phone    TEXT NOT NULL DEFAULT ''
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS portfolio (
                        id SERIAL PRIMARY KEY,
                        master_id BIGINT NOT NULL,
                        file_id TEXT NOT NULL,
                        caption TEXT
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS reminders (
                        id SERIAL PRIMARY KEY,
                        user_id BIGINT NOT NULL,
                        text TEXT NOT NULL,
                        remind_time TEXT NOT NULL,
                        is_sent INTEGER NOT NULL DEFAULT 0
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS cancellations (
                        id SERIAL PRIMARY KEY,
                        slot_id BIGINT,
                        user_id BIGINT NOT NULL,
                        client_name TEXT,
                        service_name TEXT,
                        price INTEGER,
                        date TEXT,
                        time TEXT,
                        cancelled_at TEXT NOT NULL
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS chat_screens (
                        chat_id    BIGINT PRIMARY KEY,
                        message_id BIGINT NOT NULL,
                        is_photo   BOOLEAN NOT NULL DEFAULT FALSE,
                        updated_at TEXT
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS config (
                        key TEXT PRIMARY KEY,
                        value TEXT
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS questions (
                        id SERIAL PRIMARY KEY,
                        user_id BIGINT NOT NULL,
                        question_text TEXT NOT NULL,
                        answer_text TEXT,
                        is_answered INTEGER DEFAULT 0,
                        created_at TEXT NOT NULL,
                        confirmation_message_id BIGINT
                    )
                """)
                cur.execute("""
                    INSERT INTO config (key, value) VALUES ('faq_text',
                        '💬 Вопросы и связь\n\nНапишите прямо в этот чат, и мастер ответит, как только освободится.\n\n<b>Часто спрашивают:</b>\n• можно ли с дизайном? — да\n• можно ли раньше/позже? — если есть окно, бот покажет\n• можно ли перенести запись? — да, через «Мои записи» или сообщением мастеру')
                    ON CONFLICT (key) DO NOTHING
                """)
                cur.execute(
                    "INSERT INTO config (key, value) VALUES (%s, %s) "
                    "ON CONFLICT (key) DO NOTHING",
                    (SALON_TZ_KEY, DEFAULT_TIMEZONE),
                )
                for table, column in (
                    ("slots", "client_id"),
                    ("clients", "user_id"),
                    ("portfolio", "master_id"),
                    ("reminders", "user_id"),
                    ("questions", "user_id"),
                ):
                    cur.execute("SAVEPOINT migr_id")
                    try:
                        cur.execute(f"ALTER TABLE {table} ALTER COLUMN {column} TYPE BIGINT")
                        cur.execute("RELEASE SAVEPOINT migr_id")
                        logger.info("Миграция %s.%s → BIGINT: ок", table, column)
                    except Exception as exc:
                        cur.execute("ROLLBACK TO SAVEPOINT migr_id")
                        logger.warning("Миграция %s.%s → BIGINT: %s", table, column, exc)
                cur.execute("SAVEPOINT migr_break")
                try:
                    cur.execute("ALTER TABLE services ADD COLUMN IF NOT EXISTS break_min INTEGER NOT NULL DEFAULT 0")
                    cur.execute("RELEASE SAVEPOINT migr_break")
                    logger.info("Миграция services.break_min: ок")
                except Exception as exc:
                    cur.execute("ROLLBACK TO SAVEPOINT migr_break")
                    logger.warning("Миграция services.break_min: %s", exc)
                cur.execute("SAVEPOINT migr_notes")
                try:
                    cur.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS notes TEXT NOT NULL DEFAULT ''")
                    cur.execute("RELEASE SAVEPOINT migr_notes")
                    logger.info("Миграция clients.notes: ок")
                except Exception as exc:
                    cur.execute("ROLLBACK TO SAVEPOINT migr_notes")
                    logger.warning("Миграция clients.notes: %s", exc)
                cur.execute("SAVEPOINT migr_black")
                try:
                    cur.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS is_blacklisted BOOLEAN NOT NULL DEFAULT FALSE")
                    cur.execute("RELEASE SAVEPOINT migr_black")
                    logger.info("Миграция clients.is_blacklisted: ок")
                except Exception as exc:
                    cur.execute("ROLLBACK TO SAVEPOINT migr_black")
                    logger.warning("Миграция clients.is_blacklisted: %s", exc)
                cur.execute("SAVEPOINT migr_phone")
                try:
                    cur.execute("ALTER TABLE clients ADD COLUMN IF NOT EXISTS phone TEXT NOT NULL DEFAULT ''")
                    cur.execute("RELEASE SAVEPOINT migr_phone")
                    logger.info("Миграция clients.phone: ок")
                except Exception as exc:
                    cur.execute("ROLLBACK TO SAVEPOINT migr_phone")
                    logger.exception("Миграция clients.phone: %s", exc)
                    raise
                cur.execute("SAVEPOINT migr_confirmed")
                try:
                    cur.execute(
                        "ALTER TABLE slots ADD COLUMN IF NOT EXISTS "
                        "client_confirmed INTEGER NOT NULL DEFAULT 0"
                    )
                    cur.execute("RELEASE SAVEPOINT migr_confirmed")
                    logger.info("Миграция slots.client_confirmed: ок")
                except Exception as exc:
                    cur.execute("ROLLBACK TO SAVEPOINT migr_confirmed")
                    logger.exception("Миграция slots.client_confirmed: %s", exc)
                    raise
                cur.execute("SAVEPOINT migr_rslot")
                try:
                    cur.execute("ALTER TABLE reminders ADD COLUMN IF NOT EXISTS slot_id BIGINT")
                    cur.execute("RELEASE SAVEPOINT migr_rslot")
                    logger.info("Миграция reminders.slot_id: ок")
                except Exception as exc:
                    cur.execute("ROLLBACK TO SAVEPOINT migr_rslot")
                    logger.warning("Миграция reminders.slot_id: %s", exc)
                cur.execute("SAVEPOINT migr_rkind")
                try:
                    cur.execute("ALTER TABLE reminders ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'plain'")
                    cur.execute("RELEASE SAVEPOINT migr_rkind")
                    logger.info("Миграция reminders.kind: ок")
                except Exception as exc:
                    cur.execute("ROLLBACK TO SAVEPOINT migr_rkind")
                    logger.warning("Миграция reminders.kind: %s", exc)
                cur.execute("SAVEPOINT migr_qconf")
                try:
                    cur.execute("ALTER TABLE questions ADD COLUMN IF NOT EXISTS confirmation_message_id BIGINT")
                    cur.execute("RELEASE SAVEPOINT migr_qconf")
                    logger.info("Миграция questions.confirmation_message_id: ок")
                except Exception as exc:
                    cur.execute("ROLLBACK TO SAVEPOINT migr_qconf")
                    logger.warning("Миграция questions.confirmation_message_id: %s", exc)
                # Не удаляем данные при запуске: только диагностируем
                # нестандартные ожидающие напоминания. Scheduler сам
                # обработает некорректную дату через try/except.
                cur.execute(
                    "SELECT COUNT(*) FROM reminders "
                    "WHERE is_sent = 0 AND length(remind_time) <> 16"
                )
                _bad_reminders = cur.fetchone()
                _bad_count = int(_bad_reminders[0]) if _bad_reminders else 0
                if _bad_count:
                    logger.warning(
                        "Найдено неотправленных напоминаний с нестандартным "
                        "remind_time: %s (данные не удаляются; scheduler "
                        "обработает их при проверке)", _bad_count
                    )
                cur.execute("CREATE INDEX IF NOT EXISTS idx_slots_lookup ON slots (service_id, date, is_booked)")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_slots_client ON slots (client_id, is_booked)")
                _ensure_slots_unique_index(cur)
                for index_sql in (
                    "CREATE INDEX IF NOT EXISTS idx_reminders_due ON reminders (is_sent, remind_time)",
                    "CREATE INDEX IF NOT EXISTS idx_cancel_user ON cancellations (user_id, date)",
                ):
                    cur.execute("SAVEPOINT migr_idx")
                    try:
                        cur.execute(index_sql)
                        cur.execute("RELEASE SAVEPOINT migr_idx")
                        logger.info("Индекс готов: %s", index_sql.split(" ON ")[-1])
                    except Exception as exc:
                        cur.execute("ROLLBACK TO SAVEPOINT migr_idx")
                        logger.warning("Индекс не создан (%s): %s", index_sql, exc)
        logger.info("База данных PostgreSQL готова")
    except Exception as exc:
        logger.exception("КРИТИЧЕСКАЯ ошибка init_db: %s", exc)
        alert_admin_error("Инициализация базы", exc)
        raise


# ==========================================================
#                    2. УТИЛИТЫ
# ==========================================================

def esc(text) -> str:
    return html.escape(str(text if text is not None else ""))


def _valid_salon_timezone_name(name: str) -> bool:
    try:
        ZoneInfo((name or "").strip())
        return True
    except (ZoneInfoNotFoundError, TypeError, ValueError):
        return False


def _set_active_timezone(name: str) -> bool:
    global _ACTIVE_TZ_NAME, _ACTIVE_TZ, LOCAL_TZ, TZ_NAME, BOT_TIMEZONE
    name = (name or "").strip()
    if not _valid_salon_timezone_name(name):
        return False
    zone = ZoneInfo(name)
    with _SALON_TZ_LOCK:
        _ACTIVE_TZ_NAME = name
        _ACTIVE_TZ = zone
        LOCAL_TZ = zone
        TZ_NAME = name
        BOT_TIMEZONE = name
    return True


def salon_tz_name() -> str:
    return _ACTIVE_TZ_NAME


def salon_tz():
    return _ACTIVE_TZ


def reset_salon_tz_cache() -> None:
    """Совместимость с прежним API: активная зона хранится в процессе."""
    return None


def _localize_in_zone(value: datetime, tz_name: str) -> datetime:
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, TypeError, ValueError):
        tz = ZoneInfo(DEFAULT_TIMEZONE)
    if value.tzinfo is not None:
        return value.astimezone(tz)
    candidate = value.replace(tzinfo=tz, fold=0)
    normalized = candidate.astimezone(timezone.utc).astimezone(tz).replace(tzinfo=None)
    if normalized != value:
        candidate = normalized.replace(tzinfo=tz)
    return candidate


def localize_salon(value: datetime) -> datetime:
    return _localize_in_zone(value, salon_tz_name())


def _reschedule_future_reminders_in_tx(cur, tz_name: str, now_utc: datetime) -> int:
    """Пересоздаёт только будущие ожидающие напоминания по слотам в новой зоне."""
    zone = ZoneInfo(tz_name)
    threshold = now_utc.astimezone(zone).replace(tzinfo=None)
    cur.execute("""
        SELECT s.id, s.client_id, s.date, s.time, sv.name AS service_name
        FROM slots s
        JOIN services sv ON sv.id = s.service_id
        WHERE s.is_booked = 1 AND s.client_id IS NOT NULL
          AND (s.date || ' ' || s.time)::timestamp >= %s
        ORDER BY s.id
        FOR UPDATE OF s
    """, (threshold,))
    slots = cur.fetchall() or []
    rescheduled = 0
    for slot in slots:
        try:
            moment = datetime.strptime(
                f"{slot['date']} {slot['time']}", "%Y-%m-%d %H:%M"
            )
        except (TypeError, ValueError):
            continue
        visit_aware = _localize_in_zone(moment, tz_name)
        visit_utc = visit_aware.astimezone(timezone.utc)
        text = f"У вас запись на {esc(slot['service_name'] or 'услуга')} к {esc(MASTER_NAME)}"
        cur.execute(
            "SELECT id, kind FROM reminders "
            "WHERE slot_id = %s AND is_sent = 0 ORDER BY id FOR UPDATE",
            (slot["id"],),
        )
        pending = cur.fetchall() or []
        by_kind = {}
        for item in pending:
            by_kind.setdefault(item.get("kind"), []).append(item["id"])
        for kind, delta in (("confirm", timedelta(hours=24)),
                            ("nudge", timedelta(hours=3))):
            ids = by_kind.get(kind, [])
            when_utc = visit_utc - delta
            if when_utc <= now_utc:
                # Старое время в прежней зоне уже неактуально: не отправляем.
                for rid in ids:
                    cur.execute(
                        "UPDATE reminders SET is_sent = 1 "
                        "WHERE id = %s AND is_sent = 0", (rid,)
                    )
                continue
            when_local = when_utc.astimezone(zone).strftime("%Y-%m-%d %H:%M")
            if ids:
                cur.execute(
                    "UPDATE reminders SET user_id = %s, text = %s, remind_time = %s "
                    "WHERE id = %s AND is_sent = 0",
                    (slot["client_id"], text, when_local, ids[0]),
                )
                for extra in ids[1:]:
                    cur.execute(
                        "UPDATE reminders SET is_sent = 1 "
                        "WHERE id = %s AND is_sent = 0", (extra,)
                    )
                rescheduled += 1
            else:
                cur.execute(
                    "INSERT INTO reminders (user_id, text, remind_time, slot_id, kind) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (slot["client_id"], text, when_local, slot["id"], kind),
                )
                rescheduled += 1
    return rescheduled


def _confirm_salon_timezone(new_tz: str) -> dict:
    """Атомарно меняет IANA-зону в config и пересоздаёт будущие напоминания."""
    new_tz = (new_tz or "").strip()
    if not _valid_salon_timezone_name(new_tz):
        return {"ok": False, "error": "invalid_timezone"}
    lock_conn = None
    locked = False
    old_tz = salon_tz_name()
    try:
        lock_conn = _connect_db()
        lock_conn.autocommit = False
        with lock_conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT pg_try_advisory_lock(%s) AS locked",
                (REMINDERS_ADVISORY_LOCK_KEY,),
            )
            lock_row = cur.fetchone()
            if not (lock_row and lock_row["locked"]):
                lock_conn.rollback()
                return {"ok": False, "error": "notification_lock_busy"}
            locked = True
            cur.execute(
                "SELECT value FROM config WHERE key = %s", (SALON_TZ_KEY,)
            )
            row = cur.fetchone()
            raw_old = str((row or {}).get("value") or "").strip()
            if raw_old and _valid_salon_timezone_name(raw_old):
                old_tz = raw_old
            cur.execute("""
                INSERT INTO config (key, value) VALUES (%s, %s)
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
            """, (SALON_TZ_KEY, new_tz))
            rescheduled = 0
            if old_tz != new_tz:
                rescheduled = _reschedule_future_reminders_in_tx(
                    cur, new_tz, datetime.now(timezone.utc)
                )
        lock_conn.commit()
        _set_active_timezone(new_tz)
        return {
            "ok": True,
            "timezone_changed": old_tz != new_tz,
            "reminders_rescheduled": rescheduled,
        }
    except Exception as exc:
        if lock_conn is not None:
            try:
                lock_conn.rollback()
            except Exception:
                pass
        logger.exception("Не удалось атомарно изменить часовой пояс: %s", exc)
        return {"ok": False, "error": "confirmation_failed"}
    finally:
        if lock_conn is not None:
            try:
                if locked:
                    with lock_conn.cursor() as unlock_cur:
                        unlock_cur.execute(
                            "SELECT pg_advisory_unlock(%s)",
                            (REMINDERS_ADVISORY_LOCK_KEY,),
                        )
                    lock_conn.commit()
            except Exception as exc:
                logger.warning("Не удалось снять advisory lock смены TZ: %s", exc)
            finally:
                try:
                    lock_conn.close()
                except Exception:
                    pass


def set_salon_timezone(name: str) -> bool:
    """Служебная функция владельца MAISON ÉLAN: ручная смена IANA-зоны."""
    name = (name or "").strip()
    if not _valid_salon_timezone_name(name):
        return False
    return bool(_confirm_salon_timezone(name).get("ok"))


def sync_salon_timezone_from_env() -> None:
    """Загружает сохранённую зону или применяет BOT_TIMEZONE конкретного бота.

    Не блокирует запуск и не требует подтверждения мастера: при ошибке БД
    остаётся активная зона процесса (env/Europe/Moscow или сохранённая ранее).
    """
    raw = (os.getenv("BOT_TIMEZONE") or "").strip()
    try:
        if raw and _valid_salon_timezone_name(raw):
            row = q_one(
                "SELECT value FROM config WHERE key = %s", (SALON_TZ_KEY,)
            )
            stored = str((row or {}).get("value") or "").strip()
            if stored != raw:
                result = _confirm_salon_timezone(raw)
                if not result.get("ok"):
                    logger.warning(
                        "Смена BOT_TIMEZONE=%s не применена: %s",
                        raw, result.get("error"),
                    )
            else:
                _set_active_timezone(raw)
        elif not raw:
            row = q_one(
                "SELECT value FROM config WHERE key = %s", (SALON_TZ_KEY,)
            )
            stored = str((row or {}).get("value") or "").strip()
            if stored and _valid_salon_timezone_name(stored):
                _set_active_timezone(stored)
    except Exception as exc:
        logger.warning("Не удалось синхронизировать часовой пояс при запуске: %s", exc)


def now_local() -> datetime:
    return datetime.now(salon_tz())


def today_str() -> str:
    return now_local().strftime("%Y-%m-%d")


def time_str() -> str:
    return now_local().strftime("%H:%M")


def hm_to_min(hm) -> int:
    parts = str(hm or "0:0").split(":")
    return int(parts[0]) * 60 + int(parts[1])


def fmt_date(date_iso: str) -> str:
    try:
        d = datetime.strptime(date_iso, "%Y-%m-%d")
        return f"{d.strftime('%d.%m.%Y')} ({WEEKDAYS[d.weekday()]})"
    except Exception:
        return str(date_iso)


def fmt_date_short(date_iso: str) -> str:
    try:
        d = datetime.strptime(date_iso, "%Y-%m-%d")
        return f"{d.strftime('%d.%m')} {WEEKDAYS[d.weekday()]}"
    except Exception:
        return str(date_iso)


def fmt_price(value) -> str:
    try:
        amount = int(value or 0)
    except (TypeError, ValueError):
        amount = 0
    return f"{amount:,}".replace(",", " ") + " ₽"


def plural_ru(n, one: str, few: str, many: str) -> str:
    try:
        n = abs(int(n))
    except (TypeError, ValueError):
        n = 0
    tail = n % 100
    if 11 <= tail <= 14:
        return many
    tail %= 10
    if tail == 1:
        return one
    if 2 <= tail <= 4:
        return few
    return many


def btn_text(value, limit: int = 60) -> str:
    return str(value or "").replace("\n", " ").replace("\r", " ").strip()[:limit]


def booking_status(date_iso: str, time_hm: str) -> str:
    try:
        moment = datetime.strptime(f"{date_iso} {time_hm}", "%Y-%m-%d %H:%M")
        delta = moment - now_local().replace(tzinfo=None)
        if timedelta(0) <= delta <= timedelta(hours=24):
            return "⏳ Скоро"
    except (TypeError, ValueError):
        pass
    return "✅ Подтверждена"


def days_left_text(date_iso: str) -> str:
    try:
        moment = datetime.strptime(date_iso, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return ""
    delta = (moment - now_local().date()).days
    if delta == 0:
        return "сегодня"
    if delta == 1:
        return "завтра"
    if delta < 0:
        return ""
    if 10 <= delta % 100 <= 20:
        word = "дней"
    elif delta % 10 == 1:
        word = "день"
    elif 2 <= delta % 10 <= 4:
        word = "дня"
    else:
        word = "дней"
    return f"через {delta} {word}"


MOVE_CUTOFF_HOURS = 2


def slot_is_past(date_iso: str, time_hm: str) -> bool:
    try:
        moment = datetime.strptime(f"{date_iso} {time_hm}", "%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return False
    return moment <= now_local().replace(tzinfo=None)


def can_move(slot) -> bool:
    """Перенос разрешён, пока до записи остаётся не меньше 2 часов."""
    try:
        moment = datetime.strptime(f"{slot['date']} {slot['time']}", "%Y-%m-%d %H:%M")
    except (KeyError, TypeError, ValueError):
        return False
    return now_local().replace(tzinfo=None) <= moment - timedelta(hours=MOVE_CUTOFF_HOURS)


def date_button_label(date_iso: str, count: int) -> str:
    try:
        d = datetime.strptime(date_iso, "%Y-%m-%d")
    except (TypeError, ValueError):
        return f"{date_iso} · {count}"
    tomorrow = (now_local() + timedelta(days=1)).strftime("%Y-%m-%d")
    if date_iso == today_str():
        prefix = "Сегодня"
    elif date_iso == tomorrow:
        prefix = "Завтра"
    else:
        prefix = f"{WEEKDAYS[d.weekday()]}, {d.strftime('%d.%m')}"
    return f"{prefix} · {count}"


def parse_date_input(text: str):
    raw = (text or "").strip().lower().replace("/", ".")
    today = now_local().date()
    if raw in ("сегодня", "today"):
        return today.isoformat()
    if raw in ("завтра", "tomorrow"):
        return (today + timedelta(days=1)).isoformat()
    if raw in ("послезавтра",):
        return (today + timedelta(days=2)).isoformat()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d.%m.%y", "%d.%m"):
        try:
            parsed = datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
        if fmt == "%d.%m":
            parsed = parsed.replace(year=today.year)
            if parsed < today:
                parsed = parsed.replace(year=today.year + 1)
        return parsed.isoformat()
    return None


def parse_times_input(text: str):
    parts = [p for p in re.split(r"[,;\s]+", (text or "").strip()) if p]
    good, bad = [], []
    for part in parts:
        candidate = part.replace(".", ":").replace("-", ":")
        try:
            good.append(datetime.strptime(candidate, "%H:%M").strftime("%H:%M"))
        except ValueError:
            bad.append(part)
    unique = list(dict.fromkeys(good))
    return unique, bad


MAX_GEN_SLOTS = 400


def norm_time(part: str):
    p = (part or "").strip().replace(".", ":")
    if p.isdigit():
        p = f"{int(p):02d}:00" if len(p) <= 2 else p
    try:
        return datetime.strptime(p, "%H:%M").strftime("%H:%M")
    except ValueError:
        return None


def parse_hours_range(text: str):
    raw = (text or "").strip().lower().replace(" ", "")
    for dash in ("—", "–", "..", "до"):
        raw = raw.replace(dash, "-")
    parts = [p for p in raw.split("-") if p]
    if len(parts) != 2:
        return None
    start, end = norm_time(parts[0]), norm_time(parts[1])
    if not start or not end or start >= end:
        return None
    return start, end


def generate_slots(service_id: int, start_hm: str, end_hm: str,
                   break_min: int, days: int, only_weekdays: bool = False,
                   cur=None):
    """Создаёт свободные слоты. При передаче cur работает в открытой транзакции
    вызывающего кода и не перехватывает ошибки, чтобы возможен был rollback."""
    if cur is not None:
        cur.execute(
            "SELECT id, name, duration, price, break_min FROM services WHERE id = %s",
            (service_id,),
        )
        service = cur.fetchone()
    else:
        service = get_service(service_id)
    duration = int((service or {}).get("duration") or 0)
    if duration <= 0:
        return 0, 0, 0, False
    step_min = duration + max(0, int(break_min))
    t_start = datetime.strptime(start_hm, "%H:%M")
    t_end = datetime.strptime(end_hm, "%H:%M")
    today = now_local().date()
    now_hm = time_str()

    rows, days_used, capped = [], 0, False
    cursor_time = t_start
    for offset in range(days):
        day = today + timedelta(days=offset)
        if only_weekdays and day.weekday() >= 5:
            continue
        day_iso = day.isoformat()
        added_today = False
        times = []
        cursor_time = t_start
        while cursor_time + timedelta(minutes=duration) <= t_end:
            times.append(cursor_time.strftime("%H:%M"))
            cursor_time += timedelta(minutes=step_min)
        # Добавляем слот у конца рабочего дня только если он сохраняет
        # полный интервал duration + break после предыдущего слота.
        final_slot = t_end - timedelta(minutes=duration)
        if final_slot >= t_start:
            final_hm = final_slot.strftime("%H:%M")
            if final_hm not in times:
                last_start = (
                    datetime.strptime(times[-1], "%H:%M") if times else None
                )
                if last_start is None or final_slot >= last_start + timedelta(minutes=step_min):
                    times.append(final_hm)
        for hm in times:
            if day == today and hm <= now_hm:
                continue
            if len(rows) >= MAX_GEN_SLOTS:
                capped = True
                break
            rows.append((service_id, day_iso, hm))
            added_today = True
        if added_today:
            days_used += 1
        if capped:
            break

    if not rows:
        return 0, 0, 0, capped

    dates = sorted({r[1] for r in rows})
    marks = ",".join(["%s"] * len(dates))
    slot_length = max(0, duration) + max(0, int(break_min))

    def _date_key(value):
        return value.isoformat() if hasattr(value, "isoformat") else str(value)

    def _filter_overlaps(candidates, booked_rows):
        busy_by_date = {}
        for booked in booked_rows or []:
            busy_by_date.setdefault(_date_key(booked["date"]), []).append(booked)
        filtered = []
        for candidate in candidates:
            windows = _windows_for(
                busy_by_date.get(_date_key(candidate[1]), []), slot_length
            )
            if _time_free(candidate[2], slot_length, windows):
                filtered.append(candidate)
        return filtered

    if cur is not None:
        cur.execute(
            f"SELECT date, time FROM slots WHERE service_id = %s AND date IN ({marks})",
            (service_id, *dates),
        )
        existing = {
            (_date_key(r["date"]), r["time"]) for r in (cur.fetchall() or [])
        }
        cur.execute(
            f"SELECT s.date, s.time, sv.duration, sv.break_min "
            f"FROM slots s JOIN services sv ON sv.id = s.service_id "
            f"WHERE s.is_booked = 1 AND s.date IN ({marks})",
            tuple(dates),
        )
        booked_rows = cur.fetchall() or []
        candidates = [r for r in rows if (_date_key(r[1]), r[2]) not in existing]
        fresh = _filter_overlaps(candidates, booked_rows)
        skipped = len(rows) - len(fresh)
        if fresh:
            cur.executemany(
                "INSERT INTO slots (service_id, date, time, is_booked) VALUES (%s,%s,%s,0) "
                "ON CONFLICT DO NOTHING",
                fresh,
            )
        logger.info("Генерация: сервис=%s длительность=%s перерыв=%s создано=%s пропущено=%s",
                    service_id, duration, break_min, len(fresh), skipped)
        return len(fresh), skipped, days_used, capped

    existing = {
        (_date_key(r["date"]), r["time"])
        for r in q_all(f"SELECT date, time FROM slots WHERE service_id = %s AND date IN ({marks})",
                       (service_id, *dates))
    }
    booked_rows = q_all(
        f"SELECT s.date, s.time, sv.duration, sv.break_min "
        f"FROM slots s JOIN services sv ON sv.id = s.service_id "
        f"WHERE s.is_booked = 1 AND s.date IN ({marks})",
        tuple(dates),
    )
    candidates = [r for r in rows if (_date_key(r[1]), r[2]) not in existing]
    fresh = _filter_overlaps(candidates, booked_rows)
    skipped = len(rows) - len(fresh)
    if not fresh:
        return 0, skipped, days_used, capped
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    "INSERT INTO slots (service_id, date, time, is_booked) VALUES (%s,%s,%s,0) "
                    "ON CONFLICT DO NOTHING",
                    fresh,
                )
        logger.info("Генерация: сервис=%s длительность=%s перерыв=%s создано=%s пропущено=%s",
                    service_id, duration, break_min, len(fresh), skipped)
        return len(fresh), skipped, days_used, capped
    except Exception as exc:
        logger.exception("Ошибка генерации слотов: %s", exc)
        return 0, skipped, days_used, capped


def is_admin(user_id: int) -> bool:
    return ADMIN_ID != 0 and user_id == ADMIN_ID


def safe_send(chat_id: int, text: str, reply_markup=None):
    try:
        if len(text) <= MAX_MSG_LEN:
            return bot.send_message(chat_id, text, reply_markup=reply_markup)
        chunks, buf = [], ""
        for line in text.split("\n"):
            if len(buf) + len(line) + 1 > MAX_MSG_LEN:
                chunks.append(buf)
                buf = ""
            buf += line + "\n"
        if buf:
            chunks.append(buf)
        last = None
        for i, chunk in enumerate(chunks):
            last = bot.send_message(chat_id, chunk, reply_markup=reply_markup if i == len(chunks) - 1 else None)
        return last
    except Exception as exc:
        logger.error("Не удалось отправить сообщение в %s: %s", chat_id, exc)
        return None


_screens = {}
_photo_screens = {}
_cover_messages = {}
_portfolio_messages = {}
_user_inputs = {}
_question_prompts = {}
_faq_extra_messages = {}
_portfolio_upload_pending = {}


def _message_id(value):
    if value is None:
        return None
    if hasattr(value, "message_id"):
        value = value.message_id
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _track_id(store: dict, chat_id: int, value) -> None:
    message_id = _message_id(value)
    if not message_id:
        return
    ids = store.setdefault(chat_id, [])
    if message_id not in ids:
        ids.append(message_id)


def _pop_id(store: dict, chat_id: int):
    value = store.pop(chat_id, None)
    return _message_id(value)


def _pop_ids(store: dict, chat_id: int):
    """Извлекает все ID из хранилища, поддерживая одиночные ID и списки."""
    value = store.pop(chat_id, None)
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [mid for item in value if (mid := _message_id(item))]
    mid = _message_id(value)
    return [mid] if mid else []


def _safe_delete(chat_id: int, message_id) -> None:
    message_id = _message_id(message_id)
    if not message_id:
        return
    try:
        bot.delete_message(chat_id, message_id)
    except Exception as exc:
        logger.debug("Не удалось удалить сообщение %s в %s: %s", message_id, chat_id, exc)


def _screen_id(chat_id: int):
    """Текущий экран чата. Поднимается из базы после перезапуска бота."""
    if chat_id in _screens:
        return _screens[chat_id]
    row = q_one("SELECT message_id, is_photo FROM chat_screens WHERE chat_id = %s", (chat_id,))
    if not row:
        return None
    _screens[chat_id] = row["message_id"]
    if row["is_photo"]:
        _photo_screens[chat_id] = row["message_id"]
    return row["message_id"]


def _screen_is_photo(chat_id: int) -> bool:
    mid = _screen_id(chat_id)
    return bool(mid) and _photo_screens.get(chat_id) == mid


def _screen_clear(chat_id: int):
    mid = _screen_id(chat_id)
    _screens.pop(chat_id, None)
    _photo_screens.pop(chat_id, None)
    q_exec("DELETE FROM chat_screens WHERE chat_id = %s", (chat_id,))
    return mid


def _remember_id(chat_id: int, message_id, photo: bool = False) -> None:
    mid = _message_id(message_id)
    if not mid:
        return
    _screens[chat_id] = mid
    if photo:
        _photo_screens[chat_id] = mid
    else:
        _photo_screens.pop(chat_id, None)
    q_exec("""
        INSERT INTO chat_screens (chat_id, message_id, is_photo, updated_at)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (chat_id) DO UPDATE
        SET message_id = excluded.message_id,
            is_photo = excluded.is_photo,
            updated_at = excluded.updated_at
    """, (chat_id, mid, bool(photo), now_local().strftime("%Y-%m-%d %H:%M")))


def _drop_prompt(chat_id: int, message_id) -> None:
    """Удаляет приглашение, если его не перепишет send_screen."""
    mid = _message_id(message_id)
    if not mid or _message_id(_screen_id(chat_id)) == mid:
        return
    _safe_delete(chat_id, mid)


def _delete_ids(chat_id: int, ids) -> None:
    seen = set()
    for value in ids:
        message_id = _message_id(value)
        if not message_id or message_id in seen:
            continue
        seen.add(message_id)
        _safe_delete(chat_id, message_id)


def _delete_user_inputs(chat_id: int) -> None:
    _delete_ids(chat_id, _user_inputs.pop(chat_id, []))


def _drop_tap(message) -> None:
    """Убирает нажатие кнопки нижнего меню из чата (в приватном чате — до 48 часов)."""
    chat = getattr(message, "chat", None)
    if chat is None or getattr(chat, "type", "private") != "private":
        return
    _safe_delete(chat.id, getattr(message, "message_id", None))


def _drop_input(message) -> None:
    """Убирает ввод клиента или мастера из чата (только приватный чат)."""
    chat = getattr(message, "chat", None)
    if chat is None or getattr(chat, "type", "private") != "private":
        return
    _safe_delete(chat.id, getattr(message, "message_id", None))


def _drop_question_prompt(chat_id: int) -> None:
    """Убирает все приглашения написать вопрос, если клиент ушёл в другой раздел."""
    _delete_ids(chat_id, _pop_ids(_question_prompts, chat_id))


def _clear_active(chat_id: int) -> None:
    _cancel_portfolio_upload(chat_id)
    ids = []
    ids.extend(_user_inputs.pop(chat_id, []))
    ids.extend(_portfolio_messages.pop(chat_id, []))
    ids.extend(_pop_ids(_cover_messages, chat_id))
    ids.extend(_pop_ids(_question_prompts, chat_id))
    ids.extend(_pop_ids(_faq_extra_messages, chat_id))
    ids.append(_screen_clear(chat_id))
    _delete_ids(chat_id, ids)


def _cleanup_question(chat_id: int, keep_message_id, extra_user_message_id=None) -> None:
    ids = list(_user_inputs.pop(chat_id, []))
    if extra_user_message_id:
        ids.append(extra_user_message_id)
    ids.extend(_pop_ids(_question_prompts, chat_id))
    old_screen = _screen_clear(chat_id)
    keep = _message_id(keep_message_id)
    if old_screen and _message_id(old_screen) != keep:
        ids.append(old_screen)
    if keep:
        _remember_id(chat_id, keep)
    _delete_ids(chat_id, ids)


def _remember_screen(chat_id: int, message, photo: bool = False) -> None:
    if message is None:
        return
    _remember_id(chat_id, getattr(message, "message_id", None), photo)


def send_screen(chat_id: int, text: str, reply_markup=None):
    _drop_question_prompt(chat_id)
    if isinstance(reply_markup, (types.ReplyKeyboardMarkup, types.ReplyKeyboardRemove, types.ForceReply)):
        old_id = _message_id(_screen_id(chat_id))
        message = safe_send(chat_id, text, reply_markup)
        if message and old_id and old_id != message.message_id:
            _safe_delete(chat_id, old_id)
        _remember_screen(chat_id, message)
        return message
    message_id = _message_id(_screen_id(chat_id))
    if message_id and _screen_is_photo(chat_id):
        _safe_delete(chat_id, message_id)
        _screen_clear(chat_id)
        message_id = None
    if message_id:
        try:
            message = bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                reply_markup=reply_markup,
            )
            _remember_screen(chat_id, message)
            return message
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                return None
            logger.debug("Не удалось изменить экран (%s), отправляю новое сообщение", exc)
    message = safe_send(chat_id, text, reply_markup)
    _remember_screen(chat_id, message)
    return message


def safe_edit(call, text: str, reply_markup=None):
    try:
        message = bot.edit_message_text(
            chat_id=call.message.chat.id,
            message_id=call.message.message_id,
            text=text,
            reply_markup=reply_markup,
        )
        _remember_screen(call.message.chat.id, message)
        return message
    except Exception as exc:
        if "message is not modified" in str(exc).lower():
            return None
        logger.debug("edit_message_text не удался (%s), отправляю новое сообщение", exc)
        chat_id = call.message.chat.id
        old_id = getattr(call.message, "message_id", None)
        _screen_id(chat_id)
        if old_id and _photo_screens.get(chat_id) == old_id:
            _safe_delete(chat_id, old_id)
            _screen_clear(chat_id)
        message = safe_send(chat_id, text, reply_markup)
        _remember_screen(chat_id, message)
        return message


def _call_screen(call, text: str, reply_markup=None):
    """Ответ на нажатие кнопки: картинку убираем, текстовый экран правим."""
    msg = getattr(call, "message", None)
    if msg is not None and (getattr(msg, "photo", None) or getattr(msg, "document", None)
                            or getattr(msg, "video", None)):
        chat_id = msg.chat.id
        _safe_delete(chat_id, msg.message_id)
        if _message_id(_screen_id(chat_id)) == _message_id(msg.message_id):
            _screen_clear(chat_id)
        return send_screen(chat_id, text, reply_markup)
    return safe_edit(call, text, reply_markup)


# ==========================================================
#                2.1. БАННЕРЫ ЗАПИСИ (Pillow)
# ==========================================================

BANNER_W = 900
_BANNER_BG = "#f6eddd"
_BANNER_CARD = "#fffdf7"
_BANNER_BORDER = "#e0cbaa"
_BANNER_INK = "#282320"
_BANNER_MUTED = "#73665c"
_BANNER_GOLD = "#b08a52"
_BANNER_GREEN = "#3f8f69"
_BANNER_GREEN_BG = "#eef6f0"
_BANNER_GREEN_BORDER = "#bcd9c6"
_BANNER_RULE = "#ecdfc9"


def _banner_font(name, size):
    if not PIL_OK:
        return None
    for base in (FONT_DIR, "/usr/share/fonts/truetype/dejavu"):
        path = os.path.join(base, name)
        if os.path.exists(path):
            try:
                font = ImageFont.truetype(path, size)
                if "Lora" in name:
                    try:
                        font.set_variation_by_name("Bold")
                    except Exception:
                        pass
                return font
            except Exception:
                continue
    if name.startswith("Lora"):
        return _banner_font("DejaVuSerif-Bold.ttf", size)
    return None


def _banner_tw(draw, text, font):
    box = draw.textbbox((0, 0), str(text), font=font)
    return box[2] - box[0]


def _banner_wrap(draw, text, font, max_w):
    lines, cur = [], ""
    for word in str(text).split():
        probe = (cur + " " + word).strip()
        if not cur or _banner_tw(draw, probe, font) <= max_w:
            cur = probe
        else:
            lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines


def _banner_canvas(height):
    img = Image.new("RGB", (BANNER_W, height), _BANNER_BG)
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([40, 40, BANNER_W - 40, height - 40], radius=44,
                           fill=_BANNER_CARD, outline=_BANNER_BORDER, width=2)
    return img, draw


def _banner_check(draw, cy, r=36):
    cx = BANNER_W // 2
    draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=_BANNER_GREEN_BG,
                 outline=_BANNER_GREEN_BORDER, width=2)
    draw.line([(cx - 15, cy + 1), (cx - 4, cy + 12), (cx + 16, cy - 12)],
              fill=_BANNER_GREEN, width=5, joint="curve")


def _banner_center(draw, text, font, y, fill=None):
    draw.text(((BANNER_W - _banner_tw(draw, text, font)) // 2, y),
              str(text), font=font, fill=fill or _BANNER_INK)


def _banner_rows(draw, y, rows, label_font, value_font, pad=64):
    for label, value in rows:
        draw.text((pad, y), str(label), font=label_font, fill=_BANNER_MUTED)
        draw.text((BANNER_W - pad - _banner_tw(draw, value, value_font), y),
                  str(value), font=value_font, fill=_BANNER_INK)
        y += 44
    return y


def _banner_bytes(img):
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    buf.name = "booking.png"
    return buf


def render_success_banner(master, service, date_line, price, code, name=""):
    if not PIL_OK:
        return None
    sub_f = _banner_font("DejaVuSans.ttf", 26)
    code_f = _banner_font("Lora-Bold.ttf", 30)
    if not (sub_f and code_f):
        return None

    name_clean = " ".join((name or "").split())
    if len(name_clean) > 24:
        cut = name_clean[:23]
        if " " in cut:
            cut = cut[:cut.rfind(" ")]
        name_clean = cut.rstrip() + "…"
    title = f"{name_clean}, всё готово!" if name_clean else "Готово! Ты записан(а)"

    measure = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    title_f = None
    for size in (40, 36, 32, 28, 26):
        font = _banner_font("Lora-Bold.ttf", size)
        if font and _banner_tw(measure, title, font) <= BANNER_W - 150:
            title_f = font
            break
    if not title_f:
        title_f = _banner_font("Lora-Bold.ttf", 26)
    if not title_f:
        return None

    img, draw = _banner_canvas(600)
    _banner_check(draw, 128)
    _banner_center(draw, title, title_f, 188)
    _banner_center(draw, f"к {master} · {service}", sub_f, 252, _BANNER_MUTED)
    draw.line([(90, 318), (BANNER_W - 90, 318)], fill=_BANNER_RULE, width=1)
    _banner_center(draw, date_line, sub_f, 350)
    _banner_center(draw, price, sub_f, 394)
    _banner_center(draw, code, code_f, 456)
    return _banner_bytes(img)


def render_reminder_banner(master, when, rows, note):
    if not PIL_OK:
        return None
    kick_f = _banner_font("DejaVuSans-Bold.ttf", 18)
    title_f = _banner_font("Lora-Bold.ttf", 32)
    text_f = _banner_font("DejaVuSans.ttf", 24)
    label_f = _banner_font("DejaVuSans.ttf", 24)
    value_f = _banner_font("DejaVuSans-Bold.ttf", 24)
    if not (kick_f and title_f and text_f and label_f and value_f):
        return None

    measure = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    title_lines = _banner_wrap(measure, f"{when} ждём тебя у {master}", title_f, BANNER_W - 128)
    text_lines = _banner_wrap(measure, "Если планы изменились — просто дай знать.", text_f, BANNER_W - 128)
    note_lines = _banner_wrap(measure, note, text_f, BANNER_W - 128)

    height = (84 + 26 + len(title_lines) * 42 + 8 + len(text_lines) * 34 + 16
              + 1 + 24 + len(rows) * 44 + 14 + len(note_lines) * 34 + 62)
    img, draw = _banner_canvas(height)

    draw.text((64, 84), "НАПОМИНАНИЕ", font=kick_f, fill=_BANNER_GOLD)
    y = 116
    for line in title_lines:
        draw.text((64, y), line, font=title_f, fill=_BANNER_INK)
        y += 42
    y += 4
    for line in text_lines:
        draw.text((64, y), line, font=text_f, fill=_BANNER_MUTED)
        y += 34
    y += 16
    draw.line([(64, y), (BANNER_W - 64, y)], fill=_BANNER_RULE, width=1)
    y += 24
    y = _banner_rows(draw, y, rows, label_f, value_f)
    y += 14
    for line in note_lines:
        draw.text((64, y), line, font=text_f, fill=_BANNER_MUTED)
        y += 34
    return _banner_bytes(img)


def send_banner(chat_id, image, caption, reply_markup=None):
    if not image:
        return None
    try:
        return bot.send_photo(chat_id, image, caption=caption,
                              reply_markup=reply_markup, parse_mode="HTML")
    except Exception as exc:
        logger.error("Не удалось отправить баннер: %s", exc)
        return None


def notify_admin(text: str, reply_markup=None) -> None:
    if ADMIN_ID:
        if reply_markup is None:
            reply_markup = admin_reply_menu()
        safe_send(ADMIN_ID, text, reply_markup)


_error_alert_times: dict = {}
_error_queue: list = []


_ERROR_HINTS = (
    ("Инициализация базы",
     "Бот не смог подготовить базу при запуске. Проверьте, что база доступна и пароль верный."),
    ("Бронирование слота",
     "Клиент не смог записаться, слот остался свободным. Проверьте базу и свободные места."),
    ("Кнопка:",
     "Клиент нажал кнопку, и действие не выполнилось. Напишите ему — он видел сбой."),
    ("Шаг:",
     "Клиент вводил данные, и бот их не принял. Ничего не сохранилось — попросите повторить."),
    ("Планировщик напоминаний",
     "Напоминания не ушли. Клиенты могут не узнать о записи — проверьте их вручную."),
    ("Веб-сервер",
     "Не отвечает проверка «бот жив». На записи это не влияет, но мониторинг может ругаться."),
    ("Проверка токена",
     "Telegram не принял токен бота. Бот не заработает, пока токен не заменят."),
    ("Polling",
     "Пропала связь с Telegram. Бот временно не отвечает; обычно восстанавливается сам."),
)

_EXC_HINTS = (
    ("Timeout", "не дождались ответа — медленная сеть или тяжёлый запрос"),
    ("Connection", "нет связи с внешним сервисом"),
    ("UndefinedColumn", "в базе нет нужного столбца — не прошла миграция"),
    ("UndefinedTable", "в базе нет нужной таблицы"),
    ("UniqueViolation", "запись с такими данными уже есть"),
    ("ForeignKeyViolation", "ссылка на запись, которой нет"),
    ("OperationalError", "база недоступна или запрос не выполнился"),
    ("KeyError", "в данных не оказалось нужного поля"),
    ("ValueError", "пришло неожиданное значение"),
    ("TypeError", "пришло значение не того типа"),
)


def _human_hint(context: str, exc: Exception = None) -> str:
    lines = []
    for prefix, hint in _ERROR_HINTS:
        if context.startswith(prefix):
            lines.append(hint)
            break
    if exc is not None:
        name = type(exc).__name__.lower()
        for key, hint in _EXC_HINTS:
            if key.lower() in name:
                lines.append(f"Причина: {hint}.")
                break
    return "\n".join(lines)


def _error_text(context: str, exc: Exception = None) -> str:
    detail = ""
    if exc is not None:
        detail = f"{type(exc).__name__}: {exc}"[:700]
        for secret in (TOKEN, DATABASE_URL):
            if secret:
                detail = detail.replace(secret, "***")
        detail = re.sub(r"(?i)(password|pwd)=\S+", r"\1=***", detail)
        detail = re.sub(r"postgres(?:ql)?://\S+", "postgres://***", detail)
    text = (f"⚠️ <b>Ошибка в боте</b>\n\n"
            f"🕒 {now_local().strftime('%d.%m.%Y %H:%M:%S')}\n"
            f"📍 {esc(context)}")
    hint = _human_hint(context, exc)
    if hint:
        text += "\n\n💡 " + esc(hint)
    if detail:
        text += f"\n\n<code>{esc(detail)}</code>"
    return text


def _send_alert(context: str, text: str, now_ts: float = None) -> None:
    now_ts = now_ts or time.time()
    _error_alert_times["__global__"] = now_ts
    _error_alert_times[context] = now_ts
    if len(_error_alert_times) > 200:
        _error_alert_times.clear()
        _error_alert_times["__global__"] = now_ts
        _error_alert_times[context] = now_ts
    safe_send(ADMIN_ID, text)


def alert_admin_error(context: str, exc: Exception = None) -> None:
    if not ADMIN_ID:
        return
    now_ts = time.time()
    if now_ts - _error_alert_times.get(context, 0) < 300:
        return
    text = _error_text(context, exc)
    if now_ts - _error_alert_times.get("__global__", 0) < 60:
        if not any(ctx == context for ctx, _ in _error_queue):
            _error_queue.append((context, text))
            logger.info("Алерт отложен до окна: %s", context)
        return
    _send_alert(context, text, now_ts)


def flush_error_queue() -> None:
    """Отправляет отложенные алерты, как только прошла минута."""
    while _error_queue and time.time() - _error_alert_times.get("__global__", 0) >= 60:
        context, text = _error_queue.pop(0)
        _send_alert(context, text)


# ==========================================================
#                3. FSM
# ==========================================================

user_states: dict = {}
STATE_LOCK = threading.Lock()


def set_state(user_id: int, step: str, **data) -> None:
    with STATE_LOCK:
        user_states[user_id] = {"step": step, "data": data}


def get_state(user_id: int):
    with STATE_LOCK:
        return user_states.get(user_id)


def clear_state(user_id: int) -> None:
    with STATE_LOCK:
        user_states.pop(user_id, None)


def _clear_pending_question_state(user_id: int) -> bool:
    with STATE_LOCK:
        state = user_states.get(user_id)
        if state and state.get("step") == "await_client_question":
            user_states.pop(user_id, None)
            return True
    return False


# ==========================================================
#           4. ПРОСМОТР ГЛАЗАМИ КЛИЕНТА
# ==========================================================

PREVIEW_LOCK = threading.Lock()
_preview_users: set = set()
PREVIEW_BACK_TEXT = "⬅️ Вернуться к управлению"


def is_preview(user_id: int) -> bool:
    with PREVIEW_LOCK:
        return user_id in _preview_users and is_admin(user_id)


def set_preview(user_id: int, enabled: bool) -> None:
    with PREVIEW_LOCK:
        if enabled and is_admin(user_id):
            _preview_users.add(user_id)
        else:
            _preview_users.discard(user_id)


def preview_exit_kb() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton(
        PREVIEW_BACK_TEXT, callback_data="preview:exit"))
    return kb


def add_preview_back(kb: types.InlineKeyboardMarkup) -> types.InlineKeyboardMarkup:
    kb.row(types.InlineKeyboardButton(
        PREVIEW_BACK_TEXT, callback_data="preview:exit"))
    return kb


def preview_result_kb() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    kb.row(types.InlineKeyboardButton(
        "⬅️ К просмотру", callback_data="preview:home"))
    kb.add(types.InlineKeyboardButton(
        PREVIEW_BACK_TEXT, callback_data="preview:exit"))
    return kb


def preview_client_reply_menu() -> types.ReplyKeyboardMarkup:
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    kb.row(BTN_BOOK)
    kb.row(BTN_PORTFOLIO, BTN_FAQ)
    kb.row(PREVIEW_BACK_TEXT)
    return kb


def preview_confirm_kb(slot_id: int) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton(
        "✅ Подтвердить", callback_data=f"conf:{slot_id}"))
    kb.row(types.InlineKeyboardButton(
        "◀️ К выбору времени", callback_data=f"chg:{slot_id}"))
    kb.add(types.InlineKeyboardButton(
        PREVIEW_BACK_TEXT, callback_data="preview:exit"))
    return kb


def clear_pending_steps(chat_id: int) -> None:
    try:
        bot.clear_step_handler_by_chat_id(chat_id)
    except Exception:
        pass


PORTFOLIO_UPLOAD_LOCK = threading.Lock()
_MENU_BUTTON_TEXTS = {
    BTN_BOOK, BTN_MY, BTN_CANCEL, BTN_ADMIN, BTN_PORTFOLIO, BTN_FAQ,
    PREVIEW_BACK_TEXT,
    "📅 Записи", "🗓 Расписание", "🧾 Услуги", "👥 Клиенты",
    "📊 Статистика", "⚙️ Ещё", "👁 Посмотреть глазами клиента",
}


def _cancel_portfolio_upload(chat_id: int) -> bool:
    """Завершает ожидание фото и удаляет только инструкцию этого процесса."""
    with PORTFOLIO_UPLOAD_LOCK:
        pending = _portfolio_upload_pending.pop(chat_id, None)
    if not pending:
        return False
    instruction_id = pending.get("instruction_id")
    if instruction_id:
        _safe_delete(chat_id, instruction_id)
    return True


def _has_portfolio_upload(chat_id: int, user_id: int = None) -> bool:
    with PORTFOLIO_UPLOAD_LOCK:
        pending = _portfolio_upload_pending.get(chat_id)
        if not pending:
            return False
        if user_id is not None and pending.get("user_id") != user_id:
            return False
        return True


def preview_admin_denied(chat_id: int, user_id: int) -> bool:
    if not is_preview(user_id):
        return False
    send_screen(
        chat_id,
        "👁 <b>Режим просмотра</b>\n\n"
        "Для выполнения действия вернитесь к управлению.",
        preview_exit_kb(),
    )
    return True


def preview_callback_denied(call, user_id: int) -> bool:
    if not is_preview(user_id):
        return False
    safe_edit(
        call,
        "👁 <b>Режим просмотра</b>\n\n"
        "Для выполнения действия вернитесь к управлению.",
        preview_exit_kb(),
    )
    return True


def preview_callback_allowed(data: str) -> bool:
    """Callbacks that are strictly read-only/navigation within client preview."""
    if data in {
        "start:book", "start:portfolio", "faq_start", "faq_list",
        "back:services", "back_to_main", "abort",
    }:
        return True
    return data.startswith((
        "svc:", "dts:", "day:", "busy:", "slot:", "skip:",
        "conf:", "bname:", "chg:", "port:", "faq_open:", "faq_close:",
    ))


# ==========================================================
#                    4. КЛАВИАТУРЫ
# ==========================================================

def admin_reply_menu() -> types.ReplyKeyboardMarkup:
    """Постоянная клавиатура мастера с теми же разделами, что и админ-панель."""
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2, is_persistent=True)
    kb.row("📅 Записи", "🗓 Расписание")
    kb.row("🧾 Услуги", "👥 Клиенты")
    kb.row("📊 Статистика", "⚙️ Ещё")
    kb.row("👁 Посмотреть глазами клиента")
    return kb


def main_menu(user_id: int):
    if is_admin(user_id):
        return admin_reply_menu()
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    kb.row(BTN_BOOK)
    kb.row(BTN_MY, BTN_PORTFOLIO)
    kb.row(BTN_FAQ)
    return kb


def services_kb(prefix: str) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    rows = q_all("SELECT id, name, duration, price FROM services ORDER BY id")
    for row in rows:
        name = btn_text(row["name"], 40)
        kb.add(types.InlineKeyboardButton(
            text=f"{name} · {fmt_price(row['price'])}",
            callback_data=f"{prefix}:{row['id']}",
        ))
    return kb


def admin_menu_kb() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.row(
        types.InlineKeyboardButton("📅 Записи", callback_data="adm:bookings"),
        types.InlineKeyboardButton("🗓 Расписание", callback_data="adm:schedule"),
    )
    kb.row(
        types.InlineKeyboardButton("🧾 Услуги", callback_data="adm:services"),
        types.InlineKeyboardButton("👥 Клиенты", callback_data="adm:clients"),
    )
    kb.row(
        types.InlineKeyboardButton("📊 Статистика", callback_data="adm:stats"),
        types.InlineKeyboardButton("⚙️ Ещё", callback_data="adm:more"),
    )
    kb.row(types.InlineKeyboardButton(
        "👁 Посмотреть глазами клиента", callback_data="preview:enter"))
    return kb


def send_admin_panel(chat_id: int) -> None:
    send_screen(
        chat_id,
        "⚙️ <b>Панель управления</b>\n\nВыбери раздел на клавиатуре ниже.",
        admin_reply_menu(),
    )


def admin_bookings_kb() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.row(
        types.InlineKeyboardButton("📆 На сегодня", callback_data="adm:today"),
        types.InlineKeyboardButton("📚 Все записи", callback_data="adm:all"),
    )
    kb.row(types.InlineKeyboardButton("🕳 Свободные слоты", callback_data="adm:free"))
    kb.row(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:menu"))
    return kb


def admin_schedule_kb() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.row(
        types.InlineKeyboardButton("➕ Добавить слот", callback_data="adm:add_slot"),
        types.InlineKeyboardButton("🗑 Удалить слот", callback_data="adm:delslot"),
    )
    kb.row(
        types.InlineKeyboardButton("📅 На неделю", callback_data="adm:gen_week"),
        types.InlineKeyboardButton("🗑 Удалить день", callback_data="adm:deld"),
    )
    kb.row(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:menu"))
    return kb


def admin_services_kb() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.row(
        types.InlineKeyboardButton("➕ Добавить", callback_data="adm:add_service"),
        types.InlineKeyboardButton("❌ Удалить", callback_data="adm:del_service"),
    )
    kb.row(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:menu"))
    return kb


def admin_more_kb() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.row(
        types.InlineKeyboardButton("📁 Портфолио", callback_data="adm:portfolio"),
        types.InlineKeyboardButton("📖 Команды", callback_data="adm:commands"),
    )
    kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:menu"))
    return kb


def admin_commands_kb() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.row(
        types.InlineKeyboardButton("📢 Рассылка", callback_data="adm:broadcast"),
        types.InlineKeyboardButton("🔎 Поиск по ID", callback_data="adm:find_id"),
    )
    kb.row(
        types.InlineKeyboardButton("❓ Вопросы клиентов", callback_data="adm:questions"),
        types.InlineKeyboardButton("✏️ Редактировать FAQ", callback_data="adm:edit_faq"),
    )
    kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:more"))
    return kb


def show_services_screen(chat_id: int, user_id: int) -> None:
    _clear_active(chat_id)
    kb = services_kb("svc")
    if not kb.keyboard:
        markup = preview_exit_kb() if is_preview(user_id) else main_menu(user_id)
        send_screen(chat_id, "Пока нет доступных услуг. Загляни чуть позже.", markup)
        return
    if is_preview(user_id):
        add_preview_back(kb)
    else:
        kb.row(types.InlineKeyboardButton("◀️ В меню", callback_data="back_to_main"))
    send_screen(
        chat_id,
        "Шаг 1 из 6\n\n💅 <b>Выбери услугу</b>\nПокажу свободное время и цену.",
        kb,
    )


def bookings_view(user_id: int):
    rows = my_bookings(user_id)
    if not rows:
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("📅 Записаться", callback_data="start:book"))
        kb.add(types.InlineKeyboardButton("🏠 В меню", callback_data="back_to_main"))
        return (
            "📋 <b>Мои записи</b>\n\n"
            "Пока пусто. Выбери время для себя — это займёт меньше минуты.",
            kb,
        )

    lines = ["📋 <b>Мои записи</b>", f"Активных: <b>{len(rows)}</b>"]
    kb = types.InlineKeyboardMarkup()
    for row in rows:
        service = esc(row["service_name"] or "услуга")
        left = days_left_text(row["date"])
        status = booking_status(row["date"], row["time"])
        lines.append("")
        lines.append(f"💅 <b>{service}</b> · {fmt_price(row['price'])}")
        lines.append(f"📅 {fmt_date(row['date'])} · {esc(row['time'])}")
        lines.append(f"{status} · {left}" if left else status)
        if not can_move(row):
            lines.append("Перенос закрыт: до записи меньше 2 часов")
        lines.append(f"📍 {esc(STUDIO_ADDRESS)}")
        lines.append(f"🔖 Код записи AB-{int(row['id']):04d}")
        nav = []
        if can_move(row):
            nav.append(types.InlineKeyboardButton(
                "🕒 Перенести", callback_data=f"mv:{row['id']}"))
        nav.append(types.InlineKeyboardButton(
            "❌ Отменить", callback_data=f"cxl:{row['id']}"))
        kb.row(*nav)
    kb.row(
        types.InlineKeyboardButton("➕ Записаться ещё", callback_data="start:book"),
        types.InlineKeyboardButton("🏠 В меню", callback_data="back_to_main"),
    )
    return "\n".join(lines).strip(), kb


def show_my_bookings(chat_id: int, user_id: int, call=None) -> None:
    _clear_active(chat_id)
    try:
        text, kb = bookings_view(user_id)
    except DatabaseError as exc:
        logger.exception("Не удалось загрузить записи клиента %s: %s", user_id, exc)
        alert_admin_error("Чтение записей клиента", exc)
        send_screen(
            chat_id,
            "⚠️ Не удалось загрузить ваши записи. Попробуйте ещё раз чуть позже.",
            main_menu(user_id),
        )
        return
    send_screen(chat_id, text, kb)


def calendar_link(slot) -> str:
    title = f"Запись: {slot['service_name'] or 'услуга'}"
    try:
        start_dt = datetime.strptime(f"{slot['date']} {slot['time']}", "%Y-%m-%d %H:%M")
        duration = int(slot["duration"] or 60)
    except (TypeError, ValueError):
        return "https://calendar.google.com/calendar/render"
    end_dt = start_dt + timedelta(minutes=duration)
    dates = f"{start_dt.strftime('%Y%m%dT%H%M%S')}/{end_dt.strftime('%Y%m%dT%H%M%S')}"
    return (
        "https://calendar.google.com/calendar/render?action=TEMPLATE"
        f"&text={urllib.parse.quote(title)}&dates={dates}"
        f"&ctz={urllib.parse.quote(salon_tz_name())}"
    )


# ==========================================================
#              5. ЗАПРОСЫ К БД
# ==========================================================

def get_service(service_id: int):
    return q_one_checked(
        "SELECT id, name, duration, price, break_min FROM services WHERE id = %s",
        (service_id,),
    )


_SLOT_LOAD_ERROR = object()


def get_slot(slot_id: int):
    return q_one_checked("""
        SELECT s.id, s.service_id, s.date, s.time, s.is_booked, s.client_id, s.client_name,
               s.client_confirmed,
               sv.name AS service_name, sv.price AS price, sv.duration AS duration
        FROM slots s
        LEFT JOIN services sv ON sv.id = s.service_id
        WHERE s.id = %s
    """, (slot_id,))


def _load_slot_for_callback(call, slot_id: int, user_id=None):
    try:
        return get_slot(slot_id)
    except DatabaseError as exc:
        logger.exception("Не удалось прочитать слот %s: %s", slot_id, exc)
        alert_admin_error("Чтение слота", exc)
        markup = main_menu(user_id) if user_id is not None else None
        safe_edit(call, "⚠️ Не удалось загрузить данные о времени. Попробуйте ещё раз чуть позже.", markup)
        return _SLOT_LOAD_ERROR


def _windows_for(rows, length: int = 0) -> list:
    windows = []
    for row in rows:
        start = hm_to_min(row["time"])
        duration = row.get("duration") if hasattr(row, "get") else None
        break_min = row.get("break_min") if hasattr(row, "get") else None
        if duration is None:
            slot_length = length
        else:
            slot_length = max(0, int(duration or 0)) + max(0, int(break_min or 0))
            if slot_length <= 0:
                slot_length = length
        windows.append((start, start + slot_length))
    return windows


def admin_free_slots(limit: int = 40) -> list:
    """Свободные будущие слоты для мастера с учётом реальных записей и их длительности."""
    today = today_str()
    now_hm = time_str()
    candidates = q_all_checked("""
        SELECT s.id, s.date, s.time, sv.name AS service_name,
               sv.duration AS duration, sv.break_min AS break_min
        FROM slots s
        LEFT JOIN services sv ON sv.id = s.service_id
        WHERE s.is_booked = 0
          AND (s.date > %s OR (s.date = %s AND s.time >= %s))
        ORDER BY s.date, s.time, s.id
    """, (today, today, now_hm))
    if not candidates:
        return []
    booked = q_all_checked("""
        SELECT s.date, s.time, sv.duration AS duration, sv.break_min AS break_min
        FROM slots s
        JOIN services sv ON sv.id = s.service_id
        WHERE s.is_booked = 1 AND s.date >= %s
    """, (today,))
    busy_by_date = {}
    for row in booked:
        busy_by_date.setdefault(row["date"], []).append(row)
    free = []
    for row in candidates:
        length = max(0, int(row.get("duration") or 0)) + max(0, int(row.get("break_min") or 0))
        if length <= 0:
            continue
        windows = _windows_for(busy_by_date.get(row["date"], []), length)
        if _time_free(row["time"], length, windows):
            free.append(row)
            if len(free) >= limit:
                break
    return free


def _time_free(hm: str, length: int, windows: list) -> bool:
    start = hm_to_min(hm)
    end = start + length
    for win_start, win_end in windows:
        if start < win_end and win_start < end:
            return False
    return True


def free_dates(service_id: int) -> list:
    service = get_service(service_id)
    if not service:
        return []
    length = int(service["duration"] or 0) + int(service["break_min"] or 0)
    if length <= 0:
        return []
    free = q_all_checked("""
        SELECT date, time
        FROM slots
        WHERE service_id = %s AND is_booked = 0
          AND (date > %s OR (date = %s AND time >= %s))
        ORDER BY date, time
    """, (service_id, today_str(), today_str(), time_str()))
    booked = q_all_checked("""
        SELECT s.date, s.time, sv.duration, sv.break_min
        FROM slots s
        JOIN services sv ON sv.id = s.service_id
        WHERE s.is_booked = 1 AND s.date >= %s
    """, (today_str(),))
    busy = {}
    for row in booked:
        busy.setdefault(row["date"], []).append(row)
    counts = {}
    for row in free:
        day = row["date"]
        if _time_free(row["time"], length, _windows_for(busy.get(day, []), length)):
            counts[day] = counts.get(day, 0) + 1
    result = [{"date": day, "cnt": cnt} for day, cnt in sorted(counts.items())]
    return result[:30]


def free_slots_on_date(service_id: int, date_iso: str) -> list:
    service = get_service(service_id)
    if not service:
        return []
    length = int(service["duration"] or 0) + int(service["break_min"] or 0)
    if length <= 0:
        return []
    rows = q_all_checked("""
        SELECT id, time
        FROM slots
        WHERE service_id = %s AND date = %s AND is_booked = 0
          AND (date > %s OR (date = %s AND time >= %s))
        ORDER BY time
    """, (service_id, date_iso, today_str(), today_str(), time_str()))
    booked = q_all_checked("""
        SELECT s.time, sv.duration, sv.break_min
        FROM slots s
        JOIN services sv ON sv.id = s.service_id
        WHERE s.date = %s AND s.is_booked = 1
    """, (date_iso,))
    windows = _windows_for(booked, length)
    return [row for row in rows if _time_free(row["time"], length, windows)]


def all_slots_on_date(service_id: int, date_iso: str) -> list:
    return q_all_checked("""
        SELECT id, time, is_booked
        FROM slots
        WHERE service_id = %s AND date = %s
        ORDER BY time
    """, (service_id, date_iso))


def my_bookings(user_id: int) -> list:
    return q_all_checked("""
        SELECT s.id, s.date, s.time, sv.name AS service_name, sv.price AS price, sv.duration AS duration
        FROM slots s
        LEFT JOIN services sv ON sv.id = s.service_id
        WHERE s.is_booked = 1 AND s.client_id = %s
          AND (s.date > %s OR (s.date = %s AND s.time >= %s))
        ORDER BY s.date, s.time
    """, (user_id, today_str(), today_str(), time_str()))


def all_bookings(only_today: bool = False) -> list:
    if only_today:
        return q_all_checked("""
            SELECT s.id, s.date, s.time, s.client_id, s.client_name,
                   sv.name AS service_name, sv.price AS price
            FROM slots s LEFT JOIN services sv ON sv.id = s.service_id
            WHERE s.is_booked = 1 AND s.date = %s
            ORDER BY s.time
        """, (today_str(),))
    return q_all_checked("""
        SELECT s.id, s.date, s.time, s.client_id, s.client_name,
               sv.name AS service_name, sv.price AS price
        FROM slots s LEFT JOIN services sv ON sv.id = s.service_id
        WHERE s.is_booked = 1
          AND (s.date > %s OR (s.date = %s AND s.time >= %s))
        ORDER BY s.date, s.time
        LIMIT 100
    """, (today_str(), today_str(), time_str()))


def book_slot(slot_id: int, user_id: int, client_name: str):
    try:
        with get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute("""
                    SELECT s.service_id, s.date, sv.duration, sv.break_min
                    FROM slots s
                    JOIN services sv ON sv.id = s.service_id
                    WHERE s.id = %s
                """, (slot_id,))
                slot = cur.fetchone()
                if not slot:
                    logger.warning("Бронь %s: слот не найден", slot_id)
                    return False

                # Один advisory-lock на дату: все брони этой даты проходят
                # проверку занятости последовательно, независимо от услуги.
                cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))",
                    (f"booking:{slot['date']}",),
                )
                cur.execute("""
                    SELECT s.id, s.time, s.is_booked, s.client_id, s.service_id,
                           sv.duration, sv.break_min
                    FROM slots s
                    JOIN services sv ON sv.id = s.service_id
                    WHERE s.date = %s
                    ORDER BY s.id
                    FOR UPDATE OF s
                """, (slot["date"],))
                rows = cur.fetchall()
                current = next((row for row in rows if row["id"] == slot_id), None)
                if current is None:
                    logger.warning("Бронь %s: слот не найден", slot_id)
                    return False

                if slot_is_past(slot["date"], current["time"]):
                    logger.info("Бронь %s: слот %s %s уже прошёл", slot_id, slot["date"], current["time"])
                    return "past"

                if current["is_booked"]:
                    if current["client_id"] == user_id:
                        logger.info("Бронь %s: слот уже принадлежит %s (дубль)", slot_id, user_id)
                        return "already"
                    if current["client_id"] is None:
                        logger.warning(
                            "Бронь %s: слот is_booked=1 без client_id — "
                            "некорректное состояние, новая запись отклонена", slot_id
                        )
                        return "busy"
                    logger.warning("Бронь %s: слот занят пользователем %s",
                                   slot_id, current["client_id"])
                    return "busy"

                length = int(slot["duration"] or 0) + int(slot["break_min"] or 0)
                start = hm_to_min(current["time"])
                end = start + length
                for row in rows:
                    if row["id"] == slot_id or not row["is_booked"]:
                        continue
                    busy_start = hm_to_min(row["time"])
                    busy_len = max(0, int(row.get("duration") or 0)) + max(
                        0, int(row.get("break_min") or 0)
                    )
                    if busy_len <= 0:
                        busy_len = length
                    if start < busy_start + busy_len and busy_start < end:
                        logger.warning("Бронь %s: пересечение с записью %s (%s)",
                                       slot_id, row["id"], row["time"])
                        return "busy"

                cur.execute("""
                    UPDATE slots
                    SET is_booked = 1, client_id = %s, client_name = %s, client_confirmed = 0
                    WHERE id = %s AND is_booked = 0
                """, (user_id, client_name[:100], slot_id))
                return "created" if cur.rowcount == 1 else "busy"
    except Exception as exc:
        logger.exception("Ошибка бронирования слота %s: %s", slot_id, exc)
        alert_admin_error(f"Бронирование слота {slot_id}", exc)
        return None


def unbook_slot(slot_id: int, user_id: int, force: bool = False) -> bool:
    try:
        with get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute("""
                    SELECT s.id, s.client_id, s.client_name, s.date, s.time,
                           sv.name AS service_name, sv.price
                    FROM slots s
                    LEFT JOIN services sv ON sv.id = s.service_id
                    WHERE s.id = %s
                """, (slot_id,))
                slot = cur.fetchone()
                if force:
                    cur.execute(
                        "UPDATE slots SET is_booked = 0, client_id = NULL, client_name = NULL, "
                        "client_confirmed = 0 "
                        "WHERE id = %s AND is_booked = 1", (slot_id,))
                else:
                    cur.execute(
                        "UPDATE slots SET is_booked = 0, client_id = NULL, client_name = NULL, "
                        "client_confirmed = 0 "
                        "WHERE id = %s AND is_booked = 1 AND client_id = %s", (slot_id, user_id))
                if cur.rowcount != 1:
                    return False
                if slot and slot["client_id"]:
                    log_cancellation(cur, slot)
                cur.execute(
                    "UPDATE reminders SET is_sent = 1 WHERE slot_id = %s AND is_sent = 0",
                    (slot_id,),
                )
                return True
    except Exception as exc:
        logger.exception("Ошибка отмены слота %s: %s", slot_id, exc)
        return False


def confirm_visit(call, slot_id: int) -> None:
    user_id = call.from_user.id
    slot = _load_slot_for_callback(call, slot_id, user_id)
    if slot is _SLOT_LOAD_ERROR:
        return
    if not slot or not slot["is_booked"] or slot["client_id"] != user_id:
        _call_screen(call, "⚠️ Эта запись не найдена или уже отменена.")
        return
    try:
        updated = q_exec_checked(
            "UPDATE slots SET client_confirmed = 1 "
            "WHERE id = %s AND is_booked = 1 AND client_id = %s AND client_confirmed = 0",
            (slot_id, user_id), min_rows=0,
        )
    except DatabaseError as exc:
        logger.exception("Не удалось подтвердить запись %s: %s", slot_id, exc)
        alert_admin_error("Подтверждение записи", exc)
        _call_screen(
            call,
            "⚠️ Не удалось подтвердить запись. Попробуйте ещё раз чуть позже.",
            types.InlineKeyboardMarkup().add(
                types.InlineKeyboardButton("📋 Мои записи", callback_data="my:list")),
        )
        return
    if updated == 1:
        _call_screen(
            call,
            "✅ <b>Спасибо, ждём вас!</b>\n\n"
            f"💅 {esc(slot['service_name'] or 'услуга')}\n"
            f"🗓 {fmt_date(slot['date'])} в {esc(slot['time'])}\n"
            f"📍 {esc(STUDIO_ADDRESS)}",
            types.InlineKeyboardMarkup().add(
                types.InlineKeyboardButton("📋 Мои записи", callback_data="my:list")),
        )
        notify_admin(f"✅ {esc(slot['client_name'] or user_id)} подтвердил(а) запись: "
                     f"{fmt_date(slot['date'])} в {esc(slot['time'])}")
        return
    if updated == 0:
        try:
            current = get_slot(slot_id)
        except DatabaseError as exc:
            logger.exception(
                "Не удалось прочитать состояние слота %s после подтверждения: %s",
                slot_id, exc,
            )
            alert_admin_error("Чтение слота после подтверждения", exc)
            _call_screen(
                call,
                "⚠️ Не удалось подтвердить запись. Попробуйте ещё раз чуть позже.",
                types.InlineKeyboardMarkup().add(
                    types.InlineKeyboardButton("📋 Мои записи", callback_data="my:list")),
            )
            return
        if not current or not current.get("is_booked") or current.get("client_id") != user_id:
            _call_screen(call, "⚠️ Эта запись не найдена или уже отменена.")
            return
        if int(current.get("client_confirmed") or 0) == 1:
            _call_screen(
                call,
                "✅ Запись уже подтверждена. Ждём вас!\n\n"
                f"💅 {esc(current.get('service_name') or 'услуга')}\n"
                f"🗓 {fmt_date(current.get('date'))} в {esc(current.get('time'))}\n"
                f"📍 {esc(STUDIO_ADDRESS)}",
                types.InlineKeyboardMarkup().add(
                    types.InlineKeyboardButton("📋 Мои записи", callback_data="my:list")),
            )
            return
        logger.warning(
            "Подтверждение %s: UPDATE вернул 0, но слот активен и не подтверждён",
            slot_id,
        )
        _call_screen(
            call,
            "⚠️ Не удалось подтвердить запись. Попробуйте ещё раз чуть позже.",
            types.InlineKeyboardMarkup().add(
                types.InlineKeyboardButton("📋 Мои записи", callback_data="my:list")),
        )
        return
    logger.warning("Подтверждение %s: неожиданное число обновлённых строк %s", slot_id, updated)
    _call_screen(
        call,
        "⚠️ Не удалось подтвердить запись. Попробуйте ещё раз чуть позже.",
        types.InlineKeyboardMarkup().add(
            types.InlineKeyboardButton("📋 Мои записи", callback_data="my:list")),
    )


def cancel_visit(call, slot_id: int) -> None:
    user_id = call.from_user.id
    slot = _load_slot_for_callback(call, slot_id, user_id)
    if slot is _SLOT_LOAD_ERROR:
        return
    if not slot or not slot["is_booked"] or slot["client_id"] != user_id:
        _call_screen(call, "⚠️ Эта запись не найдена или уже отменена.")
        return
    if not unbook_slot(slot_id, user_id):
        _call_screen(call, "⚠️ Не удалось отменить — попробуйте в «Моих записях».")
        return
    q_exec("UPDATE reminders SET is_sent = 1 WHERE slot_id = %s AND is_sent = 0", (slot_id,))
    _call_screen(
        call,
        "❌ <b>Запись отменена</b>\n\n"
        f"💅 {esc(slot['service_name'] or 'услуга')}\n"
        f"🗓 {fmt_date(slot['date'])} в {esc(slot['time'])}\n\n"
        "Записаться снова можно в любой момент.",
        types.InlineKeyboardMarkup().add(
            types.InlineKeyboardButton("📅 Записаться", callback_data="start:book")),
    )
    notify_admin(f"❌ Отмена: {esc(slot['client_name'] or user_id)} — "
                 f"{fmt_date(slot['date'])} в {esc(slot['time'])}")


def move_booking(old_slot_id: int, new_slot_id: int, user_id: int):
    """Переносит запись на другой слот.

    True — успех, "busy" — занято/пересечение, "late" — меньше 2 часов, None — ошибка.
    Слоты, проверка времени и напоминания меняются в одной транзакции.
    """
    now = now_local().replace(tzinfo=None)
    try:
        with get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute("SELECT id, date FROM slots WHERE id IN (%s, %s)",
                            (old_slot_id, new_slot_id))
                preview = {row["id"]: row for row in cur.fetchall()}
                if old_slot_id not in preview or new_slot_id not in preview:
                    return None
                old_date = preview[old_slot_id]["date"]
                new_date = preview[new_slot_id]["date"]

                # Та же дата-блокировка, что в book_slot() и /dbfree_yes.
                # Сортировка дат задаёт единый порядок и исключает deadlock.
                for lock_date in sorted({old_date, new_date}):
                    cur.execute(
                        "SELECT pg_advisory_xact_lock(hashtext(%s))",
                        (f"booking:{lock_date}",),
                    )
                cur.execute("""
                    SELECT s.id, s.service_id, s.date, s.time, s.is_booked,
                           s.client_id, s.client_name,
                           sv.duration, sv.break_min, sv.name AS service_name
                    FROM slots s
                    LEFT JOIN services sv ON sv.id = s.service_id
                    WHERE s.date IN (%s, %s)
                    ORDER BY s.id
                    FOR UPDATE OF s
                """, (old_date, new_date))
                rows = {row["id"]: row for row in cur.fetchall()}
                old = rows.get(old_slot_id)
                new = rows.get(new_slot_id)
                if not old or not new:
                    return None
                if not old["is_booked"] or old["client_id"] != user_id:
                    return None
                if old["service_id"] != new["service_id"] or old["id"] == new["id"]:
                    return None
                if new["is_booked"]:
                    return "busy"

                moment = None
                for slot in (old, new):
                    try:
                        slot_moment = datetime.strptime(
                            f"{slot['date']} {slot['time']}", "%Y-%m-%d %H:%M")
                    except (TypeError, ValueError):
                        return "late"
                    if now > slot_moment - timedelta(hours=MOVE_CUTOFF_HOURS):
                        return "late"
                    if slot["id"] == new_slot_id:
                        moment = slot_moment

                service = {
                    "duration": new.get("duration"),
                    "break_min": new.get("break_min"),
                    "name": new.get("service_name"),
                }
                length = max(0, int(service["duration"] or 0)) + max(
                    0, int(service["break_min"] or 0)
                )
                start = hm_to_min(new["time"])
                end = start + length
                for row in rows.values():
                    if row["id"] in (old_slot_id, new_slot_id) or not row["is_booked"]:
                        continue
                    if row["date"] != new_date:
                        continue
                    busy_start = hm_to_min(row["time"])
                    busy_len = max(0, int(row.get("duration") or 0)) + max(
                        0, int(row.get("break_min") or 0)
                    )
                    if busy_len <= 0:
                        busy_len = length
                    if start < busy_start + busy_len and busy_start < end:
                        return "busy"

                cur.execute(
                    "UPDATE slots SET is_booked = 0, client_id = NULL, client_name = NULL, "
                    "client_confirmed = 0 "
                    "WHERE id = %s AND is_booked = 1 AND client_id = %s",
                    (old_slot_id, user_id),
                )
                if cur.rowcount != 1:
                    raise RuntimeError("Не удалось освободить исходный слот")
                cur.execute("""
                    UPDATE slots SET is_booked = 1, client_id = %s, client_name = %s,
                                     client_confirmed = 0
                    WHERE id = %s AND is_booked = 0
                """, (user_id, (old["client_name"] or "")[:100], new_slot_id))
                if cur.rowcount != 1:
                    raise RuntimeError("Не удалось занять новый слот")

                # напоминания — в той же транзакции, что и перенос
                cur.execute(
                    "UPDATE reminders SET is_sent = 1 "
                    "WHERE slot_id = %s AND is_sent = 0",
                    (old_slot_id,),
                )
                service_name = service.get("name") or "услугу"
                text = f"У вас запись на {esc(service_name)} к {esc(MASTER_NAME)}"
                for kind, delta in (("confirm", timedelta(hours=24)),
                                    ("nudge", timedelta(hours=3))):
                    when = moment - delta
                    if when <= now:
                        continue
                    cur.execute(
                        "SELECT 1 FROM reminders "
                        "WHERE slot_id = %s AND kind = %s AND is_sent = 0 LIMIT 1",
                        (new_slot_id, kind),
                    )
                    if cur.fetchone():
                        continue
                    cur.execute(
                        "INSERT INTO reminders (user_id, text, remind_time, slot_id, kind) "
                        "VALUES (%s, %s, %s, %s, %s)",
                        (user_id, text, when.strftime("%Y-%m-%d %H:%M"), new_slot_id, kind),
                    )
                return True
    except Exception as exc:
        logger.exception("Ошибка переноса %s -> %s: %s", old_slot_id, new_slot_id, exc)
        try:
            alert_admin_error("Перенос записи", exc)
        except Exception as alert_exc:
            logger.exception("Не удалось уведомить мастера об ошибке переноса: %s", alert_exc)
        return None


def save_client(user_id: int, name: str, username: str = "") -> None:
    q_exec_checked("""
        INSERT INTO clients (user_id, name, username) VALUES (%s, %s, %s)
        ON CONFLICT (user_id) DO UPDATE SET name = excluded.name, username = excluded.username
    """, (user_id, (name or "").strip()[:100], (username or "")[:64]), min_rows=1)


def get_client_name(user_id: int):
    row = q_one("SELECT name FROM clients WHERE user_id = %s", (user_id,))
    return row["name"] if row and row["name"] else None


def get_client(user_id: int):
    return q_one_checked(
        "SELECT user_id, name, username, phone, notes, is_blacklisted "
        "FROM clients WHERE user_id = %s",
        (user_id,),
    )


def normalize_phone(raw) -> str:
    value = str(raw or "").strip()
    if not value:
        return ""
    compact = re.sub(r"[\s\-\(\)]+", "", value)
    if compact.startswith("+"):
        digits = compact[1:]
    else:
        digits = compact
    if not digits.isdigit() or not (5 <= len(digits) <= 15):
        return ""
    return ("+" if compact.startswith("+") else "") + digits


def set_client_phone(user_id: int, phone: str) -> bool:
    try:
        q_exec_checked("""
            INSERT INTO clients (user_id, phone) VALUES (%s, %s)
            ON CONFLICT (user_id) DO UPDATE SET phone = excluded.phone
        """, (user_id, (phone or "").strip()[:40]), min_rows=1)
        return True
    except DatabaseError as exc:
        logger.exception("Не удалось сохранить телефон клиента %s: %s", user_id, exc)
        return False


def set_client_note(user_id: int, note: str) -> None:
    q_exec_checked("""
        INSERT INTO clients (user_id, notes) VALUES (%s, %s)
        ON CONFLICT (user_id) DO UPDATE SET notes = excluded.notes
    """, (user_id, (note or "").strip()[:1000]), min_rows=1)


def set_client_name(user_id: int, name: str) -> None:
    q_exec_checked("""
        INSERT INTO clients (user_id, name) VALUES (%s, %s)
        ON CONFLICT (user_id) DO UPDATE SET name = excluded.name
    """, (user_id, (name or "").strip()[:100]), min_rows=1)


def client_label(row) -> str:
    name = (row["name"] or "").strip()
    if name:
        return name
    username = (row["username"] or "").strip()
    if username:
        return f"@{username}"
    return f"Клиент {row['user_id']}"


def set_client_blacklist(user_id: int, flag: bool) -> None:
    q_exec_checked("""
        INSERT INTO clients (user_id, is_blacklisted) VALUES (%s, %s)
        ON CONFLICT (user_id) DO UPDATE SET is_blacklisted = excluded.is_blacklisted
    """, (user_id, bool(flag)), min_rows=1)


def is_client_blacklisted(user_id: int) -> bool:
    """При ошибке БД fail-closed: не пропускаем клиента как незаблокированного."""
    try:
        row = q_one_checked(
            "SELECT is_blacklisted FROM clients WHERE user_id = %s", (user_id,)
        )
    except Exception as exc:
        logger.exception("Не удалось проверить чёрный список %s: %s", user_id, exc)
        alert_admin_error("Проверка чёрного списка", exc)
        return True
    if not row:
        return False
    try:
        return bool(row["is_blacklisted"])
    except (KeyError, IndexError, TypeError):
        return True


def client_stats(user_id: int):
    today = today_str()
    return q_one_checked("""
        SELECT COUNT(*) FILTER (WHERE s.date < %s) AS visits,
               MIN(s.date) FILTER (WHERE s.date < %s) AS first_date,
               MAX(s.date) FILTER (WHERE s.date < %s) AS last_date,
               COALESCE(SUM(sv.price) FILTER (WHERE s.date < %s), 0) AS total,
               MIN(s.date) FILTER (WHERE s.date >= %s) AS next_date
        FROM slots s
        LEFT JOIN services sv ON sv.id = s.service_id
        WHERE s.is_booked = 1 AND s.client_id = %s
    """, (today, today, today, today, today, user_id))


def client_visits(user_id: int, limit: int = 5):
    return q_all_checked("""
        SELECT s.date, s.time, sv.name AS service_name, sv.price
        FROM slots s
        LEFT JOIN services sv ON sv.id = s.service_id
        WHERE s.is_booked = 1 AND s.client_id = %s AND s.date < %s
        ORDER BY s.date DESC, s.time DESC
        LIMIT %s
    """, (user_id, today_str(), limit))


def client_cancel_stats(user_id: int):
    return q_one_checked("""
        SELECT COUNT(*) AS n, MAX(date) AS last_date
        FROM cancellations
        WHERE user_id = %s
    """, (user_id,))


def log_cancellation(cur, slot) -> None:
    cur.execute("""
        INSERT INTO cancellations (slot_id, user_id, client_name, service_name,
                                   price, date, time, cancelled_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
    """, (slot["id"], slot["client_id"], slot["client_name"], slot["service_name"],
          slot["price"], slot["date"], slot["time"],
          now_local().strftime("%Y-%m-%d %H:%M")))


def client_card_text(client) -> str:
    user_id = client["user_id"]
    name = (client["name"] or "").strip() or "Клиент"
    username = f"@{client['username']}" if client.get("username") else "—"
    stats = client_stats(user_id) or {}
    visits = stats.get("visits") or 0
    first_date = fmt_date(stats["first_date"]) if stats.get("first_date") else "—"
    last_date = fmt_date(stats["last_date"]) if stats.get("last_date") else "—"
    next_date = fmt_date(stats["next_date"]) if stats.get("next_date") else "—"
    total = int(stats.get("total") or 0)
    note = (client.get("notes") or "").strip()
    phone = (client.get("phone") or "").strip()

    lines = [f"👤 <b>{esc(name)}</b>",
             f"{esc(username)} · id {user_id}"]
    if phone:
        lines.append(f"📞 {esc(phone)}")
    if client.get("is_blacklisted"):
        lines.append("🚫 <b>В чёрном списке</b>")
    lines += ["",
              f"📅 Визитов: <b>{visits}</b> · <b>{esc(fmt_price(total))}</b>",
              f"🕓 Первый: {esc(first_date)} · последний: {esc(last_date)}",
              f"⏭ Ближайшая запись: {esc(next_date)}"]

    cancels = client_cancel_stats(user_id) or {}
    n_cancel = cancels.get("n") or 0
    if n_cancel:
        last_cancel = fmt_date(cancels["last_date"]) if cancels.get("last_date") else "—"
        lines.append(f"🚫 Отмен: <b>{n_cancel}</b> · последняя {esc(last_cancel)}")

    lines += ["", "🗓 <b>Последние визиты</b>"]
    recent = client_visits(user_id, 5)
    if recent:
        for row in recent:
            lines.append(f"• {esc(fmt_date(row['date']))} — "
                         f"{esc(row['service_name'] or 'услуга')}, {esc(fmt_price(row['price']))}")
    else:
        lines.append("— пока не было")

    lines += ["", "🗒 <b>Заметка</b>", esc(note) if note else "—"]
    return "\n".join(lines)


def client_card_kb(user_id: int) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    if is_client_blacklisted(user_id):
        kb.add(types.InlineKeyboardButton("✅ Убрать из чёрного списка", callback_data=f"unbl:{user_id}"))
    else:
        kb.add(types.InlineKeyboardButton("🚫 В чёрный список", callback_data=f"bl:{user_id}"))
    kb.add(types.InlineKeyboardButton("✏️ Изменить имя", callback_data=f"clname:{user_id}"))
    kb.add(types.InlineKeyboardButton("✏️ Изменить заметку", callback_data=f"clnote:{user_id}"))
    kb.add(types.InlineKeyboardButton("◀️ К клиентам", callback_data="adm:clients"))
    kb.add(types.InlineKeyboardButton("⚙️ Меню", callback_data="adm:menu"))
    return kb


def show_client_card(call, user_id: int) -> None:
    try:
        client = get_client(user_id)
        if not client:
            safe_edit(call, "Клиент не найден.", admin_menu_kb())
            return
        text = client_card_text(client)
        kb = client_card_kb(user_id)
    except DatabaseError as exc:
        logger.exception("Не удалось загрузить карточку клиента %s: %s", user_id, exc)
        alert_admin_error("Карточка клиента", exc)
        safe_edit(call, "⚠️ Не удалось загрузить карточку клиента. Попробуйте позже.", admin_menu_kb())
        return
    safe_edit(call, text, kb)


CLIENTS_PAGE = 10


def clients_list_kb(rows, offset: int = 0, total: int = 0) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("🔎 Найти по имени", callback_data="adm:clients_find"))
    kb.add(types.InlineKeyboardButton("🚫 Чёрный список", callback_data="adm:blacklist"))
    for row in rows:
        mark = " 🚫" if row.get("is_blacklisted") else ""
        if (row["notes"] or "").strip():
            mark += " 📝"
        label = f"{client_label(row)}{mark}".replace("\n", " ").replace("\r", " ")[:60]
        kb.add(types.InlineKeyboardButton(label, callback_data=f"cl:{row['user_id']}"))
    nav = []
    if offset > 0:
        nav.append(types.InlineKeyboardButton(
            "‹ Назад", callback_data=f"clp:{max(0, offset - CLIENTS_PAGE)}"))
    if total and offset + CLIENTS_PAGE < total:
        nav.append(types.InlineKeyboardButton(
            "Вперёд ›", callback_data=f"clp:{offset + CLIENTS_PAGE}"))
    if nav:
        kb.row(*nav)
    kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:menu"))
    return kb


def show_clients_page(call, offset: int = 0) -> None:
    try:
        total_row = q_one_checked("SELECT COUNT(*) AS n FROM clients")
        total = int(total_row["n"]) if total_row else 0
        if total == 0:
            safe_edit(call, "👥 <b>Клиенты</b>\n\nПока никого нет — клиенты появятся после первой записи.",
                      admin_menu_kb())
            return
        offset = max(0, min(int(offset or 0), ((total - 1) // CLIENTS_PAGE) * CLIENTS_PAGE))
        rows = q_all_checked("""
            SELECT user_id, name, username, notes, is_blacklisted
            FROM clients
            ORDER BY (COALESCE(TRIM(name), '') = '') ASC,
                     LOWER(COALESCE(TRIM(name), '')),
                     LOWER(COALESCE(username, '')),
                     user_id
            LIMIT %s OFFSET %s
        """, (CLIENTS_PAGE, offset))
    except DatabaseError as exc:
        logger.exception("Не удалось загрузить список клиентов: %s", exc)
        alert_admin_error("Список клиентов", exc)
        safe_edit(call, "⚠️ Не удалось загрузить клиентов. Попробуйте позже.", admin_menu_kb())
        return
    pages = (total + CLIENTS_PAGE - 1) // CLIENTS_PAGE
    page = offset // CLIENTS_PAGE + 1
    text = ("👥 <b>Клиенты</b>\n\n"
            "Выбери клиента, чтобы открыть карточку и заметку.")
    if pages > 1:
        text += f"\n\nСтр. {page} из {pages} · всего {total}"
    else:
        text += f"\n\nВсего: {total}"
    safe_edit(call, text, clients_list_kb(rows, offset, total))


# ==========================================================
#                 6. КОМАНДЫ И ГЛАВНОЕ МЕНЮ
# ==========================================================

# ==========================================================
#              FAQ: раскрывающиеся вопросы и «Как добраться?»
# ==========================================================

_FAQ_ITEM_PREFIX_RE = re.compile(r"^\s*(?:[•*\-]|[❓❔]|\d+[.)])\s*(.+?)\s*$")
_FAQ_LABELED_Q_RE = re.compile(r"^\s*(?:Вопрос|В)\s*:\s*(.+?)\s*$", re.IGNORECASE)
_FAQ_LABELED_A_RE = re.compile(r"^\s*(?:Ответ|О)\s*:\s*(.*?)\s*$", re.IGNORECASE)
_FAQ_NUMBERED_RE = re.compile(r"^\s*\d+[.)]\s*(.+?)\s*$")


def _faq_norm_text(value: str) -> str:
    return re.sub(r"[^0-9a-zа-яё]+", " ", (value or "").lower().replace("ё", "е")).strip()


def _faq_mentions_reserved(text: str) -> bool:
    return "как добраться" in _faq_norm_text(text)


def _faq_split_qa(body: str):
    best = None
    for sep in (" — ", " – ", " - "):
        idx = body.find(sep)
        if idx != -1 and (best is None or idx < best[0]):
            best = (idx, sep)
    if not best:
        return None
    question = body[:best[0]].strip()
    answer = body[best[0] + len(best[1]):].strip()
    if not question:
        return None
    return question, answer


def _faq_parse_labeled_items(lines):
    header_lines, items = [], []
    current_q, current_a = None, []
    reserved_skipped = False

    def flush():
        nonlocal current_q, current_a, reserved_skipped
        if current_q is not None:
            if _faq_mentions_reserved(current_q):
                reserved_skipped = True
            else:
                items.append({
                    "key": str(len(items)),
                    "question": current_q,
                    "answer": "\n".join(current_a).strip() or "Ответ пока не заполнен.",
                    "protected": False,
                })
        current_q, current_a = None, []

    for line in lines:
        mq = _FAQ_LABELED_Q_RE.match(line)
        if mq:
            flush()
            current_q = mq.group(1).strip()
            continue
        ma = _FAQ_LABELED_A_RE.match(line)
        if current_q is not None and ma:
            current_a.append(ma.group(1).strip())
            continue
        if current_q is not None:
            if line.strip():
                current_a.append(line.strip())
        else:
            header_lines.append(line)
    flush()
    return header_lines, items, reserved_skipped


def _faq_parse_numbered_items(lines):
    header_lines, items = [], []
    current_q, current_a = None, []
    reserved_skipped = False

    def flush():
        nonlocal current_q, current_a, reserved_skipped
        if current_q is not None:
            if _faq_mentions_reserved(current_q):
                reserved_skipped = True
            else:
                items.append({
                    "key": str(len(items)),
                    "question": current_q,
                    "answer": "\n".join(current_a).strip() or "Ответ пока не заполнен.",
                    "protected": False,
                })
        current_q, current_a = None, []

    for line in lines:
        m = _FAQ_NUMBERED_RE.match(line)
        if m and m.group(1).strip():
            flush()
            current_q = m.group(1).strip()
            continue
        if current_q is not None:
            if line.strip():
                current_a.append(line.strip())
        else:
            header_lines.append(line)
    flush()
    return header_lines, items, reserved_skipped


def _faq_parse_question_items(lines):
    header_lines, items = [], []
    current_q, current_a = None, []
    reserved_skipped = False

    def flush():
        nonlocal current_q, current_a, reserved_skipped
        if current_q is not None:
            if _faq_mentions_reserved(current_q):
                reserved_skipped = True
            else:
                items.append({
                    "key": str(len(items)),
                    "question": current_q,
                    "answer": "\n".join(current_a).strip() or "Ответ пока не заполнен.",
                    "protected": False,
                })
        current_q, current_a = None, []

    for line in lines:
        stripped = line.strip()
        if stripped.endswith("?") and len(stripped) >= 3:
            flush()
            current_q = stripped
        elif current_q is not None:
            if stripped:
                current_a.append(stripped)
        else:
            header_lines.append(line)
    flush()
    return header_lines, items, reserved_skipped


def _faq_howto_text() -> str:
    cfg = FAQ_HOWTO_CONFIG
    address = str(cfg.get("address") or "").strip() or "Адрес пока не заполнен."
    description = str(cfg.get("description") or "").strip() or "Описание маршрута пока не заполнено."
    landmarks = str(cfg.get("landmarks") or "").strip() or "Ориентиры пока не заполнены."
    question = str(cfg.get("question") or "📍 Как добраться?").strip()
    lines = [
        f"{esc(question)}",
        "",
        f"🏠 <b>{esc(STUDIO_NAME)}</b>",
        f"📍 <b>Адрес:</b> {esc(address)}",
        "",
        f"🚶 {esc(description)}",
        f"🧭 <b>Ориентиры:</b> {esc(landmarks)}",
    ]
    return "\n".join(lines)


def _faq_parse_items(raw_text: str):
    raw = (raw_text or "").strip()
    lines = raw.splitlines()
    header_lines, items = [], []
    reserved_skipped = False

    def add_item(question, answer):
        nonlocal reserved_skipped
        question = (question or "").strip()
        answer = (answer or "").strip()
        if not question:
            return False
        if _faq_mentions_reserved(question):
            reserved_skipped = True
            return False
        items.append({
            "key": str(len(items)),
            "question": question,
            "answer": answer or "Ответ пока не заполнен.",
            "protected": False,
        })
        return True

    # 1. Однострочные пары: • / * / - / ❓ / номер, либо «Вопрос? — ответ».
    for line in lines:
        stripped = line.strip()
        match = _FAQ_ITEM_PREFIX_RE.match(line)
        candidate = match.group(1).strip() if match else None
        pair = _faq_split_qa(candidate) if candidate else None
        if pair is None and "?" in stripped:
            possible = _faq_split_qa(stripped)
            if possible and possible[0].rstrip().endswith("?"):
                pair = possible
        if pair is not None:
            question, answer = pair
            if add_item(question, answer):
                continue
            if _faq_mentions_reserved(question):
                continue
        header_lines.append(line)

    # 2. Старые форматы, если однострочные пары не найдены.
    if not items:
        for parser in (
            _faq_parse_labeled_items,
            _faq_parse_numbered_items,
            _faq_parse_question_items,
        ):
            parsed_header, parsed_items, parsed_skipped = parser(lines)
            if parsed_items:
                header_lines, items, reserved_skipped = (
                    parsed_header, parsed_items, parsed_skipped,
                )
                break

    header = "\n".join(header_lines).strip()
    if not header:
        if items or reserved_skipped:
            header = "💬 <b>Вопросы и связь</b>"
        else:
            header = raw or "💬 <b>Вопросы и связь</b>"
    items.append({
        "key": "howto",
        "question": str(FAQ_HOWTO_CONFIG.get("question") or "📍 Как добраться?").strip(),
        "answer": _faq_howto_text(),
        "protected": True,
    })
    return header, items


def _faq_screen(raw_text: str, open_key=None, preview: bool = False):
    header, items = _faq_parse_items(raw_text)
    current = None
    if open_key is not None:
        key = str(open_key)
        for item in items:
            if item["key"] == key:
                current = item
                break
    text = header
    if current is not None:
        if current["protected"]:
            expanded = current["answer"]
        else:
            expanded = f"<b>{current['question']}</b>\n{current['answer']}"
        text = f"{header}\n\n{expanded}" if header else expanded
    kb = types.InlineKeyboardMarkup()
    for item in items:
        opened = current is not None and item["key"] == current["key"]
        prefix = "▾ " if opened else "▸ "
        callback_data = f"faq_close:{item['key']}" if opened else f"faq_open:{item['key']}"
        kb.add(types.InlineKeyboardButton(
            text=btn_text(prefix + item["question"], 60),
            callback_data=callback_data,
        ))
    if current is not None:
        kb.add(types.InlineKeyboardButton("⬅️ К списку вопросов", callback_data="faq_list"))
    if preview:
        add_preview_back(kb)
    else:
        kb.add(types.InlineKeyboardButton("⬅️ Вернуться", callback_data="back_to_main"))
    return text, kb


def _faq_raw_text() -> str:
    row = q_one_checked("SELECT value FROM config WHERE key='faq_text'")
    if row:
        try:
            value = row["value"]
        except (KeyError, TypeError):
            value = None
        if value is not None:
            return value
    return "Текст FAQ не найден."


def _faq_howto_photo():
    raw = str(FAQ_HOWTO_CONFIG.get("photo") or "").strip()
    if not raw:
        return None
    candidate = raw if os.path.isabs(raw) else os.path.join(BASE_DIR, raw)
    if os.path.isfile(candidate):
        return "path", candidate
    looks_like_path = (
        os.path.isabs(raw)
        or "/" in raw
        or "\\" in raw
        or raw.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"))
    )
    if looks_like_path:
        logger.warning("FAQ «Как добраться?»: файл фото не найден — %s", raw)
        return None
    return "file_id", raw


def _delete_faq_overflow(chat_id: int) -> None:
    _delete_ids(chat_id, _pop_ids(_faq_extra_messages, chat_id))


def _send_faq_text(call, text: str, kb):
    if _utf16_len(text) <= MAX_MSG_LEN:
        return safe_edit(call, text, kb)
    chat_id = call.message.chat.id
    chunks = _split_message_chunks(text, limit=MAX_MSG_LEN)
    if len(chunks) <= 1:
        return safe_edit(call, text, kb)
    sent = []
    last = None
    try:
        for index, chunk in enumerate(chunks):
            msg = bot.send_message(
                chat_id, chunk,
                reply_markup=kb if index == len(chunks) - 1 else None,
            )
            if not msg:
                raise RuntimeError("Telegram не подтвердил отправку части FAQ")
            sent.append(msg)
            last = msg
    except Exception as exc:
        logger.warning("FAQ: не удалось отправить длинный текст: %s", exc)
        for msg in sent:
            _safe_delete(chat_id, msg)
        return None
    old_id = _message_id(getattr(call.message, "message_id", None))
    if old_id:
        _safe_delete(chat_id, old_id)
    for msg in sent[:-1]:
        _track_id(_faq_extra_messages, chat_id, msg)
    _remember_screen(chat_id, last, photo=False)
    return last


def _send_faq_howto_photo(chat_id: int, text: str, kb, photo_info=None):
    if photo_info is None:
        photo_info = _faq_howto_photo()
    if not photo_info:
        return None
    if _utf16_len(text) > TELEGRAM_PHOTO_CAPTION_LIMIT:
        logger.info(
            "FAQ «Как добраться?»: текст длиннее лимита подписи (%s > %s) — отправляю текстом",
            _utf16_len(text), TELEGRAM_PHOTO_CAPTION_LIMIT,
        )
        return None
    kind, value = photo_info
    try:
        if kind == "path":
            with open(value, "rb") as photo_file:
                sent = bot.send_photo(
                    chat_id, photo_file, caption=text,
                    parse_mode="HTML", reply_markup=kb,
                )
        else:
            sent = bot.send_photo(
                chat_id, value, caption=text,
                parse_mode="HTML", reply_markup=kb,
            )
        if not sent:
            logger.warning("FAQ «Как добраться?»: Telegram не подтвердил отправку фото")
        return sent
    except Exception as exc:
        logger.warning("FAQ «Как добраться?»: не удалось отправить фото: %s", exc)
        return None


def _render_faq_callback(call, open_key=None):
    chat_id = call.message.chat.id
    user_id = call.from_user.id
    _delete_faq_overflow(chat_id)
    try:
        raw_text = _faq_raw_text()
    except DatabaseError as exc:
        logger.exception("Не удалось загрузить FAQ: %s", exc)
        alert_admin_error("Чтение FAQ", exc)
        markup = preview_exit_kb() if is_preview(user_id) else main_menu(user_id)
        safe_edit(call, "⚠️ Не удалось загрузить раздел «Вопросы и связь». Попробуйте ещё раз чуть позже.", markup)
        return None
    text, kb = _faq_screen(raw_text, open_key, preview=is_preview(user_id))
    if open_key is not None and str(open_key) == "howto":
        photo_info = _faq_howto_photo()
        if photo_info:
            sent = _send_faq_howto_photo(chat_id, text, kb, photo_info=photo_info)
            if sent:
                old_id = _message_id(getattr(call.message, "message_id", None))
                new_id = _message_id(sent)
                if old_id and old_id != new_id:
                    _safe_delete(chat_id, old_id)
                _remember_screen(chat_id, sent, photo=True)
                return sent
    return _send_faq_text(call, text, kb)


def _handle_faq_callback(call, open_key=None):
    return _render_faq_callback(call, open_key)


def _open_faq_screen(chat_id: int, user_id: int) -> None:
    preview = is_preview(user_id)
    if preview:
        _drop_question_prompt(chat_id)
        clear_state(user_id)
    _clear_active(chat_id)
    try:
        raw_text = _faq_raw_text()
    except DatabaseError as exc:
        logger.exception("Не удалось загрузить FAQ: %s", exc)
        alert_admin_error("Чтение FAQ", exc)
        markup = preview_exit_kb() if preview else main_menu(user_id)
        send_screen(chat_id, "⚠️ Не удалось загрузить раздел «Вопросы и связь». Попробуйте ещё раз чуть позже.", markup)
        return
    text, kb = _faq_screen(raw_text, None, preview=preview)
    send_screen(chat_id, text, kb)
    prompt = safe_send(
        chat_id,
        "✍️ Если у тебя есть вопрос, напиши его прямо сейчас. Мастер ответит, как только освободится.",
    )
    if prompt:
        _track_id(_question_prompts, chat_id, prompt)
        set_state(user_id, "await_client_question")


def send_client_welcome(chat_id: int, user_id: int, preview: bool = False) -> None:
    text = (
        f"<b>{esc(STUDIO_NAME)}</b>\n"
        "Красота в каждой детали.\n\n"
        "Здравствуйте! Меня зовут "
        f"{esc(MASTER_NAME)}, я мастер маникюра.\n"
        "Выберите удобное время, посмотрите работы\n"
        "или спросите что угодно — отвечу лично.\n\n"
        f"📍 {esc(STUDIO_ADDRESS)}\n"
        f"🕰 {esc(STUDIO_HOURS)}\n"
        f"👩 Мастер: <b>{esc(MASTER_NAME)}</b>\n"
        f"💬 {esc(STUDIO_CONTACT)}"
    )
    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.row(types.InlineKeyboardButton("📅 Записаться", callback_data="start:book"))
    kb.row(
        types.InlineKeyboardButton("📁 Портфолио", callback_data="start:portfolio"),
        types.InlineKeyboardButton("💬 Вопросы", callback_data="faq_start"),
    )
    if preview:
        add_preview_back(kb)

    photo_sent = False
    if os.path.exists(COVER_PATH):
        try:
            with open(COVER_PATH, "rb") as photo:
                cover_message = bot.send_photo(
                    chat_id,
                    photo,
                    caption=text,
                    parse_mode="HTML",
                    reply_markup=kb,
                )
            if cover_message:
                _track_id(_cover_messages, chat_id, cover_message)
            photo_sent = True
        except Exception as exc:
            logger.warning("Не удалось отправить обложку: %s", exc)
    if not photo_sent:
        send_screen(chat_id, text, kb)

    if preview:
        send_screen(
            chat_id,
            "Меню клиента всегда под рукой 👇",
            preview_client_reply_menu(),
        )
    else:
        send_screen(
            chat_id,
            "Меню всегда под рукой 👇",
            main_menu(user_id),
        )


class _AnyMessageContentTypes:
    def __contains__(self, item):
        return True


_ANY_MESSAGE_CONTENT_TYPES = _AnyMessageContentTypes()


@bot.message_handler(
    content_types=_ANY_MESSAGE_CONTENT_TYPES,
    func=lambda m: True,
)
def pre_handle_pending_actions(message):
    """Завершает ожидание фото/ответа перед обычной обработкой нового действия."""
    try:
        chat = getattr(message, "chat", None)
        chat_id = getattr(chat, "id", None)
        user_obj = getattr(message, "from_user", None)
        user_id = getattr(user_obj, "id", None)
        if chat_id is None or user_id is None:
            return telebot.ContinueHandling()
        content_type = getattr(message, "content_type", None)
        has_photo = bool(getattr(message, "photo", None)) and content_type in (None, "photo")
        if _portfolio_upload_pending.get(chat_id) and not has_photo:
            _cancel_portfolio_upload(chat_id)
        state = get_state(user_id)
        if state and state.get("step") == "reply_to_q":
            text = (getattr(message, "text", None) or "").strip()
            is_command = text.startswith("/")
            is_menu = text in _MENU_BUTTON_TEXTS
            if not text or has_photo or is_command or is_menu:
                clear_state(user_id)
        elif state and state.get("step") == "await_client_question":
            text = (getattr(message, "text", None) or "").strip()
            is_command = text.startswith("/")
            is_menu = text in _MENU_BUTTON_TEXTS
            if not text or has_photo or is_command or is_menu:
                clear_state(user_id)
                _drop_question_prompt(chat_id)
    except Exception as exc:
        logger.exception("Ошибка подготовки ожидающего действия: %s", exc)
    return telebot.ContinueHandling()


@bot.message_handler(commands=["start", "help"])
def cmd_start(message):
    _drop_input(message)
    clear_state(message.from_user.id)
    _clear_active(message.chat.id)
    if is_admin(message.from_user.id):
        set_preview(message.from_user.id, False)
        clear_pending_steps(message.chat.id)
        send_admin_panel(message.chat.id)
        return
    send_client_welcome(message.chat.id, message.from_user.id)


@bot.message_handler(commands=["cancel"])
def cmd_cancel_state(message):
    _drop_input(message)
    clear_state(message.from_user.id)
    _clear_active(message.chat.id)
    send_screen(message.chat.id, "🔄 Действие отменено. Выбери пункт меню 👇", main_menu(message.from_user.id))


@bot.message_handler(commands=["admin"])
def cmd_admin(message):
    _drop_input(message)
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    clear_state(message.from_user.id)
    if not is_admin(message.from_user.id):
        send_screen(message.chat.id, "⛔️ Раздел доступен только мастеру.", main_menu(message.from_user.id))
        return
    send_admin_panel(message.chat.id)


@bot.message_handler(commands=["myid"])
def cmd_myid(message):
    _drop_input(message)
    send_screen(message.chat.id, f"🆔 Твой Telegram ID: <code>{message.from_user.id}</code>")


def _start_edit_faq(chat_id: int, user_id: int) -> None:
    try:
        row = q_one_checked("SELECT value FROM config WHERE key='faq_text'")
    except DatabaseError as exc:
        logger.exception("Не удалось прочитать FAQ: %s", exc)
        alert_admin_error("Чтение FAQ", exc)
        send_screen(chat_id, "⚠️ Не удалось загрузить текущий текст FAQ. Попробуй позже.")
        return
    current_text = row["value"] if row else "Текст не найден."
    set_state(user_id, "edit_faq_text")
    cancel_kb = types.InlineKeyboardMarkup()
    cancel_kb.add(types.InlineKeyboardButton(
        "◀️ Назад", callback_data="adm:cancel_edit_faq"))
    send_screen(
        chat_id,
        f"💬 <b>Текущий текст «Вопросы и связь»:</b>\n\n{current_text}\n\n"
        "❓ Вопрос «📍 Как добраться?» закреплён в коде и не редактируется через бота.\n"
        "Обычные вопросы и ответы задавай строками вида: • вопрос — ответ\n\n"
        "✏️ Отправь новый текст «Вопросы и связь» (одним сообщением):",
        cancel_kb,
    )


@bot.message_handler(commands=["edit_faq"])
def cmd_edit_faq(message):
    _drop_input(message)
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    if not is_admin(message.from_user.id):
        return
    _start_edit_faq(message.chat.id, message.from_user.id)


def save_new_faq(message):
    if not is_admin(message.from_user.id):
        return
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    if not isinstance(message.text, str):
        send_screen(message.chat.id, "✏️ Отправь текст одним сообщением, отмена — /cancel.")
        return
    clear_state(message.from_user.id)
    new_text = message.text.strip()
    if len(new_text) < 10:
        send_screen(message.chat.id, "Текст слишком короткий. Попробуй ещё раз через /edit_faq.")
        return
    if _faq_mentions_reserved(new_text):
        send_screen(
            message.chat.id,
            "⚠️ Вопрос «📍 Как добраться?» закреплён в коде и не редактируется через бота. "
            "Убери его из текста FAQ и попробуй снова через /edit_faq.",
        )
        return
    try:
        q_exec_checked(
            "UPDATE config SET value=%s WHERE key='faq_text'",
            (new_text,), min_rows=1,
        )
    except DatabaseError as exc:
        logger.exception("Ошибка сохранения FAQ: %s", exc)
        alert_admin_error("Сохранение FAQ", exc)
        send_screen(message.chat.id, "⚠️ Не удалось сохранить текст. Попробуй ещё раз или /cancel.")
        return
    _drop_input(message)
    send_screen(message.chat.id, "✅ Текст «Вопросы и связь» обновлён!")


def _show_my_questions(chat_id: int, user_id: int, edit_call=None) -> None:
    try:
        rows = q_all_checked(
            "SELECT id, user_id, question_text, created_at "
            "FROM questions WHERE is_answered=0 ORDER BY created_at ASC"
        )
    except DatabaseError as exc:
        logger.exception("Не удалось загрузить вопросы клиентов: %s", exc)
        alert_admin_error("Вопросы клиентов", exc)
        msg = "⚠️ Не удалось загрузить вопросы клиентов. Попробуй позже."
        if edit_call is not None:
            safe_edit(edit_call, msg, admin_menu_kb())
        else:
            send_screen(chat_id, msg, admin_menu_kb())
        return
    if not rows:
        msg = "🎉 У тебя пока нет новых вопросов от клиентов."
        if edit_call is not None:
            safe_edit(edit_call, msg, admin_menu_kb())
        else:
            send_screen(chat_id, msg)
        return

    lines = ["📋 <b>Новые вопросы от клиентов:</b>\n"]
    kb = types.InlineKeyboardMarkup()
    for index, row in enumerate(rows, start=1):
        lines.append(f"🕒 {row['created_at']}\n💬 {esc(row['question_text'])}\n")
        kb.add(types.InlineKeyboardButton(
            f"✍️ Ответить (вопрос №{index})",
            callback_data=f"ans_q:{row['id']}"
        ))
    kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:more"))
    text = "\n".join(lines)
    if edit_call is not None:
        safe_edit(edit_call, text, kb)
    else:
        send_screen(chat_id, text, reply_markup=kb)


@bot.message_handler(commands=["my_q"])
def cmd_my_questions(message):
    _drop_input(message)
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    if not is_admin(message.from_user.id):
        return
    _show_my_questions(message.chat.id, message.from_user.id)


@bot.message_handler(commands=["info"])
def cmd_info(message):
    _drop_input(message)
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    if not is_admin(message.from_user.id):
        send_screen(message.chat.id, "⛔️ Эта команда только для мастера.")
        return
    text = (
        "📖 <b>Шпаргалка по командам мастера</b>\n\n"
        + master_commands_text()
        + "\n\n📍 <i>Все команды работают только для мастера.</i>"
    )
    send_screen(message.chat.id, text, main_menu(message.from_user.id))


@bot.message_handler(content_types=["photo"], func=lambda m: is_admin(m.from_user.id))
def catch_file_id(message):
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    if _has_portfolio_upload(message.chat.id, message.from_user.id):
        save_portfolio_photo(message)
        return
    file_id = message.photo[-1].file_id
    send_screen(message.chat.id, f"<b>file_id получен:</b>\n<code>{file_id}</code>")


@bot.message_handler(func=lambda m: m.text == PREVIEW_BACK_TEXT)
def on_preview_back_button(message):
    if not is_admin(message.from_user.id) or not is_preview(message.from_user.id):
        return
    _drop_tap(message)
    _drop_question_prompt(message.chat.id)
    clear_state(message.from_user.id)
    set_preview(message.from_user.id, False)
    clear_pending_steps(message.chat.id)
    _clear_active(message.chat.id)
    send_admin_panel(message.chat.id)


@bot.message_handler(func=lambda m: m.text == BTN_ADMIN)
def on_admin_button(message):
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    _drop_tap(message)
    _drop_question_prompt(message.chat.id)
    clear_state(message.from_user.id)
    if not is_admin(message.from_user.id):
        send_screen(message.chat.id, "⛔️ Раздел доступен только мастеру.", main_menu(message.from_user.id))
        return
    _clear_active(message.chat.id)
    send_admin_panel(message.chat.id)


@bot.message_handler(func=lambda m: m.text == BTN_BOOK)
def on_book(message):
    _drop_tap(message)
    _drop_question_prompt(message.chat.id)
    clear_state(message.from_user.id)
    if not is_admin(message.from_user.id) and is_client_blacklisted(message.from_user.id):
        send_screen(
            message.chat.id,
            "🚫 <b>Онлайн-запись недоступна</b>\n\nНапиши нам — подберём время вручную.",
            main_menu(message.from_user.id),
        )
        return
    show_services_screen(message.chat.id, message.from_user.id)


@bot.message_handler(func=lambda m: m.text == BTN_MY)
def on_my(message):
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    _drop_tap(message)
    _drop_question_prompt(message.chat.id)
    clear_state(message.from_user.id)
    show_my_bookings(message.chat.id, message.from_user.id)


@bot.message_handler(func=lambda m: m.text == BTN_CANCEL)
def on_cancel_booking(message):
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    _drop_tap(message)
    _drop_question_prompt(message.chat.id)
    clear_state(message.from_user.id)
    _clear_active(message.chat.id)
    rows = my_bookings(message.from_user.id)
    if not rows:
        send_screen(
            message.chat.id,
            "📭 Нет записей, которые можно отменить.\n\nСамое время выбрать время для себя.",
            main_menu(message.from_user.id),
        )
        return
    kb = types.InlineKeyboardMarkup()
    for row in rows:
        label = f"🚫 {fmt_date_short(row['date'])} {row['time']} · {row['service_name'] or 'услуга'}"
        kb.add(types.InlineKeyboardButton(
            text=btn_text(label),
            callback_data=f"cxl:{row['id']}",
        ))
    kb.add(types.InlineKeyboardButton("🏠 В меню", callback_data="back_to_main"))
    send_screen(message.chat.id, "❌ <b>Какую запись отменить?</b>", kb)


@bot.message_handler(func=lambda m: m.text == BTN_FAQ)
def faq_contact(message):
    _drop_tap(message)
    _open_faq_screen(message.chat.id, message.from_user.id)


def _submit_client_question(message):
    question = (message.text or "").strip()
    chat_id = message.chat.id
    user_id = message.from_user.id
    if is_preview(user_id):
        clear_state(user_id)
        _drop_question_prompt(chat_id)
        _safe_delete(chat_id, getattr(message, "message_id", None))
        safe_send(
            chat_id,
            "👁 <b>Предварительный просмотр</b>\n\n"
            "Вопрос не отправлен: это режим просмотра.",
            preview_result_kb(),
        )
        return
    if len(question) < 3:
        safe_send(chat_id, "❓ Вопрос слишком короткий. Напиши подробнее.")
        return
    row = q_one(
        "INSERT INTO questions (user_id, question_text, created_at) "
        "VALUES (%s, %s, %s) RETURNING id",
        (user_id, question, now_local().strftime("%Y-%m-%d %H:%M:%S")),
    )
    if not row:
        safe_send(chat_id, "⚠️ Не удалось отправить вопрос. Попробуй ещё раз.")
        return
    q_id = row["id"]
    clear_state(user_id)
    notify_admin(
        f"📩 <b>Новый вопрос от клиента!</b>\n\n"
        f"👤 От: {esc(message.from_user.first_name or 'Клиент')}\n"
        f"💬 Вопрос: {esc(question)}\n\n"
        f"Чтобы ответить, используйте команду /my_q."
    )
    confirmation = safe_send(
        chat_id,
        "✅ <b>Вопрос отправлен мастеру</b>\n\nМастер ответит здесь, как только освободится.",
        main_menu(user_id),
    )
    if confirmation:
        q_exec(
            "UPDATE questions SET confirmation_message_id=%s WHERE id=%s",
            (confirmation.message_id, q_id),
        )
        _cleanup_question(chat_id, confirmation.message_id, message.message_id)


def save_client_question(message):
    _submit_client_question(message)


def _stats_report_lines() -> list:
    today = today_str()
    rows_today = q_all_checked("""
        SELECT s.time, s.client_name, sv.name AS service_name, sv.price
        FROM slots s
        LEFT JOIN services sv ON sv.id = s.service_id
        WHERE s.is_booked = 1 AND s.date = %s
        ORDER BY s.time
    """, (today,))
    count_today = len(rows_today)
    revenue_today = sum(row["price"] or 0 for row in rows_today)
    week_start = (now_local() - timedelta(days=7)).strftime("%Y-%m-%d")
    rows_week = q_all_checked("""
        SELECT COUNT(*) AS cnt, SUM(sv.price) AS total_revenue
        FROM slots s
        LEFT JOIN services sv ON sv.id = s.service_id
        WHERE s.is_booked = 1 AND s.date >= %s AND s.date <= %s
    """, (week_start, today))
    count_week = rows_week[0]["cnt"] if rows_week else 0
    popular = q_one_checked("""
        SELECT sv.name, COUNT(*) AS cnt
        FROM slots s
        LEFT JOIN services sv ON sv.id = s.service_id
        WHERE s.is_booked = 1
        GROUP BY sv.name
        ORDER BY cnt DESC
        LIMIT 1
    """)
    lines = [
        "📊 <b>Статистика мастера</b>\n",
        f"📅 Сегодня: {count_today} записей",
        f"💰 Выручка: {revenue_today} ₽\n",
        f"📈 За неделю: {count_week} записей",
    ]
    if popular and popular["name"]:
        lines.append(f"🏆 Самая популярная: {esc(popular['name'])} ({popular['cnt']} раз)\n")
    if rows_today:
        lines.append("📍 <b>Детали по записям:</b>")
        for row in rows_today:
            lines.append(
                f"  • {row['time']} — {esc(row['client_name'] or '—')} "
                f"({esc(row['service_name'] or 'услуга')}) — {row['price'] or 0} ₽"
            )
    else:
        lines.append("\n📭 На сегодня записей нет.")
    return lines


@bot.message_handler(commands=["stats"])
def cmd_stats(message):
    _drop_input(message)
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    if not is_admin(message.from_user.id):
        send_screen(message.chat.id, "⛔️ Статистика доступна только мастеру.")
        return
    try:
        lines = _stats_report_lines()
    except DatabaseError as exc:
        logger.exception("Не удалось загрузить статистику: %s", exc)
        alert_admin_error("Статистика", exc)
        send_screen(
            message.chat.id,
            "⚠️ Не удалось загрузить статистику. Попробуй ещё раз чуть позже.",
            main_menu(message.from_user.id),
        )
        return
    send_screen(message.chat.id, "\n".join(lines), main_menu(message.from_user.id))


@bot.message_handler(commands=["reminders"])
def cmd_reminders(message):
    _drop_input(message)
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    if not is_admin(message.from_user.id):
        send_screen(message.chat.id, "⛔️ Доступно только мастеру.")
        return
    rows = q_all("""
        SELECT user_id, text, remind_time
        FROM reminders
        WHERE is_sent = 0
        ORDER BY remind_time
        LIMIT 50
    """)
    if not rows:
        send_screen(message.chat.id, "📭 Нет ожидающих напоминаний.")
        return
    lines = ["⏰ <b>Ожидающие напоминания:</b>\n"]
    for row in rows:
        lines.append(f"• {esc(row['remind_time'])} — {esc(row['text'])} (id {row['user_id']})")
    send_screen(message.chat.id, "\n".join(lines))


BROADCAST_PREFIX = "📢 <b>Рассылка от мастера:</b>\n\n"
BROADCAST_PREFIX_TITLE = "📢 Рассылка от мастера:"
BROADCAST_PREFIX_TEXT = BROADCAST_PREFIX_TITLE + "\n\n"
BROADCAST_CHUNK_UTF16 = 3500


def _utf16_len(value: str) -> int:
    return len((value or "").encode("utf-16-le")) // 2


def _split_message_chunks(text: str, limit: int = BROADCAST_CHUNK_UTF16) -> list:
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    if not text:
        return []
    chunks = []
    remaining = text
    while remaining:
        if _utf16_len(remaining) <= limit:
            chunks.append(remaining)
            break
        used = 0
        cut = 0
        last_break = 0
        for idx, ch in enumerate(remaining):
            weight = _utf16_len(ch)
            if used + weight > limit:
                break
            used += weight
            cut = idx + 1
            if ch in " \n\t":
                last_break = cut
        if cut <= 0:
            cut = 1
        if last_break >= max(1, cut // 2):
            cut = last_break
        chunks.append(remaining[:cut])
        remaining = remaining[cut:]
    return chunks


def _build_broadcast_chunks(text: str) -> list:
    chunks = []
    for index, chunk in enumerate(_split_message_chunks(text)):
        body = esc(chunk)
        if index == 0:
            body = BROADCAST_PREFIX + body
        chunks.append(body)
    return chunks


_ENTITY_FIELDS = ("type", "offset", "length", "url", "user", "language",
                  "custom_emoji_id", "unix_time", "date_time_format")


def _split_message_chunks_with_offsets(text: str, limit: int = BROADCAST_CHUNK_UTF16,
                                       protect_ranges=()) -> list:
    """Split text by UTF-16 length and return (chunk, start_u16, end_u16)."""
    if not text:
        return []
    result = []
    start = 0
    start_u16 = 0
    length = len(text)
    while start < length:
        used = 0
        cut = start
        last_break = start
        idx = start
        exceeded = False
        while idx < length:
            weight = _utf16_len(text[idx])
            if used + weight > limit:
                exceeded = True
                break
            used += weight
            cut = idx + 1
            if text[idx] in " \n\t":
                last_break = cut
            idx += 1
        if not exceeded:
            result.append((text[start:], start_u16, start_u16 + used))
            break
        if cut == start:
            cut = start + 1
            used = _utf16_len(text[start])
        rel_cut = cut - start
        rel_last = last_break - start
        if rel_last >= max(1, rel_cut // 2):
            cut = last_break
            used = _utf16_len(text[start:cut])
        # Do not cut inside a protected custom_emoji entity if it can be avoided.
        cut_u16 = start_u16 + used
        for p_start, p_end in protect_ranges:
            if p_start < cut_u16 < p_end and p_start > start_u16:
                target = p_start - start_u16
                acc = 0
                new_cut = start
                for j in range(start, cut):
                    w = _utf16_len(text[j])
                    if acc + w > target:
                        break
                    acc += w
                    new_cut = j + 1
                    if acc == target:
                        break
                if new_cut > start:
                    cut = new_cut
                    used = acc
                break
        result.append((text[start:cut], start_u16, start_u16 + used))
        start = cut
        start_u16 += used
    return result


def _normalize_entities(entities) -> list:
    result = []
    for entity in entities or []:
        if isinstance(entity, dict):
            raw = dict(entity)
        elif hasattr(entity, "to_dict"):
            raw = entity.to_dict()
        else:
            raw = {key: getattr(entity, key, None) for key in _ENTITY_FIELDS}
        try:
            offset = int(raw.get("offset"))
            length_value = int(raw.get("length"))
        except (TypeError, ValueError):
            continue
        etype = raw.get("type")
        if not etype or length_value <= 0:
            continue
        data = {key: raw.get(key) for key in _ENTITY_FIELDS}
        data["type"] = etype
        data["offset"] = offset
        data["length"] = length_value
        result.append(data)
    return result


def _slice_entities(entity_data: list, window_start: int, window_end: int) -> list:
    result = []
    for data in entity_data:
        ent_start = data["offset"]
        ent_end = ent_start + data["length"]
        start = max(ent_start, window_start)
        end = min(ent_end, window_end)
        if start < end:
            item = dict(data)
            item["offset"] = start - window_start
            item["length"] = end - start
            result.append(item)
    return result


def _trim_text_and_entities(text: str, entities=None) -> tuple:
    raw = text or ""
    left = len(raw) - len(raw.lstrip())
    right = len(raw.rstrip())
    if left >= right:
        return "", []
    trimmed = raw[left:right]
    start_u16 = _utf16_len(raw[:left])
    end_u16 = _utf16_len(raw[:right])
    return trimmed, _slice_entities(_normalize_entities(entities), start_u16, end_u16)


def _make_message_entity(data: dict, offset: int, length: int):
    user = data.get("user")
    if isinstance(user, dict):
        try:
            user = types.User.de_json(user)
        except Exception:
            user = None
    return types.MessageEntity(
        data.get("type"), offset, length,
        url=data.get("url"),
        user=user,
        language=data.get("language"),
        custom_emoji_id=data.get("custom_emoji_id"),
        unix_time=data.get("unix_time"),
        date_time_format=data.get("date_time_format"),
    )


def _build_entity_broadcast_chunks(text: str, entities=None) -> list:
    """Build sendMessage payloads with plain text, prefix and UTF-16 entities."""
    normalized = _normalize_entities(entities)
    protect_ranges = []
    for data in normalized:
        if data.get("type") == "custom_emoji":
            protect_ranges.append((data["offset"], data["offset"] + data["length"]))
    chunks = _split_message_chunks_with_offsets(
        text, BROADCAST_CHUNK_UTF16, protect_ranges=tuple(protect_ranges))
    prefix_len = _utf16_len(BROADCAST_PREFIX_TEXT)
    title_len = _utf16_len(BROADCAST_PREFIX_TITLE)
    payloads = []
    for index, (chunk, start_u16, end_u16) in enumerate(chunks):
        prefix = BROADCAST_PREFIX_TEXT if index == 0 else ""
        shift = prefix_len if index == 0 else 0
        chunk_entities = []
        if index == 0:
            chunk_entities.append(_make_message_entity(
                {"type": "bold"}, 0, title_len))
        for data in normalized:
            ent_start = data["offset"]
            ent_end = ent_start + data["length"]
            start = max(ent_start, start_u16)
            end = min(ent_end, end_u16)
            if start < end:
                chunk_entities.append(_make_message_entity(
                    data, start - start_u16 + shift, end - start))
        payloads.append({
            "text": prefix + chunk,
            "entities": chunk_entities or None,
        })
    return payloads


def _extract_broadcast_command(message) -> tuple:
    raw = getattr(message, "text", None) or ""
    match = re.match(r"^\s*\S+\s+", raw)
    if not match:
        return "", []
    start = match.end()
    entities = _slice_entities(
        _normalize_entities(getattr(message, "entities", None)),
        _utf16_len(raw[:start]),
        _utf16_len(raw),
    )
    return _trim_text_and_entities(raw[start:], entities)


def _run_broadcast(chat_id: int, user_id: int, text: str, entities=None) -> None:
    if entities is not None:
        raw_text, normalized_entities = _trim_text_and_entities(text, entities)
    else:
        raw_text = (text or "").strip()
        normalized_entities = []
    if not raw_text:
        send_screen(chat_id, "📝 Напиши текст рассылки. Например: Скидка 20%!")
        return
    try:
        rows = q_all_checked("SELECT user_id FROM clients")
    except DatabaseError as exc:
        logger.exception("Не удалось прочитать клиентов для рассылки: %s", exc)
        alert_admin_error("Рассылка клиентам", exc)
        send_screen(
            chat_id,
            "⚠️ Не удалось получить список клиентов. Рассылка не запущена.",
            admin_menu_kb(),
        )
        return
    if not rows:
        send_screen(chat_id, "📭 У тебя пока нет клиентов для рассылки.", admin_menu_kb())
        return
    if normalized_entities:
        payloads = _build_entity_broadcast_chunks(raw_text, normalized_entities)
        use_entities = True
    else:
        payloads = [{"text": chunk, "entities": None}
                    for chunk in _build_broadcast_chunks(raw_text)]
        use_entities = False
    send_screen(chat_id, "⏳ Начинаю рассылку...")
    delivered = 0
    partial = 0
    failed = 0
    for row in rows:
        recipient = row["user_id"]
        sent_count = 0
        for payload in payloads:
            try:
                if use_entities:
                    sent = bot.send_message(
                        recipient, payload["text"], parse_mode="",
                        entities=payload["entities"],
                    )
                else:
                    sent = bot.send_message(
                        recipient, payload["text"], parse_mode="HTML",
                    )
                if sent is None:
                    raise RuntimeError("Telegram не подтвердил отправку")
                sent_count += 1
            except Exception as exc:
                logger.warning(
                    "Рассылка: не доставлено сообщение пользователю %s: %s",
                    recipient, exc,
                )
                break
        if sent_count == len(payloads):
            delivered += 1
        elif sent_count:
            partial += 1
        else:
            failed += 1
        time.sleep(0.05)
    report = [
        "✅ <b>Рассылка завершена!</b>",
        f"📨 Доставлено полностью: <b>{delivered}</b>",
    ]
    if partial:
        report.append(f"⚠️ Доставлено частично: {partial}")
    report.append(f"❌ Не доставлено: <b>{failed}</b>")
    send_screen(chat_id, "\n".join(report), admin_menu_kb())


@bot.message_handler(commands=["broadcast"])
def cmd_broadcast(message):
    _drop_input(message)
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    if not is_admin(message.from_user.id):
        send_screen(message.chat.id, "⛔️ Рассылку может делать только мастер.")
        return
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2:
        send_screen(
            message.chat.id,
            "📝 Напиши текст рассылки. Например: /broadcast Скидка 20%! "
            "Или нажми «📢 Рассылка» в разделе «Ещё».",
        )
        return
    payload, payload_entities = _extract_broadcast_command(message)
    _run_broadcast(message.chat.id, message.from_user.id, payload,
                   entities=payload_entities)


DBFREE_CONFIRM_TTL_SECONDS = 300


@bot.message_handler(commands=["dbfree"])
def cmd_dbfree(message):
    _drop_input(message)
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    if not is_admin(message.from_user.id):
        send_screen(message.chat.id, "⛔️ Доступно только мастеру.")
        return
    parts = (message.text or "").split()
    if len(parts) > 1 and parts[1].lower() in ("да", "yes", "подтвердить"):
        return cmd_dbfree_yes(message)
    today = today_str()
    now_hm = time_str()
    try:
        rows = q_all_checked("""
            SELECT s.id, s.date, s.time, s.client_id, s.client_name, sv.name AS service_name
            FROM slots s LEFT JOIN services sv ON sv.id = s.service_id
            WHERE s.is_booked = 1
              AND (s.date > %s OR (s.date = %s AND s.time > %s))
            ORDER BY s.date, s.time
        """, (today, today, now_hm))
    except DatabaseError as exc:
        logger.exception("Ошибка чтения записей для /dbfree: %s", exc)
        alert_admin_error("Чтение записей для /dbfree", exc)
        send_screen(
            message.chat.id,
            "⚠️ Не удалось получить список записей из базы. "
            "Освобождение не запущено, повтори позже.",
        )
        return
    if not rows:
        send_screen(
            message.chat.id,
            "📭 Нет активных будущих записей для освобождения. "
            "Прошедшие записи не затрагиваются.",
        )
        return
    slot_ids = [int(row["id"]) for row in rows]
    set_state(
        message.from_user.id, "dbfree_confirm",
        slot_ids=slot_ids, expires_at=time.time() + DBFREE_CONFIRM_TTL_SECONDS,
    )
    lines = [f"📋 Активных будущих записей: <b>{len(rows)}</b> (показаны первые 60)\n"]
    for row in rows[:60]:
        who = row["client_name"] or row["client_id"] or "—"
        lines.append(f"• {fmt_date_short(row['date'])} {row['time']} — {esc(who)} · {esc(row['service_name'] or 'услуга')}")
    lines.append("\nПрошедшие записи не затрагиваются.\n"
                 "Чтобы освободить эти будущие слоты, отправь: <b>/dbfree_yes</b> "
                 f"(подтверждение действует {DBFREE_CONFIRM_TTL_SECONDS // 60} минут).")
    send_screen(message.chat.id, "\n".join(lines))


@bot.message_handler(commands=["dbfree_yes"])
def cmd_dbfree_yes(message):
    _drop_input(message)
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    if not is_admin(message.from_user.id):
        send_screen(message.chat.id, "⛔️ Доступно только мастеру.")
        return
    user_id = message.from_user.id
    state = get_state(user_id)
    if not state or state.get("step") != "dbfree_confirm":
        send_screen(
            message.chat.id,
            "⚠️ Сначала выполни /dbfree и подтверди освобождение заново.",
        )
        return
    data = state.get("data") or {}
    try:
        expires_at = float(data.get("expires_at") or 0)
        slot_ids = [int(x) for x in (data.get("slot_ids") or [])]
    except (TypeError, ValueError):
        clear_state(user_id)
        send_screen(message.chat.id, "⚠️ Подтверждение повреждено. Выполни /dbfree заново.")
        return
    clear_state(user_id)
    if time.time() > expires_at:
        send_screen(message.chat.id, "⚠️ Подтверждение устарело. Выполни /dbfree заново.")
        return
    if not slot_ids:
        send_screen(message.chat.id, "📭 Нет активных будущих записей для освобождения.")
        return
    today = today_str()
    now_hm = time_str()
    freed = 0
    try:
        with get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute("SELECT id, date FROM slots WHERE id = ANY(%s)", (slot_ids,))
                dates = sorted({row["date"] for row in cur.fetchall() if row.get("date")})
                for lock_date in dates:
                    cur.execute(
                        "SELECT pg_advisory_xact_lock(hashtext(%s))",
                        (f"booking:{lock_date}",),
                    )
                cur.execute("""
                    SELECT id FROM slots
                    WHERE id = ANY(%s) AND is_booked = 1
                      AND (date > %s OR (date = %s AND time > %s))
                    ORDER BY id
                    FOR UPDATE
                """, (slot_ids, today, today, now_hm))
                to_free = [row["id"] for row in cur.fetchall()]
                if to_free:
                    cur.execute("""
                        UPDATE slots
                        SET is_booked = 0, client_id = NULL, client_name = NULL, client_confirmed = 0
                        WHERE id = ANY(%s) AND is_booked = 1
                    """, (to_free,))
                    if cur.rowcount != len(to_free):
                        raise RuntimeError("Количество освобождённых слотов не совпало")
                    freed = cur.rowcount
                    cur.execute(
                        "UPDATE reminders SET is_sent = 1 "
                        "WHERE is_sent = 0 AND slot_id = ANY(%s)",
                        (to_free,),
                    )
    except Exception as exc:
        logger.exception("Ошибка /dbfree_yes: %s", exc)
        alert_admin_error("Освобождение расписания (/dbfree_yes)", exc)
        send_screen(
            message.chat.id,
            "⚠️ Не удалось освободить слоты. Изменения отменены, повтори /dbfree.",
        )
        return
    send_screen(
        message.chat.id,
        f"✅ Освобождено будущих слотов: {freed}. Прошедшие записи не изменены.",
    )


PORTFOLIO_CHUNK_SIZE = 9


def _portfolio_rows_checked():
    return q_all_checked(
        "SELECT file_id, caption FROM portfolio WHERE master_id = %s ORDER BY id",
        (ADMIN_ID,),
    )


def send_portfolio_to(chat_id: int, user_id: int) -> None:
    _clear_active(chat_id)
    try:
        rows = _portfolio_rows_checked()
    except DatabaseError as exc:
        logger.exception("Не удалось загрузить портфолио: %s", exc)
        alert_admin_error("Загрузка портфолио", exc)
        markup = preview_exit_kb() if is_preview(user_id) else main_menu(user_id)
        send_screen(chat_id, "⚠️ Не удалось загрузить портфолио. Попробуй позже.", markup)
        return
    if not rows:
        markup = preview_exit_kb() if is_preview(user_id) else main_menu(user_id)
        send_screen(chat_id, "📭 В портфолио пока нет фото. Совсем скоро здесь появятся работы.", markup)
        return
    chunks = [rows[i:i + PORTFOLIO_CHUNK_SIZE] for i in range(0, len(rows), PORTFOLIO_CHUNK_SIZE)]
    send_portfolio_chunk(chat_id, chunks[0], 0, len(chunks), user_id=user_id)


@bot.message_handler(func=lambda m: m.text == BTN_PORTFOLIO)
def show_portfolio(message):
    _drop_tap(message)
    _drop_question_prompt(message.chat.id)
    _clear_pending_question_state(message.from_user.id)
    send_portfolio_to(message.chat.id, message.from_user.id)


def _start_add_photo(chat_id: int, user_id: int) -> None:
    _cancel_portfolio_upload(chat_id)
    clear_pending_steps(chat_id)
    clear_state(user_id)
    msg = bot.send_message(
        chat_id,
        "📸 Отправь фото, которое хочешь добавить в портфолио. Можно с подписью.",
    )
    if not msg:
        return
    instruction_id = _message_id(msg)
    with PORTFOLIO_UPLOAD_LOCK:
        _portfolio_upload_pending[chat_id] = {
            "user_id": user_id,
            "instruction_id": instruction_id,
            "processing": False,
        }


def _start_del_photo(chat_id: int, user_id: int) -> None:
    try:
        rows = q_all_checked(
            "SELECT id, file_id, caption FROM portfolio WHERE master_id = %s ORDER BY id",
            (ADMIN_ID,),
        )
    except DatabaseError as exc:
        logger.exception("Не удалось загрузить портфолио для удаления: %s", exc)
        alert_admin_error("Портфолио: удаление", exc)
        send_screen(chat_id, "⚠️ Не удалось загрузить портфолио. Попробуй позже.", main_menu(user_id))
        return
    if not rows:
        send_screen(
            chat_id,
            "📭 В портфолио пока нет фото для удаления.",
            main_menu(user_id),
        )
        return
    chunk_size = 9
    chunks = [rows[i:i + chunk_size] for i in range(0, len(rows), chunk_size)]
    send_del_portfolio_chunk(chat_id, chunks[0], 0, len(chunks), user_id=user_id)


@bot.message_handler(commands=["add_photo"])
def cmd_add_photo(message):
    _drop_input(message)
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    if not is_admin(message.from_user.id):
        send_screen(message.chat.id, "⛔️ Добавлять фото может только мастер.")
        return
    _start_add_photo(message.chat.id, message.from_user.id)


@bot.message_handler(commands=["del_photo"])
def cmd_del_photo(message):
    _drop_input(message)
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    if not is_admin(message.from_user.id):
        send_screen(message.chat.id, "⛔️ Удалять фото может только мастер.")
        return
    _start_del_photo(message.chat.id, message.from_user.id)


def send_portfolio_chunk(chat_id, chunk, chunk_index, total_chunks, user_id=None):
    chunk = list(chunk or [])
    if not chunk:
        markup = preview_exit_kb() if is_preview(user_id) else (main_menu(user_id) if user_id is not None else None)
        send_screen(chat_id, "📭 Фотографий для показа нет.", markup)
        return
    media_group = [
        types.InputMediaPhoto(media=row["file_id"]) for row in chunk
        if row.get("file_id")
    ]
    if not media_group:
        markup = preview_exit_kb() if is_preview(user_id) else (main_menu(user_id) if user_id is not None else None)
        send_screen(chat_id, "📭 Фотографий для показа нет.", markup)
        return
    try:
        sent = bot.send_media_group(chat_id, media_group)
    except Exception as exc:
        logger.error("Не удалось отправить часть портфолио в %s: %s", chat_id, exc)
        markup = preview_exit_kb() if is_preview(user_id) else (main_menu(user_id) if user_id is not None else None)
        send_screen(chat_id, "⚠️ Не удалось загрузить фото портфолио. Попробуй позже.", markup)
        return
    ids = []
    if isinstance(sent, (list, tuple)):
        for item in sent:
            message_id = _message_id(item)
            if message_id:
                ids.append(message_id)
    elif sent:
        message_id = _message_id(sent)
        if message_id:
            ids.append(message_id)
    tracked = _portfolio_messages.setdefault(chat_id, [])
    tracked.extend(ids)
    if chunk_index + 1 < total_chunks:
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("➡️ Дальше", callback_data=f"port:{chunk_index + 1}"))
        if user_id is not None and is_preview(user_id):
            add_preview_back(kb)
        screen = send_screen(chat_id, "📁 Ещё фото:", reply_markup=kb)
    else:
        markup = preview_exit_kb() if (user_id is not None and is_preview(user_id)) else main_menu(user_id)
        screen = send_screen(chat_id, "📁 Работы мастера ✨", markup)
    if screen:
        _track_id(_portfolio_messages, chat_id, screen)


def send_del_portfolio_chunk(chat_id, chunk, chunk_index, total_chunks, user_id=None):
    chunk = list(chunk or [])
    media_group = []
    kb_list = []
    for index, row in enumerate(chunk):
        if not row.get("file_id"):
            continue
        media_group.append(types.InputMediaPhoto(media=row["file_id"]))
        kb_list.append(types.InlineKeyboardButton(
            f"🗑️ Удалить фото {index + 1}",
            callback_data=f"delport:{row['id']}"
        ))
    if not media_group:
        send_screen(
            chat_id,
            "📭 В портфолио пока нет фото для удаления.",
            main_menu(user_id if user_id is not None else chat_id),
        )
        return
    try:
        bot.send_media_group(chat_id, media_group)
    except Exception as exc:
        logger.error("Не удалось отправить фото для удаления в %s: %s", chat_id, exc)
        send_screen(chat_id, "⚠️ Не удалось загрузить фото. Попробуй позже.")
        return
    kb = types.InlineKeyboardMarkup(row_width=1)
    for btn in kb_list:
        kb.add(btn)
    if chunk_index > 0:
        kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data=f"delport_nav:{chunk_index - 1}"))
    if chunk_index + 1 < total_chunks:
        kb.add(types.InlineKeyboardButton("Вперёд ➡️", callback_data=f"delport_nav:{chunk_index + 1}"))
    send_screen(chat_id, "📁 Нажми на кнопку под фото, которое хочешь удалить.", reply_markup=kb)


def save_portfolio_photo(message):
    if not is_admin(message.from_user.id):
        return False
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return False
    chat_id = message.chat.id
    user_id = message.from_user.id
    with PORTFOLIO_UPLOAD_LOCK:
        pending = _portfolio_upload_pending.get(chat_id)
        if not pending or pending.get("user_id") != user_id:
            return False
        instruction_id = pending.get("instruction_id")
        if not getattr(message, "photo", None):
            _portfolio_upload_pending.pop(chat_id, None)
            cancel_only = True
        else:
            if pending.get("processing"):
                return False
            pending["processing"] = True
            cancel_only = False
    if cancel_only:
        _safe_delete(chat_id, instruction_id)
        return False
    file_id = message.photo[-1].file_id
    caption = message.caption or ""
    try:
        q_exec_checked(
            "INSERT INTO portfolio (master_id, file_id, caption) VALUES (%s, %s, %s)",
            (user_id, file_id, caption), min_rows=1,
        )
    except DatabaseError as exc:
        logger.exception("Ошибка добавления фото в портфолио: %s", exc)
        alert_admin_error("Добавление фото в портфолио", exc)
        with PORTFOLIO_UPLOAD_LOCK:
            if _portfolio_upload_pending.get(chat_id) is pending:
                pending["processing"] = False
        send_screen(chat_id, "⚠️ Не удалось сохранить фото. Попробуй позже.", main_menu(user_id))
        return False
    with PORTFOLIO_UPLOAD_LOCK:
        if _portfolio_upload_pending.get(chat_id) is pending:
            _portfolio_upload_pending.pop(chat_id, None)
    _safe_delete(chat_id, getattr(message, "message_id", None))
    _safe_delete(chat_id, instruction_id)
    send_screen(chat_id, "✅ Фото добавлено в портфолио!", main_menu(user_id))
    return True


# ==========================================================
# 7. CALLBACK-ОБРАБОТЧИК
# ==========================================================

@bot.callback_query_handler(func=lambda call: True)
def on_callback(call):
    data = call.data or ""
    if not data.startswith("busy:"):
        try:
            bot.answer_callback_query(call.id)
        except Exception:
            pass

    user_id = call.from_user.id
    is_faq_panel_action = data == "faq_list" or data.startswith(("faq_open:", "faq_close:"))
    _chat = getattr(call.message, "chat", None)
    if _chat is not None:
        _cancel_portfolio_upload(_chat.id)
    _pending_state = get_state(user_id)
    if _pending_state and _pending_state.get("step") == "reply_to_q":
        clear_state(user_id)
    if (_pending_state and _pending_state.get("step") == "await_client_question"
            and not is_faq_panel_action
            and not (_chat is not None and _question_prompts.get(_chat.id))):
        clear_state(user_id)
    if _chat is not None and not is_faq_panel_action:
        had_question_prompt = bool(_question_prompts.get(_chat.id))
        _drop_question_prompt(_chat.id)
        if had_question_prompt:
            clear_state(user_id)

    try:
        if data == "preview:enter":
            if not is_admin(user_id):
                safe_edit(call, "⛔️ Просмотр доступен только мастеру.")
                return
            set_preview(user_id, True)
            clear_state(user_id)
            clear_pending_steps(call.message.chat.id)
            _clear_active(call.message.chat.id)
            send_client_welcome(call.message.chat.id, user_id, preview=True)
        elif data == "preview:exit":
            if not is_admin(user_id):
                safe_edit(call, "⛔️ Доступно только мастеру.")
                return
            set_preview(user_id, False)
            clear_state(user_id)
            clear_pending_steps(call.message.chat.id)
            _clear_active(call.message.chat.id)
            send_admin_panel(call.message.chat.id)
        elif data == "preview:home":
            if not is_admin(user_id) or not is_preview(user_id):
                safe_edit(call, "⛔️ Просмотр недоступен.")
                return
            clear_state(user_id)
            _clear_active(call.message.chat.id)
            send_client_welcome(call.message.chat.id, user_id, preview=True)
        elif is_preview(user_id) and not preview_callback_allowed(data):
            preview_callback_denied(call, user_id)
        elif data == "start:book":
            _drop_question_prompt(call.message.chat.id)
            clear_state(user_id)
            if not is_admin(user_id) and is_client_blacklisted(user_id):
                send_screen(
                    call.message.chat.id,
                    "🚫 <b>Онлайн-запись недоступна</b>\n\nНапиши нам — подберём время вручную.",
                    main_menu(user_id),
                )
                return
            show_services_screen(call.message.chat.id, user_id)
        elif data == "start:portfolio":
            _drop_question_prompt(call.message.chat.id)
            send_portfolio_to(call.message.chat.id, user_id)
        elif data == "my:list":
            _drop_question_prompt(call.message.chat.id)
            show_my_bookings(call.message.chat.id, user_id, call=call)
        elif data.startswith("mvday:"):
            _, old_id, sid, date_iso = data.split(":", 3)
            show_times(call, int(sid), date_iso, move_id=int(old_id))
        elif data.startswith("mvslot:"):
            _, old_id, new_id = data.split(":", 2)
            do_move(call, int(old_id), int(new_id))
        elif data.startswith("mvback:"):
            show_my_bookings(call.message.chat.id, user_id, call=call)
        elif data.startswith("mvd:"):
            _, old_id, sid, offset = data.split(":", 3)
            show_dates(call, int(sid), int(offset), move_id=int(old_id))
        elif data.startswith("cf:"):
            confirm_visit(call, int(data.split(":")[1]))
        elif data.startswith("cc:"):
            cancel_visit(call, int(data.split(":")[1]))
        elif data.startswith("mv:"):
            start_move(call, int(data.split(":")[1]))
        elif data.startswith("svc:"):
            show_dates(call, int(data.split(":")[1]))
        elif data.startswith("dts:"):
            _, sid, offset = data.split(":", 2)
            show_dates(call, int(sid), int(offset))
        elif data.startswith("day:"):
            _, sid, date_iso = data.split(":", 2)
            show_times(call, int(sid), date_iso)
        elif data.startswith("busy:"):
            bot.answer_callback_query(call.id, "Это время уже занято — выбери другое")
        elif data.startswith("slot:"):
            start_confirm(call, int(data.split(":")[1]))
        elif data.startswith("skip:"):
            slot_id = int(data.split(":")[1])
            slot = _load_slot_for_callback(call, slot_id, user_id)
            if slot is _SLOT_LOAD_ERROR:
                return
            if not slot or slot["is_booked"]:
                clear_state(user_id)
                safe_edit(call, "Это время уже заняли. Нажми «📅 Записаться».")
                return
            if slot_is_past(slot["date"], slot["time"]):
                clear_state(user_id)
                safe_edit(call, "⏳ Это время уже прошло. Выбери другое время.")
                return
            set_state(user_id, "await_confirm", slot_id=slot_id, comment="-")
            name = get_client_name(user_id) or "Клиент"
            safe_edit(call, confirm_text(slot, name, "-"), confirm_kb(slot_id))
        elif data.startswith("pskip:"):
            slot_id = int(data.split(":")[1])
            slot = _load_slot_for_callback(call, slot_id, user_id)
            if slot is _SLOT_LOAD_ERROR:
                return
            if not slot or slot["is_booked"]:
                clear_state(user_id)
                safe_edit(call, "Это время уже заняли. Нажми «📅 Записаться».")
                return
            if slot_is_past(slot["date"], slot["time"]):
                clear_state(user_id)
                safe_edit(call, "⏳ Это время уже прошло. Выбери другое время.")
                return
            ask_comment(call.message.chat.id, user_id, slot_id, edit_call=call)
        elif data.startswith("bphone:"):
            target = _load_slot_for_callback(call, int(data.split(":", 1)[1]), user_id)
            if target is _SLOT_LOAD_ERROR:
                return
            if not target or target["is_booked"]:
                clear_state(user_id)
                safe_edit(call, "Это время уже заняли. Начни запись заново: «📅 Записаться».")
                return
            if slot_is_past(target["date"], target["time"]):
                clear_state(user_id)
                safe_edit(call, "⏳ Это время уже прошло. Выбери другое время.")
                return
            ask_phone(call.message.chat.id, user_id, target["id"], edit_call=call)
        elif data.startswith("conf:"):
            do_book(call, int(data.split(":")[1]))
        elif data.startswith("bname:"):
            target = _load_slot_for_callback(call, int(data.split(":", 1)[1]), user_id)
            if target is _SLOT_LOAD_ERROR:
                return
            if not target:
                safe_edit(call, "Запись не найдена. Начни заново: «📅 Записаться».",
                          main_menu(user_id))
                return
            if slot_is_past(target["date"], target["time"]):
                clear_state(user_id)
                safe_edit(call, "⏳ Это время уже прошло. Выбери другое время.")
                return
            set_state(user_id, "await_name", slot_id=target["id"])
            kb = types.InlineKeyboardMarkup()
            kb.row(
                types.InlineKeyboardButton(
                    "◀️ Назад",
                    callback_data=f"day:{target['service_id']}:{target['date']}"),
                types.InlineKeyboardButton("🏠 В меню", callback_data="back_to_main"),
            )
            safe_edit(
                call,
                "Шаг 4 из 6\n\n<b>Как тебя зовут?</b>\n"
                "Напиши имя — сохраню его для следующих записей.\n──────────────",
                kb,
            )
        elif data.startswith("chg:"):
            slot = _load_slot_for_callback(call, int(data.split(":")[1]), user_id)
            if slot is _SLOT_LOAD_ERROR:
                return
            if not slot:
                safe_edit(call, "Запись не найдена. Начни запись заново: «📅 Записаться».")
                return
            clear_state(user_id)
            show_times(call, slot["service_id"], slot["date"])
        elif data == "back:services":
            kb = services_kb("svc")
            if not kb.keyboard:
                markup = preview_exit_kb() if is_preview(user_id) else main_menu(user_id)
                safe_edit(call, "Пока нет доступных услуг.", markup)
                return
            if is_preview(user_id):
                add_preview_back(kb)
            else:
                kb.row(types.InlineKeyboardButton("◀️ В меню", callback_data="back_to_main"))
            safe_edit(call, "Шаг 1 из 6\n\n💅 <b>Выбери услугу</b>\nПокажу свободное время и цену.", kb)
        elif data.startswith("cal:"):
            slot_id = int(data.split(":")[1])
            slot = _load_slot_for_callback(call, slot_id, user_id)
            if slot is _SLOT_LOAD_ERROR:
                return
            if not slot:
                safe_edit(call, "Запись не найдена.")
                return
            calendar_url = calendar_link(slot)
            bot.answer_callback_query(call.id, "📅 Открываю календарь...")
            kb = types.InlineKeyboardMarkup()
            kb.add(types.InlineKeyboardButton("📅 Добавить в календарь", url=calendar_url))
            safe_edit(
                call,
                "📅 <b>Добавь запись в календарь</b>\n\nНажми на кнопку ниже.",
                reply_markup=kb,
            )
        elif data.startswith("delport:"):
            if not is_admin(user_id):
                safe_edit(call, "⛔️ Удалять фото может только мастер.")
                return
            try:
                photo_id = int(data.split(":", 1)[1])
            except (ValueError, IndexError):
                safe_edit(call, "⚠️ Некорректная кнопка удаления.")
                return
            try:
                deleted = q_exec_checked(
                    "DELETE FROM portfolio WHERE id=%s AND master_id=%s",
                    (photo_id, ADMIN_ID), min_rows=1,
                )
            except DatabaseError as exc:
                logger.exception("Ошибка удаления фото %s: %s", photo_id, exc)
                alert_admin_error("Удаление фото из портфолио", exc)
                safe_edit(call, "⚠️ Не удалось удалить фото. Попробуй позже.")
                return
            bot.answer_callback_query(call.id, "🗑️ Фото удалено. Обновляю список...")
            _start_del_photo(call.message.chat.id, user_id)
        elif data.startswith("delport_nav:"):
            if not is_admin(user_id):
                safe_edit(call, "⛔️ Доступно только мастеру.")
                return
            try:
                chunk_index = int(data.split(":", 1)[1])
            except (ValueError, IndexError):
                safe_edit(call, "⚠️ Некорректный номер страницы.")
                return
            try:
                rows = q_all_checked(
                    "SELECT id, file_id, caption FROM portfolio WHERE master_id = %s ORDER BY id",
                    (ADMIN_ID,),
                )
            except DatabaseError as exc:
                logger.exception("Не удалось загрузить портфолио: %s", exc)
                alert_admin_error("Портфолио: навигация", exc)
                safe_edit(call, "⚠️ Не удалось загрузить портфолио. Попробуй позже.")
                return
            chunk_size = 9
            chunks = [rows[i:i + chunk_size] for i in range(0, len(rows), chunk_size)]
            if not chunks:
                safe_edit(call, "📭 В портфолио пока нет фото для удаления.")
                return
            chunk_index = max(0, min(chunk_index, len(chunks) - 1))
            send_del_portfolio_chunk(
                call.message.chat.id, chunks[chunk_index], chunk_index, len(chunks), user_id=user_id
            )
            bot.answer_callback_query(call.id, "📂 Загружаю следующую партию...")
        elif data.startswith("ans_q:"):
            if not is_admin(user_id):
                safe_edit(call, "⛔️ Отвечать на вопросы может только мастер.")
                return
            q_id = int(data.split(":")[1])
            try:
                row = q_one_checked("SELECT user_id, question_text FROM questions WHERE id=%s", (q_id,))
            except DatabaseError as exc:
                logger.exception("Не удалось загрузить вопрос %s: %s", q_id, exc)
                alert_admin_error("Чтение вопроса", exc)
                safe_edit(call, "⚠️ Не удалось загрузить вопрос. Попробуйте позже.", admin_menu_kb())
                return
            if not row:
                safe_edit(call, "❌ Вопрос не найден.", admin_menu_kb())
                return
            clear_pending_steps(call.message.chat.id)
            set_state(call.from_user.id, "reply_to_q", q_id=q_id, client_id=row["user_id"])
            bot.send_message(call.from_user.id, f"✍️ Напиши ответ на вопрос клиента:\n\n💬 {row['question_text']}")
        elif data == "faq_start":
            _open_faq_screen(call.message.chat.id, call.from_user.id)
        elif data == "faq_list":
            _handle_faq_callback(call, None)
        elif data.startswith("faq_open:"):
            _handle_faq_callback(call, data.split(":", 1)[1])
        elif data.startswith("faq_close:"):
            _handle_faq_callback(call, None)
        elif data == "back_to_main":
            if is_preview(user_id):
                set_preview(user_id, False)
                clear_state(user_id)
                _clear_active(call.message.chat.id)
                send_admin_panel(call.message.chat.id)
                return
            clear_state(call.from_user.id)
            _clear_active(call.message.chat.id)
            send_screen(
                call.message.chat.id,
                "🏠 <b>Главное меню</b>\n\nВыбери действие 👇",
                main_menu(call.from_user.id),
            )
        elif data == "abort":
            if is_preview(user_id):
                clear_state(user_id)
                safe_edit(
                    call,
                    "👁 <b>Предварительный просмотр</b>\n\n"
                    "Реальная запись не создана.",
                    preview_result_kb(),
                )
                return
            clear_state(user_id)
            _delete_user_inputs(user_id)
            kb = types.InlineKeyboardMarkup()
            kb.add(types.InlineKeyboardButton("📅 Выбрать время", callback_data="start:book"))
            kb.add(types.InlineKeyboardButton("🏠 В меню", callback_data="back_to_main"))
            safe_edit(
                call,
                "❌ <b>Запись не подтверждена</b>\n\nВсё в порядке — можно выбрать другое время.",
                kb,
            )
        elif data.startswith("cxl:"):
            do_unbook(call, int(data.split(":")[1]))
        elif (data.startswith("adm:") or data.startswith("aslot:") or data.startswith("adel:")
              or data.startswith("gsvc:") or data.startswith("delsvc:")
              or data.startswith("deld") or data.startswith("delsl")
              or data.startswith("cl:") or data.startswith("clp:")
              or data.startswith("clnote:") or data.startswith("bl:")
              or data.startswith("unbl:") or data.startswith("clname:")):
            if not is_admin(user_id):
                safe_edit(call, "⛔️ Доступно только мастеру.")
                return
            handle_admin_callback(call, data)
        elif data.startswith("port:"):
            try:
                chunk_index = int(data.split(":", 1)[1])
            except (ValueError, IndexError):
                safe_edit(call, "⚠️ Некорректный номер страницы портфолио.")
                return
            try:
                rows = _portfolio_rows_checked()
            except DatabaseError as exc:
                logger.exception("Не удалось загрузить портфолио: %s", exc)
                alert_admin_error("Загрузка портфолио", exc)
                markup = preview_exit_kb() if is_preview(user_id) else main_menu(user_id)
                safe_edit(call, "⚠️ Не удалось загрузить портфолио. Попробуй позже.", markup)
                return
            chunks = [rows[i:i + PORTFOLIO_CHUNK_SIZE] for i in range(0, len(rows), PORTFOLIO_CHUNK_SIZE)]
            if not chunks:
                if is_preview(user_id):
                    markup = preview_exit_kb()
                elif is_admin(user_id):
                    markup = admin_bookings_kb()
                else:
                    markup = main_menu(user_id)
                safe_edit(call, "📭 В портфолио пока нет фото.", markup)
                return
            chunk_index = max(0, min(chunk_index, len(chunks) - 1))
            send_portfolio_chunk(
                call.message.chat.id, chunks[chunk_index], chunk_index, len(chunks), user_id=user_id
            )
            bot.answer_callback_query(call.id, "📁 Загружаю следующее...")
        else:
            safe_edit(call, "Не понял кнопку. Открой меню командой /start")

    except Exception as exc:
        logger.exception("Ошибка в callback '%s': %s", data, exc)
        alert_admin_error(f"Кнопка: {data[:40]}", exc)
        send_screen(user_id, "⚠️ Что-то пошло не так. Попробуй ещё раз или напиши /start")


_reply_locks = {}


def save_master_reply(message):
    if not is_admin(message.from_user.id):
        return
    if preview_admin_denied(message.chat.id, message.from_user.id):
        return
    user_id = message.from_user.id
    lock = _reply_locks.setdefault(user_id, threading.Lock())
    if not lock.acquire(blocking=False):
        logger.info("Пропущен дубль ответа мастера: user=%s", user_id)
        return
    try:
        state = get_state(user_id)
        if not state or state.get("step") != "reply_to_q":
            return
        data = state.get("data") or {}
        try:
            q_id = int(data.get("q_id"))
            client_id = int(data.get("client_id"))
        except (TypeError, ValueError):
            clear_state(user_id)
            send_screen(message.chat.id, "⚠️ Данные вопроса устарели, открой его заново через /my_q.")
            return
        if not isinstance(message.text, str):
            send_screen(message.chat.id, "✍️ Отправь ответ текстом, отмена — /cancel.")
            return
        answer = message.text.strip()
        if len(answer) < 2:
            send_screen(message.chat.id, "Ответ слишком короткий.")
            return
        try:
            question = q_one_checked(
                "SELECT question_text, confirmation_message_id FROM questions WHERE id=%s",
                (q_id,),
            )
        except DatabaseError as exc:
            logger.exception("Ошибка чтения вопроса %s перед ответом мастера: %s", q_id, exc)
            alert_admin_error("Чтение вопроса для ответа", exc)
            send_screen(message.chat.id, "⚠️ Не удалось загрузить вопрос. Попробуй ещё раз или /cancel.")
            return
        if not question:
            clear_state(user_id)
            send_screen(message.chat.id, "❌ Вопрос не найден.", admin_menu_kb())
            return
        try:
            q_exec_checked(
                "UPDATE questions SET answer_text=%s, is_answered=1 WHERE id=%s",
                (answer, q_id), min_rows=1,
            )
        except DatabaseError as exc:
            logger.exception("Ошибка сохранения ответа мастера: %s", exc)
            alert_admin_error("Сохранение ответа мастеру", exc)
            send_screen(message.chat.id, "⚠️ Не удалось сохранить ответ. Попробуй ещё раз или /cancel.")
            return
        _safe_delete(message.chat.id, getattr(message, "message_id", None))
        clear_state(user_id)
        try:
            sent = bot.send_message(
                client_id,
                f"📬 <b>Ответ от мастера:</b>\n\n💬 Ваш вопрос: {esc(question['question_text'])}\n✍️ Ответ: {esc(answer)}",
            )
            if not sent:
                send_screen(
                    message.chat.id,
                    "✅ Ответ сохранён, но Telegram не подтвердил отправку клиенту. "
                    "Проверь чат с клиентом или отправь ответ вручную.",
                )
                return
            confirmation_id = question.get("confirmation_message_id")
            if confirmation_id:
                _safe_delete(client_id, confirmation_id)
                if _message_id(_screen_id(client_id)) == _message_id(confirmation_id):
                    _screen_clear(client_id)
            send_screen(message.chat.id, "✅ Ответ сохранён! Он отправлен клиенту.")
        except Exception as e:
            logger.error("Не удалось отправить ответ клиенту: %s", e)
            alert_admin_error("Отправка ответа клиенту", e)
            send_screen(
                message.chat.id,
                "✅ Ответ сохранён, но не удалось отправить его клиенту. "
                "Проверь чат с клиентом или отправь ответ вручную.",
            )
    finally:
        lock.release()


def confirm_text(slot, client_name: str, comment: str = "-") -> str:
    lines = [
        "Шаг 6 из 6",
        "",
        "<b>Проверь запись</b>",
        "",
        f"👤 {esc(client_name)}",
        f"💅 {esc(slot['service_name'] or 'услуга')}",
        f"📅 {fmt_date(slot['date'])} · {esc(slot['time'])}",
        f"⏱ {slot['duration'] or 0} мин",
        f"💰 <b>{fmt_price(slot['price'])}</b>",
    ]
    if comment and comment != "-":
        lines += ["", f"📝 {esc(comment)}"]
    lines += ["", "Всё верно?"]
    return "\n".join(lines)


def confirm_text_with_comment(slot, client_name: str, comment: str) -> str:
    return confirm_text(slot, client_name, comment)


def show_dates(call, service_id: int, offset: int = 0, move_id=None) -> None:
    try:
        service = get_service(service_id)
        if not service:
            safe_edit(call, "Услуга не найдена. Начни запись заново: «📅 Записаться».")
            return
        dates = free_dates(service_id)
    except DatabaseError as exc:
        logger.exception("Не удалось загрузить даты для услуги %s: %s", service_id, exc)
        alert_admin_error("Загрузка расписания", exc)
        safe_edit(call, "⚠️ Не удалось загрузить расписание. Попробуйте ещё раз чуть позже.")
        return
    if not dates:
        kb = types.InlineKeyboardMarkup()
        back = f"mvback:{move_id}" if move_id else "back:services"
        label = "◀️ К записи" if move_id else "◀️ Назад"
        kb.add(types.InlineKeyboardButton(label, callback_data=back))
        if is_preview(call.from_user.id):
            add_preview_back(kb)
        safe_edit(call, f"На услугу <b>{esc(service['name'])}</b> пока нет свободного времени.", kb)
        return

    try:
        offset = int(offset)
    except (TypeError, ValueError):
        offset = 0
    page_size = 6
    max_offset = max(0, ((len(dates) - 1) // page_size) * page_size)
    offset = min(max(0, offset), max_offset)
    page = dates[offset:offset + page_size]

    buttons = [
        types.InlineKeyboardButton(
            text=date_button_label(row["date"], row["cnt"]),
            callback_data=(f"mvday:{move_id}:{service_id}:{row['date']}" if move_id
                           else f"day:{service_id}:{row['date']}"),
        )
        for row in page
    ]
    kb = types.InlineKeyboardMarkup()
    for i in range(0, len(buttons), 2):
        kb.row(*buttons[i:i + 2])

    nav = []
    def _nav_cb(value: int) -> str:
        return f"mvd:{move_id}:{service_id}:{value}" if move_id else f"dts:{service_id}:{value}"

    if offset > 0:
        nav.append(types.InlineKeyboardButton("‹ Раньше", callback_data=_nav_cb(max(0, offset - page_size))))
    if offset + page_size < len(dates):
        nav.append(types.InlineKeyboardButton("Позже ›", callback_data=_nav_cb(offset + page_size)))
    if nav:
        kb.row(*nav)
    if move_id:
        kb.row(types.InlineKeyboardButton("◀️ К записи", callback_data=f"mvback:{move_id}"))
    else:
        kb.row(types.InlineKeyboardButton("◀️ Назад", callback_data="back:services"))
    if is_preview(call.from_user.id):
        add_preview_back(kb)

    head = ("🕒 <b>Перенос записи</b>\n\n" if move_id else "Шаг 2 из 6\n\n")
    safe_edit(
        call,
        (f"{head}<b>{esc(service['name'])}</b> · {fmt_price(service['price'])}\n"
         f"{service['duration']} мин\n\n"
         "Выбери день — покажу свободное время.\n"
         "Цифра на кнопке — число окон."),
        kb,
    )


def show_times(call, service_id: int, date_iso: str, move_id=None, note=None) -> None:
    try:
        service = get_service(service_id)
        slots = free_slots_on_date(service_id, date_iso) if service else []
        all_slots = all_slots_on_date(service_id, date_iso) if service else []
    except DatabaseError as exc:
        logger.exception("Не удалось загрузить время для услуги %s: %s", service_id, exc)
        alert_admin_error("Загрузка расписания", exc)
        safe_edit(call, "⚠️ Не удалось загрузить расписание. Попробуйте ещё раз чуть позже.")
        return
    if not service:
        safe_edit(call, "Услуга не найдена. Начни запись заново: «📅 Записаться».")
        return
    back_cb = f"mvd:{move_id}:{service_id}:0" if move_id else f"svc:{service_id}"
    back_label = "◀️ Назад"
    kb = types.InlineKeyboardMarkup()

    free_ids = {row["id"] for row in slots}
    now = now_local().replace(tzinfo=None)
    now_min = now.hour * 60 + now.minute
    is_today = date_iso == today_str()
    time_buttons = []
    for row in all_slots:
        if is_today and hm_to_min(row["time"]) <= now_min:
            continue
        if move_id and not can_move({"date": date_iso, "time": row["time"]}):
            continue
        if row["id"] in free_ids:
            cb = f"mvslot:{move_id}:{row['id']}" if move_id else f"slot:{row['id']}"
            time_buttons.append(types.InlineKeyboardButton(
                text=f"🟢 {row['time']}", callback_data=cb))
        else:
            time_buttons.append(types.InlineKeyboardButton(
                text=f"🔴 {row['time']}", callback_data=f"busy:{row['id']}"))

    if not time_buttons:
        kb.add(types.InlineKeyboardButton(back_label, callback_data=back_cb))
        if is_preview(call.from_user.id):
            add_preview_back(kb)
        safe_edit(
            call,
            f"На {fmt_date(date_iso)} свободного времени уже нет.\n\nВыбери другой день — я рядом.",
            kb,
        )
        return

    for i in range(0, len(time_buttons), 3):
        kb.row(*time_buttons[i:i + 3])
    kb.row(types.InlineKeyboardButton(back_label, callback_data=back_cb))
    if is_preview(call.from_user.id):
        add_preview_back(kb)
    head = ("🕒 <b>Перенос записи</b>\n\n" if move_id else "Шаг 3 из 6\n\n")
    if note:
        head = f"{note}\n\n{head}"
    legend = "\n\n🟢 свободно · 🔴 занято" if len(free_ids) < len(time_buttons) else ""
    safe_edit(
        call,
        (f"{head}<b>{esc(service['name'])}</b> · {fmt_price(service['price'])}\n"
         f"📅 {fmt_date(date_iso)}\n\n"
         f"Выбери удобное время:{legend}"),
        kb,
    )


def confirm_kb(slot_id: int) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("✅ Подтвердить", callback_data=f"conf:{slot_id}"))
    kb.row(
        types.InlineKeyboardButton("◀️ Назад", callback_data=f"chg:{slot_id}"),
        types.InlineKeyboardButton("❌ Отмена", callback_data="abort"),
    )
    return kb


def phone_step_kb(slot_id: int) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("➡️ Пропустить", callback_data=f"pskip:{slot_id}"))
    kb.row(
        types.InlineKeyboardButton("◀️ Назад", callback_data=f"bname:{slot_id}"),
        types.InlineKeyboardButton("🏠 В меню", callback_data="back_to_main"),
    )
    return kb


def ask_phone(chat_id: int, user_id: int, slot_id: int, edit_call=None, notice: str = "") -> None:
    set_state(user_id, "await_phone", slot_id=slot_id)
    saved_phone = ""
    try:
        client = get_client(user_id)
        saved_phone = (client.get("phone") or "").strip() if client else ""
    except Exception:
        saved_phone = ""
    if saved_phone:
        phone_hint = (
            f"У тебя уже сохранён номер: <b>{esc(saved_phone)}</b>\n"
            "Если он актуален, просто нажми «Пропустить» — номер останется.\n"
            "Если нужно изменить, напиши новый номер.\n"
        )
    else:
        phone_hint = "Напиши номер, чтобы мастер мог подтвердить запись, или нажми «Пропустить».\n"
    text = (
        "Шаг 5 из 6\n\n📱 <b>Телефон для связи</b>\n"
        f"{phone_hint}"
        "Можно также прислать контакт Telegram.\n──────────────"
    )
    if notice:
        text = f"{notice}\n\n{text}"
    kb = phone_step_kb(slot_id)
    if edit_call is not None:
        safe_edit(edit_call, text, kb)
    else:
        send_screen(chat_id, text, reply_markup=kb)


def ask_comment(chat_id: int, user_id: int, slot_id: int, edit_call=None) -> None:
    set_state(user_id, "await_comment", slot_id=slot_id)
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("➡️ Пропустить", callback_data=f"skip:{slot_id}"))
    kb.row(
        types.InlineKeyboardButton("◀️ Назад", callback_data=f"bphone:{slot_id}"),
        types.InlineKeyboardButton("🏠 В меню", callback_data="back_to_main"),
    )
    text = (
        "Шаг 6 из 6\n\n💬 <b>Пожелания к записи</b>\n"
        "Напиши, что важно учесть.\n──────────────"
    )
    if edit_call is not None:
        safe_edit(edit_call, text, kb)
    else:
        send_screen(chat_id, text, reply_markup=kb)


def start_confirm(call, slot_id: int) -> None:
    try:
        slot = get_slot(slot_id)
    except DatabaseError as exc:
        logger.exception("Не удалось прочитать слот %s: %s", slot_id, exc)
        alert_admin_error("Чтение слота", exc)
        safe_edit(
            call,
            "⚠️ Не удалось загрузить данные о времени. Попробуйте ещё раз чуть позже.",
            main_menu(call.from_user.id),
        )
        return
    if not slot or slot["is_booked"]:
        safe_edit(call, "Это время только что заняли. Выбери другое.")
        return
    if slot_is_past(slot["date"], slot["time"]):
        safe_edit(call, "⏳ Это время уже прошло. Выбери другое время.")
        return
    user_id = call.from_user.id
    if is_preview(user_id):
        safe_edit(
            call,
            confirm_text(slot, get_client_name(user_id) or "Клиент", "-")
            + "\n\n👁 <i>Режим просмотра: реальная запись не будет создана.</i>",
            preview_confirm_kb(slot_id),
        )
        return
    name = get_client_name(user_id)
    if not name:
        set_state(user_id, "await_name", slot_id=slot_id)
        kb = types.InlineKeyboardMarkup()
        kb.row(
            types.InlineKeyboardButton("◀️ Назад", callback_data=f"day:{slot['service_id']}:{slot['date']}"),
            types.InlineKeyboardButton("🏠 В меню", callback_data="back_to_main"),
        )
        safe_edit(
            call,
            "Шаг 4 из 6\n\n<b>Как тебя зовут?</b>\n"
            "Напиши имя — сохраню его для следующих записей.\n──────────────",
            kb,
        )
        return
    ask_phone(call.message.chat.id, user_id, slot_id, edit_call=call)


def _move_kb(slot) -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton(
        "🕒 Выбрать другое время",
        callback_data=f"mvd:{slot['id']}:{slot['service_id']}:0",
    ))
    kb.add(types.InlineKeyboardButton("🏠 В меню", callback_data="back_to_main"))
    return kb


def start_move(call, slot_id: int) -> None:
    user_id = call.from_user.id
    slot = _load_slot_for_callback(call, slot_id, user_id)
    if slot is _SLOT_LOAD_ERROR:
        return
    if not slot or not slot["is_booked"] or slot["client_id"] != user_id:
        safe_edit(call, "Эта запись уже неактивна.", main_menu(user_id))
        return
    if not can_move(slot):
        safe_edit(
            call,
            "⏳ <b>Перенос недоступен</b>\n\n"
            "До записи меньше 2 часов. Напиши мастеру — подберём время вручную.",
            main_menu(user_id),
        )
        return
    clear_state(user_id)
    show_dates(call, slot["service_id"], 0, move_id=slot_id)


def do_move(call, old_slot_id: int, new_slot_id: int) -> None:
    user_id = call.from_user.id
    old_slot = _load_slot_for_callback(call, old_slot_id, user_id)
    if old_slot is _SLOT_LOAD_ERROR:
        return
    if not old_slot or not old_slot["is_booked"] or old_slot["client_id"] != user_id:
        safe_edit(call, "Эта запись уже неактивна.", main_menu(user_id))
        return
    if not can_move(old_slot):
        safe_edit(call, "⏳ <b>Перенос недоступен</b>\n\nДо записи меньше 2 часов.",
                  main_menu(user_id))
        return
    new_slot = _load_slot_for_callback(call, new_slot_id, user_id)
    if new_slot is _SLOT_LOAD_ERROR:
        return
    if not new_slot:
        show_times(call, old_slot["service_id"], old_slot["date"], move_id=old_slot_id,
                   note="Это время уже недоступно — вот актуальные окна:")
        return
    if new_slot["is_booked"]:
        show_times(call, old_slot["service_id"], new_slot["date"], move_id=old_slot_id,
                   note="Это время только что заняли — вот актуальные окна:")
        return
    if not can_move(new_slot):
        safe_edit(call, "⏳ <b>Слишком поздно</b>\n\nДо выбранного времени меньше 2 часов.",
                  _move_kb(old_slot))
        return

    result = move_booking(old_slot_id, new_slot_id, user_id)
    if result is None:
        safe_edit(call, "⚠️ Не удалось перенести запись. Попробуй ещё раз.", _move_kb(old_slot))
        return
    if result == "busy":
        show_times(call, old_slot["service_id"], new_slot["date"], move_id=old_slot_id,
                   note="Это время только что заняли — вот актуальные окна:")
        return
    if result == "late":
        safe_edit(call, "⏳ <b>Слишком поздно</b>\n\nДо записи меньше 2 часов — перенос закрыт.",
                  main_menu(user_id))
        return

    try:
        refreshed_slot = get_slot(new_slot_id)
    except DatabaseError as exc:
        logger.exception("Не удалось обновить слот %s после переноса: %s", new_slot_id, exc)
        alert_admin_error("Чтение слота после переноса", exc)
        refreshed_slot = None
    new_slot = refreshed_slot or new_slot
    booking_code = f"AB-{int(new_slot_id):04d}"

    kb = types.InlineKeyboardMarkup(row_width=2)
    kb.row(
        types.InlineKeyboardButton("📋 Мои записи", callback_data="my:list"),
        types.InlineKeyboardButton("📅 В календарь", url=calendar_link(new_slot)),
    )
    kb.add(types.InlineKeyboardButton("🏠 В меню", callback_data="back_to_main"))
    safe_edit(
        call,
        "🕒 <b>Запись перенесена</b>\n\n"
        f"💅 {esc(new_slot['service_name'] or 'услуга')}\n"
        f"Было: {fmt_date(old_slot['date'])} · {esc(old_slot['time'])}\n"
        f"Стало: <b>{fmt_date(new_slot['date'])} · {esc(new_slot['time'])}</b>\n"
        f"🔖 Новый код: <code>{booking_code}</code>",
        kb,
    )
    notify_admin(
        "🕒 <b>ПЕРЕНОС ЗАПИСИ</b>\n\n"
        f"👤 {esc(old_slot['client_name'] or call.from_user.first_name)} "
        f"(id {user_id})\n"
        f"💅 {esc(new_slot['service_name'] or 'услуга')}\n"
        f"Было: {fmt_date(old_slot['date'])} в {esc(old_slot['time'])}\n"
        f"Стало: {fmt_date(new_slot['date'])} в {esc(new_slot['time'])}"
    )
    logger.info("Перенос: slot=%s -> %s user=%s", old_slot_id, new_slot_id, user_id)


_confirm_locks = {}


def do_book(call, slot_id: int) -> None:
    user_id = call.from_user.id
    if is_preview(user_id):
        clear_state(user_id)
        safe_edit(
            call,
            "👁 <b>Предварительный просмотр</b>\n\n"
            "Это предварительный просмотр. Реальная запись не создана.",
            preview_result_kb(),
        )
        return
    if not is_admin(user_id) and is_client_blacklisted(user_id):
        safe_edit(call, "🚫 <b>Онлайн-запись недоступна</b>\n\nНапиши нам — подберём время вручную.")
        return
    key = (user_id, slot_id)
    lock = _confirm_locks.setdefault(key, threading.Lock())
    if not lock.acquire(blocking=False):
        # Параллельный дубль того же подтверждения — молча игнорируем.
        logger.info("Пропущен дубль confirm: user=%s slot=%s", user_id, slot_id)
        return
    try:
        state = get_state(user_id)
        comment = "-"
        if state and state.get("step") == "await_confirm":
            saved = state.get("data") or {}
            try:
                saved_slot = int(saved.get("slot_id", 0))
            except (TypeError, ValueError):
                saved_slot = 0
            if saved_slot == int(slot_id):
                comment = (saved.get("comment") or "-").strip() or "-"
        name = get_client_name(user_id) or (call.from_user.first_name or "Клиент")
        try:
            slot = get_slot(slot_id)
        except DatabaseError as exc:
            logger.exception("Не удалось прочитать слот %s перед записью: %s", slot_id, exc)
            alert_admin_error("Чтение слота", exc)
            safe_edit(call, "⚠️ Не удалось загрузить данные о времени. Попробуйте ещё раз чуть позже.")
            return
        clear_state(user_id)
        if not slot:
            safe_edit(call, "Слот не найден. Попробуй записаться заново.")
            return
        book_result = book_slot(slot_id, user_id, name)
        if book_result is None:
            safe_edit(call, "⚠️ Техническая ошибка при записи. Попробуй ещё раз через минуту.")
            return
        if book_result == "past":
            safe_edit(call, "⏳ Это время уже прошло. Выбери другое время.")
            return
        if book_result in (False, "busy"):
            safe_edit(call, "Это время занял другой клиент. Выбери другое: " + BTN_BOOK)
            return

        already_booked = book_result == "already"
        try:
            reminder_status = schedule_slot_reminders(
                slot_id, user_id, slot["service_name"], slot["date"], slot["time"]
            )
        except Exception as exc:
            logger.exception("Напоминание для слота %s: %s", slot_id, exc)
            _alert_reminder_schedule_error(slot_id, exc)
            reminder_status = "error"
        reminder_line = None
        if reminder_status == "ok":
            reminder_line = "Накануне пришлем напоминание."
        elif reminder_status == "none_due":
            reminder_line = "До визита осталось мало времени — автоматическое напоминание не предусмотрено."
        elif reminder_status == "inactive":
            try:
                current_slot = get_slot(slot_id)
            except DatabaseError as exc:
                logger.exception(
                    "Не удалось проверить слот %s после планирования напоминаний: %s",
                    slot_id, exc,
                )
                alert_admin_error("Проверка слота после записи", exc)
                reminder_status = "error"
            else:
                if (not current_slot or not current_slot.get("is_booked")
                        or current_slot.get("client_id") != user_id):
                    safe_edit(call, "⚠️ Эта запись уже неактивна. Попробуйте выбрать другое время.")
                    return
                reminder_line = "Автоматическое напоминание сейчас не настроено."
        if reminder_line is None:
            reminder_line = "Напоминания сейчас не настроены — мастер свяжется с вами."
        booking_code = f"AB-{int(slot_id):04d}"
        kb_success = types.InlineKeyboardMarkup(row_width=2)
        kb_success.row(
            types.InlineKeyboardButton("📋 Мои записи", callback_data="my:list"),
            types.InlineKeyboardButton("📅 В календарь", url=calendar_link(slot)),
        )
        if can_move(slot):
            kb_success.add(types.InlineKeyboardButton("🕒 Перенести", callback_data=f"mv:{int(slot_id)}"))
        kb_success.add(types.InlineKeyboardButton("🏠 В меню", callback_data="back_to_main"))
        text_success = (
            f"🥳 <b>Запись успешно оформлена!</b>\n\n"
            "Мы забронировали для вас окошко. Ждем вас в нашей студии.\n"
            f"{reminder_line}\n\n"
            f"💅 <b>{esc(slot['service_name'] or 'услуга')}</b> · "
            f"{fmt_date(slot['date'])} · {esc(slot['time'])}\n"
            f"💰 {fmt_price(slot['price'])}\n"
            f"🎟 Код вашей записи: <code>{booking_code}</code>"
        )
        if already_booked:
            safe_edit(call, text_success, kb_success)
            _delete_user_inputs(call.message.chat.id)
            logger.info("Повторное подтверждение записи: slot=%s user=%s", slot_id, user_id)
            return
        try:
            bot.send_chat_action(call.message.chat.id, "upload_photo")
        except Exception:
            pass
        banner = None
        try:
            banner = render_success_banner(
                MASTER_NAME or "мастер",
                slot["service_name"] or "услуга",
                f"{fmt_date(slot['date'])} · {slot['time']}",
                f"{slot['service_name'] or 'услуга'} · {fmt_price(slot['price'])}",
                booking_code,
                name=name,
            )
        except Exception as exc:
            logger.error("Баннер записи: %s", exc)
        sent = None
        if banner:
            sent = send_banner(
                call.message.chat.id,
                banner,
                (f"🥳 <b>Запись успешно оформлена!</b>\n\n"
                 "Мы забронировали для вас окошко. Ждем вас в нашей студии.\n"
                 f"{reminder_line}\n\n"
                 f"🎟 Код вашей записи: <code>{booking_code}</code>"),
                kb_success,
            )
        if sent:
            _remember_screen(call.message.chat.id, sent, photo=True)
            old_id = getattr(call.message, "message_id", None)
            if old_id and old_id != sent.message_id:
                _safe_delete(call.message.chat.id, old_id)
        else:
            safe_edit(call, text_success, kb_success)
        _delete_user_inputs(call.message.chat.id)

        username = f"@{call.from_user.username}" if call.from_user.username else "—"
        try:
            client = get_client(user_id)
            note = (client["notes"] or "").strip() if client else ""
            phone = (client.get("phone") or "").strip() if client else ""
        except Exception as exc:
            logger.warning("Не удалось прочитать данные клиента %s: %s", user_id, exc)
            note = ""
            phone = ""
        admin_text = ("🔔 <b>НОВАЯ ЗАПИСЬ</b>\n\n"
            f"👤 {esc(name)} ({esc(username)}, id {user_id})\n"
            + (f"📞 {esc(phone)}\n" if phone else "")
            + f"💅 {esc(slot['service_name'] or 'услуга')}\n"
            f"🗓 {fmt_date(slot['date'])} в {esc(slot['time'])}\n"
            f"🔖 Код записи: <code>{booking_code}</code>\n")
        if comment and comment != "-":
            admin_text += f"📝 Пожелание: {esc(comment)}\n"
        if note:
            admin_text += f"🗒 Заметка: {esc(note)}\n"
        admin_text += f"💰 {fmt_price(slot['price'])} · ⏱ {slot['duration'] or 0} мин"
        note_kb = types.InlineKeyboardMarkup()
        note_kb.add(types.InlineKeyboardButton("🗒 Заметка", callback_data=f"clnote:{user_id}"))
        notify_admin(admin_text, note_kb)
        logger.info("Запись: slot=%s user=%s comment=%s", slot_id, user_id, comment)
    finally:
        try:
            lock.release()
        finally:
            _confirm_locks.pop(key, None)


def do_unbook(call, slot_id: int) -> None:
    user_id = call.from_user.id
    slot = _load_slot_for_callback(call, slot_id, user_id)
    if slot is _SLOT_LOAD_ERROR:
        return
    if not slot or not slot["is_booked"] or slot["client_id"] != user_id:
        safe_edit(call, "Эта запись уже неактивна.")
        return
    if not unbook_slot(slot_id, user_id):
        safe_edit(call, "⚠️ Не удалось отменить запись.")
        return
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("📋 Мои записи", callback_data="my:list"))
    kb.row(
        types.InlineKeyboardButton("📅 Записаться", callback_data="start:book"),
        types.InlineKeyboardButton("🏠 В меню", callback_data="back_to_main"),
    )
    safe_edit(
        call,
        ("✅ <b>Запись отменена</b>\n\n"
         f"💅 {esc(slot['service_name'] or 'услуга')}\n"
         f"📅 {fmt_date(slot['date'])} · {esc(slot['time'])}\n\n"
         "Спасибо, что предупредили. Слот снова свободен."),
        kb,
    )
    notify_admin("⚠️ <b>ОТМЕНА ЗАПИСИ</b>\n\n"
        f"👤 {esc(slot['client_name'] or call.from_user.first_name)} (id {user_id})\n"
        f"💅 {esc(slot['service_name'] or 'услуга')}\n"
        f"🗓 {fmt_date(slot['date'])} в {esc(slot['time'])}\n"
        "🟢 Слот снова свободен.")
    logger.info("Отмена: slot=%s user=%s", slot_id, user_id)


# --------------- админские callback-и ----------------

def _render_delslot_day(call, service_id: int, date_iso: str, note=None) -> None:
    try:
        service = get_service(service_id)
        rows = q_all_checked("""
            SELECT id, time FROM slots
            WHERE service_id = %s AND date = %s AND is_booked = 0
            ORDER BY time
        """, (service_id, date_iso))
    except DatabaseError as exc:
        logger.exception("Не удалось загрузить слоты услуги %s на %s: %s", service_id, date_iso, exc)
        alert_admin_error("Удаление слота", exc)
        safe_edit(call, "⚠️ Не удалось загрузить слоты. Попробуйте позже.", admin_schedule_kb())
        return
    kb = types.InlineKeyboardMarkup()
    for row in rows:
        kb.add(types.InlineKeyboardButton(
            text=f"🗑 {row['time']}", callback_data=f"delsl1:{row['id']}"))
    kb.add(types.InlineKeyboardButton("◀️ К дням", callback_data=f"delsl:{service_id}"))
    head = f"🗑 <b>{esc(service['name']) if service else 'Услуга'}</b>\n📅 {fmt_date(date_iso)}\n\n"
    if note:
        head = f"{note}\n\n{head}"
    if not rows:
        safe_edit(call, head + "Свободных слотов на этот день нет.", kb)
        return
    safe_edit(call, head + "Нажми на время, чтобы удалить слот.", kb)


def delete_service_safely(service_id: int) -> tuple[bool, int]:
    """Delete a service only when it has no booked slots; preserve bookings."""
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                # Блокируем слоты до проверки, чтобы параллельная запись не
                # превратила свободный слот в занятый между проверкой и удалением.
                cur.execute(
                    "SELECT id, is_booked FROM slots WHERE service_id=%s ORDER BY id FOR UPDATE",
                    (service_id,),
                )
                locked_slots = cur.fetchall()
                booked_count = sum(1 for row in locked_slots if int(row[1]) == 1)
                if booked_count:
                    return False, booked_count
                cur.execute("DELETE FROM slots WHERE service_id=%s AND is_booked=0", (service_id,))
                cur.execute("DELETE FROM services WHERE id=%s", (service_id,))
                deleted_service = cur.rowcount
                return deleted_service == 1, 0
    except Exception as exc:
        logger.exception("Не удалось безопасно удалить услугу %s: %s", service_id, exc)
        return False, 0


def handle_admin_callback(call, data: str) -> None:
    user_id = call.from_user.id
    if preview_callback_denied(call, user_id):
        return

    if data == "adm:menu":
        clear_state(user_id)
        _clear_active(call.message.chat.id)
        send_admin_panel(call.message.chat.id)

    elif data == "adm:bookings":
        clear_state(user_id)
        safe_edit(call, "📅 <b>Записи</b>\n\nЧто показать?", admin_bookings_kb())

    elif data == "adm:schedule":
        clear_state(user_id)
        safe_edit(call, "🗓 <b>Расписание</b>\n\nУправление слотами.", admin_schedule_kb())

    elif data == "adm:services":
        clear_state(user_id)
        safe_edit(call, "🧾 <b>Услуги</b>\n\nДобавить или удалить позицию.", admin_services_kb())

    elif data == "adm:more":
        clear_state(user_id)
        safe_edit(call, "⚙️ <b>Ещё</b>\n\nПолезные разделы.", admin_more_kb())

    elif data == "adm:portfolio":
        clear_state(user_id)
        kb = types.InlineKeyboardMarkup()
        kb.row(
            types.InlineKeyboardButton("➕ Добавить фото", callback_data="adm:add_photo"),
            types.InlineKeyboardButton("🗑 Удалить фото", callback_data="adm:del_photo"),
        )
        kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:more"))
        safe_edit(call, "📁 <b>Управление портфолио</b>\n\nВыбери действие:", kb)

    elif data == "adm:add_photo":
        clear_state(user_id)
        _clear_active(call.message.chat.id)
        _start_add_photo(call.message.chat.id, user_id)

    elif data == "adm:del_photo":
        clear_state(user_id)
        _start_del_photo(call.message.chat.id, user_id)

    elif data == "adm:broadcast":
        clear_state(user_id)
        set_state(user_id, "broadcast_text")
        safe_edit(
            call,
            "📢 <b>Рассылка клиентам</b>\n\n"
            "Отправь текст рассылки одним сообщением.\n"
            "Символы <code>&lt; &gt; &amp;</code> будут показаны как обычный текст.\n"
            "Отмена — /cancel",
        )

    elif data == "adm:find_id":
        clear_state(user_id)
        set_state(user_id, "client_id_search")
        safe_edit(
            call,
            "🔎 <b>Поиск клиента по Telegram ID</b>\n\n"
            "Отправь числовой ID одним сообщением.\n"
            "Отмена — /cancel",
        )

    elif data == "adm:questions":
        clear_state(user_id)
        _show_my_questions(call.message.chat.id, user_id, edit_call=call)

    elif data == "adm:edit_faq":
        clear_state(user_id)
        _start_edit_faq(call.message.chat.id, user_id)

    elif data == "adm:cancel_edit_faq":
        clear_state(user_id)
        text = "📖 <b>Команды мастера</b>\n\n" + master_commands_text()
        safe_edit(call, text, admin_commands_kb())

    elif data == "adm:add_service":
        set_state(user_id, "svc_name")
        safe_edit(call, "🧾 <b>Новая услуга</b>\n\nШаг 1/3. Введи название:\nОтмена — /cancel")

    elif data == "adm:add_slot":
        kb = services_kb("aslot")
        if not kb.keyboard:
            safe_edit(call, "Сначала добавь хотя бы одну услугу.", admin_schedule_kb())
            return
        kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:schedule"))
        safe_edit(call, "➕ <b>Новый слот</b>\n\nДля какой услуги?", kb)

    elif data == "adm:today":
        try:
            rows = all_bookings(only_today=True)
        except DatabaseError as exc:
            logger.exception("Не удалось загрузить записи на сегодня: %s", exc)
            alert_admin_error("Записи на сегодня", exc)
            safe_edit(call, "⚠️ Не удалось загрузить записи. Попробуйте позже.", admin_bookings_kb())
            return
        if not rows:
            safe_edit(call, "📆 На сегодня записей нет. Отдыхай 😎", admin_bookings_kb())
            return
        lines = [f"📆 <b>Записи на {fmt_date(today_str())}</b>", ""]
        total = 0
        for row in rows:
            total += row["price"] or 0
            lines.append(f"🕒 <b>{esc(row['time'])}</b> — {esc(row['client_name'] or '—')} · "
                         f"{esc(row['service_name'] or 'услуга')} · {fmt_price(row['price'])}")
        lines.append(f"\n💰 Итого за день: <b>{fmt_price(total)}</b>")
        safe_edit(call, "\n".join(lines), admin_bookings_kb())

    elif data == "adm:all":
        try:
            rows = all_bookings()
        except DatabaseError as exc:
            logger.exception("Не удалось загрузить все записи: %s", exc)
            alert_admin_error("Все записи", exc)
            safe_edit(call, "⚠️ Не удалось загрузить записи. Попробуйте позже.", admin_bookings_kb())
            return
        if not rows:
            safe_edit(call, "📚 Активных записей нет.", admin_bookings_kb())
            return
        lines = ["📚 <b>Все активные записи</b>", ""]
        current_date = None
        for row in rows:
            if row["date"] != current_date:
                current_date = row["date"]
                lines.append(f"\n<b>🗓 {fmt_date(current_date)}</b>")
            lines.append(f"  🕒 {esc(row['time'])} — {esc(row['client_name'] or '—')} · "
                         f"{esc(row['service_name'] or 'услуга')} · {fmt_price(row['price'])}")
        safe_edit(call, "\n".join(lines), admin_bookings_kb())

    elif data == "adm:clients":
        clear_state(user_id)
        show_clients_page(call, 0)

    elif data.startswith("clp:"):
        try:
            offset = int(data.split(":", 1)[1])
        except (ValueError, IndexError):
            offset = 0
        show_clients_page(call, offset)

    elif data == "adm:clients_find":
        set_state(user_id, "client_search")
        safe_edit(call, "🔎 <b>Поиск клиента</b>\n\nНапиши имя или его часть:")

    elif data == "adm:blacklist":
        clear_state(user_id)
        try:
            rows = q_all_checked("""
                SELECT user_id, name, username
                FROM clients
                WHERE is_blacklisted = TRUE
                ORDER BY name NULLS LAST, user_id
                LIMIT 50
            """)
        except DatabaseError as exc:
            logger.exception("Не удалось загрузить чёрный список: %s", exc)
            alert_admin_error("Чёрный список", exc)
            safe_edit(call, "⚠️ Не удалось загрузить чёрный список. Попробуйте позже.", admin_menu_kb())
            return
        kb = types.InlineKeyboardMarkup()
        for row in rows:
            name = (row["name"] or "").strip() or f"Клиент {row['user_id']}"
            kb.add(types.InlineKeyboardButton(f"✅ {name}"[:60], callback_data=f"unbl:{row['user_id']}"))
        kb.add(types.InlineKeyboardButton("🔎 Найти по имени", callback_data="adm:clients_find"))
        kb.add(types.InlineKeyboardButton("◀️ К клиентам", callback_data="adm:clients"))
        if rows:
            text = ("🚫 <b>Чёрный список</b>\n\n"
                    f"Заблокировано: <b>{len(rows)}</b>\n\n"
                    "Нажми на имя, чтобы открыть карточку и разблокировать.")
        else:
            text = ("🚫 <b>Чёрный список</b>\n\n"
                    "Пока пусто. Открой карточку клиента и нажми «🚫 В чёрный список».")
        safe_edit(call, text, kb)

    elif data.startswith("bl:"):
        try:
            client_id = int(data.split(":", 1)[1])
        except (ValueError, IndexError):
            safe_edit(call, "Клиент не найден.", admin_menu_kb())
            return
        if not get_client(client_id):
            safe_edit(call, "Клиент не найден.", admin_menu_kb())
            return
        set_client_blacklist(client_id, True)
        clear_state(user_id)
        show_client_card(call, client_id)

    elif data.startswith("unbl:"):
        try:
            client_id = int(data.split(":", 1)[1])
        except (ValueError, IndexError):
            safe_edit(call, "Клиент не найден.", admin_menu_kb())
            return
        if not get_client(client_id):
            safe_edit(call, "Клиент не найден.", admin_menu_kb())
            return
        set_client_blacklist(client_id, False)
        clear_state(user_id)
        show_client_card(call, client_id)

    elif data.startswith("clnote:"):
        try:
            client_id = int(data.split(":", 1)[1])
        except (ValueError, IndexError):
            safe_edit(call, "Клиент не найден.", admin_menu_kb())
            return
        client = get_client(client_id)
        if not client:
            safe_edit(call, "Клиент не найден.", admin_menu_kb())
            return
        name = (client["name"] or "").strip() or "Клиент"
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("◀️ К карточке", callback_data=f"cl:{client_id}"))
        prompt = safe_send(call.message.chat.id,
                           f"🗒 <b>Заметка о клиенте</b>\n\n"
                           f"👤 {esc(name)}\n\n"
                           "Напиши текст заметки одним сообщением. Чтобы удалить заметку — отправь «-».\n"
                           "Отмена — /cancel",
                           kb)
        set_state(user_id, "client_note", client_id=client_id,
                  prompt_id=getattr(prompt, "message_id", None))
        if prompt:
            _remember_screen(call.message.chat.id, prompt)

    elif data.startswith("clname:"):
        try:
            client_id = int(data.split(":", 1)[1])
        except (ValueError, IndexError):
            safe_edit(call, "Клиент не найден.", admin_menu_kb())
            return
        client = get_client(client_id)
        if not client:
            safe_edit(call, "Клиент не найден.", admin_menu_kb())
            return
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("◀️ К карточке", callback_data=f"cl:{client_id}"))
        prompt = safe_send(call.message.chat.id,
                           f"✏️ <b>Имя клиента</b>\n\n"
                           f"Сейчас: {esc(client_label(client))}\n\n"
                           "Напиши новое имя одним сообщением.\n"
                           "Отмена — /cancel",
                           kb)
        set_state(user_id, "client_name", client_id=client_id,
                  prompt_id=getattr(prompt, "message_id", None))
        if prompt:
            _remember_screen(call.message.chat.id, prompt)

    elif data.startswith("cl:"):
        try:
            client_id = int(data.split(":", 1)[1])
        except (ValueError, IndexError):
            safe_edit(call, "Клиент не найден.", admin_menu_kb())
            return
        clear_state(user_id)
        show_client_card(call, client_id)

    elif data == "adm:free":
        try:
            rows = admin_free_slots()
        except DatabaseError as exc:
            logger.exception("Не удалось загрузить свободные слоты: %s", exc)
            alert_admin_error("Свободные слоты", exc)
            safe_edit(call, "⚠️ Не удалось загрузить свободные слоты. Попробуй позже.", admin_bookings_kb())
            return
        if not rows:
            safe_edit(call, "🕳 Свободных слотов нет — добавь новые.", admin_bookings_kb())
            return
        kb = types.InlineKeyboardMarkup()
        for row in rows:
            label = f"🗑 {fmt_date_short(row['date'])} {row['time']} · {row['service_name'] or 'услуга'}"
            kb.add(types.InlineKeyboardButton(text=btn_text(label), callback_data=f"adel:{row['id']}"))
        kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:bookings"))
        safe_edit(call, "🕳 <b>Свободные слоты</b>\nНажми, чтобы удалить слот:", kb)

    elif data == "adm:del_service":
        try:
            rows = q_all_checked("SELECT id, name FROM services ORDER BY id")
        except DatabaseError as exc:
            logger.exception("Не удалось загрузить услуги для удаления: %s", exc)
            alert_admin_error("Удаление услуги", exc)
            safe_edit(call, "⚠️ Не удалось загрузить услуги. Попробуйте позже.", admin_services_kb())
            return
        if not rows:
            safe_edit(call, "📭 Нет услуг для удаления.", admin_services_kb())
            return
        kb = types.InlineKeyboardMarkup()
        for row in rows:
            kb.add(types.InlineKeyboardButton(
                text=btn_text(f"❌ {row['name']}"),
                callback_data=f"delsvc:{row['id']}",
            ))
        kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:services"))
        safe_edit(call, "❌ <b>Какую услугу удалить?</b>", kb)

    elif data == "adm:stats":
        try:
            lines = _stats_report_lines()
        except DatabaseError as exc:
            logger.exception("Не удалось загрузить статистику: %s", exc)
            alert_admin_error("Статистика", exc)
            safe_edit(
                call,
                "⚠️ Не удалось загрузить статистику. Попробуй ещё раз чуть позже.",
                admin_menu_kb(),
            )
            return
        safe_edit(call, "\n".join(lines), admin_menu_kb())

    elif data.startswith("delsvc:"):
        service_id = int(data.split(":")[1])
        deleted, booked_count = delete_service_safely(service_id)
        if booked_count:
            safe_edit(
                call,
                f"⚠️ Нельзя удалить услугу: по ней есть активные записи ({booked_count}).\n\n"
                "Сначала перенеси или отмени эти записи, затем повтори удаление. "
                "Сами записи и слоты не изменены.",
                admin_menu_kb(),
            )
        elif deleted:
            safe_edit(call, "🗑 Услуга и её свободные слоты удалены.", admin_menu_kb())
        else:
            safe_edit(call, "⚠️ Услуга не удалена. Возможно, она уже отсутствует или произошла ошибка.",
                      admin_menu_kb())

    elif data.startswith("adel:"):
        slot_id = int(data.split(":")[1])
        try:
            rowcount = q_exec_checked(
                "DELETE FROM slots WHERE id = %s AND is_booked = 0",
                (slot_id,), min_rows=0,
            )
        except DatabaseError as exc:
            logger.exception("Ошибка удаления слота %s: %s", slot_id, exc)
            alert_admin_error("Удаление слота", exc)
            safe_edit(call, "⚠️ Не удалось удалить слот: ошибка базы данных. Попробуйте позже.", admin_menu_kb())
            return
        if rowcount == 1:
            safe_edit(call, "🗑 Слот удалён.", admin_menu_kb())
        else:
            safe_edit(call, "⚠️ Слот не найден или уже занят — удалить нельзя.", admin_menu_kb())

    elif data == "adm:delslot":
        kb = services_kb("delsl")
        if not kb.keyboard:
            safe_edit(call, "Сначала добавь хотя бы одну услугу.", admin_schedule_kb())
            return
        kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:schedule"))
        safe_edit(call, "🗑 <b>Удаление слота</b>\n\nВыбери услугу.", kb)

    elif data.startswith("delsl:"):
        service_id = int(data.split(":")[1])
        try:
            service = get_service(service_id)
            rows = q_all_checked("""
                SELECT date, COUNT(*) AS cnt
                FROM slots
                WHERE service_id = %s AND is_booked = 0 AND date >= %s
                GROUP BY date ORDER BY date LIMIT 30
            """, (service_id, today_str()))
        except DatabaseError as exc:
            logger.exception("Не удалось загрузить дни для удаления слотов: %s", exc)
            alert_admin_error("Удаление слотов", exc)
            safe_edit(call, "⚠️ Не удалось загрузить расписание. Попробуйте позже.", admin_schedule_kb())
            return
        title = f"🗑 <b>{esc(service['name']) if service else 'Услуга'}</b>\n\n"
        if not rows:
            kb = types.InlineKeyboardMarkup()
            kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:delslot"))
            safe_edit(call, title + "Свободных слотов нет.", kb)
            return
        kb = types.InlineKeyboardMarkup()
        buttons = [
            types.InlineKeyboardButton(
                text=btn_text(f"{fmt_date_short(row['date'])} · {row['cnt']}"),
                callback_data=f"delsld:{service_id}:{row['date']}",
            )
            for row in rows
        ]
        for i in range(0, len(buttons), 2):
            kb.row(*buttons[i:i + 2])
        kb.row(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:delslot"))
        safe_edit(call, title + "Выбери день — покажу свободные окна.", kb)

    elif data.startswith("delsld:"):
        _, sid, date_iso = data.split(":", 2)
        _render_delslot_day(call, int(sid), date_iso)

    elif data.startswith("delsl1:"):
        slot_id = int(data.split(":")[1])
        try:
            row = q_one_checked(
                "SELECT service_id, date, time, is_booked FROM slots WHERE id = %s",
                (slot_id,),
            )
        except DatabaseError as exc:
            logger.exception("Ошибка чтения слота %s для удаления: %s", slot_id, exc)
            alert_admin_error("Удаление слота", exc)
            safe_edit(call, "⚠️ Не удалось загрузить слот: ошибка базы данных. Попробуйте позже.", admin_schedule_kb())
            return
        if not row:
            safe_edit(call, "Слот уже удалён.", admin_schedule_kb())
            return
        if row.get("is_booked"):
            _render_delslot_day(
                call, row["service_id"], row["date"],
                f"⚠️ Слот {row['time']} занят — удалить нельзя.",
            )
            return
        try:
            deleted = q_exec_checked(
                "DELETE FROM slots WHERE id = %s AND is_booked = 0",
                (slot_id,), min_rows=0,
            )
        except DatabaseError as exc:
            logger.exception("Ошибка удаления слота %s: %s", slot_id, exc)
            alert_admin_error("Удаление слота", exc)
            safe_edit(call, "⚠️ Не удалось удалить слот: ошибка базы данных. Попробуйте позже.", admin_schedule_kb())
            return
        if deleted == 1:
            note = f"✅ Слот {row['time']} удалён."
        else:
            note = f"⚠️ Слот {row['time']} не найден или уже занят — удалить нельзя."
        _render_delslot_day(call, row["service_id"], row["date"], note)

    elif data == "adm:deld":
        kb = services_kb("deld")
        if not kb.keyboard:
            safe_edit(call, "Сначала добавь хотя бы одну услугу.", admin_schedule_kb())
            return
        kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:schedule"))
        safe_edit(
            call,
            "🗑 <b>Удаление свободных слотов</b>\n\n"
            "Выбери услугу — покажу дни, где есть свободные окна.\n"
            "Записи клиентов не удаляются.",
            kb,
        )

    elif data.startswith("deld:"):
        service_id = int(data.split(":")[1])
        try:
            service = get_service(service_id)
            rows = q_all_checked("""
                SELECT date, COUNT(*) AS cnt
                FROM slots
                WHERE service_id = %s AND is_booked = 0 AND date >= %s
                GROUP BY date ORDER BY date LIMIT 30
            """, (service_id, today_str()))
        except DatabaseError as exc:
            logger.exception("Не удалось загрузить дни для удаления свободных слотов: %s", exc)
            alert_admin_error("Удаление свободных слотов", exc)
            safe_edit(call, "⚠️ Не удалось загрузить расписание. Попробуйте позже.", admin_schedule_kb())
            return
        title = f"🗑 <b>{esc(service['name']) if service else 'Услуга'}</b>\n\n"
        if not rows:
            kb = types.InlineKeyboardMarkup()
            kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:deld"))
            safe_edit(call, title + "Свободных слотов нет.", kb)
            return
        kb = types.InlineKeyboardMarkup()
        buttons = [
            types.InlineKeyboardButton(
                text=btn_text(f"{fmt_date_short(row['date'])} · {row['cnt']}"),
                callback_data=f"delddate:{service_id}:{row['date']}",
            )
            for row in rows
        ]
        for i in range(0, len(buttons), 2):
            kb.row(*buttons[i:i + 2])
        kb.row(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:deld"))
        safe_edit(call, title + "Выбери день — удалю все свободные окна этого дня.", kb)

    elif data.startswith("delddate:"):
        _, sid, date_iso = data.split(":", 2)
        service_id = int(sid)
        try:
            service = get_service(service_id)
            cnt_row = q_one_checked(
                "SELECT COUNT(*) AS cnt FROM slots "
                "WHERE service_id = %s AND date = %s AND is_booked = 0",
                (service_id, date_iso))
        except DatabaseError as exc:
            logger.exception("Не удалось загрузить день для удаления: %s", exc)
            alert_admin_error("Удаление свободных слотов", exc)
            safe_edit(call, "⚠️ Не удалось загрузить данные дня. Попробуйте позже.", admin_schedule_kb())
            return
        cnt = cnt_row["cnt"] if cnt_row else 0
        kb = types.InlineKeyboardMarkup()
        if cnt:
            kb.add(types.InlineKeyboardButton(
                f"🗑 Удалить {cnt}", callback_data=f"deldok:{service_id}:{date_iso}"))
        kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data=f"deld:{service_id}"))
        safe_edit(
            call,
            f"🗑 <b>{esc(service['name']) if service else 'Услуга'}</b>\n"
            f"📅 {fmt_date(date_iso)}\n\n"
            f"Свободных слотов: <b>{cnt}</b>.\n"
            "Записи клиентов останутся на месте.\n\nУдалить весь день?",
            kb,
        )

    elif data.startswith("deldok:"):
        _, sid, date_iso = data.split(":", 2)
        service_id = int(sid)
        kb = types.InlineKeyboardMarkup()
        kb.add(types.InlineKeyboardButton("🗑 Ещё день", callback_data=f"deld:{service_id}"))
        kb.add(types.InlineKeyboardButton("🏠 В админку", callback_data="adm:menu"))
        try:
            deleted = q_exec_checked(
                "DELETE FROM slots WHERE service_id = %s AND date = %s AND is_booked = 0",
                (service_id, date_iso), min_rows=0)
        except DatabaseError as exc:
            logger.exception("Не удалось удалить свободные слоты %s на %s: %s", service_id, date_iso, exc)
            alert_admin_error("Удаление свободных слотов", exc)
            safe_edit(
                call,
                "⚠️ Не удалось удалить свободные слоты: ошибка базы данных. "
                "Записи клиентов не тронуты.",
                kb,
            )
            return
        safe_edit(
            call,
            f"✅ Удалено слотов: <b>{deleted}</b>\n📅 {fmt_date(date_iso)}\n\n"
            "Записи клиентов не тронуты.",
            kb,
        )

    elif data == "adm:gen_week":
        kb = services_kb("gsvc")
        if not kb.keyboard:
            safe_edit(call, "Сначала добавь хотя бы одну услугу.", admin_schedule_kb())
            return
        kb.add(types.InlineKeyboardButton("◀️ Назад", callback_data="adm:schedule"))
        safe_edit(call, "📅 <b>Расписание на неделе</b>\n\nДля какой услуги?", kb)

    elif data == "adm:gen_go":
        state = get_state(user_id)
        if not state or state.get("step") != "gen_confirm":
            safe_edit(call, "⚠️ Данные устарели. Запусти расписание заново.", admin_menu_kb())
            return
        d = state["data"]
        service_id = int(d["service_id"])
        break_min = int(d["break_min"])
        try:
            # Все изменения расписания идут в одной транзакции: ошибка
            # на любом этапе откатывает и break_min, и свободные слоты.
            with get_conn() as conn:
                with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                    cur.execute(
                        "SELECT id, name, duration, price FROM services "
                        "WHERE id=%s FOR UPDATE", (service_id,)
                    )
                    service = cur.fetchone()
                    if not service:
                        raise LookupError("Услуга не найдена")
                    cur.execute(
                        "UPDATE services SET break_min=%s WHERE id=%s",
                        (break_min, service_id),
                    )
                    if cur.rowcount != 1:
                        raise RuntimeError("Не удалось обновить break_min")
                    cur.execute(
                        "SELECT COUNT(*) AS cnt FROM slots "
                        "WHERE service_id=%s AND is_booked=1",
                        (service_id,),
                    )
                    booked_count = int((cur.fetchone() or {}).get("cnt") or 0)
                    cur.execute(
                        "DELETE FROM slots WHERE service_id=%s AND is_booked=0",
                        (service_id,),
                    )
                    deleted = cur.rowcount
                    if deleted < 0:
                        raise RuntimeError("Не удалось удалить свободные слоты")
                    added, skipped, days_used, capped = generate_slots(
                        service_id, d["start"], d["end"], break_min,
                        int(d["days"]), bool(d["only_weekdays"]), cur=cur,
                    )
        except Exception as exc:
            logger.exception("Ошибка атомарной генерации расписания: %s", exc)
            alert_admin_error("Генерация расписания", exc)
            clear_state(user_id)
            safe_edit(
                call,
                "⚠️ Не удалось обновить расписание. Изменения отменены (rollback), "
                "расписание осталось прежним.",
                admin_menu_kb(),
            )
            return
        clear_state(user_id)
        report = [f"📅 <b>Расписание обновлено: {esc(service['name'])}</b>",
                  f"🕒 {d['start']}–{d['end']} · услуга {service['duration']} мин · перерыв {break_min} мин",
                  f"🗓 Дней: {days_used}" + (" (только будни)" if d["only_weekdays"] else ""),
                  ""]
        report.append(f"🗑 Удалено старых свободных слотов: {deleted}")
        report.append(f"✅ Создано слотов: <b>{added}</b>")
        if booked_count:
            report.append(f"💾 Сохранено записей клиентов: {booked_count}")
        if skipped:
            report.append(f"⏭ Не создано (совпало с записями): {skipped}")
        if capped:
            report.append(f"⚠️ Лимит {MAX_GEN_SLOTS} слотов за раз.")
        if not added and not skipped:
            report.append("😕 Слоты не созданы — проверь рабочие часы и длительность услуги.")
        safe_edit(call, "\n".join(report), admin_menu_kb())

    elif data == "adm:gen_cancel":
        clear_state(user_id)
        safe_edit(call, "🚫 Расписание не изменено.", admin_menu_kb())

    elif data.startswith("gsvc:"):
        service_id = int(data.split(":")[1])
        service = get_service(service_id)
        if not service:
            safe_edit(call, "Услуга не найдена.", admin_menu_kb())
            return
        set_state(user_id, "gen_hours", service_id=service_id)
        safe_edit(call, f"💅 Услуга: <b>{esc(service['name'])}</b>\n\n"
                        "Шаг 1/3. Твои рабочие часы:\n<code>10:00-19:00</code>")

    elif data == "adm:commands":
        clear_state(user_id)
        text = "📖 <b>Команды мастера</b>\n\n" + master_commands_text()
        safe_edit(call, text, admin_commands_kb())

    elif data.startswith("aslot:"):
        service_id = int(data.split(":")[1])
        service = get_service(service_id)
        if not service:
            safe_edit(call, "Услуга не найдена.", admin_menu_kb())
            return
        set_state(user_id, "slot_date", service_id=service_id)
        safe_edit(call, f"➕ Услуга: <b>{esc(service['name'])}</b>\n\n"
                        "Шаг 1/2. Введи дату:\nсегодня / завтра / 15.03 / 2025-03-15")


# ==========================================================
# 8. ТЕКСТОВЫЙ ОБРАБОТЧИК
# ==========================================================

@bot.message_handler(content_types=["text"])
def on_text(message):
    user_id = message.from_user.id
    text = (message.text or "").strip()
    state = get_state(user_id)

    # Кнопки постоянной клавиатуры мастера работают и во время незавершённого ввода.
    if is_admin(user_id) and not is_preview(user_id):
        admin_actions = {
            "📅 Записи": "adm:bookings",
            "🗓 Расписание": "adm:schedule",
            "🧾 Услуги": "adm:services",
            "👥 Клиенты": "adm:clients",
            "📊 Статистика": "adm:stats",
            "⚙️ Ещё": "adm:more",
            "👁 Посмотреть глазами клиента": "preview:enter",
        }
        action = admin_actions.get(text)
        if action:
            _drop_tap(message)
            _drop_question_prompt(message.chat.id)
            clear_state(user_id)
            _clear_active(message.chat.id)
            fake_message = SimpleNamespace(
                chat=message.chat, message_id=message.message_id,
                photo=None, document=None, video=None,
            )
            fake_call = SimpleNamespace(
                id=None, data=action,
                from_user=message.from_user, message=fake_message,
            )
            if action == "preview:enter":
                set_preview(user_id, True)
                clear_pending_steps(message.chat.id)
                send_client_welcome(message.chat.id, user_id, preview=True)
            else:
                handle_admin_callback(fake_call, action)
            return

    # При уходе из ввода вопроса по Reply-кнопке удаляем приглашение и состояние.
    if state and state.get("step") == "await_client_question":
        if text in {BTN_BOOK, BTN_MY, BTN_CANCEL, BTN_PORTFOLIO, BTN_FAQ, BTN_ADMIN}:
            clear_state(user_id)
            _drop_question_prompt(message.chat.id)

    if is_preview(user_id):
        if state and state.get("step") == "await_client_question":
            _submit_client_question(message)
        else:
            safe_send(
                message.chat.id,
                "👁 <b>Предварительный просмотр</b>\n\n"
                "Действия в просмотре не изменяют данные.",
                preview_result_kb(),
            )
        return

    if not state:
        if is_admin(user_id):
            send_admin_panel(message.chat.id)
            return
        _kb_ask = types.InlineKeyboardMarkup()
        _kb_ask.add(types.InlineKeyboardButton(
            "💬 Задать вопрос мастеру", callback_data="faq_start"))
        send_screen(
            message.chat.id,
            "Я всего лишь бот и пока не умею отвечать на сообщения текстом.\n"
            "Но вы можете нажать кнопку ниже, чтобы задать вопрос мастеру 🤍",
            _kb_ask,
        )
        return

    step = state["step"]
    data = state["data"]

    if step in ("await_name", "await_phone", "await_comment", "await_client_question",
                "client_note", "client_search", "client_id_search",
                "edit_faq_text", "broadcast_text",
                "svc_name", "svc_duration", "svc_price",
                "slot_date", "slot_time",
                "gen_hours", "gen_step", "gen_days"):
        _drop_input(message)

    try:
        if step == "reply_to_q":
            save_master_reply(message)
            return

        if step == "await_name":
            if len(text) < 2 or len(text) > 60:
                send_screen(message.chat.id, "✍️ Имя должно быть от 2 до 60 символов. Попробуй ещё раз:")
                return
            try:
                slot = get_slot(int(data.get("slot_id", 0)))
            except DatabaseError as exc:
                logger.exception("Не удалось прочитать слот при вводе имени: %s", exc)
                alert_admin_error("Чтение слота", exc)
                send_screen(
                    message.chat.id,
                    "⚠️ Не удалось загрузить данные о времени. Попробуйте ещё раз чуть позже.",
                    main_menu(user_id),
                )
                return
            try:
                save_client(user_id, text, message.from_user.username or "")
            except DatabaseError as exc:
                logger.exception("Не удалось сохранить имя клиента %s: %s", user_id, exc)
                alert_admin_error("Сохранение имени клиента", exc)
                send_screen(
                    message.chat.id,
                    "⚠️ Не удалось сохранить имя. Попробуй ещё раз чуть позже.",
                    main_menu(user_id),
                )
                return
            clear_state(user_id)
            if not slot or slot["is_booked"]:
                send_screen(message.chat.id, "Это время уже заняли.", main_menu(user_id))
                return
            if slot_is_past(slot["date"], slot["time"]):
                send_screen(message.chat.id, "⏳ Это время уже прошло. Выбери другое время.",
                            main_menu(user_id))
                return
            ask_phone(message.chat.id, user_id, data["slot_id"])
            return

        if step == "await_phone":
            slot_id = int(data.get("slot_id", 0))
            try:
                slot = get_slot(slot_id)
            except DatabaseError as exc:
                logger.exception("Не удалось прочитать слот при вводе телефона: %s", exc)
                alert_admin_error("Чтение слота", exc)
                send_screen(
                    message.chat.id,
                    "⚠️ Не удалось загрузить данные о времени. Попробуйте ещё раз чуть позже.",
                    main_menu(user_id),
                )
                return
            if not slot or slot["is_booked"]:
                clear_state(user_id)
                send_screen(message.chat.id, "Это время уже заняли.", main_menu(user_id))
                return
            if slot_is_past(slot["date"], slot["time"]):
                clear_state(user_id)
                send_screen(message.chat.id, "⏳ Это время уже прошло. Выбери другое время.",
                            main_menu(user_id))
                return
            raw = (text or "").strip()
            if raw.lower() in {"-", "пропустить", "➡️ пропустить", "далее", "➡️ далее"}:
                ask_comment(message.chat.id, user_id, slot_id)
                return
            phone = normalize_phone(raw)
            if not phone:
                ask_phone(
                    message.chat.id, user_id, slot_id,
                    notice="⚠️ Не удалось распознать номер. Напиши его цифрами, например +7 999 123-45-67.",
                )
                return
            if not set_client_phone(user_id, phone):
                ask_phone(
                    message.chat.id, user_id, slot_id,
                    notice="⚠️ Не удалось сохранить телефон. Попробуй ещё раз или нажми «Пропустить».",
                )
                return
            ask_comment(message.chat.id, user_id, slot_id)
            return

        if step == "await_comment":
            if text == "➡️ Далее" or text == "-":
                comment = "-"
            else:
                comment = text
            try:
                slot = get_slot(data["slot_id"])
            except DatabaseError as exc:
                logger.exception("Не удалось прочитать слот при вводе комментария: %s", exc)
                alert_admin_error("Чтение слота", exc)
                send_screen(
                    message.chat.id,
                    "⚠️ Не удалось загрузить данные о времени. Попробуйте ещё раз чуть позже.",
                    main_menu(user_id),
                )
                return
            if not slot:
                clear_state(user_id)
                send_screen(message.chat.id, "Слот не найден. Начни запись заново: /start",
                            main_menu(user_id))
                return
            if slot_is_past(slot["date"], slot["time"]):
                clear_state(user_id)
                send_screen(message.chat.id, "⏳ Это время уже прошло. Выбери другое время.",
                            main_menu(user_id))
                return
            set_state(user_id, "await_confirm", slot_id=data["slot_id"], comment=comment)
            name = get_client_name(user_id) or "Клиент"
            send_screen(message.chat.id, confirm_text(slot, name, comment), confirm_kb(slot["id"]))
            return

        if step == "await_client_question":
            _submit_client_question(message)
            return

        if step == "edit_faq_text":
            save_new_faq(message)
            return

        if step == "broadcast_text":
            if not is_admin(user_id):
                clear_state(user_id)
                return
            clear_state(user_id)
            _run_broadcast(
                message.chat.id, user_id, message.text or "",
                entities=getattr(message, "entities", None),
            )
            return

        if step == "client_id_search":
            if not is_admin(user_id):
                clear_state(user_id)
                return
            raw_id = (text or "").strip()
            if not raw_id.isdigit() or int(raw_id) <= 0 or int(raw_id) > 9223372036854775807:
                send_screen(
                    message.chat.id,
                    "⚠️ ID должен состоять только из цифр и быть положительным числом. Попробуй ещё раз:",
                )
                return
            client_id = int(raw_id)
            try:
                client = get_client(client_id)
                if client:
                    card_text = client_card_text(client)
                    card_kb = client_card_kb(client_id)
            except DatabaseError as exc:
                logger.exception("Не удалось выполнить поиск клиента по ID %s: %s", client_id, exc)
                alert_admin_error("Поиск клиента по ID", exc)
                send_screen(
                    message.chat.id,
                    "⚠️ Не удалось выполнить поиск. Попробуй позже.",
                    admin_menu_kb(),
                )
                return
            clear_state(user_id)
            if not client:
                kb = types.InlineKeyboardMarkup()
                kb.add(types.InlineKeyboardButton("🔎 Искать снова", callback_data="adm:find_id"))
                kb.add(types.InlineKeyboardButton("👥 Все клиенты", callback_data="adm:clients"))
                send_screen(
                    message.chat.id,
                    f"🔎 Клиент с Telegram ID <code>{client_id}</code> не найден.",
                    kb,
                )
                return
            send_screen(
                message.chat.id,
                f"🔎 <b>Клиент найден</b>\n\n{card_text}",
                card_kb,
            )
            return

        if step == "client_note":
            if not is_admin(user_id):
                clear_state(user_id)
                return
            if not text:
                send_screen(message.chat.id, "Напиши текст заметки или «-», чтобы удалить:")
                return
            if len(text) > 1000:
                send_screen(message.chat.id, "Заметка слишком длинная (максимум 1000 символов). Сократи:")
                return
            try:
                client_id = int(data.get("client_id", 0))
            except (TypeError, ValueError):
                clear_state(user_id)
                send_screen(message.chat.id, "⚠️ Данные устарели, открой клиента заново.", admin_menu_kb())
                return
            try:
                set_client_note(client_id, "" if text == "-" else text)
            except DatabaseError as exc:
                logger.exception("Не удалось сохранить заметку клиента %s: %s", client_id, exc)
                alert_admin_error("Сохранение заметки клиента", exc)
                send_screen(message.chat.id, "⚠️ Не удалось сохранить заметку. Попробуй ещё раз чуть позже.")
                return
            _drop_prompt(message.chat.id, data.get("prompt_id"))
            _safe_delete(message.chat.id, getattr(message, "message_id", None))
            clear_state(user_id)
            client = get_client(client_id)
            if client:
                send_screen(message.chat.id,
                            "✅ Заметка сохранена.\n\n" + client_card_text(client),
                            client_card_kb(client_id))
            else:
                send_screen(message.chat.id, "✅ Заметка сохранена.", admin_menu_kb())
            return

        if step == "client_name":
            if not is_admin(user_id):
                clear_state(user_id)
                return
            new_name = (text or "").strip()
            if len(new_name) < 2:
                send_screen(message.chat.id, "Имя слишком короткое. Напиши хотя бы 2 символа:")
                return
            if len(new_name) > 100:
                send_screen(message.chat.id, "Слишком длинно (максимум 100 символов). Сократи:")
                return
            try:
                client_id = int(data.get("client_id", 0))
            except (TypeError, ValueError):
                clear_state(user_id)
                send_screen(message.chat.id, "⚠️ Данные устарели, открой клиента заново.", admin_menu_kb())
                return
            try:
                set_client_name(client_id, new_name)
            except DatabaseError as exc:
                logger.exception("Не удалось сохранить имя клиента %s: %s", client_id, exc)
                alert_admin_error("Сохранение имени клиента", exc)
                send_screen(message.chat.id, "⚠️ Не удалось сохранить имя. Попробуй ещё раз чуть позже.")
                return
            _drop_prompt(message.chat.id, data.get("prompt_id"))
            _safe_delete(message.chat.id, getattr(message, "message_id", None))
            clear_state(user_id)
            client = get_client(client_id)
            if client:
                send_screen(message.chat.id, "✅ Имя сохранено.\n\n" + client_card_text(client),
                            client_card_kb(client_id))
            else:
                send_screen(message.chat.id, "✅ Имя сохранено.", admin_menu_kb())
            return

        if step == "client_search":
            if not is_admin(user_id):
                clear_state(user_id)
                return
            if len(text) < 2:
                send_screen(message.chat.id, "Введи хотя бы 2 символа имени:")
                return
            try:
                rows = q_all_checked("""
                    SELECT user_id, name, username, notes, is_blacklisted
                    FROM clients
                    WHERE name ILIKE %s
                    ORDER BY name NULLS LAST, user_id
                    LIMIT 30
                """, (f"%{text}%",))
            except DatabaseError as exc:
                logger.exception("Не удалось выполнить поиск клиента по имени: %s", exc)
                alert_admin_error("Поиск клиента по имени", exc)
                send_screen(message.chat.id, "⚠️ Не удалось выполнить поиск. Попробуй позже.")
                return
            _safe_delete(message.chat.id, getattr(message, "message_id", None))
            clear_state(user_id)
            if not rows:
                kb = types.InlineKeyboardMarkup()
                kb.add(types.InlineKeyboardButton("🔎 Искать снова", callback_data="adm:clients_find"))
                kb.add(types.InlineKeyboardButton("👥 Все клиенты", callback_data="adm:clients"))
                send_screen(message.chat.id, f"🔎 По запросу «{esc(text)}» никого не нашёл.", kb)
                return
            send_screen(message.chat.id, f"🔎 <b>Найдено: {len(rows)}</b>\nВыбери клиента:",
                        clients_list_kb(rows))
            return

        if step == "svc_name":
            if not is_admin(user_id):
                clear_state(user_id)
                return
            if len(text) < 2 or len(text) > 80:
                send_screen(message.chat.id, "Название должно быть 2–80 символов:")
                return
            set_state(user_id, "svc_duration", name=text)
            _delete_user_inputs(message.chat.id)
            send_screen(message.chat.id, "Шаг 2/3. Длительность в минутах:")
            return

        if step == "svc_duration":
            if not is_admin(user_id):
                clear_state(user_id)
                return
            if not text.isdigit() or not (5 <= int(text) <= 600):
                send_screen(message.chat.id, "Нужно число от 5 до 600:")
                return
            set_state(user_id, "svc_price", name=data["name"], duration=int(text))
            _delete_user_inputs(message.chat.id)
            send_screen(message.chat.id, "Шаг 3/3. Цена в рублях:")
            return

        if step == "svc_price":
            if not is_admin(user_id):
                clear_state(user_id)
                return
            digits = text.replace(" ", "").replace("₽", "")
            if not digits.isdigit() or int(digits) > 1_000_000:
                send_screen(message.chat.id, "Нужно целое число:")
                return
            price = int(digits)
            try:
                q_exec_checked(
                    "INSERT INTO services (name, duration, price) VALUES (%s,%s,%s)",
                    (data["name"], data["duration"], price), min_rows=1,
                )
            except DatabaseError as exc:
                logger.exception("Не удалось добавить услугу: %s", exc)
                alert_admin_error("Добавление услуги", exc)
                send_screen(
                    message.chat.id,
                    "⚠️ Не удалось сохранить услугу. Попробуй ещё раз чуть позже.",
                    main_menu(user_id),
                )
                return
            clear_state(user_id)
            _delete_user_inputs(message.chat.id)
            send_screen(
                message.chat.id,
                f"✅ <b>Услуга добавлена</b>\n\n"
                f"💅 {esc(data['name'])}\n"
                f"⏱ {data['duration']} мин · 💰 {price} ₽\n\n"
                "⚙️ Выбери раздел:",
                admin_menu_kb(),
            )
            return

        if step == "slot_date":
            if not is_admin(user_id):
                clear_state(user_id)
                return
            date_iso = parse_date_input(text)
            if not date_iso:
                send_screen(message.chat.id, "❗️ Не понял дату. Примеры: завтра, 15.03, 2025-03-15")
                return
            if date_iso < today_str():
                send_screen(message.chat.id, "❗️ Дата в прошлом.")
                return
            set_state(user_id, "slot_time", service_id=data["service_id"], date=date_iso)
            send_screen(message.chat.id,
                      f"🗓 Дата: <b>{fmt_date(date_iso)}</b>\n\n"
                      "Шаг 2/2. Введи время (можно несколько через запятую):\n10:00, 11:30, 13:00")
            return

        if step == "slot_time":
            if not is_admin(user_id):
                clear_state(user_id)
                return
            times, bad = parse_times_input(text)
            if not times:
                send_screen(message.chat.id, "❗️ Не понял время. Формат ЧЧ:ММ")
                return
            service_id = int(data["service_id"])
            date_iso = data["date"]
            added, skipped = [], []
            db_error = False
            try:
                for t in times:
                    exists = q_one_checked(
                        "SELECT id FROM slots WHERE service_id = %s AND date = %s AND time = %s",
                        (service_id, date_iso, t),
                    )
                    if exists:
                        skipped.append(t)
                        continue
                    inserted = q_exec_checked(
                        "INSERT INTO slots (service_id, date, time, is_booked) VALUES (%s,%s,%s, 0)",
                        (service_id, date_iso, t), min_rows=0,
                    )
                    if inserted == 1:
                        added.append(t)
                    else:
                        skipped.append(t)
            except DatabaseError as exc:
                db_error = True
                logger.exception("Ошибка добавления слотов: %s", exc)
                alert_admin_error("Добавление слотов", exc)
            clear_state(user_id)
            _delete_user_inputs(message.chat.id)
            service = None
            try:
                service = get_service(service_id)
            except DatabaseError as exc:
                logger.exception("Не удалось прочитать услугу %s после добавления слотов: %s", service_id, exc)
                alert_admin_error("Чтение услуги", exc)
            report = [f"💅 <b>{esc(service['name'] if service else 'услуга')}</b>\n🗓 {fmt_date(date_iso)}"]
            if added:
                report.append("✅ Добавлено: " + ", ".join(added))
            if skipped:
                report.append("⏭ Пропущено: " + ", ".join(skipped))
            if bad:
                report.append("⚠️ Не распознано: " + ", ".join(bad))
            if db_error:
                report.append("⚠️ Ошибка базы данных: часть слотов могла не добавиться. Проверь расписание.")
            send_screen(message.chat.id, "\n".join(report) + "\n\n⚙️ Выбери раздел:", admin_menu_kb())
            return

        if step == "gen_hours":
            if not is_admin(user_id):
                clear_state(user_id)
                return
            rng = parse_hours_range(text)
            if not rng:
                send_screen(message.chat.id, "❗️ Формат: <code>10:00-19:00</code>")
                return
            set_state(user_id, "gen_step", service_id=data["service_id"], start=rng[0], end=rng[1])
            _delete_user_inputs(message.chat.id)
            send_screen(message.chat.id,
                      f"🕒 Часы: <b>{rng[0]}–{rng[1]}</b>\n\n"
                      "Шаг 2/3. Перерыв между записями, мин:\n<code>0</code> · <code>10</code> · <code>15</code> · <code>20</code>")
            return

        if step == "gen_step":
            if not is_admin(user_id):
                clear_state(user_id)
                return
            if not text.isdigit() or not (0 <= int(text) <= 120):
                send_screen(message.chat.id, "Нужно число от 0 до 120:")
                return
            set_state(user_id, "gen_days", service_id=data["service_id"],
                      start=data["start"], end=data["end"], break_min=int(text))
            _delete_user_inputs(message.chat.id)
            send_screen(message.chat.id,
                      "Шаг 3/3. На сколько дней вперёд? (1–60)\n\n"
                      "Добавь <b>будни</b>, чтобы пропустить Сб и Вс:\n"
                      "<code>7</code> · <code>14</code> · <code>14 будни</code>")
            return

        if step == "gen_days":
            if not is_admin(user_id):
                clear_state(user_id)
                return
            only_weekdays = "будн" in text.lower()
            digits = re.sub(r"\D", "", text)
            if not digits or not (1 <= int(digits) <= 60):
                send_screen(message.chat.id, "Нужно число от 1 до 60.")
                return
            service_id = int(data["service_id"])
            try:
                service = get_service(service_id)
            except DatabaseError as exc:
                logger.exception("Не удалось прочитать услугу %s перед генерацией: %s", service_id, exc)
                alert_admin_error("Генерация расписания", exc)
                send_screen(
                    message.chat.id,
                    "⚠️ Не удалось загрузить услугу. Попробуй ещё раз чуть позже.",
                    main_menu(user_id),
                )
                return
            if not service:
                clear_state(user_id)
                send_screen(message.chat.id, "Услуга не найдена.")
                return
            set_state(user_id, "gen_confirm", service_id=service_id,
                      start=data["start"], end=data["end"],
                      break_min=int(data["break_min"]), days=int(digits),
                      only_weekdays=only_weekdays)
            kb = types.InlineKeyboardMarkup()
            kb.add(types.InlineKeyboardButton("✅ Продолжить", callback_data="adm:gen_go"))
            kb.add(types.InlineKeyboardButton("🚫 Отмена", callback_data="adm:gen_cancel"))
            days_line = f"🗓 Дней: {int(digits)}"
            if only_weekdays:
                days_line += " (только будни)"
            send_screen(message.chat.id,
                "⚠️ <b>Пересоздание расписания</b>\n\n"
                f"💅 {esc(service['name'])}\n"
                f"🕒 {data['start']}–{data['end']}\n"
                f"⏱ Услуга: {service['duration']} мин\n"
                f"☕️ Перерыв: {int(data['break_min'])} мин\n"
                f"{days_line}\n\n"
                "Все старые свободные слоты этой услуги будут удалены и созданы заново.\n"
                "Записи клиентов сохранятся.\n\n"
                "Продолжить?",
                reply_markup=kb)
            return

        clear_state(user_id)
        send_screen(message.chat.id, "🔄 Диалог сброшен.", main_menu(user_id))

    except Exception as exc:
        logger.exception("Ошибка в шаге '%s': %s", step, exc)
        alert_admin_error(f"Шаг: {step}", exc)
        clear_state(user_id)
        send_screen(message.chat.id, "⚠️ Ошибка обработки. Начни заново: /start", main_menu(user_id))


@bot.message_handler(content_types=["photo", "sticker", "voice", "video", "document",
                                    "audio", "location", "contact", "animation"])
def on_other_content(message):
    user_id = message.from_user.id
    contact = getattr(message, "contact", None)
    if not is_preview(user_id) and contact is not None:
        state = get_state(user_id)
        if state and state.get("step") == "await_phone":
            data = state.get("data") or {}
            slot_id = int(data.get("slot_id", 0))
            try:
                slot = get_slot(slot_id)
            except DatabaseError as exc:
                logger.exception("Не удалось прочитать слот при отправке контакта: %s", exc)
                alert_admin_error("Чтение слота", exc)
                send_screen(
                    message.chat.id,
                    "⚠️ Не удалось загрузить данные о времени. Попробуйте ещё раз чуть позже.",
                    main_menu(user_id),
                )
                return
            if not slot or slot["is_booked"]:
                clear_state(user_id)
                send_screen(message.chat.id, "Это время уже заняли.", main_menu(user_id))
                return
            if slot_is_past(slot["date"], slot["time"]):
                clear_state(user_id)
                send_screen(message.chat.id, "⏳ Это время уже прошло. Выбери другое время.",
                            main_menu(user_id))
                return
            if isinstance(contact, dict):
                raw_phone = contact.get("phone_number", "")
            else:
                raw_phone = getattr(contact, "phone_number", "")
            phone = normalize_phone(raw_phone)
            if not phone:
                ask_phone(
                    message.chat.id, user_id, slot_id,
                    notice="⚠️ Не удалось прочитать номер из контакта. Напиши его текстом.",
                )
                return
            if not set_client_phone(user_id, phone):
                ask_phone(
                    message.chat.id, user_id, slot_id,
                    notice="⚠️ Не удалось сохранить телефон. Попробуй ещё раз или нажми «Пропустить».",
                )
                return
            _drop_input(message)
            ask_comment(message.chat.id, user_id, slot_id)
            return
    _kb_ask = types.InlineKeyboardMarkup()
    _kb_ask.add(types.InlineKeyboardButton(
        "💬 Задать вопрос мастеру", callback_data="faq_start"))
    send_screen(
        message.chat.id,
        "Я всего лишь бот и пока не умею отвечать на сообщения текстом.\n"
        "Но вы можете нажать кнопку ниже, чтобы задать вопрос мастеру 🤍",
        _kb_ask,
    )


# ---------- Планировщик ----------
def _alert_reminder_schedule_error(slot_id: int, exc: Exception) -> None:
    try:
        alert_admin_error("Создание напоминаний", exc)
    except Exception as alert_exc:
        logger.exception(
            "Не удалось уведомить мастера об ошибке напоминаний %s: %s",
            slot_id, alert_exc,
        )


def schedule_slot_reminders(slot_id: int, user_id: int, service_name: str,
                           date_iso: str, time_hm: str) -> str:
    """Планирует напоминания за сутки и за 3 часа.

    Возвращает:
    - "ok" — есть хотя бы одно ожидающее напоминание (создано или уже было);
    - "none_due" — запись активна, но актуальных времён напоминаний не осталось;
    - "inactive" — слот не забронирован или принадлежит другому клиенту;
    - "error" — ошибка БД/сохранения (запись при этом не отменяется).
    """
    try:
        moment = datetime.strptime(f"{date_iso} {time_hm}", "%Y-%m-%d %H:%M")
    except (TypeError, ValueError) as exc:
        logger.exception("Напоминания для слота %s: %s", slot_id, exc)
        _alert_reminder_schedule_error(slot_id, exc)
        return "error"
    text = f"У вас запись на {esc(service_name)} к {esc(MASTER_NAME)}"
    now_aware = now_local()
    if now_aware.tzinfo is None:
        now_aware = localize_salon(now_aware)
    zone = salon_tz()
    visit_aware = localize_salon(moment)
    visit_utc = visit_aware.astimezone(timezone.utc)
    now_utc = now_aware.astimezone(timezone.utc)
    scheduled_count = 0
    try:
        with get_conn() as conn:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(
                    "SELECT is_booked, client_id FROM slots WHERE id = %s FOR UPDATE",
                    (slot_id,),
                )
                slot = cur.fetchone()
                if not slot or not slot["is_booked"] or slot["client_id"] != user_id:
                    logger.info("Напоминания для слота %s не созданы: запись неактивна", slot_id)
                    return "inactive"
                for kind, delta in (("confirm", timedelta(hours=24)), ("nudge", timedelta(hours=3))):
                    when_utc = visit_utc - delta
                    if when_utc <= now_utc:
                        cur.execute(
                            "UPDATE reminders SET is_sent = 1 "
                            "WHERE slot_id = %s AND kind = %s AND is_sent = 0",
                            (slot_id, kind),
                        )
                        if cur.rowcount:
                            logger.info(
                                "Напоминание %s для слота %s снято: время уже прошло",
                                kind, slot_id,
                            )
                        continue
                    cur.execute(
                        "SELECT 1 FROM reminders "
                        "WHERE slot_id = %s AND kind = %s AND is_sent = 0 LIMIT 1",
                        (slot_id, kind),
                    )
                    if cur.fetchone():
                        scheduled_count += 1
                        continue
                    when_local = when_utc.astimezone(zone)
                    cur.execute(
                        "INSERT INTO reminders (user_id, text, remind_time, slot_id, kind) "
                        "VALUES (%s, %s, %s, %s, %s)",
                        (user_id, text, when_local.strftime("%Y-%m-%d %H:%M"), slot_id, kind),
                    )
                    if cur.rowcount != 1:
                        raise RuntimeError(
                            f"Напоминание {kind} для слота {slot_id} не сохранено"
                        )
                    scheduled_count += 1
    except Exception as exc:
        logger.exception("Напоминания для слота %s не созданы: %s", slot_id, exc)
        _alert_reminder_schedule_error(slot_id, exc)
        return "error"
    return "ok" if scheduled_count > 0 else "none_due"


REMINDERS_ADVISORY_LOCK_KEY = 0x4D4149534F4E


def check_reminders():
    now = now_local()
    if now.tzinfo is None:
        now = localize_salon(now)
    now_str = now.strftime("%Y-%m-%d %H:%M")
    contact = f"\n\n📞 Связь с мастером: {esc(MASTER_CONTACT)}" if MASTER_CONTACT else ""
    conn = None
    lock_acquired = False
    try:
        conn = _connect_db()
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT pg_try_advisory_lock(%s) AS locked",
                (REMINDERS_ADVISORY_LOCK_KEY,),
            )
            lock_row = cur.fetchone()
            lock_acquired = bool(lock_row and lock_row["locked"])
            conn.commit()
            if not lock_acquired:
                logger.info("Проверка напоминаний уже выполняется другим экземпляром")
                return
            cur.execute("""
                SELECT id, user_id, text, remind_time, slot_id, kind
                FROM reminders
                WHERE is_sent = 0 AND remind_time <= %s
                ORDER BY remind_time
            """, (now_str,))
            due = cur.fetchall()
            conn.commit()
            for row in due:
                r_id = row["id"]
                user_id = row["user_id"]
                text = row["text"]

                def _mark_reminder_sent(reminder_id):
                    try:
                        cur.execute("UPDATE reminders SET is_sent=1 WHERE id=%s", (reminder_id,))
                        if cur.rowcount != 1:
                            logger.warning(
                                "Напоминание %s: is_sent не обновлён (rowcount=%s)",
                                reminder_id, cur.rowcount,
                            )
                            conn.rollback()
                            return False
                        conn.commit()
                        return True
                    except Exception as exc:
                        logger.exception("Не удалось отметить напоминание %s отправленным: %s", reminder_id, exc)
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                        return False

                try:
                    remind_dt = datetime.strptime(row["remind_time"], "%Y-%m-%d %H:%M")
                except (TypeError, ValueError):
                    if not _mark_reminder_sent(r_id):
                        alert_admin_error("Фиксация напоминания", RuntimeError("не удалось снять некорректное напоминание"))
                    continue
                remind_aware = localize_salon(remind_dt)
                slot_id = row.get("slot_id")
                slot = None
                if slot_id:
                    try:
                        slot = get_slot(slot_id)
                    except DatabaseError as exc:
                        logger.exception(
                            "Напоминание %s: не удалось прочитать слот %s: %s",
                            r_id, slot_id, exc,
                        )
                        alert_admin_error("Чтение слота для напоминания", exc)
                        continue
                    if not (slot and slot["is_booked"] and slot["client_id"] == user_id):
                        if not _mark_reminder_sent(r_id):
                            alert_admin_error("Фиксация напоминания", RuntimeError("не удалось снять напоминание неактивной записи"))
                        continue
                    try:
                        visit_at = datetime.strptime(f"{slot['date']} {slot['time']}", "%Y-%m-%d %H:%M")
                    except (TypeError, ValueError):
                        visit_at = None
                    deadline = localize_salon(visit_at) if visit_at else None
                    deadline = deadline or (remind_aware + timedelta(hours=6))
                else:
                    deadline = remind_aware + timedelta(minutes=15)
                if now >= deadline:
                    logger.warning("Напоминание %s просрочено (%s) — пропущено",
                                   r_id, deadline.strftime("%Y-%m-%d %H:%M"))
                    if not _mark_reminder_sent(r_id):
                        alert_admin_error("Фиксация напоминания", RuntimeError("не удалось снять просроченное напоминание"))
                    continue

                try:
                    sent = False
                    kind = row.get("kind") or "plain"
                    if slot:
                        when_text = (f"Сегодня в {slot['time']}" if kind == "nudge"
                                     else f"{fmt_date(slot['date'])} в {slot['time']}")
                        when_word = "Сегодня" if kind == "nudge" else "Завтра"
                        svc = slot["service_name"] or "услуга"
                        image = render_reminder_banner(
                            MASTER_NAME or "мастер",
                            when_text,
                            [("Услуга", f"{svc} · {slot['duration'] or 0} мин"),
                             ("Адрес", STUDIO_ADDRESS),
                             ("Код", f"AB-{int(slot_id):04d}")],
                            "Подтвердите запись кнопкой ниже.",
                        )
                        kb = types.InlineKeyboardMarkup()
                        kb.row(
                            types.InlineKeyboardButton(
                                "✅ Приду, всё в силе", callback_data=f"cf:{int(slot_id)}"),
                            types.InlineKeyboardButton(
                                "❌ Отменить запись", callback_data=f"cc:{int(slot_id)}"),
                        )
                        if can_move(slot):
                            kb.add(types.InlineKeyboardButton(
                                "⏰ Перенести", callback_data=f"mv:{int(slot_id)}"))
                        cap = (f"⏰ <b>Напоминание о визите</b>\n\n"
                               f"Здравствуйте! {when_word} ждем вас на {esc(svc)}.\n"
                               "Пожалуйста, подтвердите запись или предупредите, "
                               "если планы изменились.")
                        if image:
                            sent = bot.send_photo(
                                user_id, image,
                                caption=cap,
                                reply_markup=kb,
                            ) is not None
                        if not sent:
                            bot.send_message(user_id, cap,
                                parse_mode='HTML', reply_markup=kb)
                            sent = True
                    if not sent:
                        bot.send_message(user_id,
                            f"⏰ <b>Напоминание:</b> {text}{contact}",
                            parse_mode='HTML')
                except Exception as e:
                    reason = str(e).lower()
                    if ("bot was blocked" in reason or "chat not found" in reason
                            or "user is deactivated" in reason):
                        logger.warning("Напоминание %s доставить нельзя (%s) — снимаю", r_id, e)
                        if not _mark_reminder_sent(r_id):
                            alert_admin_error("Фиксация напоминания", RuntimeError("не удалось снять недоставимое напоминание"))
                        continue
                    logger.warning("Напоминание %s не отправлено: %s", r_id, e)
                    continue
                if not _mark_reminder_sent(r_id):
                    logger.warning(
                        "Напоминание %s отправлено, но is_sent=1 не зафиксирован; "
                        "повторная отправка возможна в следующем тике",
                        r_id,
                    )
                    alert_admin_error("Фиксация напоминания", RuntimeError("не удалось обновить is_sent после отправки"))
    except Exception:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        raise
    finally:
        if conn is not None:
            try:
                if lock_acquired:
                    with conn.cursor() as unlock_cur:
                        unlock_cur.execute(
                            "SELECT pg_advisory_unlock(%s)",
                            (REMINDERS_ADVISORY_LOCK_KEY,),
                        )
                        unlock_row = unlock_cur.fetchone()
                    if not unlock_row or not bool(unlock_row[0]):
                        logger.warning("Advisory lock напоминаний не был снят")
                    conn.commit()
            except Exception as exc:
                logger.warning("Не удалось снять advisory lock напоминаний: %s", exc)
            finally:
                try:
                    conn.close()
                except Exception:
                    pass


def run_scheduler():
    schedule.every(1).minutes.do(check_reminders)
    schedule.every(1).minutes.do(flush_error_queue)
    while True:
        try:
            schedule.run_pending()
        except Exception as exc:
            logger.exception("Планировщик: %s", exc)
            alert_admin_error("Планировщик напоминаний", exc)
        time.sleep(1)


_scheduler_thread = None
_scheduler_lock = threading.Lock()


def scheduler_disabled() -> bool:
    raw = (os.getenv("BOT_DISABLE_SCHEDULER") or "").strip().lower()
    return raw in ("1", "true", "yes")


def start_scheduler() -> bool:
    global _scheduler_thread
    if scheduler_disabled():
        logger.info("Планировщик отключён: BOT_DISABLE_SCHEDULER")
        return False
    with _scheduler_lock:
        if _scheduler_thread is not None and _scheduler_thread.is_alive():
            return False
        _scheduler_thread = threading.Thread(
            target=run_scheduler, daemon=True, name="scheduler")
        _scheduler_thread.start()
        logger.info("Планировщик запущен")
        return True


# ==========================================================
# 9. FLASK-ЗАГЛУШКА (health-check для Render)
# ==========================================================

def start_web_server() -> None:
    port_raw = (os.getenv("PORT") or "").strip()
    if not port_raw:
        logger.info("PORT не задан — веб-сервер не запускаю.")
        return
    try:
        from flask import Flask
    except ImportError:
        logger.warning("Flask не установлен — health-check пропущен.")
        return

    app = Flask(__name__)

    @app.route("/")
    @app.route("/health")
    def health():
        return "Bot is alive", 200

    def run():
        try:
            app.run(host="0.0.0.0", port=int(port_raw), debug=False, use_reloader=False)
        except Exception as exc:
            logger.error("Веб-сервер упал: %s", exc)
            alert_admin_error("Веб-сервер (health-check)", exc)

    threading.Thread(target=run, daemon=True, name="flask-health").start()
    logger.info("Health-check сервер запущен на порту %s", port_raw)


# ==========================================================
# 10. ТОЧКА ВХОДА
# ==========================================================

POLLING_INSTANCE_LOCK_KEY = 0x4D41494C4F434B
_instance_lock_conn = None


def acquire_instance_lock() -> bool:
    """Не даёт запустить второй polling-экземпляр на той же базе."""
    global _instance_lock_conn
    conn = _connect_db()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT pg_try_advisory_lock(%s) AS locked",
                (POLLING_INSTANCE_LOCK_KEY,),
            )
            row = cur.fetchone()
        conn.commit()
        if isinstance(row, dict):
            locked = bool(row.get("locked"))
        else:
            locked = bool(row and row[0])
        if not locked:
            conn.close()
            return False
        _instance_lock_conn = conn
        return True
    except Exception:
        try:
            conn.close()
        finally:
            raise


def main() -> None:
    init_db()
    try:
        if not acquire_instance_lock():
            logger.error(
                "Другой экземпляр бота уже запущен для этой базы. "
                "Второй экземпляр не запускается."
            )
            return
    except Exception as exc:
        logger.exception("Не удалось получить блокировку единственного экземпляра: %s", exc)
        alert_admin_error("Блокировка экземпляра", exc)
        raise
    sync_salon_timezone_from_env()
    start_web_server()
    start_scheduler()

    try:
        me = bot.get_me()
        logger.info("Бот @%s запущен. ADMIN_ID=%s, TZ=%s", me.username, ADMIN_ID, salon_tz_name())
    except Exception as exc:
        logger.error("Не удалось проверить токен (get_me): %s", exc)
        alert_admin_error("Проверка токена (get_me)", exc)

    while True:
        try:
            # Политика: накопившиеся обновления Telegram не выбрасываем при
            # перезапуске; устаревшие действия безопасно отклоняются handlers.
            bot.delete_webhook(drop_pending_updates=False)
            bot.infinity_polling(
                none_stop=True,
                timeout=30,
                long_polling_timeout=30,
                skip_pending=False,
            )
        except Exception as exc:
            logger.exception("Polling прервался: %s. Перезапуск через 10 сек...", exc)
            alert_admin_error("Polling (связь с Telegram)", exc)
            time.sleep(10)


if __name__ == "__main__":
    main()
