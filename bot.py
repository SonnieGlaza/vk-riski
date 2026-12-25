import asyncio
from contextlib import contextmanager
import vk_api
from vk_api.utils import get_random_id
import difflib
import re
import os
import json
import time
import tempfile
import threading
import logging
import psycopg2
from psycopg2.extras import RealDictCursor
from psycopg2 import pool as psycopg2_pool
from datetime import datetime, date, timedelta
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import PlainTextResponse
import requests
from requests.adapters import HTTPAdapter
import concurrent.futures
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.properties import PageSetupProperties

try:  # разбор «какой работы проведено» из файла или текста (см. work_import.py)
    import work_import
except ImportError:  # pragma: no cover — файл рядом со скриптом, а не в sys.path
    import sys as _sys

    _sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        import work_import
    except ImportError:
        # Файл не попал в сборку — из-за помощника бот падать не должен:
        # анкеты, рассылки и выгрузки работают, а «/работа» честно скажет, что недоступна.
        work_import = None
        logging.getLogger("vk_bot").warning(
            "work_import.py не найден: загрузка истории работы отключена"
        )

# --- ЛОГИРОВАНИЕ ---
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("vk_bot")

def log_msg(msg):
    print(f"[BOT] {msg}", flush=True)

# --- РЕГЕКСЫ ---
PHONE_PATTERN = re.compile(r'^(\+7|7|8)?[\s\-]?\(?\d{3}\)?[\s\-]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}$')
# Телефон в свободном тексте: «+7 (912) 345-67-89», «8 922 333 44 55» и т. п.
PHONE_CANDIDATE_PATTERN = re.compile(r"\+?\d[\d\s().\-]{6,}\d")
# Телефон с кодом страны/междугородним префиксом и любыми разделителями.
PHONE_STRICT_PATTERN = re.compile(
    r"(?<!\d)(?:\+7|8|7)[\s\-().]*\d{3}[\s\-().]*\d{3}[\s\-().]*\d{2}"
    r"[\s\-().]*\d{2}(?!\d)"
)
EMAIL_PATTERN = re.compile(r'^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$')
NAME_PATTERN = re.compile(r"^[а-яёА-ЯЁa-zA-Z]+(?:['\-][а-яёА-ЯЁa-zA-Z]+)*$")

# --- ПРЕДВЫЧИСЛЕННЫЕ КЛАВИАТУРЫ ---
KB_START = json.dumps({"one_time": False, "buttons": [[{"action": {"type": "text", "label": "Начать анкету"}, "color": "positive"}]]})
KB_RESTART = json.dumps({"one_time": False, "buttons": [
    [{"action": {"type": "text", "label": "🔄 Пройти заново"}, "color": "negative"}]
]})
# Подтверждение загрузки истории работы (см. «/работа»).
KB_WORK_IMPORT = json.dumps({"one_time": True, "buttons": [[
    {"action": {"type": "text", "label": "Загрузить"}, "color": "positive"},
    {"action": {"type": "text", "label": "Отмена"}, "color": "negative"}
]]})

# --- ВСПОМОГАТЕЛЬНЫЕ ---
def format_numbered_list(items, start_from=1, truncate=True):
    lines = []
    for i, item in enumerate(items, start=start_from):
        if truncate and len(item) > 80:
            item = item[:77] + "…"
        lines.append(f"{i} — {item}")
    return "\n".join(lines)


def validate_fio(text):
    text = text.strip()
    lower = text.lower()
    if lower in ("начать анкету", "пройти заново", "🔄 пройти заново", "/restart"):
        return False, (
            "Кажется, вы нажали кнопку вместо ответа 🙂\n"
            "Пожалуйста, укажите Фамилию Имя и Отчество через пробел.\n"
            "Например: Иванов Иван Иванович\n"
            "Если отчества нет — поставьте «-» (например: Иванов Иван -)."
        )
    parts = text.split()
    if len(parts) != 3:
        return False, (
            "Нужно указать ровно три слова: Фамилия, Имя, Отчество — через пробел.\n"
            "Например: Иванов Иван Иванович\n"
            "Если отчества нет — поставьте «-» (например: Иванов Иван -)."
        )
    surname, first_name, patronymic = parts
    errors = []
    if not NAME_PATTERN.match(surname) or len(surname) < 2:
        errors.append("фамилия")
    if not NAME_PATTERN.match(first_name) or len(first_name) < 2:
        errors.append("имя")
    if patronymic != "-" and (not NAME_PATTERN.match(patronymic) or len(patronymic) < 2):
        errors.append("отчество")
    if errors:
        hint = (
            "Проверьте следующие поля: " + ", ".join(errors) + ".\n"
            "Используйте только буквы (допускается дефис в двойных фамилиях).\n"
            "Если отчества нет — поставьте «-» (например: Иванов Иван -)."
        )
        return False, hint

    def cap(s):
        if s == "-":
            return s
        return "-".join(p.capitalize() for p in s.split("-"))

    normalized = f"{cap(surname)} {cap(first_name)} {cap(patronymic)}"
    return True, normalized


def _phone_from_digits(digits):
    """+7XXXXXXXXXX из строки цифр (10 или 11 цифр с 7/8 в начале)."""
    if len(digits) == 11 and digits[0] in "78":
        return "+7" + digits[1:]
    if len(digits) == 10:
        return "+7" + digits
    return None


def _extract_phone(text):
    """Первый телефон из текста: пробелы, скобки и дефисы допускаются."""
    text = text or ""
    # 1. Номер с префиксом 7/8 и любыми разделителями.
    for match in PHONE_STRICT_PATTERN.finditer(text):
        phone = _phone_from_digits(re.sub(r"\D", "", match.group(0)))
        if phone:
            return phone
    # 2. Просто 10 цифр подряд (номер без кода страны).
    for run in re.findall(r"(?<!\d)\d{10}(?!\d)", text):
        phone = _phone_from_digits(run)
        if phone:
            return phone
    # 3. Номер, разбитый на группы без префикса («912 111-22-33»).
    for candidate in PHONE_CANDIDATE_PATTERN.findall(text):
        phone = _phone_from_digits(re.sub(r"\D", "", candidate))
        if phone:
            return phone
        for piece in re.split(r"\s+", candidate.strip()):
            phone = _phone_from_digits(re.sub(r"\D", "", piece))
            if phone:
                return phone
    return None


def validate_contacts(text):
    text = text.strip()
    email = None
    # Телефон ищем по всему тексту: «+7 (912) 345-67-89» — один телефон,
    # а разбивка на слова его бы потеряла.
    for part in re.split(r'[\s,;]+', text):
        part = part.strip()
        if part and email is None and EMAIL_PATTERN.match(part):
            email = part.lower()
    phone = _extract_phone(text)
    if phone or email:
        contacts = []
        if phone:
            contacts.append(phone)
        if email:
            contacts.append(email)
        return True, "; ".join(contacts)
    return False, None


# ================= НАСТРОЙКИ ИЗ ENV =================
VK_TOKEN = os.getenv("VK_TOKEN")
ADMIN_IDS = set(map(int, os.getenv("ADMIN_IDS", "").split(","))) if os.getenv("ADMIN_IDS") else set()
GROUP_ID = int(os.getenv("GROUP_ID"))
DATABASE_URL = os.getenv("DATABASE_URL")
CALLBACK_CONFIRM_TOKEN = os.getenv("CALLBACK_CONFIRM_TOKEN", "")

if not VK_TOKEN or not DATABASE_URL:
    raise ValueError("Не заданы переменные окружения VK_TOKEN или DATABASE_URL")
# =====================================================

# ----------------- VK СЕССИЯ С ТАЙМАУТОМ -----------------
vk_session_type = getattr(vk_api, "VkApiGroup", vk_api.VkApi)
vk_session = vk_session_type(token=VK_TOKEN)
vk = vk_session.get_api()
# Keep-alive pool aligned with the message worker count (requests defaults to 10).
vk_session.http.mount("https://", HTTPAdapter(pool_connections=30, pool_maxsize=30))

_original_request = vk_session.http.request

def _patched_request(method, url, **kwargs):
    kwargs.setdefault("timeout", 5)
    return _original_request(method, url, **kwargs)

vk_session.http.request = _patched_request

# ----------------- ПУЛ СОЕДИНЕНИЙ БД -----------------
db_pool = None
_inbox_context = threading.local()
_inbox_wake = threading.Event()
_outbox_wake = threading.Event()

class _BorrowedConnection:
    """Connection facade that keeps handler writes inside the inbox transaction."""
    def __init__(self, connection):
        self.connection = connection

    def cursor(self, *args, **kwargs):
        return self.connection.cursor(*args, **kwargs)

    def commit(self):
        # The inbox worker commits the full state + outbox transaction.
        return None

    def rollback(self):
        return self.connection.rollback()

def _current_inbox_context():
    return getattr(_inbox_context, "current", None)

def init_db_pool():
    global db_pool
    dsn = DATABASE_URL
    if "?" in dsn:
        dsn += "&connect_timeout=5"
    else:
        dsn += "?connect_timeout=5"
    db_pool = psycopg2_pool.ThreadedConnectionPool(
        minconn=2,
        maxconn=40,
        dsn=dsn,
        options="-c statement_timeout=10000"
    )

def get_db():
    context = _current_inbox_context()
    if context is not None:
        return context["borrowed_connection"]
    return db_pool.getconn()

def release_db(conn):
    context = _current_inbox_context()
    if context is not None and conn is context["borrowed_connection"]:
        return
    db_pool.putconn(conn)

def init_db():
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute("""CREATE TABLE IF NOT EXISTS answers (
                user_id BIGINT PRIMARY KEY,
                fio TEXT, institution TEXT, specialty TEXT, study_group TEXT,
                course TEXT, form_of_study TEXT, contacts TEXT,
                employment_status TEXT, target_contract TEXT, experience TEXT,
                practice_eval TEXT, events TEXT, resume_status TEXT,
                interview_training TEXT, special_status TEXT, military TEXT,
                maternity TEXT, graduate TEXT, post_plans TEXT, help_needed TEXT,
                education_level TEXT)""")
        c.execute("ALTER TABLE answers ADD COLUMN IF NOT EXISTS consent_status BOOLEAN")
        c.execute("ALTER TABLE answers ADD COLUMN IF NOT EXISTS created_at TIMESTAMP")
        c.execute("ALTER TABLE answers ADD COLUMN IF NOT EXISTS education_level TEXT")
        c.execute("""CREATE TABLE IF NOT EXISTS progress (
                user_id BIGINT PRIMARY KEY,
                step_index INTEGER DEFAULT 0,
                uni_page INTEGER DEFAULT 0,
                started INTEGER DEFAULT 0)""")
        c.execute("ALTER TABLE progress ADD COLUMN IF NOT EXISTS started_at TIMESTAMP")
        # Напоминания о незавершённой анкете: когда человек последний раз отвечал,
        # когда бот последний раз напоминал и сколько раз уже напомнил.
        c.execute("ALTER TABLE progress ADD COLUMN IF NOT EXISTS last_activity TIMESTAMP")
        c.execute("ALTER TABLE progress ADD COLUMN IF NOT EXISTS reminded_at TIMESTAMP")
        c.execute("ALTER TABLE progress ADD COLUMN IF NOT EXISTS remind_count INTEGER DEFAULT 0")
        c.execute("CREATE INDEX IF NOT EXISTS idx_progress_user_id ON progress(user_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_answers_user_id ON answers(user_id)")
        c.execute("""CREATE TABLE IF NOT EXISTS bot_inbox (
                id BIGSERIAL PRIMARY KEY,
                peer_id BIGINT NOT NULL,
                user_id BIGINT NOT NULL,
                vk_message_id BIGINT NOT NULL,
                vk_date BIGINT NOT NULL,
                text TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                attempts INTEGER NOT NULL DEFAULT 0,
                available_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                received_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                last_error TEXT,
                UNIQUE (peer_id, vk_message_id))""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_bot_inbox_pending ON bot_inbox(status, available_at, id)")
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_bot_inbox_user_order "
            "ON bot_inbox(user_id, vk_date, vk_message_id, id) WHERE status='pending'"
        )
        c.execute("""CREATE TABLE IF NOT EXISTS bot_outbox (
                id BIGSERIAL PRIMARY KEY,
                inbox_id BIGINT NOT NULL REFERENCES bot_inbox(id),
                sequence INTEGER NOT NULL,
                peer_id BIGINT NOT NULL,
                message TEXT NOT NULL,
                keyboard TEXT,
                attachment TEXT,
                random_id BIGINT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                attempts INTEGER NOT NULL DEFAULT 0,
                available_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                locked_at TIMESTAMPTZ,
                sent_at TIMESTAMPTZ,
                last_error TEXT,
                UNIQUE (inbox_id, sequence))""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_bot_outbox_pending ON bot_outbox(status, available_at, id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_bot_outbox_peer_order ON bot_outbox(peer_id, id, status)")
        c.execute("UPDATE bot_outbox SET status='pending', locked_at=NULL, available_at=now(), "
                  "last_error='Retrying previously failed send' WHERE status='failed'")
        c.execute("UPDATE bot_outbox SET status='pending', locked_at=NULL, available_at=now() "
                  "WHERE status='sending' AND locked_at < now() - interval '2 minutes'")
        # Unstick stale pending inbox rows (e.g. after crash/redeploy) so they never block newer messages.
        c.execute("UPDATE bot_inbox SET status='failed', last_error='stale pending on startup' "
                  "WHERE status='pending' AND available_at < now() - interval '10 minutes'")
        # «Не беспокоить»: по просьбе человека напоминания и рассылки ему не приходят.
        # Таблица общая с email_campaign.py и call_campaign.py.
        c.execute("""CREATE TABLE IF NOT EXISTS opt_out (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT,
                email TEXT,
                phone TEXT,
                channel TEXT NOT NULL DEFAULT 'all',
                source TEXT,
                reason TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_opt_out_user "
                  "ON opt_out(user_id) WHERE user_id IS NOT NULL")
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_opt_out_email "
                  "ON opt_out(lower(email)) WHERE email IS NOT NULL")
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_opt_out_phone "
                  "ON opt_out(phone) WHERE phone IS NOT NULL")
        # Адресаты MAX-бота: MAX не отдаёт телефон, поэтому связь «анкета в VK ↔ чат в MAX»
        # храним отдельно. Заполняется автоматически, когда человек пишет MAX-боту
        # (см. max_bot.py), либо вручную SQL-запросом.
        c.execute("""CREATE TABLE IF NOT EXISTS max_contacts (
                user_id BIGINT PRIMARY KEY,
                max_chat_id BIGINT,
                max_user_id BIGINT,
                fio TEXT,
                phone TEXT,
                email TEXT,
                source TEXT,
                linked_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_max_contacts_chat "
                  "ON max_contacts(max_chat_id)")
        # Черновик рассылки по городу: админ задаёт город и текст, бот показывает
        # предпросмотр и ждёт подтверждения. Черновик живёт только в базе.
        c.execute("""CREATE TABLE IF NOT EXISTS broadcast_drafts (
                admin_id BIGINT PRIMARY KEY,
                city TEXT NOT NULL,
                message TEXT NOT NULL,
                channels TEXT NOT NULL DEFAULT 'vk',
                created_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
        # Журнал рассылок по городу: что, когда, кому и с каким итогом.
        c.execute("""CREATE TABLE IF NOT EXISTS broadcast_log (
                id BIGSERIAL PRIMARY KEY,
                admin_id BIGINT,
                city TEXT,
                channel TEXT,
                target_id BIGINT,
                status TEXT,
                error TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_broadcast_log_created "
                  "ON broadcast_log(created_at)")
        # Отчёт о проделанной работе по человеку: что именно мы сделали и когда.
        # Заполняется автоматически при рассылках и может дополняться вручную.
        c.execute("""CREATE TABLE IF NOT EXISTS outreach_actions (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT,
                city TEXT,
                channel TEXT,
                action TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_outreach_actions_user "
                  "ON outreach_actions(user_id, created_at)")
        # «Да/нет»-отметки по человеку из колонок R–X выгрузки (ПКР, стажировка,
        # практика, целевое обучение). Заполняются при загрузке истории «/работа»
        # и возвращаются в те же колонки при следующей выгрузке.
        c.execute("""CREATE TABLE IF NOT EXISTS work_services (
                user_id BIGINT PRIMARY KEY,
                pkr_plan TEXT,
                pkr_any TEXT,
                pkr_full TEXT,
                internship TEXT,
                practice TEXT,
                target_education TEXT,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
        # Вложения входящих сообщений: нужны, чтобы админ мог прислать боту файл
        # (например, таблицу «какая работа проведена») — см. блок «ИМПОРТ ИСТОРИИ РАБОТЫ».
        c.execute("ALTER TABLE bot_inbox ADD COLUMN IF NOT EXISTS attachments TEXT")
        # Черновик загрузки истории работы: строки ждут подтверждения админа.
        c.execute("""CREATE TABLE IF NOT EXISTS work_import_drafts (
                admin_id BIGINT PRIMARY KEY,
                source TEXT,
                payload TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now())""")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        release_db(conn)

# ----------------- КЭШ ПРОГРЕССА В ПАМЯТИ -----------------
progress_cache = {}
cache_lock = threading.Lock()
progress_cache_ready = False

def _load_progress_from_db(user_id):
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute("SELECT step_index, uni_page, started FROM progress WHERE user_id=%s", (user_id,))
        row = c.fetchone()
        if row:
            return {
                "step_index": row[0] if row[0] is not None else 0,
                "uni_page": row[1] if row[1] is not None else 0,
                "started": row[2] if row[2] is not None else 0
            }
        return {"step_index": 0, "uni_page": 0, "started": 0}
    finally:
        release_db(conn)

def preload_progress_cache():
    global progress_cache_ready
    cache_started = time.monotonic()
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute("SELECT user_id, step_index, uni_page, started FROM progress")
        rows = c.fetchall()
    except Exception:
        log.exception("Не удалось предварительно загрузить кэш прогресса")
        return
    finally:
        release_db(conn)

    with cache_lock:
        for user_id, step_index, uni_page, row_started in rows:
            progress_cache[user_id] = {
                "step_index": step_index if step_index is not None else 0,
                "uni_page": uni_page if uni_page is not None else 0,
                "started": row_started if row_started is not None else 0
            }
        progress_cache_ready = True
    log.info(
        "Кэш прогресса загружен: %s пользователей за %.3fs",
        len(rows), time.monotonic() - cache_started
    )

def get_progress_cached(user_id):
    with cache_lock:
        p = progress_cache.get(user_id)
        cache_ready = progress_cache_ready
    if p is None:
        loaded = (
            {"step_index": 0, "uni_page": 0, "started": 0}
            if cache_ready else _load_progress_from_db(user_id)
        )
        with cache_lock:
            p = progress_cache.setdefault(user_id, loaded)
    return p["step_index"], p["uni_page"], p["started"]

def _update_progress_cache(user_id, step_index, uni_page, started):
    context = _current_inbox_context()
    progress = {"step_index": step_index, "uni_page": uni_page, "started": started}
    if context is not None:
        context["progress_updates"][user_id] = progress
        return
    with cache_lock:
        progress_cache[user_id] = progress

def set_progress_cached(user_id, step_index, uni_page=0, started=1):
    conn = get_db()
    try:
        c = conn.cursor()
        if started == 1:
            c.execute(
                "INSERT INTO progress (user_id, step_index, uni_page, started, started_at) "
                "VALUES (%s,%s,%s,%s,%s) "
                "ON CONFLICT (user_id) DO UPDATE SET step_index=%s, uni_page=%s, started=%s, "
                "started_at=COALESCE(progress.started_at, EXCLUDED.started_at)",
                (user_id, step_index, uni_page, started, datetime.now(),
                 step_index, uni_page, started)
            )
        else:
            c.execute(
                "INSERT INTO progress (user_id, step_index, uni_page, started) "
                "VALUES (%s,%s,%s,%s) "
                "ON CONFLICT (user_id) DO UPDATE SET step_index=%s, uni_page=%s, started=%s, "
                "reminded_at=NULL, remind_count=0",
                (user_id, step_index, uni_page, started, step_index, uni_page, started)
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        release_db(conn)
    _update_progress_cache(user_id, step_index, uni_page, started)

# ----------------- ОТПРАВКА СООБЩЕНИЙ -----------------
_vk_thread = threading.local()
_vk_send_rate_lock = threading.Lock()
_vk_next_send_at = 0.0
_VK_SEND_INTERVAL = 0.055  # Около 18 отправок/с, ниже лимита сообщества.

def _get_message_vk():
    api = getattr(_vk_thread, "api", None)
    if api is None:
        session_type = getattr(vk_api, "VkApiGroup", vk_api.VkApi)
        session = session_type(token=VK_TOKEN, api_version=vk_session.api_version)
        session.http.mount("https://", HTTPAdapter(pool_connections=1, pool_maxsize=1))
        original_request = session.http.request

        def request_with_timeout(method, url, **kwargs):
            kwargs.setdefault("timeout", 5)
            return original_request(method, url, **kwargs)

        session.http.request = request_with_timeout
        _vk_thread.session = session
        _vk_thread.api = session.get_api()
        api = _vk_thread.api
    return api

def _wait_for_vk_send_slot():
    global _vk_next_send_at
    with _vk_send_rate_lock:
        now = time.monotonic()
        slot = max(now, _vk_next_send_at)
        _vk_next_send_at = slot + _VK_SEND_INTERVAL
    if slot > now:
        time.sleep(slot - now)

_vk_last_error = threading.local()

def _set_last_send_error(text):
    _vk_last_error.text = text

def _take_last_send_error():
    text = getattr(_vk_last_error, "text", None)
    _vk_last_error.text = None
    return text

def _vk_error_code(exc):
    code = getattr(exc, "code", None)
    if code is None:
        error_data = getattr(exc, "error", None)
        if isinstance(error_data, dict):
            code = error_data.get("error_code")
    return None if code is None else str(code)

def _is_attachment_error(exc):
    """VK отверг именно вложение (ошибка 100/113), а не всю отправку."""
    text = str(exc).lower()
    return _vk_error_code(exc) in ("100", "113") and ("attach" in text or "doc" in text or "param" in text)

def send_message(user_id, message, keyboard=None, attachment=None, random_id=None):
    context = _current_inbox_context()
    if context is not None:
        context["replies"].append({
            "peer_id": user_id,
            "message": message,
            "keyboard": keyboard,
            "attachment": attachment
        })
        return True

    started = time.monotonic()
    try:
        _wait_for_vk_send_slot()
        params = {
            "peer_id": user_id,
            "message": message,
            "random_id": random_id if random_id is not None else get_random_id()
        }
        if keyboard:
            params["keyboard"] = keyboard
        if attachment:
            params["attachment"] = attachment
        try:
            _get_message_vk().messages.send(**params)
        except Exception as exc:
            # Вложение могло устареть/не пройти проверку VK. Тогда терять весь ответ
            # незачем: отправляем текст без файла и громко пишем причину в журнал.
            if attachment and _is_attachment_error(exc):
                log.warning(
                    "VK отклонил вложение %s для peer=%s (%s) — повторяю без файла",
                    attachment, user_id, exc
                )
                _set_last_send_error(f"attachment rejected: {exc}"[:500])
                params.pop("attachment", None)
                _get_message_vk().messages.send(**params)
            else:
                raise
        elapsed = time.monotonic() - started
        if elapsed >= 1:
            log.warning("Медленная отправка VK peer=%s duration=%.3fs", user_id, elapsed)
        return True
    except Exception as exc:
        elapsed = time.monotonic() - started
        error_code = getattr(exc, "code", None)
        if error_code is None:
            error_data = getattr(exc, "error", None)
            if isinstance(error_data, dict):
                error_code = error_data.get("error_code")
        if str(error_code) == "901":
            _set_last_send_error("VK ApiError 901: user has not allowed community messages")
            log.error(
                "VK запретил отправку peer=%s: пользователь не разрешил сообщения "
                "от сообщества (ApiError 901)", user_id
            )
            return None
        _set_last_send_error(f"{error_code}: {exc}"[:500])
        log.exception("Ошибка отправки VK peer=%s duration=%.3fs", user_id, elapsed)
        return False

# ----------------- ВУЗы -----------------
UNIVERSITIES = [
    "БПОУ УР «Воткинский промышленный техникум»",
    "БПОУ УР «Воткинский музыкально-педагогический колледж имени П.И. Чайковского»",
    "БПОУ УР «Воткинский машиностроительный техникум имени В.Г.Садовникова»",
    "АПОУ УР «Глазовский аграрно-промышленный техникум»",
    "БПОУ УР «Глазовский технический колледж»",
    "БПОУ «Дебесский политехникум»",
    "Филиал БПОУ УР «Дебесский политехникум» п. Кез",
    "БПОУР «Игринский политехнический техникум»",
    "БПОУ УР «Ижевский торгово-экономический техникум»",
    "БПОУ УР «Ижевский монтажный техникум»",
    "БПОУ «Ижевский агростроительный техникум»",
    "ЧПОО «Нефтяной техникум»",
    "БПОУ УР «Ижевский политехнический колледж»",
    "БПОУ УР «Ижевский промышленно-экономический колледж»",
    "Филиал АПОУ УР Ижевский промышленно-экономический колледж в г.Можга",
    "БПОУ УР «Ижевский машиностроительный техникум им. С.Н. Борина»",
    "Камбарский Машиностроительный Колледж (филиал)",
    "БПОУ УР «Радиомеханический техникум имени В.А. Шутова»",
    "АПОУ УР «Экономико-технологический колледж»",
    "БПОУ УР «Асановский аграрно-технический техникум»",
    "АПОУ УР «Топливно-энергетический колледж»",
    "БПОУ УР «Ижевский техникум индустрии питания»",
    "КПОУ УР «Удмуртский республиканский колледж культуры»",
    "АНПОО «Международный Восточно-Европейский колледж»",
    "АПОУ УР «Техникум радиоэлектроники и информационных технологий им. А.В. Воскресенского»",
    "Можгинский филиал АПОУ УР Республиканский медицинский колледж имени Героя Советского Союза Ф.А. Пушиной",
    "Сарапульский филиал АПОУ УР Республиканский медицинский колледж имени Героя Советского Союза Ф.А. Пушиной",
    "АПОУ УР «Республиканский медицинский колледж имени Героя Советского Союза Ф.А. Пушиной Министерства здравоохранения Удмуртской Республики»",
    "Республиканский медицинский колледж имени Героя Советского Союза Ф.А. Пушиной, Глазовский филиал",
    "Воткинский филиал АПОУ УР «Республиканский медицинский колледж имени Героя Советского Союза Ф.А. Пушиной Министерства здравоохранения Удмуртской Республики»",
    "ПОЧУ «Ижевский техникум экономики, управления и права Удмуртпотребсоюза»",
    "АНПОО СПО «Ижевский финансово-юридический колледж»",
    "БПОУ УР «Удмуртский республиканский социально-педагогический колледж»",
    "АПОУ УР «Строительный техникум»",
    "ФГБОУ ВО «Ижевская государственная медицинская академия»",
    "КПОУ УР «Республиканский музыкальный колледж»",
    "БПОУ УР «Ижевский промышленно-экономический колледж» в г. Можга",
    "БПОУ УР «Можгинский педагогический колледж имени Т.К. Борисова»",
    "БПОУ УР «Можгинский агропромышленный колледж»",
    "БПОУ УР «Сарапульский политехнический техникум»",
    "БПОУ УР «Сарапульский многопрофильный колледж»",
    "БПОУ УР «Сарапульский колледж социально-педагогических технологий и сервиса»",
    "БПОУ УР «Сюмсинский техникум лесного и сельского хозяйства»",
    "БПОУ УР «Увинский профессиональный колледж»",
    "БПОУ УР «Ярский политехникум»",
    "ФГБОУ ВО «Приволжский государственный университет путей сообщения»",
    "БПОУ УР «Ижевский индустриальный техникум имени Евгения Фёдоровича Драгунова»",
    "БПОУ УР «Глазовский политехнический колледж»",
    "Ижевский институт (филиал) ВГУЮ (РПА Минюста России)",
    "ФГБОУ ВО «Удмуртский государственный университет»",
    "ФГБОУ ВО «Удмуртский государственный университет» филиал в г.Воткинске",
    "ФГБОУ ВО «Удмуртский государственный аграрный университет»",
    "ФГБОУ ВО «Ижевский государственный технический университет имени М.Т. Калашникова»",
    "Камбарский филиал ФГБОУ ВО «Ижевский государственный технический университет имени М.Т. Калашникова»",
    "Глазовский инженерно-экономический институт(филиал) ФГБОУ ВО «ИжГТУ имени М.Т. Калашникова»",
    "БПОУ УР «Ижевский автотранспортный техникум»",
    "ФГБОУ ВО «Глазовский государственный инженерно-педагогический университет имени В.Г. Короленко»",
    "Сарапульский техникум машиностроения и информационных технологий"
]
ITEMS_PER_PAGE = 10

# ----------------- РАЙОНЫ УДМУРТИИ -----------------
DISTRICTS_UNIVERSITIES = {
    "Ижевск": [
        "БПОУ УР «Ижевский торгово-экономический техникум»",
        "БПОУ УР «Ижевский монтажный техникум»",
        "БПОУ «Ижевский агростроительный техникум»",
        "ЧПОО «Нефтяной техникум»",
        "БПОУ УР «Ижевский политехнический колледж»",
        "БПОУ УР «Ижевский промышленно-экономический колледж»",
        "БПОУ УР «Ижевский машиностроительный техникум им. С.Н. Борина»",
        "БПОУ УР «Радиомеханический техникум имени В.А. Шутова»",
        "АПОУ УР «Экономико-технологический колледж»",
        "АПОУ УР «Топливно-энергетический колледж»",
        "БПОУ УР «Ижевский техникум индустрии питания»",
        "КПОУ УР «Удмуртский республиканский колледж культуры»",
        "АНПОО «Международный Восточно-Европейский колледж»",
        "АПОУ УР «Техникум радиоэлектроники и информационных технологий им. А.В. Воскресенского»",
        "АПОУ УР «Республиканский медицинский колледж имени Героя Советского Союза Ф.А. Пушиной Министерства здравоохранения Удмуртской Республики»",
        "ПОЧУ «Ижевский техникум экономики, управления и права Удмуртпотребсоюза»",
        "АНПОО СПО «Ижевский финансово-юридический колледж»",
        "БПОУ УР «Удмуртский республиканский социально-педагогический колледж»",
        "АПОУ УР «Строительный техникум»",
        "Министерство юстиции Российской Федерации",
        "ФГБОУ ВО «Ижевская государственная медицинская академия»",
        "КПОУ УР «Республиканский музыкальный колледж»",
        "ФГБОУ ВО «Приволжский государственный университет путей сообщения»",
        "БПОУ УР «Ижевский индустриальный техникум имени Евгения Фёдоровича Драгунова»",
        "Ижевский институт (филиал) ВГУЮ (РПА Минюста России)",
        "ФГБОУ ВО «Удмуртский государственный университет»",
        "БПОУ УР «Ижевский автотранспортный техникум»",
        "ФГБОУ ВО «Удмуртский государственный аграрный университет»",
        "ФГБОУ ВО «Ижевский государственный технический университет имени М.Т. Калашникова»",
    ],
    "Воткинск": [
        "БПОУ УР «Воткинский промышленный техникум»",
        "БПОУ УР «Воткинский музыкально-педагогический колледж имени П.И. Чайковского»",
        "ФГБОУ ВО «Удмуртский государственный университет» филиал в г.Воткинске",
        "Воткинский филиал АПОУ УР «Республиканский медицинский колледж имени Героя Советского Союза Ф.А. Пушиной Министерства здравоохранения Удмуртской Республики»",
        "БПОУ УР «Воткинский машиностроительный техникум имени В.Г.Садовникова»",
    ],
    "Глазов": [
        "АПОУ УР «Глазовский аграрно-промышленный техникум»",
        "БПОУ УР «Глазовский технический колледж»",
        "БПОУ УР «Глазовский политехнический колледж»",
        "ФГБОУ ВО «Глазовский государственный инженерно-педагогический университет имени В. Г. Корененко»",
        "Республиканский медицинский колледж имени Героя Советского Союза Ф.А. Пушиной, Глазовский филиал",
        "ФГБОУ ВО «Глазовский государственный инженерно-педагогический университет имени В. Г. Короленко»",
        "ФГБОУ ВО «Глазовский государственный инженерно-педагогический университет имени В.Г. Короленко»",
        "Глазовский инженерно-экономический институт(филиал) ФГБОУ ВО «ИжГТУ имени М.Т. Калашникова»",
    ],
    "Можга": [
        "БПОУ УР «Ижевский промышленно-экономический колледж» в г. Можга",
        "БПОУ УР «Можгинский педагогический колледж имени Т.К. Борисова»",
        "Филиал АПОУ УР Ижевский промышленно-экономический колледж в г.Можга",
        "Можгинский филиал АПОУ УР Республиканский медицинский колледж имени Героя Советского Союза Ф.А. Пушиной",
        "БПОУ УР «Можгинский агропромышленный колледж»",
    ],
    "Сарапул": [
        "БПОУ УР «Сарапульский политехнический техникум»",
        "БПОУ УР «Сарапульский многопрофильный колледж»",
        "Сарапульский филиал АПОУ УР Республиканский медицинский колледж имени Героя Советского Союза Ф.А. Пушиной",
        "БПОУ УР «Сарапульский колледж социально-педагогических технологий и сервиса»",
        "Сарапульский техникум машиностроения и информационных технологий",
    ],
    "Алнаши": ["БПОУ УР «Асановский аграрно-технический техникум»"],
    "Дебесы": ["БПОУ «Дебесский политехникум»"],
    "Кез": ["Филиал БПОУ УР «Дебесский политехникум» п. Кез"],
    "Камбарка": [
        "ФГБОУ ВО «Ижевский государственный технический университет имени М.Т. Калашникова» Камбарский филиал",
        "Камбарский Машиностроительный Колледж (филиал)",
        "Камбарский филиал ФГБОУ ВО «Ижевский государственный технический университет имени М.Т. Калашникова»",
        "Камбарский филиал ФГБОУ ВО «Ижевский государственный технический университет имени М.Т. Калашникова»Глазовский инженерно-экономический институт(филиал) ФГБОУ ВО «ИжГТУ имени М.Т. Калашникова»",
    ],
    "Игра": ["БПОУР «Игринский политехнический техникум»"],
    "Сюмси": ["БПОУ УР «Сюмсинский техникум лесного и сельского хозяйства»"],
    "Ува": ["БПОУ УР «Увинский профессиональный колледж»"],
    "Яр": ["БПОУ УР «Ярский политехникум»"],
}

INSTITUTION_TO_DISTRICT = {}
for _district, _unis in DISTRICTS_UNIVERSITIES.items():
    for _uni in _unis:
        INSTITUTION_TO_DISTRICT[_uni] = _district


def _normalize_institution_name(name):
    """Привести название заведения к сравнимому виду.

    В анкетах встречаются лишние пробелы, «ё/е», «им.» вместо «имени»,
    другие кавычки и точки, а также слипшиеся названия («филиалГлазовский»),
    поэтому сравниваем нормализованные строки.
    """
    text = str(name or "").replace("ё", "е").replace("Ё", "Е")
    # Слипшиеся названия: «филиалГлазовский» -> «филиал Глазовский».
    text = re.sub(r"(?<=[а-яеА-ЯЕa-zA-Z])(?=[А-ЯЁA-Z])", " ", text)
    text = text.casefold()
    text = text.replace("им.", "имени")
    text = re.sub(r"[«»\"'()\.,;:!?]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


# Как заведение могло сохраниться в старой анкете -> название из справочника.
INSTITUTION_ALIASES = {
    (
        "Камбарский машиностроительный колледж. Филиал Ижевского государственного "
        "технического университета им. М.Т. Калашникова."
    ): "ФГБОУ ВО «Ижевский государственный технический университет имени М.Т. Калашникова» Камбарский филиал",
    "Камбарский машиностроительный колледж": "Камбарский Машиностроительный Колледж (филиал)",
    "Камбарский филиал ИжГТУ имени М.Т. Калашникова": (
        "ФГБОУ ВО «Ижевский государственный технический университет имени М.Т. Калашникова» "
        "Камбарский филиал"
    ),
    # Слипшееся название из старых анкет: Камбарский филиал + Глазовский институт.
    (
        "ФГБОУ ВО «Ижевский государственный технический университет имени М.Т. Калашникова» "
        "Камбарский филиалГлазовский инженерно-экономический институт(филиал) ФГБОУ ВО "
        "«ИжГТУ имени М.Т. Калашникова»"
    ): "ФГБОУ ВО «Ижевский государственный технический университет имени М.Т. Калашникова» Камбарский филиал",
}

INSTITUTION_ALIASES_NORMALIZED = {
    _normalize_institution_name(alias): target for alias, target in INSTITUTION_ALIASES.items()
}

INSTITUTION_TO_DISTRICT_NORMALIZED = {
    _normalize_institution_name(name): district
    for name, district in INSTITUTION_TO_DISTRICT.items()
}


def resolve_district(institution):
    """Район учебного заведения из анкеты; терпимо к написанию названия."""
    if not institution:
        return None
    district = INSTITUTION_TO_DISTRICT.get(institution)
    if district:
        return district
    key = _normalize_institution_name(institution)
    district = INSTITUTION_TO_DISTRICT_NORMALIZED.get(key)
    if district:
        return district
    alias_target = INSTITUTION_ALIASES_NORMALIZED.get(key)
    if alias_target:
        return INSTITUTION_TO_DISTRICT.get(alias_target)
    close = difflib.get_close_matches(
        key, INSTITUTION_TO_DISTRICT_NORMALIZED, n=1, cutoff=0.9
    )
    if close:
        district = INSTITUTION_TO_DISTRICT_NORMALIZED[close[0]]
        log.warning(
            "Заведение %r нет в справочнике дословно; считаю его как %r (район «%s»)",
            institution, close[0], district
        )
        return district
    return None


# ----------------- РУЧНОЙ ПЕРЕНОС АНКЕТ В ДРУГОЙ ГОРОД -----------------
# Город анкеты определяется по учебному заведению, но студент может учиться в
# филиале другого города, а в анкете выбрать головное заведение. Так, студенты
# Воткинского филиала медицинского колледжа имени Ф.А. Пушиной отметили головной
# колледж в Ижевске и попадали в лист «Ижевск». Такие анкеты переносим вручную,
# по user_id: список ведёт администратор (исходник — воткинск.xlsx в папке бота).
# Формат: {user_id: город из DISTRICTS_UNIVERSITIES}.
MANUAL_DISTRICT_BY_USER = {
    # Воткинский филиал АПОУ УР «Республиканский медицинский колледж
    # имени Героя Советского Союза Ф.А. Пушиной», группы В-СД-30х.
    297599068: "Воткинск",   # Савинцева Екатерина Александровна
    416599337: "Воткинск",   # Стерхова Софья Дмитриевна
    465427090: "Воткинск",   # Казаков Данил Михайлович
    466301547: "Воткинск",   # Фертикова Дарья Алексеевна
    485186372: "Воткинск",   # Обухова Валерия Дмитриевна
    505800008: "Воткинск",   # Шкляева Полина Александровна
    527975749: "Воткинск",   # Овчинникова Кристина Владиславовна
    530804501: "Воткинск",   # Вахрушева Юлия Алексеевна
    555572926: "Воткинск",   # Созонова Татьяна Сергеевна
    581145033: "Воткинск",   # Ашихмина Алиса Александровна
    591013399: "Воткинск",   # Мартюшева Софья Алексеевна
    594655254: "Воткинск",   # Михалева Вероника Алексеевна
    631999060: "Воткинск",   # Шушакова Софья Михайловна
    635240553: "Воткинск",   # Бочкарева Мария Александровна
    652031911: "Воткинск",   # Шадрина Радалина Артёмовна
    654059880: "Воткинск",   # Кашин Никита Александрович
    655426352: "Воткинск",   # Сазонова Марина Олеговна
    668938495: "Воткинск",   # Фурина Софья Сергеевна
    692653677: "Воткинск",   # Макарова Ангелина Владимировна
    761288056: "Воткинск",   # Шишкина София Викторовна
    823688213: "Воткинск",   # Назарова Карина Сергеевна
    -412626513: "Воткинск",  # Чубукова Екатерина Николаевна
    -455417431: "Воткинск",  # Власова Ксения Николаевна
    # КПОУ УР «Удмуртский республиканский колледж культуры», группа В-СД-301.
    431476369: "Воткинск",   # Бабушкина Алиса Михайловна
    # Студентки филиала УдГУ в Воткинске: в анкете указали головной вуз
    # (Ижевск), поэтому переносим по user_id.
    614781634: "Воткинск",   # Зверева Мария Евгеньевна
    598344454: "Воткинск",   # Дьячкова Владислава Ильинична
    519576175: "Воткинск",
    748076155: "Воткинск",
    534981642: "Воткинск",
}


def manual_district(user_id):
    """Город, заданный для анкеты вручную; None — город берём из заведения."""
    try:
        key = int(user_id)
    except (TypeError, ValueError):
        return None
    return MANUAL_DISTRICT_BY_USER.get(key)


def manual_user_ids_for_city(city):
    """user_id анкет, перенесённых в этот город вручную."""
    return [
        user_id for user_id, district in MANUAL_DISTRICT_BY_USER.items()
        if district == city
    ]


def resolve_district_for_row(row):
    """Город анкеты: сначала ручной перенос по user_id, потом по заведению."""
    if not row:
        return None
    district = manual_district(row.get("user_id"))
    if district:
        return district
    return resolve_district(row.get("institution"))


def row_is_in_city(row, city, institutions=None):
    """Относится ли анкета к городу — с учётом ручного переноса по user_id.

    У перенесённых анкет заведение может быть из другого города, поэтому они
    отбираются по user_id и в списки своего прежнего города не попадают.
    """
    district = manual_district(row.get("user_id"))
    if district is not None:
        return district == city
    if institutions is None:
        institutions = set(_institutions_for_city(city))
    return (row.get("institution") or "") in institutions


# ----------------- ШАГИ АНКЕТЫ -----------------
STEPS = [
    "fio", "consent", "institution", "specialty", "study_group",
    "course", "form_of_study", "contacts",
    "employment_status", "target_contract", "experience",
    "practice_eval", "events", "resume_status",
    "interview_training", "special_status", "military",
    "maternity", "graduate", "post_plans", "help_needed",
    # Новый вопрос добавляем в конец, чтобы не сбить step_index у тех, кто
    # уже заполняет анкету.
    "education_level"
]

STEP_TO_DB = {s: s for s in STEPS}

QUESTIONS = {
    "fio": "Пожалуйста, укажите ваши фамилию, имя и отчество полностью:",
    "consent": (
        "Я, {fio}, на основании статей 9, 11 Федерального закона от 27 июля 2006 г. N 152-ФЗ "
        "\"О персональных данных\" в целях моей профессиональной ориентации даю свое согласие "
        "казенному учреждению Удмуртской Республики «Республиканский центр занятости населения» "
        "на автоматизированную, а также без использования средств автоматизации обработку своих "
        "персональных данных, включая сбор, систематизацию, накопление, хранение, уточнение "
        "(обновление, изменение), использование, обезличивание, блокирование, уничтожение "
        "персональных данных о моих фамилии, имени, отчестве, номере телефона, адресе электронной почты.\n\n"
        "Настоящее согласие действует в течение 1 года с даты анкетирования.\n\n"
        "Пожалуйста, подтвердите согласие, нажав кнопку ниже:"
    ),
    "institution": "Выберите ваше учебное заведение из списка (используйте «далее» / «назад» для пролистывания):",
    "specialty": "Укажите вашу специальность обучения:",
    "study_group": "Укажите номер вашей учебной группы:",
    "course": "Выберите ваш курс обучения:",
    "form_of_study": "Выберите форму обучения:",
    "contacts": "Укажите контактные данные — телефон и/или e-mail (например: +79991234567 student@mail.ru). Можно указать оба контакта через пробел или запятую:",
    "employment_status": "Ваш статус занятости прямо сейчас. Выберите один вариант, указав его номер:",
    "target_contract": "Есть ли у вас заключённый договор о целевом обучении с работодателем?",
    "experience": "Есть ли у вас опыт работы или оплачиваемой стажировки по основной или близкой к ней специальности?",
    "practice_eval": "Как вы в целом оцениваете результаты своих производственных практик у работодателей по специальности обучения?",
    "events": "Участвовали ли вы в течение обучения в мероприятиях, которые помогают познакомиться с работодателями (ярмарки вакансий, дни карьеры, профтуры на предприятия, встречи с работодателями и т.д.)?",
    "resume_status": "Наличие резюме для поиска работы:",
    "interview_training": "Проходили ли вы занятия или тренинги по навыкам прохождения собеседования?",
    "special_status": "Есть ли у вас особый статус или жизненные обстоятельства?",
    "military": "Планируется ли в отношении вас призыв на военную службу в ближайшее время (после окончания текущего года обучения)?",
    "maternity": "Планируете ли вы уходить в отпуск по уходу за ребёнком в период обучения или сразу после окончания обучения (или продолжать уже начатый отпуск)?",
    "graduate": "Являетесь ли вы студентом последнего (выпускного) курса? Программа обучения заканчивается в текущем учебном году (кто-то учится 2 года, кто-то 4 года — отметьте «да», если этот курс для вас последний).",
    "post_plans": "Ваши планы после выпуска. Выберите один или несколько вариантов, указав их номера через запятую (например: 1, 3):",
    "help_needed": "Какую помощь от Кадрового центра «Работа России» вы бы считали наиболее полезной? Выберите все подходящие варианты, указав их номера через запятую (например: 1, 2, 4):",
    "education_level": "На каком уровне образования вы обучаетесь? Выберите один вариант, указав его номер:"
}

OPTIONS = {
    "consent": ["Да, я согласен(на)", "Нет, я не согласен(на)"],
    "course": ["1 курс", "2 курс", "3 курс", "4 курс", "5 курс"],
    "form_of_study": ["очная", "очно-заочная", "заочная"],
    "employment_status": [
        "Работаю по трудовому договору (в том числе по совместительству)",
        "Работаю по гражданско-правовому договору (договор подряда, услуг и т.п.)",
        "Являюсь самозанятым / ИП / учредителем юрлица",
        "Прохожу оплачиваемую стажировку / практику у работодателя",
        "Работаю временно (разовые подработки), не по специальности обучения",
        "Ничего из вышеперечисленного"
    ],
    "target_contract": ["да, договор о целевом обучении заключён", "нет, договора о целевом обучении нет"],
    "experience": [
        "да, есть опыт работы / оплачиваемой стажировки по основной или близкой специальности",
        "есть опыт работы только вне специальности обучения",
        "нет, опыта работы и оплачиваемых стажировок пока не было"
    ],
    "practice_eval": [
        "скорее доволен(льна) или полностью доволен(льна)",
        "скорее не доволен(на) / совсем не доволен(льна) результатами практик",
        "не проходил(а) производственную практику"
    ],
    "events": [
        "да, за последний год участвовал(а) хотя бы в одном таком мероприятии",
        "участвовал(а), но более года назад",
        "нет, ещё ни разу не участвовал(а)"
    ],
    "resume_status": [
        "есть актуальное резюме, которым я пользуюсь или готов(а) пользоваться",
        "резюме есть, но оно устарело / резюме нет, я его не составлял(а)"
    ],
    "interview_training": ["да, проходил(а) одно или несколько таких мероприятий", "пока не проходил(а)"],
    "special_status": [
        "да, имею группу инвалидности",
        "отношусь к категории детей-сирот и детей, оставшихся без попечения родителей",
        "планирую переезд в другой регион / страну после окончания обучения",
        "ничего из вышеперечисленного"
    ],
    "military": ["да, планируется призыв", "нет / не подлежу призыву / вопрос уже решён (служба пройдена и др.)"],
    "maternity": ["да, планирую", "пока не планирую"],
    "graduate": ["да, это мой последний (выпускной) курс", "нет, я не на последнем курсе"],
    "post_plans": [
        "У меня есть подписанный трудовой договор (или договор на целевое обучение)",
        "Есть устная договорённость с работодателем, но без подписанных документов",
        "Прохожу стажировку",
        "Планирую организовать своё дело (самозанятость / ИП / учредитель юрлица)",
        "Планирую продолжить обучение (магистратура / аспирантура и пр.)",
        "Сейчас ищу работу",
        "Пока нет планов"
    ],
    "help_needed": [
        "Подбор актуальных вакансий с учётом специальности",
        "Тренинги по составлению резюме, подготовке к собеседованиям, сопроводительных писем",
        "Профтур-экскурсии на предприятия",
        "Подбор оплачиваемой стажировки",
        "Подбор работодателя для практики",
        "Заключение договора с работодателем на целевое обучение",
        "Помощь с ЕЦП «Работа России»",
        "Другое (укажите)"
    ],
    "education_level": [
        "СПО (среднее профессиональное образование: колледж, техникум, училище)",
        "ВО (высшее образование: бакалавриат, специалитет, магистратура)"
    ]
}

MULTI_STEPS = ["post_plans", "help_needed"]

MESSAGES = {
    "welcome": (
        "👋 Здравствуйте!\n\n"
        "Я задам несколько коротких вопросов о вашем обучении и занятости. "
        "Это займёт примерно 5–7 минут. По итогу анкетирования кадровый центр "
        "«Работа России» поможет Вам в прохождении тестирования на определение "
        "склонностей к профессиям, в составлении грамотного резюме, "
        "а также в подборе подходящих вакансий.\n\n"
        "Нажмите кнопку «Начать анкету», чтобы приступить."
    ),
    "invalid_contact": (
        "Не удалось распознать контакты. Пожалуйста, введите:\n\n"
        "• Номер телефона в формате +79991234567 или 89991234567\n"
        "и/или\n"
        "• Адрес электронной почты в формате example@mail.ru\n\n"
        "Можно указать оба контакта через пробел или запятую."
    ),
    "invalid_number": "Пожалуйста, введите номер от 1 до {}.",
    "invalid_multi": "Пожалуйста, укажите номера вариантов через запятую (например: 1, 3, 5). Проверьте, что номера от 1 до {}.",
    "no_data": "Пока нет собранных анкет для выгрузки.",
    "no_data_today": "Сегодня пока нет новых анкет для выгрузки.",
    "no_data_report": "Пока нет собранных анкет для отчёта.",
    "no_data_report_today": "Сегодня пока нет новых анкет для отчёта.",
    "admin_only": "Эта команда доступна только администраторам.",
    "opt_out_done": (
        "🔕 Готово: больше не будем присылать напоминания и рассылки.\n\n"
        "Анкету можно продолжить в любой момент — просто ответьте на вопрос.\n\n"
        "Передумаете — отправьте /подписаться."
    ),
    "opt_out_already": (
        "🔕 Вы уже в списке «не беспокоить»: напоминания и рассылки вам не приходят.\n\n"
        "Вернуть их можно командой /подписаться."
    ),
    "opt_out_resumed": (
        "🔔 Готово: напоминания и рассылки снова будут приходить. "
        "Спасибо, что остаётесь на связи!"
    ),
    "finished": "✅ Спасибо! Анкета заполнена.\n\nПредоставленная вами информация позволит нам детально проанализировать ситуацию и предложить оптимальное решение.\n\nЕсли хотите пройти анкету заново — нажмите кнопку «Пройти заново».",
    "already_finished": "✅ Вы уже заполнили анкету ранее. Если хотите пройти заново — нажмите кнопку ниже.",
}

# ----------------- ОТПРАВКА И ВОПРОСЫ -----------------

def ask_university_page(user_id, page, prefix=None):
    page = page if isinstance(page, int) else 0
    start = page * ITEMS_PER_PAGE
    end = min(start + ITEMS_PER_PAGE, len(UNIVERSITIES))
    items = UNIVERSITIES[start:end]
    list_text = format_numbered_list(items, start_from=start + 1, truncate=True)
    nav = []
    if page > 0:
        nav.append("«назад» — предыдущая страница")
    if end < len(UNIVERSITIES):
        nav.append("«далее» — следующая страница")
    nav_text = "\n".join(nav) if nav else ""
    message = f"{QUESTIONS['institution']}\n\n{list_text}"
    if nav_text:
        message += f"\n\n{nav_text}"
    message += "\n\nВведите номер вашего учебного заведения."
    if prefix:
        message = f"{prefix}\n\n{message}"
    return send_message(user_id, message)

def ask_step(user_id, step_key, uni_page=0, fio_text=None, prefix=None):
    uni_page = uni_page if isinstance(uni_page, int) else 0
    if step_key == "institution":
        return ask_university_page(user_id, uni_page, prefix=prefix)
    if step_key == "consent":
        if fio_text is None:
            conn = get_db()
            try:
                c = conn.cursor()
                c.execute("SELECT fio FROM answers WHERE user_id=%s", (user_id,))
                row = c.fetchone()
                fio_text = row[0] if row and row[0] else "[ФИО не указано]"
            finally:
                release_db(conn)
        message = QUESTIONS["consent"].format(fio=fio_text)
        opts = OPTIONS["consent"]
        list_text = format_numbered_list(opts, truncate=False)
        hint = "Напишите номер выбранного варианта (1 или 2)."
        message = f"{message}\n\n{list_text}\n\n{hint}"
    elif step_key in OPTIONS:
        opts = OPTIONS[step_key]
        list_text = format_numbered_list(opts, truncate=False)
        if step_key in MULTI_STEPS:
            hint = "Напишите номера выбранных вариантов через запятую (например: 1, 3)."
        else:
            hint = "Напишите номер выбранного варианта (например: 1)."
        message = f"{QUESTIONS[step_key]}\n\n{list_text}\n\n{hint}"
    else:
        message = QUESTIONS[step_key]
    if prefix:
        message = f"{prefix}\n\n{message}"
    return send_message(user_id, message)

# ----------------- СОХРАНЕНИЕ ОТВЕТА + СДВИГ ПРОГРЕССА В ОДНОЙ ТРАНЗАКЦИИ -----------------
def save_and_advance(user_id, field, value, step_index, uni_page=0, fio_text=None):
    db_started = time.monotonic()
    conn = get_db()
    try:
        c = conn.cursor()
        # Сохраняем ответ
        if field == "consent_status":
            c.execute(
                "INSERT INTO answers (user_id) VALUES (%s) ON CONFLICT (user_id) DO NOTHING",
                (user_id,)
            )
            c.execute(
                "UPDATE answers SET consent_status=%s WHERE user_id=%s",
                (value, user_id)
            )
        elif field:
            c.execute(
                f"INSERT INTO answers (user_id, {field}) VALUES (%s, %s) "
                f"ON CONFLICT (user_id) DO UPDATE SET {field}=EXCLUDED.{field}",
                (user_id, value)
            )
        # Сдвигаем прогресс
        next_idx = step_index + 1
        now = datetime.now()
        if next_idx >= len(STEPS):
            # Анкета завершена
            c.execute("UPDATE answers SET created_at=%s WHERE user_id=%s", (now, user_id))
            c.execute(
                "INSERT INTO progress (user_id, step_index, uni_page, started, started_at, last_activity) "
                "VALUES (%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT (user_id) DO UPDATE SET step_index=%s, uni_page=%s, started=%s, "
                "started_at=COALESCE(progress.started_at, EXCLUDED.started_at), last_activity=%s",
                (user_id, next_idx, 0, 2, now, now, next_idx, 0, 2, now)
            )
            conn.commit()
        else:
            c.execute(
                "INSERT INTO progress (user_id, step_index, uni_page, started, started_at, last_activity) "
                "VALUES (%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT (user_id) DO UPDATE SET step_index=%s, uni_page=%s, started=%s, "
                "started_at=COALESCE(progress.started_at, EXCLUDED.started_at), last_activity=%s",
                (user_id, next_idx, 0, 1, now, now, next_idx, 0, 1, now)
            )
            conn.commit()
        _update_progress_cache(
            user_id, next_idx, 0, 2 if next_idx >= len(STEPS) else 1
        )
    except Exception:
        conn.rollback()
        raise
    finally:
        release_db(conn)
        log.info(
            "db_write user=%s duration=%.3fs",
            user_id, time.monotonic() - db_started
        )
    # Отправляем следующий шаг или сообщение о завершении
    if next_idx >= len(STEPS):
        send_message(user_id, MESSAGES["finished"], KB_RESTART)
    else:
        ask_step(user_id, STEPS[next_idx], 0, fio_text)

# ----------------- ПАРСИНГ -----------------

def parse_single_number(text, max_val):
    text = text.strip()
    if text.isdigit():
        n = int(text)
        if 1 <= n <= max_val:
            return n
    return None

def parse_multi_numbers(text, max_val):
    try:
        parts = [p.strip() for p in text.split(",") if p.strip()]
        nums = [int(p) for p in parts]
        if any(n < 1 or n > max_val for n in nums):
            return None
        return nums
    except ValueError:
        return None

# ----------------- ПОДСЧЁТ БАЛЛОВ -----------------

def calculate_scores(row):
    scores = {}
    emp = (row.get("employment_status") or "").lower()
    if "трудовому договору" in emp:
        scores["employment"] = 0
    elif any(k in emp for k in ["гражданско-правовому", "самозанят", "стажировк"]):
        scores["employment"] = 0
    elif "ничего из вышеперечисленного" in emp:
        scores["employment"] = 1
    elif "Работаю временно (разовые подработки), не по специальности обучения" in emp:
        scores ["employment"] = 1
    tc = (row.get("target_contract") or "").lower()
    if "да" in tc and "нет" not in tc:
        scores["target_contract"] = 0
    elif "нет" in tc:
        scores["target_contract"] = 2
    exp = (row.get("experience") or "").lower()
    if "да, есть опыт" in exp:
        scores["experience"] = 0
    elif "вне специальности" in exp:
        scores["experience"] = 3
    elif "нет, опыта" in exp:
        scores["experience"] = 3
    pe = (row.get("practice_eval") or "").lower()
    if "не доволен" in pe or "недоволен" in pe:
        scores["practice_eval"] = 2
    elif "доволен" in pe:
        scores["practice_eval"] = 0
    elif "не проходил" in pe:
        scores["practice_eval"] = 2
    ev = (row.get("events") or "").lower()
    if "за последний год" in ev:
        scores["events"] = 0
    elif "более года назад" in ev or "ни разу" in ev:
        scores["events"] = 2
    rs = (row.get("resume_status") or "").lower()
    if "актуальное" in rs:
        scores["resume"] = 0
    elif "устарело" in rs or "не составлял" in rs:
        scores["resume"] = 1
    it = (row.get("interview_training") or "").lower()
    if "да" in it and "не проходил" not in it:
        scores["interview"] = 1
    elif "не проходил" in it:
        scores["interview"] = 0
    ss = (row.get("special_status") or "").lower()
    if "ничего из вышеперечисленного" in ss:
        scores["special_status"] = 0
    elif ss:
        scores["special_status"] = 1
    mil = (row.get("military") or "").lower()
    if "да, планируется" in mil:
        scores["military"] = 1
    elif "нет" in mil or "не подлежу" in mil:
        scores["military"] = 0
    total = sum(v for v in scores.values())
    return scores, total

# ----------------- ВЫГРУЗКА -----------------

EXPORT_HEADERS = {
    "user_id": "ID пользователя", "fio": "ФИО", "institution": "Учебное заведение",
    "specialty": "Специальность", "study_group": "Учебная группа", "course": "Курс",
    "form_of_study": "Форма обучения", "contacts": "Контакты",
    "employment_status": "Статус занятости", "target_contract": "Целевой договор",
    "experience": "Опыт работы", "practice_eval": "Оценка практик",
    "events": "Участие в мероприятиях", "resume_status": "Наличие резюме",
    "interview_training": "Тренинги по собеседованию", "special_status": "Особый статус",
    "military": "Призыв на военную службу", "maternity": "Отпуск по уходу за ребёнком",
    "graduate": "Выпускной курс", "post_plans": "Планы после выпуска",
    "help_needed": "Нужная помощь", "education_level": "Уровень образования",
    "created_at": "Дата заполнения",
}

def _queue_export_reply(admin_id, message, inbox_id=None, attachment=None):
    if inbox_id is None:
        return send_message(admin_id, message, attachment=attachment)

    conn = db_pool.getconn()
    try:
        c = conn.cursor()
        # Номер sequence не фиксированный: несколько ответов на одну заявку (старт, файл,
        # ошибка) раньше писались все как sequence=1, и ON CONFLICT DO NOTHING молча
        # выбрасывал сообщение с файлом. Теперь берём следующий свободный номер.
        c.execute(
            "INSERT INTO bot_outbox "
            "(inbox_id, sequence, peer_id, message, attachment, random_id) "
            "SELECT %s, COALESCE(MAX(sequence), -1) + 1, %s, %s, %s, %s "
            "FROM bot_outbox WHERE inbox_id = %s "
            "RETURNING id, sequence",
            (inbox_id, admin_id, message, attachment, get_random_id(), inbox_id)
        )
        row = c.fetchone()
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        db_pool.putconn(conn)
    outbox_id = row[0] if row else None
    log.info(
        "outbox_enqueue id=%s inbox=%s peer=%s sequence=%s attachment=%s",
        outbox_id, inbox_id, admin_id, row[1] if row else None, attachment or "нет"
    )
    _outbox_wake.set()
    return True


# Сколько ВК принимает в одном документе сообщения: примерно 5 МБ на вложение.
# Запас берём меньше лимита, чтобы не упираться в границу.
EXPORT_MAX_DOC_BYTES = 4_500_000
EXPORT_SPLIT_TARGET_BYTES = 4_000_000

# Лист «Анкеты»: ФИО оставляем, чтобы человека можно было найти. Поля, которые
# уже есть на районных листах (контакты, согласие, курс, группа, дата), не дублируем.
EXPORT_FULL_COLUMNS = (
    "user_id", "fio", "institution", "education_level", "specialty", "form_of_study",
    "employment_status", "target_contract", "experience", "practice_eval",
    "events", "resume_status", "interview_training", "special_status",
    "military", "maternity", "graduate", "post_plans", "help_needed",
)

DISTRICT_HEADERS = [
    "ФИО",
    "Учебное заведение",
    "Контакты",
    "Согласие на обработку ПДн",
    "Курс",
    "Уровень образования",
    "Выпускной курс",
    "Учебная группа",
    "Дата заполнения",
    "Статус занятости",
    "Целевой договор",
    "Опыт работы",
    "Оценка практик",
    "Мероприятия",
    "Резюме",
    "Собеседование",
    "Особый статус",
    "Военный призыв",
    "Отпуск по уходу за ребёнком",
    "Сумма баллов",
    # Колонка сразу после баллов: в ней видно, что уже сделано по человеку.
    "Какая работа проведена",
    "Реализуется индивидуальный план карьерного развития (ПКР) (да/нет)",
    "Получивший хотя бы один сервис из ПКР, (да/нет)",
    "Полностью получивший сервисы из ПКР, (да/нет)",
    "Получивший сервис «Подбор стажировки», (да/нет)",
    "Получивший сервис «Подбор практики», (да/нет)",
    "Получивший сервис «Целевое обучение», (да/нет)",
]

# Порядок колонок 22–27 листа района — те же ключи, что и в work_import.SERVICE_KEYS.
DISTRICT_SERVICE_KEYS = (
    "pkr_plan", "pkr_any", "pkr_full",
    "internship", "practice", "target_education",
)


def _yes_no_text(value):
    """«да»/«нет» из ячейки; прочее возвращаем как есть."""
    text = str(value or "").strip()
    low = text.casefold()
    if low.startswith("да"):
        return "да"
    if low.startswith("нет"):
        return "нет"
    return text

SCORE_KEYS = [
    "employment", "target_contract", "experience", "practice_eval",
    "events", "resume", "interview", "special_status", "military",
]


def _is_yes(value):
    """Ответ анкеты начинается с «да» (выпускной курс, призыв, отпуск по уходу)."""
    return str(value or "").strip().casefold().startswith("да")


def _has_special_circumstances(row):
    """Призыв на военную службу или уход за ребёнком."""
    return any(_is_yes(row.get(field)) for field in ("military", "maternity"))


def normalize_education_level(value):
    """Свести ответ студента об уровне образования к «СПО» / «ВО» / пустой строке."""
    text = str(value or "").strip().casefold()
    if not text:
        return ""
    if text.startswith("спо") or ("средн" in text and "профессиональн" in text):
        return "СПО"
    if re.match(r"^во\b", text) or "высшее образование" in text:
        return "ВО"
    return ""


def detect_education_level(row):
    """Уровень обучения: из ответа студента (СПО/ВО), иначе по названию заведения."""
    explicit = normalize_education_level(row.get("education_level"))
    if explicit:
        return explicit
    institution = str(row.get("institution") or "").strip().casefold()
    if not institution:
        return "Не указано"
    # «Колледж»/«техникум» важнее слов «университет»/«институт»: у колледжей
    # в официальном названии часто есть «… филиал … университета».
    if any(marker in institution for marker in ("колледж", "техникум", "училище")):
        return "СПО"
    if any(marker in institution for marker in ("фгбоу во", "вгу", "университет", "академия", "институт", "юстиции")):
        return "ВО"
    return "СПО"


# Разбивка по курсам рядом с итогами СПО/ВО: те же анкеты, но по курсам обучения.
COURSE_LABELS = ("1 курс", "2 курс", "3 курс", "4 курс", "5 курс", "Курс не указан")


def _course_label(row):
    """Нормализовать курс из анкеты: «1 курс» … «5 курс» или «Курс не указан»."""
    raw = str(row.get("course") or "").strip()
    match = re.search(r"[1-5]", raw)
    if match:
        return COURSE_LABELS[int(match.group()) - 1]
    return COURSE_LABELS[-1]


def _present_course_labels(rows):
    """Только те курсы, по которым есть хотя бы одна анкета."""
    present = {_course_label(row) for row in rows}
    return [label for label in COURSE_LABELS if label in present]


def _course_counts(rows, labels=None):
    """Сколько анкет пришло с каждого курса (по умолчанию — все COURSE_LABELS)."""
    if labels is None:
        labels = COURSE_LABELS
    labels = list(labels)
    counts = {label: 0 for label in labels}
    for row in rows:
        label = _course_label(row)
        if label in counts:
            counts[label] += 1
    return [counts[label] for label in labels]


def _format_created_at(value):
    if value is None:
        return ""
    if hasattr(value, "strftime"):
        return value.strftime("%Y-%m-%d %H:%M")
    return str(value)


def write_score_sheet(workbook, sheet_name, sheet_rows, actions=None, services=None):
    """Лист района: ФИО, вуз, контакты, согласие, курс, группа, дата, баллы, сводка.

    actions — история работы по людям (user_id -> список строк), выводится в
    колонке «Какая работа проведена».
    services — отметки «да/нет» из колонок ПКР и сервисов (user_id -> {ключ: значение}).
    """
    actions = actions or {}
    services = services or {}
    ws = workbook.create_sheet(title=sheet_name)
    header_font = Font(bold=True)
    bold_font = Font(bold=True)
    total_fill = PatternFill(start_color="D9E1F2", end_color="D9E1F2", fill_type="solid")
    action_fill = PatternFill(start_color="FFF2CC", end_color="FFF2CC", fill_type="solid")

    for col_idx, header in enumerate(DISTRICT_HEADERS, start=1):
        cell = ws.cell(row=1, column=col_idx, value=header)
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    sorted_rows = sorted(sheet_rows, key=lambda r: r.get("created_at") or datetime.min)
    row_idx = 2
    for r in sorted_rows:
        scores, total = calculate_scores(dict(r))
        ws.cell(row=row_idx, column=1, value=r.get("fio") or "")
        ws.cell(row=row_idx, column=2, value=r.get("institution") or "")
        ws.cell(row=row_idx, column=3, value=r.get("contacts") or "")
        consent_val = r.get("consent_status")
        consent_text = "Да" if consent_val is True else ("Нет" if consent_val is False else "")
        ws.cell(row=row_idx, column=4, value=consent_text)
        ws.cell(row=row_idx, column=5, value=r.get("course") or "")
        ws.cell(row=row_idx, column=6, value=detect_education_level(r) or "")
        ws.cell(row=row_idx, column=7, value=r.get("graduate") or "")
        ws.cell(row=row_idx, column=8, value=r.get("study_group") or "")
        ws.cell(row=row_idx, column=9, value=_format_created_at(r.get("created_at")))
        for i, key in enumerate(SCORE_KEYS, start=10):
            value = scores.get(key)
            ws.cell(row=row_idx, column=i, value=value if value is not None else "")
        ws.cell(row=row_idx, column=19, value=r.get("maternity") or "")
        total_cell = ws.cell(row=row_idx, column=20, value=total)
        total_cell.font = bold_font
        total_cell.fill = total_fill
        total_cell.alignment = Alignment(horizontal="center")
        # «Какая работа проведена» — история по этому человеку из outreach_actions.
        history = actions.get(r.get("user_id")) or []
        if history:
            action_cell = ws.cell(row=row_idx, column=21, value="\n".join(history))
            action_cell.alignment = Alignment(vertical="top", wrap_text=True)
            action_cell.fill = action_fill
        # Колонки 22–27: ПКР и сервисы «да/нет» из истории работы.
        person_services = services.get(r.get("user_id")) or {}
        for offset, key in enumerate(DISTRICT_SERVICE_KEYS):
            value = _yes_no_text(person_services.get(key))
            if not value:
                continue
            service_cell = ws.cell(row=row_idx, column=22 + offset, value=value)
            service_cell.alignment = Alignment(horizontal="center", vertical="top")
        row_idx += 1

    # Итоговые строки под таблицей: сколько людей в работе и что уже сделано.
    row_idx += 1
    workers_cell = ws.cell(row=row_idx, column=1, value="Кто работает")
    workers_cell.font = bold_font
    workers_cell.fill = action_fill
    workers_cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
    worked_cell = ws.cell(row=row_idx, column=2, value="Какая работа проведена")
    worked_cell.font = bold_font
    worked_cell.fill = action_fill
    worked_cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)

    row_idx += 1
    summary_cell = ws.cell(row=row_idx, column=1, value=f"Студентов в листе: {len(sorted_rows)}")
    summary_cell.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)
    performed = [text for texts in actions.values() for text in texts]
    performed_text = (
        "\n".join(performed) if performed
        else "рассылок и другой работы по этому городу пока не зафиксировано"
    )
    performed_cell = ws.cell(row=row_idx, column=2, value=performed_text)
    performed_cell.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)
    if performed:
        performed_cell.fill = action_fill

    for col_idx in range(1, len(DISTRICT_HEADERS) + 1):
        width = 25
        if col_idx == 5:
            width = 10   # Курс
        elif col_idx == 6:
            width = 16   # Уровень образования
        elif col_idx == 7:
            width = 28   # Выпускной курс
        elif col_idx == 8:
            width = 15   # Учебная группа
        elif col_idx == 9:
            width = 18   # Дата заполнения
        elif col_idx == 19:
            width = 30   # Отпуск по уходу за ребёнком
        elif col_idx == 21:
            width = 45   # Какая работа проведена
        ws.column_dimensions[get_column_letter(col_idx)].width = width


def _build_export_workbook(rows):
    """Собрать книгу xlsx во временный файл и вернуть её путь.

    Строки уже отфильтрованы вызывающим кодом (например, по городу — см. _fetch_answers).
    """
    wb = Workbook()
    ws1 = wb.active
    ws1.title = "Анкеты"
    header_font = Font(bold=True)
    available = rows[0].keys()
    cols = [name for name in EXPORT_FULL_COLUMNS if name in available]
    for col_idx, col_name in enumerate(cols, start=1):
        cell = ws1.cell(row=1, column=col_idx, value=EXPORT_HEADERS.get(col_name, col_name))
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center")
    for row_idx, r in enumerate(rows, start=2):
        for col_idx, col_name in enumerate(cols, start=1):
            value = r[col_name]
            if col_name == "created_at" and value is not None:
                value = _format_created_at(value)
            ws1.cell(row=row_idx, column=col_idx, value=value if value is not None else "")

    # Сводная таблица Y:AE рядом с подробной выгрузкой.
    grouped_rows = {"СПО": [], "ВО": [], "Не указано": []}
    for row in rows:
        grouped_rows[detect_education_level(row)].append(row)

    ws1["Y1"] = "Студенты"
    ws1["Z1"] = (
        "Количество студентов ПОО, в отношении которых проведена "
        "оценка риска нетрудоустройства, чел."
    )
    ws1["AB1"] = "Число студентов ПОО, находящихся под риском нетрудоустройства, чел."
    ws1["Z2"] = "Всего"
    ws1["AA2"] = "Из них"
    ws1["AA4"] = "Студентов выпускных курсов"
    ws1["AB2"] = "Всего"
    ws1["AC2"] = "Из них"
    ws1["AC3"] = (
        "Студентов, призывающихся на военную службу или собирающихся "
        "осуществлять уход за ребенком"
    )
    ws1["AD3"] = "Студентов выпускных курсов"
    ws1["AE3"] = "Из них"
    ws1["AE4"] = (
        "Студентов, призывающихся на военную службу или собирающихся "
        "осуществлять уход за ребенком"
    )
    # Справа от сводки — те же СПО/ВО, но только по тем курсам, где есть анкеты.
    course_start_col = 32  # столбец AF
    course_labels = _present_course_labels(rows)
    course_end_col = course_start_col + len(course_labels) - 1
    if course_labels:
        ws1.cell(row=1, column=course_start_col, value="Из них по курсам обучения, чел.")
        for offset, label in enumerate(course_labels):
            ws1.cell(row=2, column=course_start_col + offset, value=label)
    for merged_range in (
        "Y1:Y4", "Z1:AA1", "Z2:Z4", "AA2:AA3", "AB1:AE1", "AB2:AB4",
        "AC2:AE2", "AC3:AC4", "AD3:AD4"
    ):
        ws1.merge_cells(merged_range)
    if course_labels:
        ws1.merge_cells(
            start_row=1, start_column=course_start_col,
            end_row=1, end_column=course_end_col
        )
        for offset in range(len(course_labels)):
            column = course_start_col + offset
            ws1.merge_cells(
                start_row=2, start_column=column, end_row=4, end_column=column
            )

    thin_border = Border(
        left=Side(style="thin", color="000000"),
        right=Side(style="thin", color="000000"),
        top=Side(style="thin", color="000000"),
        bottom=Side(style="thin", color="000000")
    )
    summary_header_fill = PatternFill(start_color="D9E1F2", end_color="D9E1F2", fill_type="solid")
    for row in ws1.iter_rows(
        min_row=1, max_row=4, min_col=25, max_col=course_end_col
    ):
        for cell in row:
            cell.font = Font(bold=True, size=10)
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.fill = summary_header_fill
            cell.border = thin_border

    summary_levels = ["СПО", "ВО"]
    if grouped_rows["Не указано"]:
        summary_levels.append("Не указано")
    for row_idx, level in enumerate(summary_levels, start=5):
        level_rows = grouped_rows[level]
        risk_rows = [r for r in level_rows if calculate_scores(dict(r))[1] >= 5]
        graduate_rows = [r for r in level_rows if _is_yes(r.get("graduate"))]
        risk_graduates = [r for r in risk_rows if _is_yes(r.get("graduate"))]
        values = (
            level,
            len(level_rows),
            len(graduate_rows),
            len(risk_rows),
            sum(1 for r in risk_rows if _has_special_circumstances(r)),
            len(risk_graduates),
            sum(1 for r in risk_graduates if _has_special_circumstances(r)),
            *_course_counts(level_rows, course_labels),
        )
        for col_idx, value in enumerate(values, start=25):
            cell = ws1.cell(row=row_idx, column=col_idx, value=value)
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.border = thin_border

    ws1.row_dimensions[1].height = 60
    ws1.row_dimensions[2].height = 32
    ws1.row_dimensions[3].height = 75
    ws1.row_dimensions[4].height = 75
    for col_idx in range(1, ws1.max_column + 1):
        ws1.column_dimensions[get_column_letter(col_idx)].width = 25
    for column, width in {
        "Y": 14, "Z": 12, "AA": 15, "AB": 12, "AC": 27, "AD": 16, "AE": 30
    }.items():
        ws1.column_dimensions[column].width = width
    for offset, label in enumerate(course_labels):
        column = get_column_letter(course_start_col + offset)
        ws1.column_dimensions[column].width = (
            14 if label == COURSE_LABELS[-1] else 10
        )

    for district_name in DISTRICTS_UNIVERSITIES:
        district_rows = [r for r in rows if resolve_district_for_row(r) == district_name]
        if district_rows:
            write_score_sheet(
                wb, district_name, district_rows,
                _outreach_actions_for_users([r.get("user_id") for r in district_rows]),
                _work_services_for_users([r.get("user_id") for r in district_rows])
            )
    other_rows = [r for r in rows if r.get("institution") and resolve_district_for_row(r) is None]
    if other_rows:
        unknown = sorted({str(r.get("institution") or "не указано") for r in other_rows})
        log.warning(
            "Выгрузка: заведения вне справочника районов (%s), попадут в «Прочие»: %s",
            len(unknown), "; ".join(unknown)
        )
        write_score_sheet(
            wb, "Прочие", other_rows,
            _outreach_actions_for_users([r.get("user_id") for r in other_rows]),
            _work_services_for_users([r.get("user_id") for r in other_rows])
        )

    fd, path = tempfile.mkstemp(suffix=".xlsx")
    os.close(fd)
    wb.save(path)
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        raise RuntimeError("Не удалось создать файл выгрузки.")
    return path


def _upload_export_document(path, title, admin_id):
    """Загрузить xlsx в VK и вернуть attachment вида doc{owner}_{id}[_key]."""
    api = _get_message_vk()
    size = os.path.getsize(path)
    max_upload_attempts = 3
    result = None
    for attempt in range(1, max_upload_attempts + 1):
        upload_server = api.docs.getMessagesUploadServer(type='doc', peer_id=admin_id)
        upload_url = upload_server['upload_url']
        with open(path, "rb") as f:
            resp = requests.post(
                upload_url,
                files={"file": ("survey_export.xlsx", f, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
                timeout=120
            )
        if resp.status_code != 200:
            raise RuntimeError(
                f"VK upload вернул HTTP {resp.status_code} (файл {size} байт): {resp.text[:300]}"
            )
        result = resp.json()
        if result.get("file"):
            break

        upload_error = str(result).casefold()
        if "no_free_space" not in upload_error or attempt == max_upload_attempts:
            raise RuntimeError(f"VK не принял файл ({size} байт): {result}")
        delay = 2 ** (attempt - 1)
        log.warning(
            "VK upload server has no free space; retry %s/%s in %ss",
            attempt, max_upload_attempts, delay
        )
        time.sleep(delay)

    saved = api.docs.save(file=result["file"], title=title)
    if isinstance(saved, dict) and "doc" in saved:
        document = saved["doc"]
    elif isinstance(saved, dict) and saved.get("docs"):
        document = saved["docs"][0]
    else:
        raise RuntimeError(f"Неожиданный ответ docs.save: {saved}")
    attachment = f"doc{document['owner_id']}_{document['id']}"
    if document.get("access_key"):
        attachment += f"_{document['access_key']}"
    log.info("Выгрузка: файл загружен в VK, вложение=%s size=%s байт", attachment, size)
    return attachment


_EXPORT_DATE_TOKEN_RE = re.compile(
    r"(?<!\d)(\d{4})-(\d{1,2})-(\d{1,2})(?!\d)"
    r"|(?<!\d)(\d{1,2})[.\-/](\d{1,2})(?:[.\-/](\d{2,4}))?(?!\d)"
)


def _export_date_from_token(token):
    """Дата из «05.11.2026», «05.11.26», «05.11» (текущий год) или «2026-11-05»."""
    token = (token or "").strip().strip(",;.:")
    try:
        m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", token)
        if m:
            year, month, day = (int(v) for v in m.groups())
            return date(year, month, day)
        m = re.fullmatch(r"(\d{1,2})[.\-/](\d{1,2})(?:[.\-/](\d{2,4}))?", token)
        if m:
            day, month, raw_year = m.groups()
            year = date.today().year if raw_year is None else int(raw_year)
            if year < 100:
                year += 2000
            return date(year, int(month), int(day))
    except ValueError:
        return None
    return None


def _parse_export_period(text):
    """Период из команды выгрузки: (с, по) включительно или None.

    Понимает «05.11.2026», «05.11», «2026-11-05», «01.10.2026-15.10.2026»,
    «с 01.10 по 15.10», а также «сегодня», «вчера», «позавчера».
    Если дата некорректна — ValueError.
    """
    normalized = " ".join((text or "").lower().replace("ё", "е").split())
    found = []
    for match in _EXPORT_DATE_TOKEN_RE.finditer(normalized):
        parsed = _export_date_from_token(match.group(0))
        if parsed is None:
            raise ValueError(f"некорректная дата «{match.group(0)}»")
        found.append(parsed)
    if found:
        if len(found) > 2:
            raise ValueError("укажите одну дату или период из двух дат")
        first, last = found[0], found[-1]
        return (first, last) if first <= last else (last, first)
    words = set(re.findall(r"[а-я]+", normalized))
    today = date.today()
    if "сегодня" in words:
        return today, today
    if "вчера" in words:
        return today - timedelta(days=1), today - timedelta(days=1)
    if "позавчера" in words:
        return today - timedelta(days=2), today - timedelta(days=2)
    return None


def _period_label(date_from, date_to):
    """«05.11.2026» для одного дня или «01.10.2026–15.10.2026» для периода."""
    if not date_from or not date_to:
        return None
    if date_from == date_to:
        return date_from.strftime("%d.%m.%Y")
    return f"{date_from.strftime('%d.%m.%Y')}–{date_to.strftime('%d.%m.%Y')}"


def _export_help_text():
    return (
        "📊 Выгрузка анкет\n\n"
        "• «/выгрузить» — все анкеты\n"
        "• «/выгрузить сегодня» — за сегодня (или «/выгрузить вчера»)\n"
        "• «/выгрузить 05.11.2026» — за конкретный день\n"
        "• «/выгрузить 01.10.2026-15.10.2026» — за период "
        "(можно «с 01.10 по 15.10»)\n"
        "• «/Ижевск 01.10.2026-15.10.2026» — по городу и периоду"
    )


def _export_message_text(rows, today_only, part_index=1, part_count=1, city=None,
                         date_from=None, date_to=None):
    sheet_list = []
    for district_name in DISTRICTS_UNIVERSITIES:
        count = sum(1 for r in rows if resolve_district_for_row(r) == district_name)
        if count:
            sheet_list.append(f"  • «{district_name}» — {count} чел.")
    other_count = sum(
        1 for r in rows
        if r.get("institution") and resolve_district_for_row(r) is None
    )
    if other_count:
        sheet_list.append(f"  • «Прочие» — {other_count} чел.")
    sheets_text = "\n".join(sheet_list)
    period_label = _period_label(date_from, date_to)
    if city:
        header = f"📊 Выгрузка по городу «{city}»"
        if period_label:
            header += f" за {period_label}"
        header += ":\n\n"
    elif period_label:
        header = f"📊 Выгрузка анкет за {period_label}:\n\n"
    elif today_only:
        header = f"📊 Выгрузка анкет за сегодня ({date.today().strftime('%d.%m.%Y')}):\n\n"
    else:
        header = "📊 Вот полная выгрузка анкет:\n\n"
    part_note = f"Часть {part_index} из {part_count}.\n\n" if part_count > 1 else ""
    return (
        f"{header}{part_note}"
        f"• Лист «Анкеты» — полные ответы (ФИО и ответы анкеты) и сводка "
        f"по СПО/ВО с разбивкой по курсам\n"
        f"• Листы по районам — ФИО, курс, уровень образования, выпускной курс, "
        f"отпуск по уходу за ребёнком, учебная группа, дата заполнения, баллы:\n\n"
        f"{sheets_text}\n\nВсего анкет в файле: {len(rows)}"
    )


def _split_rows(rows, part_count):
    part_count = max(1, min(part_count, len(rows)))
    chunk_size = -(-len(rows) // part_count)
    return [rows[i:i + chunk_size] for i in range(0, len(rows), chunk_size)]


def _fetch_answers(today_only=False, city=None, date_from=None, date_to=None):
    """Все анкеты, только за сегодня или за выбранный период.

    city — если задан, остаются только анкеты заведений этого города.
    date_from/date_to — границы периода включительно; если заданы, имеют
    приоритет над today_only.
    """
    conn = get_db()
    try:
        c = conn.cursor(cursor_factory=RealDictCursor)
        query = "SELECT a.* FROM answers a LEFT JOIN progress p ON a.user_id = p.user_id"
        params = []
        if date_from and date_to:
            query += " WHERE a.created_at::date BETWEEN %s AND %s"
            params.extend([date_from, date_to])
        elif today_only:
            query += " WHERE a.created_at::date = %s"
            params.append(date.today())
        query += " ORDER BY p.started_at ASC NULLS FIRST"
        c.execute(query, params)
        rows = c.fetchall()
    finally:
        release_db(conn)
    if city:
        institutions = set(_institutions_for_city(city))
        rows = [r for r in rows if row_is_in_city(r, city, institutions)]
    return rows


def export_to_table(admin_id, today_only=False, inbox_id=None, city=None,
                    date_from=None, date_to=None):
    rows = _fetch_answers(
        today_only, city=city, date_from=date_from, date_to=date_to
    )
    period_label = _period_label(date_from, date_to)

    if not rows:
        log.info(
            "Выгрузка: нет строк (today_only=%s city=%s period=%s) admin=%s",
            today_only, city, period_label, admin_id
        )
        if city:
            if period_label:
                no_data_text = f"В «{city}» нет анкет за {period_label}."
            else:
                no_data_text = f"В «{city}» нет анкет для выгрузки."
            _queue_export_reply(admin_id, no_data_text, inbox_id)
        elif period_label:
            _queue_export_reply(
                admin_id, f"За {period_label} анкет для выгрузки нет.", inbox_id
            )
        else:
            _queue_export_reply(
                admin_id,
                MESSAGES["no_data_today"] if today_only else MESSAGES["no_data"],
                inbox_id
            )
        return True

    paths = []
    try:
        full_path = _build_export_workbook(rows)
        paths.append(full_path)
        size = os.path.getsize(full_path)
        log.info("Выгрузка: файл готов admin=%s rows=%s size=%s байт", admin_id, len(rows), size)

        parts = [(full_path, rows)]
        if size > EXPORT_MAX_DOC_BYTES:
            # ВК не принимает документ больше ~5 МБ в сообщении — режем на части
            # и отправляем несколькими файлами.
            part_count = size // EXPORT_SPLIT_TARGET_BYTES + 1
            chunks = _split_rows(rows, part_count)
            os.remove(full_path)
            paths.remove(full_path)
            parts = []
            for chunk in chunks:
                chunk_path = _build_export_workbook(chunk)
                paths.append(chunk_path)
                parts.append((chunk_path, chunk))
            sizes = ", ".join(str(os.path.getsize(p)) for p, _ in parts)
            log.warning(
                "Выгрузка: файл %s байт больше лимита ВК, режу на %s частей (%s байт)",
                size, len(parts), sizes
            )

        base_title = (
            f"Выгрузка за {date.today().strftime('%d.%m.%Y')}" if today_only else "Выгрузка анкет"
        )
        if period_label:
            base_title = f"Выгрузка за {period_label}"
        if city:
            base_title = f"{city} — {base_title.lower()}"
        for index, (path, chunk) in enumerate(parts, start=1):
            title = base_title if len(parts) == 1 else f"{base_title} (часть {index} из {len(parts)})"
            attachment = _upload_export_document(path, title, admin_id)
            _queue_export_reply(
                admin_id,
                _export_message_text(
                    chunk, today_only, index, len(parts), city=city,
                    date_from=date_from, date_to=date_to
                ),
                inbox_id,
                attachment
            )
            log.info(
                "Файл выгрузки загружен и поставлен в outbox admin=%s rows=%s part=%s/%s",
                admin_id, len(chunk), index, len(parts)
            )
        return True
    finally:
        for path in paths:
            try:
                os.remove(path)
            except OSError:
                log.warning("Не удалось удалить временный файл выгрузки: %s", path)


def _run_export_task(admin_id, today_only, inbox_id=None, city=None,
                     date_from=None, date_to=None):
    log.info(
        "Запуск задачи выгрузки admin=%s today_only=%s city=%s period=%s",
        admin_id, today_only, city, _period_label(date_from, date_to)
    )
    try:
        export_to_table(
            admin_id, today_only, inbox_id, city=city,
            date_from=date_from, date_to=date_to
        )
        log.info(
            "Задача выгрузки завершена admin=%s today_only=%s city=%s period=%s",
            admin_id, today_only, city, _period_label(date_from, date_to)
        )
    except Exception as exc:
        log.exception("Не удалось подготовить выгрузку для admin=%s", admin_id)
        if "no_free_space" in str(exc).casefold():
            failure_message = (
                "VK сформировал отказ из-за отсутствия свободного места на сервере загрузки. "
                "Файл не удалось передать; попробуйте повторить выгрузку позже."
            )
        else:
            failure_message = "❌ Не удалось сформировать или отправить выгрузку. Подробности записаны в журнал."
        try:
            _queue_export_reply(
                admin_id,
                failure_message,
                inbox_id
            )
        except Exception:
            log.exception("Не удалось поставить сообщение об ошибке выгрузки в outbox admin=%s", admin_id)


def _submit_export(admin_id, today_only, inbox_id=None, city=None,
                   date_from=None, date_to=None):
    try:
        if _executor_heavy is None:
            raise RuntimeError("Фоновый исполнитель выгрузки ещё не запущен")
        _executor_heavy.submit(
            _run_export_task, admin_id, today_only, inbox_id, city,
            date_from, date_to
        )
        log.info(
            "Задача выгрузки поставлена в очередь admin=%s today_only=%s city=%s period=%s",
            admin_id, today_only, city, _period_label(date_from, date_to)
        )
    except Exception:
        log.exception("Не удалось запустить выгрузку для admin=%s", admin_id)
        try:
            _queue_export_reply(
                admin_id,
                "❌ Не удалось запустить выгрузку. Попробуйте позже.",
                inbox_id
            )
        except Exception:
            log.exception("Не удалось поставить сообщение о запуске выгрузки в outbox admin=%s", admin_id)


def _schedule_export(admin_id, today_only, city=None, date_from=None, date_to=None):
    context = _current_inbox_context()
    if context is not None:
        context["exports"].append(
            (admin_id, today_only, context["inbox_id"], city, date_from, date_to)
        )
        return
    _submit_export(
        admin_id, today_only, city=city, date_from=date_from, date_to=date_to
    )


# ----------------- ОТЧЁТ ПО ФОРМЕ «ОЦЕНКА РИСКА НЕТРУДОУСТРОЙСТВА» -----------------
#
# Команда /отчет формирует уже заполненную форму «Оценка риска нетрудоустройства
# (уч. год 2026-2027).xlsx»: те же заголовки и объединённые ячейки (строки 1-4),
# та же нумерация граф (строка 5), тот же перечень заведений по районам,
# те же пометки «х» в неприменимых графах.

REPORT_TITLE = "Оценка риска нетрудоустройства (уч. год 2026-2027)"
REPORT_FORM_SHEET = "Лист1"
REPORT_SUMMARY_SHEET = "Сводка"
REPORT_HEADER_ROWS = 5
REPORT_RISK_THRESHOLD = 5
# Пометка «данных нет»: такие графы в форме закрашиваем серым.
REPORT_EMPTY_MARKER = "х"
REPORT_EMPTY_FILL_COLOR = "D9D9D9"

REPORT_FORM_HEADERS = {
    "A1": "Место на-хождение",
    "B1": "Наименование учебного заведения",
    "C1": (
        "Количество студентов ПОО, в отношении которых проведена оценка "
        "риска нетрудоустройства, чел."
    ),
    "C2": "Всего",
    "D2": "из них",
    "D3": "студентов выпускных курсов",
    "E1": "Число студентов ПОО, находящихся под риском нетрудоустройства, чел.",
    "E2": "Всего",
    "F2": "из них",
    "F3": (
        "студентов, призывающихся на военную службу или собирающихся "
        "осуществлять уход за ребенком"
    ),
    "G3": "студентов выпускных курсов",
    "H3": "из них",
    "H4": (
        "студентов, призывающихся на военную службу или собирающихся "
        "осуществлять уход за ребенком"
    ),
    "I1": (
        "Количество студентов ОО ВО, в отношении которых проведена оценка "
        "риска нетрудоустройства, чел."
    ),
    "I2": "Всего",
    "J2": "из них",
    "J3": "студентов выпускных курсов",
    "K1": "Число студентов ОО ВО, находящихся под риском нетрудоустройства, чел.",
    "K2": "Всего",
    "L2": "из них",
    "L3": (
        "студентов, призывающихся на военную службу или собирающихся "
        "осуществлять уход за ребенком"
    ),
    "M3": "студентов выпускных курсов",
    "N3": "из них",
    "N4": (
        "студентов, призывающихся на военную службу или собирающихся "
        "осуществлять уход за ребенком"
    ),
}

REPORT_FORM_MERGES = (
    "A1:A4", "B1:B4", "C1:D1", "C2:C4", "D3:D4",
    "E1:H1", "E2:E4", "F2:H2", "F3:F4", "G3:G4",
    "I1:J1", "I2:I4", "J3:J4",
    "K1:N1", "K2:K4", "L2:N2", "L3:L4", "M3:M4",
)

# Нумерация граф из строки 5 шаблона.
REPORT_COLUMN_LABELS = (
    "1", "1а", "2", "2а", "2б", "2в",
    "3", "3а", "4", "4а", "4б", "4в",
)

REPORT_FORM_WIDTHS = {
    "A": 13.4, "B": 38.4, "C": 11.0, "D": 15.7, "E": 11.0, "F": 16.7, "G": 9.7,
    "H": 16.9, "I": 11.0, "J": 15.4, "K": 11.0, "L": 16.0, "M": 11.1, "N": 19.1,
}

# Строки формы (строка 6 и далее в шаблоне):
# (место нахождения, наименование в форме, уровень графы, названия заведений в анкете).
REPORT_FORM_ROWS = (
    (
        "Алнаши", "БПОУ УР «Асановский аграрно-технический техникум»", "СПО",
        ("БПОУ УР «Асановский аграрно-технический техникум»",),
    ),
    (
        "Воткинск", "БПОУ УР «Воткинский промышленный техникум»", "СПО",
        ("БПОУ УР «Воткинский промышленный техникум»",),
    ),
    (
        "Воткинск",
        "БПОУ УР «Воткинский музыкально-педагогический колледж  имени П.И. Чайковского»",
        "СПО",
        ("БПОУ УР «Воткинский музыкально-педагогический колледж имени П.И. Чайковского»",),
    ),
    (
        "Воткинск", "БПОУ УР «Воткинский машиностроительный техникум имени В.Г.Садовникова»",
        "СПО",
        ("БПОУ УР «Воткинский машиностроительный техникум имени В.Г.Садовникова»",),
    ),
    (
        "Воткинск", "УдГУ филиал в г. Воткинске", "ВО",
        ("ФГБОУ ВО «Удмуртский государственный университет» филиал в г.Воткинске",),
    ),
    ("Воткинск", "ВФ ФГБОУ ВО им. Калашникова филиал в г.Воткинске", "ВО", ()),
    (
        "Воткинск", "Воткинский медицинский колледж", "СПО",
        (
            "Воткинский филиал АПОУ УР «Республиканский медицинский колледж имени Героя "
            "Советского Союза Ф.А. Пушиной Министерства здравоохранения Удмуртской Республики»",
        ),
    ),
    (
        "Глазов", "АПОУ УР «Глазовский аграрно-промышленный техникум»", "СПО",
        ("АПОУ УР «Глазовский аграрно-промышленный техникум»",),
    ),
    (
        "Глазов", "БПОУ УР «Глазовский технический колледж»", "СПО",
        ("БПОУ УР «Глазовский технический колледж»",),
    ),
    (
        "Глазов", "БПОУ УР «Глазовский политехнический колледж»", "СПО",
        ("БПОУ УР «Глазовский политехнический колледж»",),
    ),
    (
        "Глазов", "ГИПУ", "ВО",
        (
            "ФГБОУ ВО «Глазовский государственный инженерно-педагогический университет "
            "имени В.Г. Короленко»",
            "ФГБОУ ВО «Глазовский государственный инженерно-педагогический университет "
            "имени В. Г. Короленко»",
            "ФГБОУ ВО «Глазовский государственный инженерно-педагогический университет "
            "имени В. Г. Корененко»",
        ),
    ),
    (
        "Глазов", "Глазовский филиал Республиканского медицинского колледжа", "СПО",
        (
            "Республиканский медицинский колледж имени Героя Советского Союза "
            "Ф.А. Пушиной, Глазовский филиал",
        ),
    ),
    (
        "Глазов", "ВУЗ «ИжГТУ имени М. Т. Калашникова, филиал»", "ВО",
        (
            "Глазовский инженерно-экономический институт(филиал) ФГБОУ ВО «ИжГТУ имени "
            "М.Т. Калашникова»",
        ),
    ),
    (
        "Дебесы", "БПОУ «Дебесский политехникум»", "СПО",
        ("БПОУ «Дебесский политехникум»",),
    ),
    (
        "Игра", "БПОУР «Игринский политехнический техникум»", "СПО",
        ("БПОУР «Игринский политехнический техникум»",),
    ),
    (
        "Ижевск", "БПОУ УР «Ижевский торгово-экономический техникум»", "СПО",
        ("БПОУ УР «Ижевский торгово-экономический техникум»",),
    ),
    (
        "Ижевск", "БПОУ УР «Ижевский монтажный техникум»", "СПО",
        ("БПОУ УР «Ижевский монтажный техникум»",),
    ),
    (
        "Ижевск", "БПОУ «Ижевский агростроительный техникум»", "СПО",
        ("БПОУ «Ижевский агростроительный техникум»",),
    ),
    ("Ижевск", "ЧПОО «Нефтяной техникум»", "СПО", ("ЧПОО «Нефтяной техникум»",)),
    (
        "Ижевск", "БПОУ УР «Ижевский политехнический колледж»", "СПО",
        ("БПОУ УР «Ижевский политехнический колледж»",),
    ),
    (
        "Ижевск", "БПОУ УР «Ижевский промышленно-экономический колледж»", "СПО",
        ("БПОУ УР «Ижевский промышленно-экономический колледж»",),
    ),
    (
        "Ижевск", "БПОУ УР «Ижевский машиностроительный техникум им. С.Н. Борина»", "СПО",
        ("БПОУ УР «Ижевский машиностроительный техникум им. С.Н. Борина»",),
    ),
    (
        "Ижевск", "БПОУ УР «Радиомеханический техникум имени В.А. Шутова»", "СПО",
        ("БПОУ УР «Радиомеханический техникум имени В.А. Шутова»",),
    ),
    (
        "Ижевск", "АПОУ УР «Экономико-технологический колледж»", "СПО",
        ("АПОУ УР «Экономико-технологический колледж»",),
    ),
    (
        "Ижевск", "АПОУ УР «Топливно-энергетический колледж»", "СПО",
        ("АПОУ УР «Топливно-энергетический колледж»",),
    ),
    (
        "Ижевск", "БПОУ УР «Ижевский техникум индустрии питания»", "СПО",
        ("БПОУ УР «Ижевский техникум индустрии питания»",),
    ),
    (
        "Ижевск", "КПОУ УР «Удмуртский республиканский колледж культуры»", "СПО",
        ("КПОУ УР «Удмуртский республиканский колледж культуры»",),
    ),
    (
        "Ижевск", "АНПОО «Международный Восточно-Европейский колледж»", "СПО",
        ("АНПОО «Международный Восточно-Европейский колледж»",),
    ),
    (
        "Ижевск",
        "АПОУ УР «Техникум радиоэлектроники и информационных технологий им. А.В. Воскресенского»",
        "СПО",
        (
            "АПОУ УР «Техникум радиоэлектроники и информационных технологий им. А.В. "
            "Воскресенского»",
        ),
    ),
    (
        "Ижевск",
        "АПОУ УР «Республиканский медицинский колледж имени Героя Советского Союза Ф.А. "
        "Пушиной Министерства здравоохранения Удмуртской Республики»",
        "СПО",
        (
            "АПОУ УР «Республиканский медицинский колледж имени Героя Советского Союза "
            "Ф.А. Пушиной Министерства здравоохранения Удмуртской Республики»",
        ),
    ),
    (
        "Ижевск",
        "ПОЧУ «Ижевский техникум экономики, управления и права Удмуртпотребсоюза»",
        "СПО",
        ("ПОЧУ «Ижевский техникум экономики, управления и права Удмуртпотребсоюза»",),
    ),
    (
        "Ижевск", "АНПОО СПО «Ижевский финансово-юридический колледж»", "СПО",
        ("АНПОО СПО «Ижевский финансово-юридический колледж»",),
    ),
    (
        "Ижевск", "БПОУ УР «Удмуртский республиканский социально-педагогический колледж»",
        "СПО",
        ("БПОУ УР «Удмуртский республиканский социально-педагогический колледж»",),
    ),
    (
        "Ижевск", "АПОУ УР «Строительный техникум»", "СПО",
        ("АПОУ УР «Строительный техникум»",),
    ),
    (
        "Ижевск", "ФГБОУ ВО «Ижевская государственная медицинский университет»", "ВО",
        ("ФГБОУ ВО «Ижевская государственная медицинская академия»",),
    ),
    (
        "Ижевск", "КПОУ УР Республиканский музыкальный колледж»", "СПО",
        ("КПОУ УР «Республиканский музыкальный колледж»",),
    ),
    (
        "Ижевск",
        "БПОУ УР «Ижевский индустриальный техникум имени Евгения Фёдоровича Драгунова»",
        "СПО",
        (
            "БПОУ УР «Ижевский индустриальный техникум имени Евгения Фёдоровича "
            "Драгунова»",
        ),
    ),
    (
        "Ижевск",
        "Ижевский институт (филиал) Всероссийского государственного университета юстиции "
        "(РПА Минюста России)",
        "ВО",
        (
            "Ижевский институт (филиал) ВГУЮ (РПА Минюста России)",
            "Министерство юстиции Российской Федерации",
        ),
    ),
    (
        "Ижевск", "УдГУ", "ВО",
        ("ФГБОУ ВО «Удмуртский государственный университет»",),
    ),
    (
        "Ижевск", "УдГАУ", "ВО",
        ("ФГБОУ ВО «Удмуртский государственный аграрный университет»",),
    ),
    (
        "Ижевск", "ИжГТУ", "ВО",
        (
            "ФГБОУ ВО «Ижевский государственный технический университет имени М.Т. "
            "Калашникова»",
        ),
    ),
    (
        "Ижевск", "БПОУ УР «Ижевский автотранспортный техникум»", "СПО",
        ("БПОУ УР «Ижевский автотранспортный техникум»",),
    ),
    (
        "Ижевск", "ФГБОУ ВО «Приволжский государственный университет путей сообщения»", "ВО",
        ("ФГБОУ ВО «Приволжский государственный университет путей сообщения»",),
    ),
    (
        "Камбарка",
        "Камбарский машиностроительный колледж. Филиал Ижевского государственного "
        "технического университета им. М.Т. Калашникова.",
        "СПО",
        (
            "Камбарский Машиностроительный Колледж (филиал)",
            "Камбарский машиностроительный колледж. Филиал Ижевского государственного "
            "технического университета им. М.Т. Калашникова.",
            "Камбарский филиал ФГБОУ ВО «Ижевский государственный технический университет "
            "имени М.Т. Калашникова»",
            "ФГБОУ ВО «Ижевский государственный технический университет имени М.Т. "
            "Калашникова» Камбарский филиал",
            "Камбарский филиал ФГБОУ ВО «Ижевский государственный технический университет "
            "имени М.Т. Калашникова»Глазовский инженерно-экономический институт(филиал) "
            "ФГБОУ ВО «ИжГТУ имени М.Т. Калашникова»",
        ),
    ),
    (
        "Кез", 'БПОУ УР "Дебесский политехникум"', "СПО",
        ("Филиал БПОУ УР «Дебесский политехникум» п. Кез",),
    ),
    (
        "Можга", "БПОУ УР «Ижевский промышленно-экономический колледж» в г.Можга", "СПО",
        (
            "Филиал АПОУ УР Ижевский промышленно-экономический колледж в г.Можга",
            "БПОУ УР «Ижевский промышленно-экономический колледж» в г. Можга",
        ),
    ),
    (
        "Можга", "БПОУ УР «Можгинский педагогический колледж имени Т.К. Борисова»", "СПО",
        ("БПОУ УР «Можгинский педагогический колледж имени Т.К. Борисова»",),
    ),
    (
        "Можга", "БПОУ УР «Можгинский агропромышленный колледж»", "СПО",
        ("БПОУ УР «Можгинский агропромышленный колледж»",),
    ),
    (
        "Можга", "Можгинский филиал Республиканского медицинского колледжа", "СПО",
        (
            "Можгинский филиал АПОУ УР Республиканский медицинский колледж имени Героя "
            "Советского Союза Ф.А. Пушиной",
        ),
    ),
    (
        "Сарапул", "Сарапульский техникум машиностроения и информационных технологий", "СПО",
        ("Сарапульский техникум машиностроения и информационных технологий",),
    ),
    (
        "Сарапул", "БПОУ УР «Сарапульский политехнический техникум»", "СПО",
        ("БПОУ УР «Сарапульский политехнический техникум»",),
    ),
    (
        "Сарапул", "БПОУ УР «Сарапульский многопрофильный колледж»", "СПО",
        ("БПОУ УР «Сарапульский многопрофильный колледж»",),
    ),
    (
        "Сарапул",
        "БПОУ УР «Сарапульский колледж социально-педагогических технологий сервис»",
        "СПО",
        (
            "БПОУ УР «Сарапульский колледж социально-педагогических технологий и сервиса»",
        ),
    ),
    (
        "Сарапул", "Медицинский колледж филиал в г.Сарапуле", "СПО",
        (
            "Сарапульский филиал АПОУ УР Республиканский медицинский колледж имени Героя "
            "Советского Союза Ф.А. Пушиной",
        ),
    ),
    (
        "Сюмси", "БПОУ УР «Сюмсинский техникум лесного и сельского хозяйства»", "СПО",
        ("БПОУ УР «Сюмсинский техникум лесного и сельского хозяйства»",),
    ),
    (
        "Ува", "БПОУ УР «Увинский профессиональный колледж»", "СПО",
        ("БПОУ УР «Увинский профессиональный колледж»",),
    ),
    (
        "Яр", "БПОУ УР «Ярский политехникум»", "СПО",
        ("БПОУ УР «Ярский политехникум»",),
    ),
)


# Название заведения из анкеты -> номер строки формы.
REPORT_INSTITUTION_TO_FORM = {}
for _form_index, (_form_district, _form_name, _form_level, _form_sources) in enumerate(REPORT_FORM_ROWS):
    for _form_source in _form_sources:
        REPORT_INSTITUTION_TO_FORM[_normalize_institution_name(_form_source)] = _form_index


def _resolve_form_index(institution):
    """Номер строки формы для заведения из анкеты; терпимо к написанию названия."""
    key = _normalize_institution_name(institution)
    if not key:
        return None
    form_index = REPORT_INSTITUTION_TO_FORM.get(key)
    if form_index is not None:
        return form_index
    alias_target = INSTITUTION_ALIASES_NORMALIZED.get(key)
    if alias_target:
        return REPORT_INSTITUTION_TO_FORM.get(_normalize_institution_name(alias_target))
    close = difflib.get_close_matches(key, REPORT_INSTITUTION_TO_FORM, n=1, cutoff=0.9)
    if close:
        form_index = REPORT_INSTITUTION_TO_FORM[close[0]]
        log.warning(
            "Заведение %r отнесено к строке формы %r", institution, REPORT_FORM_ROWS[form_index][1]
        )
        return form_index
    return None


def _form_level_metrics(level_rows):
    """Показатели графы формы для одной группы студентов (ПОО или ВО)."""
    risk_rows = [r for r in level_rows if calculate_scores(dict(r))[1] >= REPORT_RISK_THRESHOLD]
    graduate_rows = [r for r in level_rows if _is_yes(r.get("graduate"))]
    risk_graduate_rows = [r for r in risk_rows if _is_yes(r.get("graduate"))]
    return {
        "assessed": len(level_rows),
        "graduates": len(graduate_rows),
        "risk": len(risk_rows),
        "risk_special": sum(1 for r in risk_rows if _has_special_circumstances(r)),
        "risk_graduates": len(risk_graduate_rows),
        "risk_graduates_special": sum(
            1 for r in risk_graduate_rows if _has_special_circumstances(r)
        ),
    }


def _form_metrics_values(metrics):
    """Шесть чисел графы: всего, из них выпускники, под риском и далее по форме."""
    return [
        metrics["assessed"], metrics["graduates"], metrics["risk"],
        metrics["risk_special"], metrics["risk_graduates"],
        metrics["risk_graduates_special"],
    ]


def _collect_form_stats(rows):
    """Разложить анкеты по строкам формы; анкеты вне формы не учитываются.

    Уровень берём из ответа студента (СПО/ВО). Для старых анкет без ответа
    используем уровень из самой формы (графы ПОО или ОО ВО), чтобы цифры
    не терялись и попадали в размеченные графы шаблона.
    """
    stats = [{"СПО": [], "ВО": [], "Не указано": []} for _ in REPORT_FORM_ROWS]
    for row in rows:
        form_index = _resolve_form_index(row.get("institution"))
        if form_index is None:
            continue
        level = normalize_education_level(row.get("education_level")) or REPORT_FORM_ROWS[form_index][2]
        stats[form_index][level].append(row)
    return stats


def _count_rows_outside_form(rows):
    """Сколько анкет не нашло себе строку в форме (такого заведения в перечне нет)."""
    return sum(
        1 for row in rows
        if _resolve_form_index(row.get("institution")) is None
    )


def _count_unfinished_surveys(today_only=False):
    """Сколько человек начали анкету, но так и не дошли до конца.

    Учтены только те, кто ни разу не завершил анкету: если человек уже
    заполнил её когда-то (есть created_at), он в форму попадает.
    """
    conn = get_db()
    try:
        c = conn.cursor()
        sql = (
            "SELECT COUNT(*) FROM progress p "
            "LEFT JOIN answers a ON a.user_id = p.user_id "
            "WHERE p.started <> 2 AND p.step_index < %s AND a.created_at IS NULL"
        )
        params = [len(STEPS)]
        if today_only:
            sql += " AND p.started_at::date = %s"
            params.append(date.today())
        c.execute(sql, tuple(params))
        row = c.fetchone()
        return int(row[0]) if row else 0
    finally:
        release_db(conn)


def _write_report_form_sheet(ws, stats):
    """Лист с заполненной формой: шапка шаблона, номера граф и строки заведений."""
    thin = Side(style="thin", color="000000")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    header_font = Font(bold=True, size=10)
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)

    for coordinate, text in REPORT_FORM_HEADERS.items():
        cell = ws[coordinate]
        cell.value = text
    for merged_range in REPORT_FORM_MERGES:
        ws.merge_cells(merged_range)

    for col_idx, label in enumerate(REPORT_COLUMN_LABELS, start=3):
        ws.cell(row=REPORT_HEADER_ROWS, column=col_idx, value=label)

    first_data_row = REPORT_HEADER_ROWS + 1
    for offset, (district, name, form_level, _sources) in enumerate(REPORT_FORM_ROWS):
        excel_row = first_data_row + offset
        ws.cell(row=excel_row, column=1, value=district)
        ws.cell(row=excel_row, column=2, value=name)
        spo_values = _form_metrics_values(_form_level_metrics(stats[offset]["СПО"]))
        vo_values = _form_metrics_values(_form_level_metrics(stats[offset]["ВО"]))
        empty_marker = [REPORT_EMPTY_MARKER] * 6
        if form_level == "ВО":
            # ВУЗу нечего показывать в графах ПОО, если среди его анкет нет студентов ПОО.
            spo_cells = spo_values if stats[offset]["СПО"] else empty_marker
            vo_cells = vo_values
        else:
            spo_cells = spo_values
            vo_cells = vo_values if stats[offset]["ВО"] else empty_marker
        for col_idx, value in enumerate(list(spo_cells) + list(vo_cells), start=3):
            ws.cell(row=excel_row, column=col_idx, value=value)
        name_lines = max(1, -(-len(name) // 38))
        ws.row_dimensions[excel_row].height = max(31.5, 15.0 * name_lines + 3)

    last_data_row = first_data_row + len(REPORT_FORM_ROWS) - 1

    # «Место на-хождение» объединяем по группам одного района, как в шаблоне.
    group_start = 0
    districts = [form_row[0] for form_row in REPORT_FORM_ROWS]
    for index in range(1, len(districts) + 1):
        if index == len(districts) or districts[index] != districts[group_start]:
            if index - group_start > 1:
                ws.merge_cells(
                    start_row=first_data_row + group_start, start_column=1,
                    end_row=first_data_row + index - 1, end_column=1
                )
            group_start = index

    empty_fill = PatternFill(
        start_color=REPORT_EMPTY_FILL_COLOR,
        end_color=REPORT_EMPTY_FILL_COLOR,
        fill_type="solid"
    )
    for cells_row in ws.iter_rows(
        min_row=1, max_row=last_data_row, min_col=1, max_col=14
    ):
        for cell in cells_row:
            cell.border = border
            if cell.row <= REPORT_HEADER_ROWS:
                cell.font = header_font
                cell.alignment = center
            elif cell.column == 2:
                cell.alignment = Alignment(
                    horizontal="justify", vertical="center", wrap_text=True
                )
            else:
                cell.alignment = center
            # Графы с пометкой «х» (информации нет) заливаем серым.
            if cell.row > REPORT_HEADER_ROWS and cell.value == REPORT_EMPTY_MARKER:
                cell.fill = empty_fill

    ws.row_dimensions[1].height = 56.25
    ws.row_dimensions[4].height = 77.25
    for column, width in REPORT_FORM_WIDTHS.items():
        ws.column_dimensions[column].width = width

    ws.print_title_rows = f"1:{REPORT_HEADER_ROWS}"
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)


def _write_report_summary_row(
    ws, row, label, rows, border, center, bold=False, fill=None, indent=0
):
    """Записать строку сводки: уровень/курс и те же шесть показателей."""
    values = [label] + _form_metrics_values(_form_level_metrics(rows))
    for col_idx, value in enumerate(values, start=1):
        cell = ws.cell(row=row, column=col_idx, value=value)
        cell.alignment = center
        cell.border = border
        if bold:
            cell.font = Font(bold=True)
        if fill is not None:
            cell.fill = fill
    if indent:
        ws.cell(row=row, column=1).alignment = Alignment(
            horizontal="left", vertical="center", indent=indent
        )


def _write_report_summary_sheet(ws, stats, skipped, today_only):
    """Сводка по уровням обучения и сколько человек не попало в форму."""
    thin = Side(style="thin", color="000000")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    header_fill = PatternFill(start_color="D9E1F2", end_color="D9E1F2", fill_type="solid")

    ws["A1"] = f"Сводка к отчёту «{REPORT_TITLE}»"
    ws["A1"].font = Font(bold=True, size=12)
    ws["A2"] = f"Дата формирования: {datetime.now().strftime('%d.%m.%Y %H:%M')}"
    ws["A3"] = (
        f"Учтены анкеты за {date.today().strftime('%d.%m.%Y')}"
        if today_only else "Учтены все анкеты из базы"
    )

    headers = (
        "Уровень обучения",
        "Анкет, чел.",
        "Из них выпускных курсов",
        "Под риском нетрудоустройства (5 и более баллов)",
        "из них призывающихся на военную службу или собирающихся осуществлять "
        "уход за ребенком",
        "из них студентов выпускных курсов",
        "из них призывающихся на военную службу или собирающихся осуществлять "
        "уход за ребенком",
    )
    header_row = 5
    for col_idx, header in enumerate(headers, start=1):
        cell = ws.cell(row=header_row, column=col_idx, value=header)
        cell.font = Font(bold=True, size=10)
        cell.alignment = center
        cell.border = border
        cell.fill = header_fill

    grouped = _grouped_report_rows(stats)
    totals = grouped["СПО"] + grouped["ВО"] + grouped["Не указано"]
    levels = [
        level for level in ("СПО", "ВО", "Не указано") if grouped[level]
    ]

    level_fill = PatternFill(start_color="EDEDED", end_color="EDEDED", fill_type="solid")
    total_fill = PatternFill(start_color="DDEBF7", end_color="DDEBF7", fill_type="solid")
    excel_row = header_row
    for level in levels:
        level_rows = grouped[level]
        excel_row += 1
        _write_report_summary_row(
            ws, excel_row, level, level_rows, border, center,
            bold=True, fill=level_fill
        )
        # Под уровнем — только те курсы, по которым есть анкеты.
        for course_label in COURSE_LABELS:
            course_rows = [
                r for r in level_rows if _course_label(r) == course_label
            ]
            if not course_rows:
                continue
            excel_row += 1
            _write_report_summary_row(
                ws, excel_row, f"{level} {course_label}", course_rows,
                border, center, indent=1
            )

    excel_row += 1
    _write_report_summary_row(
        ws, excel_row, "ИТОГО", totals, border, center,
        bold=True, fill=total_fill
    )

    # Сколько человек осталось за рамками формы: не завершили анкету или их
    # заведения нет в перечне.
    excel_row += 2
    ws.cell(row=excel_row, column=1, value="Не попали в форму отчёта").font = Font(
        bold=True, size=11
    )
    for label, value in (
        ("Начали, но не завершили анкету, чел.", skipped["unfinished"]),
        ("Анкет с заведением, которого нет в форме, чел.", skipped["outside_form"]),
    ):
        excel_row += 1
        label_cell = ws.cell(row=excel_row, column=1, value=label)
        label_cell.alignment = Alignment(
            horizontal="left", vertical="center", wrap_text=True
        )
        label_cell.border = border
        value_cell = ws.cell(row=excel_row, column=2, value=value)
        value_cell.alignment = center
        value_cell.border = border

    for column, width in {
        "A": 46, "B": 12, "C": 14, "D": 20, "E": 26, "F": 16, "G": 26
    }.items():
        ws.column_dimensions[column].width = width


def _grouped_report_rows(stats):
    """Собрать строки отчёта по уровням обучения (СПО, ВО, Не указано)."""
    grouped = {"СПО": [], "ВО": [], "Не указано": []}
    for row_stats in stats:
        for level, level_rows in row_stats.items():
            grouped[level].extend(level_rows)
    return grouped


def _build_report_workbook(rows, today_only=False, unfinished_count=0):
    """Собрать книгу отчёта (форма и сводка с разбивкой по курсам)."""
    stats = _collect_form_stats(rows)
    skipped = {
        "unfinished": unfinished_count,
        "outside_form": _count_rows_outside_form(rows),
    }
    wb = Workbook()
    form_ws = wb.active
    form_ws.title = REPORT_FORM_SHEET
    _write_report_form_sheet(form_ws, stats)
    _write_report_summary_sheet(
        wb.create_sheet(title=REPORT_SUMMARY_SHEET), stats, skipped, today_only
    )

    fd, path = tempfile.mkstemp(suffix=".xlsx")
    os.close(fd)
    wb.save(path)
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        raise RuntimeError("Не удалось создать файл отчёта.")
    return path


def _report_message_text(stats, today_only):
    spo_rows = [row for row_stats in stats for row in row_stats["СПО"]]
    vo_rows = [row for row_stats in stats for row in row_stats["ВО"]]
    form_rows = spo_rows + vo_rows
    risk_count = sum(
        1 for r in form_rows if calculate_scores(dict(r))[1] >= REPORT_RISK_THRESHOLD
    )
    filled_count = sum(1 for level_rows in stats if level_rows["СПО"] or level_rows["ВО"])
    present_labels = _present_course_labels(form_rows)
    course_totals = _course_counts(form_rows, present_labels)
    courses_text = ", ".join(
        f"{label} — {count}"
        for label, count in zip(present_labels, course_totals)
        if count
    )
    period = "за сегодня" if today_only else "за весь период"
    lines = [
        f"📋 Отчёт по форме «{REPORT_TITLE}» {period} готов.",
        "",
        f"• Всего анкет: {len(form_rows)} (ПОО — {len(spo_rows)}, ВО — {len(vo_rows)})",
        f"• Под риском нетрудоустройства (5 и более баллов): {risk_count}",
        f"• Заведений в форме: {len(REPORT_FORM_ROWS)}, из них с анкетами: {filled_count}",
    ]
    if courses_text:
        lines.append(f"• По курсам: {courses_text}")
    lines += [
        "",
        f"Лист «{REPORT_FORM_SHEET}» — форма с заполненными графами, "
        f"лист «{REPORT_SUMMARY_SHEET}» — сводка по уровням обучения "
        f"с разбивкой по курсам СПО/ВО."
    ]
    return "\n".join(lines)


def report_to_template(admin_id, today_only=False, inbox_id=None):
    """Сформировать и отправить администратору заполненную форму отчёта."""
    rows = _fetch_answers(today_only)

    if not rows:
        log.info("Отчёт: в таблице answers нет строк — отправляю только текст admin=%s", admin_id)
        _queue_export_reply(
            admin_id,
            MESSAGES["no_data_report_today"] if today_only else MESSAGES["no_data_report"],
            inbox_id
        )
        return True

    stats = _collect_form_stats(rows)
    unfinished_count = _count_unfinished_surveys(today_only)
    path = None
    try:
        path = _build_report_workbook(rows, today_only, unfinished_count)
        size = os.path.getsize(path)
        if size > EXPORT_MAX_DOC_BYTES:
            log.warning("Отчёт: файл %s байт больше лимита ВК", size)
        title = (
            f"Отчёт за {date.today().strftime('%d.%m.%Y')}"
            if today_only else "Отчёт о риске нетрудоустройства"
        )
        attachment = _upload_export_document(path, title, admin_id)
        log.info("Отчёт: файл загружен admin=%s rows=%s size=%s байт", admin_id, len(rows), size)
        _queue_export_reply(
            admin_id,
            _report_message_text(stats, today_only),
            inbox_id,
            attachment
        )
        return True
    finally:
        if path:
            try:
                os.remove(path)
            except OSError:
                log.warning("Не удалось удалить временный файл отчёта: %s", path)


def _run_report_task(admin_id, today_only, inbox_id=None):
    log.info("Запуск задачи отчёта по форме admin=%s today_only=%s", admin_id, today_only)
    try:
        report_to_template(admin_id, today_only, inbox_id)
        log.info("Задача отчёта по форме завершена admin=%s today_only=%s", admin_id, today_only)
    except Exception as exc:
        log.exception("Не удалось подготовить отчёт для admin=%s", admin_id)
        if "no_free_space" in str(exc).casefold():
            failure_message = (
                "VK сформировал отказ из-за отсутствия свободного места на сервере загрузки. "
                "Отчёт не удалось передать; попробуйте повторить позже."
            )
        else:
            failure_message = (
                "❌ Не удалось сформировать или отправить отчёт. Подробности записаны в журнал."
            )
        try:
            _queue_export_reply(admin_id, failure_message, inbox_id)
        except Exception:
            log.exception("Не удалось поставить сообщение об ошибке отчёта в outbox admin=%s", admin_id)


def _submit_report(admin_id, today_only, inbox_id=None):
    try:
        if _executor_heavy is None:
            raise RuntimeError("Фоновый исполнитель отчёта ещё не запущен")
        _executor_heavy.submit(_run_report_task, admin_id, today_only, inbox_id)
        log.info("Задача отчёта поставлена в очередь admin=%s today_only=%s", admin_id, today_only)
    except Exception:
        log.exception("Не удалось запустить отчёт для admin=%s", admin_id)
        try:
            _queue_export_reply(
                admin_id,
                "❌ Не удалось запустить формирование отчёта. Попробуйте позже.",
                inbox_id
            )
        except Exception:
            log.exception("Не удалось поставить сообщение о запуске отчёта в outbox admin=%s", admin_id)


def _schedule_report(admin_id, today_only):
    context = _current_inbox_context()
    if context is not None:
        context["reports"].append((admin_id, today_only, context["inbox_id"]))
        return
    _submit_report(admin_id, today_only)


# ----------------- ДОЛГОВЕЧНАЯ ОЧЕРЕДЬ ВХОДЯЩИХ -----------------
def enqueue_incoming(user_id, peer_id, message_id, text, vk_date=None, attachments=None):
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute(
            "INSERT INTO bot_inbox (peer_id, user_id, vk_message_id, vk_date, text, attachments) "
            "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (peer_id, vk_message_id) DO NOTHING",
            (peer_id, user_id, message_id, int(vk_date or time.time()), text, attachments)
        )
        inserted = c.rowcount > 0
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        release_db(conn)
    _inbox_wake.set()
    return inserted

def enqueue_incoming_batch(entries):
    if not entries:
        return 0
    conn = get_db()
    try:
        c = conn.cursor()
        c.executemany(
            "INSERT INTO bot_inbox (peer_id, user_id, vk_message_id, vk_date, text, attachments) "
            "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (peer_id, vk_message_id) DO NOTHING",
            entries
        )
        inserted = max(c.rowcount, 0)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        release_db(conn)
    _inbox_wake.set()
    return inserted

# ----------------- ОБРАБОТКА НЕПРОЧИТАННЫХ -----------------

def process_unread_messages():
    enqueued = 0
    skipped = 0
    conversations = []
    offset = 0
    api = _get_message_vk()
    try:
        while True:
            result = api.messages.getConversations(
                filter='unread', count=200, offset=offset, extended=0
            )
            items = result.get('items', [])
            conversations.extend(items)
            if len(items) < 200:
                break
            offset += len(items)
    except Exception as e:
        log.exception("Ошибка getConversations")
        return

    for conv in conversations:
        conv_info = conv.get('conversation', {})
        peer_id = conv_info.get('peer', {}).get('id')
        unread_count = conv_info.get('unread_count', 0)
        if not peer_id or not unread_count:
            continue

        messages = []
        history_offset = 0
        failed = False
        while len(messages) < unread_count:
            count = min(200, unread_count - len(messages))
            try:
                history = api.messages.getHistory(
                    peer_id=peer_id, count=count, offset=history_offset
                )
            except Exception:
                log.exception("Ошибка getHistory peer=%s", peer_id)
                failed = True
                break
            batch = history.get('items', [])
            if not batch:
                failed = True
                break
            messages.extend(message for message in batch if message.get('from_id', 0) >= 0)
            skipped += sum(1 for message in batch if message.get('from_id', 0) < 0)
            history_offset += len(batch)
            if len(batch) < count and len(messages) < unread_count:
                failed = True
                break

        messages = messages[:unread_count]
        messages.reverse()
        pending = []
        for message in messages:
            text = (message.get('text') or '').strip()
            message_id = message.get('id')
            if not message_id:
                log.error("У непрочитанного сообщения нет id: peer=%s", peer_id)
                failed = True
                break
            pending.append((
                peer_id, peer_id, message_id, int(message.get('date') or time.time()), text,
                _attachments_json(message.get('attachments'))
            ))

        if len(messages) < unread_count:
            failed = True
        if pending and not failed:
            try:
                enqueued += enqueue_incoming_batch(pending)
            except Exception:
                log.exception("Не удалось сохранить историю peer=%s", peer_id)
                failed = True

        if not failed:
            try:
                api.messages.markAsRead(peer_id=peer_id)
            except Exception:
                log.exception("Ошибка markAsRead peer=%s", peer_id)

    log.info("В очередь добавлено сообщений: %s; пропущено: %s", enqueued, skipped)


def _unread_recovery_worker():
    while True:
        try:
            process_unread_messages()
        except Exception:
            log.exception("Ошибка периодического восстановления непрочитанных")
        time.sleep(60)

# ----------------- НАПОМИНАНИЯ О НЕЗАВЕРШЁННЫХ АНКЕТАХ -----------------
#
# Если человек начал анкету и остановился на каком-то шаге, бот повторяет
# последний вопрос. Напоминания идут фоном и уступают живым сообщениям:
# как только в очередях появляется чья-то анкета или ответ, рассылка останавливается.

REMINDER_PAUSE_MINUTES = int(os.getenv("REMINDER_PAUSE_MINUTES", "30"))
REMINDER_REPEAT_MINUTES = int(os.getenv("REMINDER_REPEAT_MINUTES", "120"))
REMINDER_MAX_COUNT = int(os.getenv("REMINDER_MAX_COUNT", "2"))
REMINDER_BATCH = int(os.getenv("REMINDER_BATCH", "20"))
REMINDER_POLL_SECONDS = int(os.getenv("REMINDER_POLL_SECONDS", "60"))
REMINDER_SEND_DELAY = float(os.getenv("REMINDER_SEND_DELAY", "1.0"))

# --- «НЕ БЕСПОКОИТЬ»: УЧЁТ В РАССЫЛКАХ ---
#
# Кнопки «🔕 Не беспокоить» в клавиатурах больше нет: человек не видит, как отписаться.
# Сама просьба по-прежнему распознаётся, если написать её текстом (OPT_OUT_COMMANDS),
# и все, кто отписался раньше, в рассылки не попадают.

OPT_OUT_BUTTON = "🔕 Не беспокоить"
OPT_IN_BUTTON = "🔔 Вернуть рассылки"

# Команды и кнопки, которыми человек просит больше ему не писать.
OPT_OUT_COMMANDS = {
    OPT_OUT_BUTTON.lower(),
    "/не беспокоить", "/не_беспокоить", "/небеспокоить",
    "не беспокоить", "отписаться", "/отписаться", "/отписка",
    "/стоп", "стоп", "/stop", "stop", "/unsubscribe", "unsubscribe",
}

OPT_IN_COMMANDS = {
    OPT_IN_BUTTON.lower(),
    "/подписаться", "подписаться", "/вернуть рассылки", "/вернуть_рассылки",
    "/subscribe", "subscribe",
}


def _contacts_for_user(user_id):
    """Телефон и e-mail из анкеты — чтобы отписка касалась и рассылок по почте."""
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute("SELECT contacts FROM answers WHERE user_id=%s", (user_id,))
        row = c.fetchone()
    finally:
        release_db(conn)
    text = row[0] if row and row[0] else ""
    ok, parsed = validate_contacts(text)
    if not ok or not parsed:
        return None, None
    parts = [part.strip() for part in parsed.split(";") if part.strip()]
    phone = next((part for part in parts if part.startswith("+")), None)
    email = next((part for part in parts if "@" in part), None)
    return phone, email


def is_opted_out(user_id):
    """Стоит ли человек в списке «не беспокоить»."""
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute("SELECT 1 FROM opt_out WHERE user_id=%s LIMIT 1", (user_id,))
        return c.fetchone() is not None
    finally:
        release_db(conn)


def register_opt_out(user_id, reason=None):
    """Добавляет человека в список «не беспокоить». True — если запись новая."""
    phone, email = _contacts_for_user(user_id)
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute("SELECT 1 FROM opt_out WHERE user_id=%s LIMIT 1", (user_id,))
        existed = c.fetchone() is not None
        if email:
            # Отписка могла прийти из письма или от оператора без user_id — связываем.
            c.execute(
                "UPDATE opt_out SET user_id=%s WHERE user_id IS NULL AND lower(email)=lower(%s)",
                (user_id, email)
            )
        c.execute(
            "INSERT INTO opt_out (user_id, email, phone, channel, source, reason) "
            "VALUES (%s, %s, %s, 'all', 'bot_button', %s) ON CONFLICT DO NOTHING",
            (user_id, email, phone, reason)
        )
        c.execute(
            "UPDATE opt_out SET email=COALESCE(%s, email), phone=COALESCE(%s, phone), "
            "channel='all', source='bot_button', reason=COALESCE(%s, reason) WHERE user_id=%s",
            (email, phone, reason, user_id)
        )
        conn.commit()
        return not existed
    except Exception:
        conn.rollback()
        raise
    finally:
        release_db(conn)


def unregister_opt_out(user_id):
    """Возвращает человека в рассылки (если он передумал). True — если что-то удалили."""
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute("DELETE FROM opt_out WHERE user_id=%s", (user_id,))
        removed = c.rowcount or 0
        conn.commit()
        return removed > 0
    except Exception:
        conn.rollback()
        raise
    finally:
        release_db(conn)


REMINDER_TEXT = "⏰ Напоминаю: анкета пока не завершена. Ответьте на вопрос ниже."

# Что попадает в колонку «Какая работа проведена», когда бот шлёт напоминание.
AUTO_REMINDER_ACTION = "отправлено автоматическое напоминание (анкета не завершена)"
REMINDER_BROADCAST_ACTION = "отправлено напоминание (рассылка по незавершённым анкетам)"


def _fetch_reminder_targets(limit=REMINDER_BATCH):
    """Кому пора напомнить: анкета не завершена и человек давно не отвечал."""
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute(
            "SELECT p.user_id, p.step_index, p.uni_page FROM progress p "
            "LEFT JOIN answers a ON a.user_id = p.user_id "
            "LEFT JOIN opt_out o ON o.user_id = p.user_id "
            "WHERE p.started <> 2 AND p.step_index < %s AND a.created_at IS NULL "
            "AND o.user_id IS NULL "
            "AND COALESCE(p.last_activity, p.started_at) IS NOT NULL "
            "AND COALESCE(p.last_activity, p.started_at) < now() - make_interval(mins => %s) "
            "AND (p.reminded_at IS NULL OR p.reminded_at < now() - make_interval(mins => %s)) "
            "AND COALESCE(p.remind_count, 0) < %s "
            "ORDER BY COALESCE(p.last_activity, p.started_at) ASC "
            "LIMIT %s",
            (
                len(STEPS), REMINDER_PAUSE_MINUTES, REMINDER_REPEAT_MINUTES,
                REMINDER_MAX_COUNT, limit
            )
        )
        return c.fetchall()
    finally:
        release_db(conn)


def _mark_reminded(user_id):
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute(
            "UPDATE progress SET reminded_at=now(), "
            "remind_count=COALESCE(remind_count, 0) + 1 WHERE user_id=%s",
            (user_id,)
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        release_db(conn)


def _live_messages_waiting():
    """Есть ли в очередях живые сообщения: они важнее любых напоминаний."""
    try:
        return _count_ready_inbox() > 0 or _count_ready_outbox() > 0
    except Exception:
        log.exception("Не удалось проверить очереди перед напоминанием")
        return True


def _send_reminders():
    """Повторить последний вопрос тем, кто остановился на середине анкеты."""
    targets = _fetch_reminder_targets()
    if not targets:
        return 0
    sent = 0
    for user_id, step_index, _saved_page in targets:
        if _live_messages_waiting():
            log.info("Напоминания: в очередях есть живые сообщения, круг прерван")
            break
        if step_index is None or not 0 <= step_index < len(STEPS):
            continue
        try:
            with _lock_user(user_id):
                current_step, current_page, started = get_progress_cached(user_id)
                if started == 2 or current_step != step_index:
                    # Человек уже ответил или закончил анкету — не мешаем.
                    continue
                if _live_messages_waiting():
                    log.info("Напоминания: в очередях есть живые сообщения, круг прерван")
                    break
                # Пока список формировался, человек мог нажать «не беспокоить».
                try:
                    if is_opted_out(user_id):
                        continue
                except Exception:
                    log.exception("Не удалось проверить «не беспокоить» user=%s", user_id)
                delivered = ask_step(
                    user_id,
                    STEPS[current_step],
                    current_page if isinstance(current_page, int) else 0,
                    prefix=REMINDER_TEXT
                )
                _mark_reminded(user_id)
                sent += 1
                if delivered:
                    record_outreach_action(user_id, None, "vk", AUTO_REMINDER_ACTION)
                log.info(
                    "Напоминание отправлено user=%s step=%s", user_id, STEPS[current_step]
                )
        except Exception:
            log.exception("Не удалось отправить напоминание user=%s", user_id)
            continue
        time.sleep(REMINDER_SEND_DELAY)
    return sent


def _reminder_worker():
    log.info(
        "Напоминания включены: пауза %s мин, повтор %s мин, не больше %s раз, "
        "проверка каждые %s с",
        REMINDER_PAUSE_MINUTES, REMINDER_REPEAT_MINUTES, REMINDER_MAX_COUNT,
        REMINDER_POLL_SECONDS
    )
    while True:
        try:
            sent = _send_reminders()
            if sent:
                log.info("Напоминания разосланы: %s", sent)
        except Exception:
            log.exception("Ошибка рассылки напоминаний")
        time.sleep(REMINDER_POLL_SECONDS)


# --- Разовая рассылка всем, кто не дошёл до конца анкеты (команда /рассылка) ---

REMINDER_BROADCAST_LIMIT = int(os.getenv("REMINDER_BROADCAST_LIMIT", "5000"))
REMINDER_BROADCAST_DELAY = float(os.getenv("REMINDER_BROADCAST_DELAY", "0.2"))
REMINDER_BROADCAST_PROGRESS_EVERY = int(os.getenv("REMINDER_BROADCAST_PROGRESS_EVERY", "100"))
REMINDER_BROADCAST_YIELD_SECONDS = float(os.getenv("REMINDER_BROADCAST_YIELD_SECONDS", "20"))

_broadcast_guard = threading.Lock()


def _fetch_unfinished_for_broadcast(limit=REMINDER_BROADCAST_LIMIT):
    """Все, кто начал анкету и не дошёл до конца (без порогов напоминаний).

    Согласие на обработку данных проверяем: тем, кто в нём отказался, не пишем.
    """
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute(
            "SELECT p.user_id, p.step_index, p.uni_page FROM progress p "
            "LEFT JOIN answers a ON a.user_id = p.user_id "
            "LEFT JOIN opt_out o ON o.user_id = p.user_id "
            "WHERE p.started <> 2 AND p.step_index < %s AND a.created_at IS NULL "
            "AND o.user_id IS NULL "
            "AND (a.consent_status IS NULL OR a.consent_status = TRUE) "
            "ORDER BY p.user_id LIMIT %s",
            (len(STEPS), limit)
        )
        return c.fetchall()
    finally:
        release_db(conn)


def _wait_while_live_messages(max_wait=REMINDER_BROADCAST_YIELD_SECONDS):
    """Уступить живым сообщениям: ждём, пока очереди опустеют."""
    waited = 0.0
    while waited < max_wait:
        if not _live_messages_waiting():
            return
        time.sleep(1.0)
        waited += 1.0


def _broadcast_reminders(admin_id, inbox_id=None):
    """Повторить вопрос всем незавершившим анкету (разово, без лимитов напоминаний)."""
    if not _broadcast_guard.acquire(blocking=False):
        _queue_export_reply(
            admin_id, "📣 Рассылка уже идёт — дождитесь её окончания.", inbox_id
        )
        return
    try:
        targets = _fetch_unfinished_for_broadcast()
        if not targets:
            _queue_export_reply(
                admin_id, "Незавершённых анкет нет: все, кто начинал, уже дошли до конца.",
                inbox_id
            )
            return
        log.info("Рассылка запущена admin=%s targets=%s", admin_id, len(targets))
        _queue_export_reply(
            admin_id,
            f"📣 Рассылка запущена: {len(targets)} человек, которые не дошли до конца анкеты.",
            inbox_id
        )
        sent = 0
        failed = 0
        skipped = 0
        for index, (user_id, step_index, _saved_page) in enumerate(targets, start=1):
            if step_index is None or not 0 <= step_index < len(STEPS):
                skipped += 1
                continue
            _wait_while_live_messages()
            try:
                with _lock_user(user_id):
                    current_step, current_page, started = get_progress_cached(user_id)
                    if started == 2 or current_step != step_index:
                        skipped += 1
                        continue
                    try:
                        if is_opted_out(user_id):
                            skipped += 1
                            continue
                    except Exception:
                        log.exception("Не удалось проверить «не беспокоить» user=%s", user_id)
                    result = ask_step(
                        user_id,
                        STEPS[current_step],
                        current_page if isinstance(current_page, int) else 0,
                        prefix=REMINDER_TEXT
                    )
                if result:
                    sent += 1
                    _mark_reminded(user_id)
                    record_outreach_action(user_id, None, "vk", REMINDER_BROADCAST_ACTION)
                else:
                    failed += 1
            except Exception:
                log.exception("Рассылка: не удалось написать user=%s", user_id)
                failed += 1
            if index % REMINDER_BROADCAST_PROGRESS_EVERY == 0:
                log.info(
                    "Рассылка: обработано %s из %s (отправлено %s, ошибок %s)",
                    index, len(targets), sent, failed
                )
                _queue_export_reply(
                    admin_id,
                    f"📣 Рассылка: обработано {index} из {len(targets)} "
                    f"(отправлено {sent}, ошибок {failed})…",
                    inbox_id
                )
            time.sleep(REMINDER_BROADCAST_DELAY)
        summary = (
            "📣 Рассылка завершена.\n\n"
            f"• Всего в списке: {len(targets)}\n"
            f"• Отправлено: {sent}\n"
            f"• Не доставлено (запретили сообщения или ошибка VK): {failed}\n"
            f"• Пропущено (уже ответили или закончили анкету): {skipped}"
        )
        log.info(
            "Рассылка завершена admin=%s targets=%s sent=%s failed=%s skipped=%s",
            admin_id, len(targets), sent, failed, skipped
        )
        _queue_export_reply(admin_id, summary, inbox_id)
    except Exception:
        log.exception("Рассылка напоминаний упала admin=%s", admin_id)
        try:
            _queue_export_reply(
                admin_id,
                "❌ Рассылка прервалась из-за ошибки. Подробности записаны в журнал.",
                inbox_id
            )
        except Exception:
            log.exception("Не удалось сообщить об ошибке рассылки admin=%s", admin_id)
    finally:
        _broadcast_guard.release()


def _submit_broadcast(admin_id, inbox_id=None):
    try:
        if _executor_heavy is None:
            raise RuntimeError("Фоновый исполнитель рассылки ещё не запущен")
        _executor_heavy.submit(_broadcast_reminders, admin_id, inbox_id)
        log.info("Задача рассылки поставлена в очередь admin=%s", admin_id)
    except Exception:
        log.exception("Не удалось запустить рассылку для admin=%s", admin_id)
        try:
            _queue_export_reply(
                admin_id, "❌ Не удалось запустить рассылку. Попробуйте позже.", inbox_id
            )
        except Exception:
            log.exception("Не удалось сообщить о сбое запуска рассылки admin=%s", admin_id)


def _schedule_broadcast(admin_id):
    context = _current_inbox_context()
    if context is not None:
        context["broadcasts"].append((admin_id, context["inbox_id"]))
        return
    _submit_broadcast(admin_id)


# --- РАССЫЛКА ПО ГОРОДУ СО СВОИМ ТЕКСТОМ (VK + MAX) ---
#
# Админ запускает её из VK-бота командой «/рассылка_город Ижевск», затем пишет текст.
# Бот показывает предпросмотр (сколько человек, в каких каналах) и ждёт «отправить».
# Отбор: анкета завершена (progress.started = 2, answers.created_at заполнен), человек не в
# opt_out, заведение относится к выбранному городу, дано согласие на обработку данных,
# сумма баллов больше BROADCAST_MIN_SCORE и выбран хотя бы один сервис кадрового центра.

BROADCAST_CHANNELS = ("vk", "max")
BROADCAST_CITY_COMMANDS = {"/рассылка_город", "/город", "/рассылка город"}
BROADCAST_CITY_PREFIXES = ("/город_", "/рассылка_город_")
BROADCAST_CITY_ALIASES = {
    "ижевск": "Ижевск", "воткинск": "Воткинск", "глазов": "Глазов",
    "можга": "Можга", "сарапул": "Сарапул", "алнаши": "Алнаши",
    "дебесы": "Дебесы", "игра": "Игра", "сюмси": "Сюмси",
    "кез": "Кез", "камбарка": "Камбарка", "ува": "Ува", "яр": "Яр",
}
BROADCAST_DELAY = float(os.getenv("BROADCAST_DELAY", "0.2"))
BROADCAST_PROGRESS_EVERY = int(os.getenv("BROADCAST_PROGRESS_EVERY", "100"))
BROADCAST_MAX_TEXT = int(os.getenv("BROADCAST_MAX_TEXT", "3500"))
BROADCAST_MAX_SEND = os.getenv("BROADCAST_MAX_SEND", "1") not in ("0", "false", "no")
MAX_API_BASE = os.getenv("MAX_API_BASE", "https://platform-api2.max.ru")


def _is_city_export_command(text):
    """Это «/Ижевск» или «/город Ижевск» — выгрузка по городу, а не рассылка?

    Отличаем от диалога рассылки: там голое «/город» без названия и команды
    «/рассылка_город». Здесь город обязателен и указан в самой команде.
    """
    parts = (text or "").strip().split(maxsplit=1)
    if not parts:
        return False
    head = parts[0].lstrip("/").strip().lower()
    if not head:
        return False
    if head in ("город", "выгрузить_город", "export_city", "город_выгрузка"):
        return bool(parts[1].strip()) if len(parts) > 1 else False
    if head in ("рассылка_город", "рассылка"):
        return False
    return _resolve_city(head) is not None


def _city_from_export_command(text):
    """Город из команды «/Ижевск» или «/город Ижевск» (можно с периодом)."""
    parts = (text or "").strip().split(maxsplit=1)
    if not parts:
        return None
    head = parts[0].lstrip("/").strip().lower()
    if head in ("город", "выгрузить_город", "export_city", "город_выгрузка"):
        if len(parts) < 2:
            return None
        rest = _EXPORT_DATE_TOKEN_RE.sub(" ", parts[1])
        rest = re.sub(
            r"(?i)\b(?:за|с|по|до|сейчас|сегодня|вчера|позавчера|период)\b",
            " ", rest
        )
        rest = " ".join(rest.split()).strip(" -—–")
        return _resolve_city(rest) if rest else None
    return _resolve_city(head)


def _city_export_help_text():
    cities = ", ".join(f"/{name}" for name in DISTRICTS_UNIVERSITIES)
    return (
        "📊 Выгрузка по городу\n\n"
        "Отправьте «/Ижевск» (или другой город) — придёт файл только с анкетами "
        "этого города: лист города с колонкой «Какая работа проведена» и лист «Анкеты». "
        "В обоих листах есть уровень образования (СПО/ВО), выпускной курс и "
        "отпуск по уходу за ребёнком.\n\n"
        "Можно указать дату или период: «/Ижевск 05.11.2026», "
        "«/Ижевск 01.10.2026-15.10.2026», «/Ижевск с 01.10 по 15.10».\n\n"
        f"Города: {cities}."
    )


def _resolve_city(raw):
    """Название города из справочника районов; терпимо к регистру и лишним пробелам."""
    key = " ".join((raw or "").strip().lower().split())
    if not key:
        return None
    for city in DISTRICTS_UNIVERSITIES:
        if city.lower() == key:
            return city
    return BROADCAST_CITY_ALIASES.get(key)


def _institutions_for_city(city):
    """Заведения выбранного города по справочнику DISTRICTS_UNIVERSITIES."""
    return list(DISTRICTS_UNIVERSITIES.get(city) or [])


# Кому уходит рассылка по городу: согласие на обработку данных, сумма баллов больше
# порога и интерес хотя бы к одному сервису кадрового центра (вопрос «Нужная помощь»).
BROADCAST_MIN_SCORE = int(os.getenv("BROADCAST_MIN_SCORE", "5"))
# Вариант «Другое (укажите)» сам по себе о сервисах ничего не говорит — его не считаем.
OTHER_SERVICE_LABEL = "Другое (укажите)"
BROADCAST_SERVICE_LABELS = tuple(
    label for label in OPTIONS["help_needed"] if label != OTHER_SERVICE_LABEL
)


def _services_interest(row):
    """Выбрал ли человек хотя бы один конкретный сервис кадрового центра."""
    answer = str(row.get("help_needed") or "").casefold()
    if not answer.strip():
        return False
    return any(label.casefold() in answer for label in BROADCAST_SERVICE_LABELS)


def _broadcast_filter_reason(row):
    """Почему человек не попадает в рассылку; None — подходит."""
    if row.get("consent_status") is not True:
        return "no_consent"
    if not _services_interest(row):
        return "no_interest"
    _scores, total = calculate_scores(dict(row))
    if total <= BROADCAST_MIN_SCORE:
        return "low_score"
    return None


def _broadcast_filter_note(stats):
    """Строка «кто не подошёл по условиям» для предпросмотра и отчётов."""
    if not stats:
        return ""
    skipped = (
        stats.get("no_consent", 0) + stats.get("low_score", 0) + stats.get("no_interest", 0)
    )
    if not skipped:
        return ""
    return (
        f"  – баллов ≤ {BROADCAST_MIN_SCORE}: {stats.get('low_score', 0)}\n"
        f"  – без интереса к сервисам центра: {stats.get('no_interest', 0)}\n"
        f"  – без согласия на обработку данных: {stats.get('no_consent', 0)}"
    )


def _fetch_city_recipients(city):
    """Кто подходит для рассылки по городу.

    Кроме города и «не беспокоить» проверяем условия: согласие на обработку данных,
    сумма баллов больше BROADCAST_MIN_SCORE и выбранный сервис кадрового центра.

    Возвращает (список VK-получателей, список MAX-получателей, статистику отсева).
    """
    institutions = _institutions_for_city(city)
    if not institutions:
        return [], [], {}
    # Анкеты, перенесённые в город вручную, выбираем по user_id: заведение в них
    # может быть из другого города (например, головной колледж с филиалом).
    manual_ids = manual_user_ids_for_city(city)
    condition = "a.institution = ANY(%s)"
    params = [institutions]
    if manual_ids:
        condition += " OR a.user_id = ANY(%s)"
        params.append(manual_ids)
    conn = get_db()
    try:
        c = conn.cursor(cursor_factory=RealDictCursor)
        c.execute(
            "SELECT a.*, m.max_chat_id, m.max_user_id "
            "FROM answers a "
            "JOIN progress p ON p.user_id = a.user_id "
            "LEFT JOIN opt_out o ON o.user_id = a.user_id "
            "LEFT JOIN max_contacts m ON m.user_id = a.user_id "
            "WHERE p.started = 2 AND a.created_at IS NOT NULL "
            "AND o.user_id IS NULL "
            "AND (" + condition + ") "
            "ORDER BY a.user_id",
            tuple(params)
        )
        rows = c.fetchall()
    finally:
        release_db(conn)
    # Анкеты, перенесённые вручную в другой город, в этой рассылке не участвуют.
    rows = [row for row in rows if row_is_in_city(row, city, set(institutions))]

    stats = {
        "candidates": len(rows), "suitable": 0,
        "no_consent": 0, "low_score": 0, "no_interest": 0,
    }
    vk_targets = []
    max_targets = []
    for row in rows:
        reason = _broadcast_filter_reason(row)
        if reason:
            stats[reason] += 1
            continue
        stats["suitable"] += 1
        item = {
            "user_id": row["user_id"],
            "fio": (row["fio"] or "").strip(),
            "institution": (row["institution"] or "").strip(),
        }
        vk_targets.append(dict(item))
        chat_id = row.get("max_chat_id")
        max_user_id = row.get("max_user_id")
        if chat_id or max_user_id:
            max_item = dict(item)
            max_item["max_chat_id"] = chat_id
            max_item["max_user_id"] = max_user_id
            max_targets.append(max_item)
    if stats["candidates"] != stats["suitable"]:
        log.info(
            "Рассылка по городу %s: подходит %s из %s (без согласия %s, баллов ≤ %s у %s, "
            "без интереса к сервисам %s)",
            city, stats["suitable"], stats["candidates"], stats["no_consent"],
            BROADCAST_MIN_SCORE, stats["low_score"], stats["no_interest"]
        )
    return vk_targets, max_targets, stats


def _max_is_configured():
    return bool(os.getenv("MAX_TOKEN", "").strip())


def _send_max_message(text, max_chat_id=None, max_user_id=None, timeout=15):
    """Отправить сообщение в MAX. True — принято, False — ошибка, None — MAX не настроен.

    Текст читаем из окружения в момент отправки: MAX_TOKEN нужен только для
    рассылки в MAX, без него VK-часть продолжает работать.
    """
    token = os.getenv("MAX_TOKEN", "").strip()
    if not token:
        return None
    params = {}
    if max_user_id:
        params["user_id"] = max_user_id
    elif max_chat_id:
        params["chat_id"] = max_chat_id
    else:
        return False
    try:
        response = requests.post(
            f"{MAX_API_BASE}/messages",
            params=params,
            headers={"Authorization": token, "Content-Type": "application/json"},
            json={"text": text},
            timeout=timeout
        )
    except Exception as exc:
        log.warning("MAX: не удалось отправить в %s: %s", params, exc)
        return False
    if response.status_code == 200:
        return True
    log.warning("MAX: ответ %s на отправку %s: %s", response.status_code, params, response.text[:300])
    return False


def _log_broadcast(admin_id, city, channel, target_id, status, error=None):
    """Журнал рассылки: чтобы потом было видно, кому и что ушло."""
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute(
            "INSERT INTO broadcast_log "
            "(admin_id, city, channel, target_id, status, error) "
            "VALUES (%s,%s,%s,%s,%s,%s)",
            (admin_id, city, channel, target_id, status, (error or "")[:500] or None)
        )
        conn.commit()
    except Exception:
        conn.rollback()
        log.exception("Не удалось записать строку журнала рассылки")
    finally:
        release_db(conn)


def record_outreach_action(user_id, city, channel, action):
    """Запомнить, какая работа проведена с человеком (для листа «Ижевск» и др.)."""
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute(
            "INSERT INTO outreach_actions (user_id, city, channel, action) "
            "VALUES (%s,%s,%s,%s)",
            (user_id, city, channel, action)
        )
        conn.commit()
    except Exception:
        conn.rollback()
        log.exception("Не удалось записать действие по user=%s", user_id)
    finally:
        release_db(conn)


def _outreach_actions_for_users(user_ids):
    """История работы по людям: user_id -> список строк «дата — что сделано»."""
    user_ids = [uid for uid in user_ids if uid is not None]
    if not user_ids:
        return {}
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute(
            "SELECT user_id, created_at, action FROM outreach_actions "
            "WHERE user_id = ANY(%s) ORDER BY created_at ASC, id ASC",
            (user_ids,)
        )
        rows = c.fetchall()
    finally:
        release_db(conn)
    history = {}
    for user_id, created_at, action in rows:
        when = created_at.strftime("%d.%m.%Y") if hasattr(created_at, "strftime") else str(created_at)
        history.setdefault(user_id, []).append(f"{when} {action}")
    return history


def _work_services_for_users(user_ids):
    """Отметки «да/нет» по людям: user_id -> {pkr_plan: 'да', ...}."""
    user_ids = [uid for uid in user_ids if uid is not None]
    if not user_ids:
        return {}
    conn = get_db()
    try:
        c = conn.cursor(cursor_factory=RealDictCursor)
        c.execute("SELECT * FROM work_services WHERE user_id = ANY(%s)", (user_ids,))
        rows = c.fetchall()
    except Exception:
        log.exception("Не удалось прочитать work_services — колонки ПКР будут пустыми")
        return {}
    finally:
        release_db(conn)
    services = {}
    for row in rows:
        person = {
            key: row.get(key)
            for key in DISTRICT_SERVICE_KEYS
            if str(row.get(key) or "").strip()
        }
        if person:
            services[row.get("user_id")] = person
    return services


def _outreach_channel_phrase(channel, sent=0):
    """Формулировка для колонки «Какая работа проведена»."""
    channel = (channel or "").lower()
    if channel == "vk":
        return f"отправлено письмо в ВК ({sent} чел.)"
    if channel == "max":
        return f"отправлено письмо в Макс ({sent} чел.)"
    if channel in ("vk+max", "max+vk", "оба"):
        return f"отправлено письмо в ВК и Макс ({sent} чел.)"
    return f"проведена рассылка ({channel or 'канал не указан'})"


# ----------------- ЗВОНКИ (VOXIMPLANT) -----------------
#
# Сценарий outbound_survey.js после звонка присылает результат POST-запросом на
# /voximplant/call (адрес задаётся VOXIMPLANT_RESULT_WEBHOOK, см. VOXIMPLANT.md).
# Человека ищем в анкетах по номеру телефона и дописываем результат в историю
# работы — он попадает в колонку «Какая работа проведена» вместе с рассылками.

VOXIMPLANT_WEBHOOK_TOKEN = os.getenv("VOXIMPLANT_WEBHOOK_TOKEN", "").strip()
PHONE_INDEX_TTL = float(os.getenv("PHONE_INDEX_TTL", "300"))

# Статус звонка из сценария -> формулировка для истории работы.
CALL_STATUS_ACTIONS = {
    "answered": "звонок: разговор состоялся",
    "rejected": "звонок: попросили больше не звонить (нажали «1»)",
    "no_answer": "звонок: не ответили",
    "failed": "звонок: не удалось дозвониться",
}

_phone_index = {"built_at": 0.0, "by_phone": {}}
_phone_index_guard = threading.Lock()

# Похоже на телефон: 10 и больше цифр, возможно с разделителями.
_PHONE_RUN_PATTERN = re.compile(r"\d[\d\s().\-]{8,}\d")


def _phone_digits(value):
    """Только цифры: «+7 (912) 111-22-33» -> «79121112233»."""
    return re.sub(r"\D", "", str(value or ""))


def _phone_key(value):
    """Ключ сравнения телефонов — последние 10 цифр первого номера в тексте.

    «+7 912 111-22-33», «8-912-111-22-33» и «79121112233» дают один ключ, а
    цифры из e-mail («user1990@mail.ru») в ключ не попадают.
    """
    for candidate in _PHONE_RUN_PATTERN.findall(str(value or "")):
        digits = _phone_digits(candidate)
        if len(digits) >= 10:
            return digits[-10:]
    return ""


def _load_phone_index():
    """Карта «последние 10 цифр телефона -> user_id и заведение», с кэшем."""
    now = time.monotonic()
    with _phone_index_guard:
        if _phone_index["by_phone"] and now - _phone_index["built_at"] < PHONE_INDEX_TTL:
            return _phone_index["by_phone"]
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute(
            "SELECT user_id, contacts, institution FROM answers "
            "WHERE contacts IS NOT NULL"
        )
        rows = c.fetchall()
    finally:
        release_db(conn)
    index = {}
    for user_id, contacts, institution in rows:
        key = _phone_key(contacts)
        if key:
            index.setdefault(key, {"user_id": user_id, "institution": institution})
    with _phone_index_guard:
        _phone_index["by_phone"] = index
        _phone_index["built_at"] = now
    return index


def _call_action_text(data):
    """Строка для колонки «Какая работа проведена» по результату звонка."""
    status = str(data.get("status") or "").strip().lower()
    text = CALL_STATUS_ACTIONS.get(status) or f"звонок: результат «{status or 'не указан'}»"
    duration = data.get("duration")
    if status == "answered" and isinstance(duration, (int, float)) and duration:
        text += f", {int(duration)} сек"
    error = str(data.get("error") or "").strip()
    if error:
        text += f" ({error[:200]})"
    campaign = str(data.get("campaign") or "").strip()
    if campaign:
        text += f" — кампания «{campaign}»"
    recording = str(data.get("recording_url") or "").strip()
    if recording:
        text += f"\nзапись разговора: {recording}"
    return text


def record_call_result(data):
    """Записать результат звонка в историю работы; вернуть отчёт для webhook."""
    if not isinstance(data, dict):
        log.warning("Звонок: отчёт не словарь, записывать нечего")
        return {"ok": False, "matched": False, "reason": "invalid_payload"}
    phone = _phone_key(data.get("phone"))
    if not phone:
        log.warning("Звонок: в отчёте нет телефона, записывать некуда")
        return {"ok": False, "matched": False, "reason": "no_phone"}
    entry = _load_phone_index().get(phone)
    if not entry:
        log.warning("Звонок: анкеты с телефоном …%s не нашлось", phone[-4:])
        return {"ok": True, "matched": False, "reason": "not_found"}
    user_id = entry["user_id"]
    record_outreach_action(
        user_id,
        resolve_district_for_row(entry),
        "call",
        _call_action_text(data)
    )
    log.info(
        "Звонок записан user=%s phone=…%s status=%s",
        user_id, phone[-4:], data.get("status")
    )
    return {"ok": True, "matched": True, "user_id": user_id}


# ----------------- ИМПОРТ ИСТОРИИ РАБОТЫ (ФАЙЛ ИЛИ ТЕКСТ В VK) -----------------
#
# Админ отправляет «/работа», а затем присылает боту файл (.xlsx/.xlsm/.csv/.txt)
# или строки «ФИО | что сделано». Бот сопоставляет строки с анкетами (answers) по
# ФИО (однофамильцев разводят заведение и контакты), показывает предпросмотр и после
# «загрузить» дописывает историю в outreach_actions — оттуда её берёт колонка
# «Какая работа проведена» в выгрузках (см. _outreach_actions_for_users).
# Отметки «да/нет» из колонок R–X (ПКР, стажировка, практика, целевое обучение)
# сохраняются в work_services и возвращаются в те же колонки выгрузки.
#
# Ничего не удаляет и не переписывает: только добавляет записи, одинаковые
# «студент + что сделано» повторно не пишет.
#
# Разбор файла и поиск студента живут в work_import.py — там нет ни VK, ни базы,
# поэтому логика проверяется тестом (tests/test_work_import.py).

WORK_IMPORT_COMMANDS = {
    "/работа", "/работы", "/работа_файл", "/загрузить_работы", "/импорт_работ"
}
WORK_IMPORT_CONFIRM = {
    "загрузить", "загружай", "/загрузить", "подтверждаю", "да", "ок", "окей"
}
WORK_IMPORT_CANCEL = {"отмена", "отменить", "/отмена", "нет", "cancel"}
WORK_IMPORT_CHANNEL = "import"
WORK_IMPORT_MAX_FILE_MB = float(os.getenv("WORK_IMPORT_MAX_FILE_MB", "25"))
WORK_IMPORT_MAX_ROWS = int(os.getenv("WORK_IMPORT_MAX_ROWS", "5000"))
WORK_IMPORT_TEXT_LIMIT = 3800


def _attachments_json(attachments):
    """Вложения входящего сообщения в JSON-строку для очереди (None — если их нет)."""
    if not attachments:
        return None
    try:
        return json.dumps(attachments, ensure_ascii=False)[:20000]
    except (TypeError, ValueError):
        log.warning("Вложения сообщения не удалось сохранить в JSON")
        return None


def _message_documents(attachments):
    """Документы из вложений сообщения: [{id, owner_id, title, url, size…}]."""
    if isinstance(attachments, str):
        try:
            attachments = json.loads(attachments)
        except (TypeError, ValueError):
            return []
    if isinstance(attachments, dict):
        attachments = attachments.get("items") or []
    documents = []
    for attachment in attachments or []:
        if not isinstance(attachment, dict):
            continue
        doc = attachment.get("doc") if attachment.get("type") == "doc" else None
        if isinstance(doc, dict) and doc.get("id"):
            documents.append(doc)
    return documents


def _download_document(doc):
    """Скачать присланный документ: сначала прямая ссылка VK, иначе docs.getById."""
    title = str(doc.get("title") or "файл")
    size = doc.get("size")
    if size and float(size) > WORK_IMPORT_MAX_FILE_MB * 1024 * 1024:
        raise RuntimeError(f"файл больше {WORK_IMPORT_MAX_FILE_MB:.0f} МБ")
    url = str(doc.get("url") or "")
    if not url:
        api = _get_message_vk()
        info = api.docs.getById(docs=[f"{doc.get('owner_id')}_{doc.get('id')}"])
        items = info.get("items") if isinstance(info, dict) else info
        if items:
            url = str((items[0] or {}).get("url") or "")
    if not url:
        raise RuntimeError("VK не отдал ссылку на файл")
    response = requests.get(url, timeout=60)
    response.raise_for_status()
    return title, response.content


def _work_import_help_text():
    return (
        "📥 Загрузка истории работы («Какая работа проведена»)\n\n"
        "1. Пришлите файл .xlsx/.xlsm/.csv с колонками «ФИО» и «Какая работа проведена».\n"
        "   «Контакты», «Учебное заведение» и «Дата работы» можно добавить —\n"
        "   они помогают найти человека и развести однофамильцев.\n"
        "   Если в файле есть «да/нет»-колонки ПКР, «Подбор стажировки»,\n"
        "   «Подбор практики», «Целевое обучение» — они тоже прочитаются\n"
        "   и вернутся в те же колонки следующей выгрузки. Можно прислать\n"
        "   саму выгрузку бота: заполненные колонки R–X подхватятся.\n"
        "2. Или вставьте строки текстом: ФИО | что сделано\n"
        "   (нужно три колонки — пишите ФИО | Учебное заведение | что сделано;\n"
        "   в одном сообщении можно сколько угодно строк, можно несколькими сообщениями).\n"
        "3. Я покажу предпросмотр: сколько строк нашло студента, кого не нашёл\n"
        "   и где однофамильцы. Затем отправьте «загрузить» или «отмена».\n\n"
        "Старые записи не меняются: история только дописывается, одинаковые\n"
        "«студент + что сделано» повторно не записываются."
    )


def _save_work_draft(admin_id, draft):
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute(
            "INSERT INTO work_import_drafts (admin_id, source, payload, created_at) "
            "VALUES (%s,%s,%s, now()) ON CONFLICT (admin_id) DO UPDATE SET "
            "source=EXCLUDED.source, payload=EXCLUDED.payload, created_at=now()",
            (admin_id, draft.get("source") or "", json.dumps(draft, ensure_ascii=False))
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        release_db(conn)


def _get_work_draft(admin_id):
    """Черновик загрузки: строки, которые ждут подтверждения админа."""
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute(
            "SELECT source, payload FROM work_import_drafts WHERE admin_id=%s", (admin_id,)
        )
        row = c.fetchone()
    finally:
        release_db(conn)
    if not row:
        return None
    try:
        draft = json.loads(row[1] or "{}")
    except (TypeError, ValueError):
        log.warning("Черновик загрузки admin=%s повреждён, начинаю заново", admin_id)
        return None
    if not isinstance(draft, dict):
        return None
    draft["source"] = row[0] or draft.get("source") or ""
    draft.setdefault("rows", [])
    draft.setdefault("mode", "awaiting")
    return draft


def _clear_work_draft(admin_id):
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute("DELETE FROM work_import_drafts WHERE admin_id=%s", (admin_id,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        release_db(conn)


def _answer_candidates():
    """Анкеты для сопоставления: user_id, ФИО, заведение, контакты."""
    conn = get_db()
    try:
        c = conn.cursor(cursor_factory=RealDictCursor)
        c.execute("SELECT user_id, fio, institution, contacts FROM answers")
        rows = c.fetchall()
    finally:
        release_db(conn)
    return [dict(row) for row in rows]


def _prepare_work_rows(raw_rows):
    """Привязать строки из файла к анкетам и определить город для истории."""
    matched = work_import.match_rows(raw_rows, _answer_candidates())
    for row in matched:
        if str(row.get("status") or "").startswith("ok"):
            row["city"] = resolve_district_for_row({
                "user_id": row.get("user_id"),
                "institution": row.get("matched_institution"),
            })
    return matched[:WORK_IMPORT_MAX_ROWS]


def _short(text, limit=70):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _work_row_summary(row, limit=70):
    """Что запишем по строке: текст работы и/или отметки ПКР и сервисов."""
    parts = []
    action = " ".join(str(row.get("action") or "").split())
    if action:
        parts.append(action)
    services = row.get("services") or {}
    if services:
        parts.append("; ".join(
            f"{work_import.SERVICE_TITLES.get(key, key)}: {value}"
            for key, value in services.items()
        ))
    return _short("; ".join(parts), limit)


def _work_import_preview(draft, added=None):
    """Предпросмотр: что найдено, что не найдено и что именно будет записано."""
    rows = draft.get("rows") or []
    counts = work_import.count_statuses(rows)
    ready = work_import.ready_rows(rows)
    lines = ["📥 Предпросмотр загрузки истории работы", ""]
    if draft.get("source"):
        lines.append(f"• Источник: {_short(draft['source'], 60)}")
    if added is not None:
        lines.append(f"• Добавлено строк в этом сообщении: {added}")
    lines.append(f"• Строк прочитано: {len(rows)}")
    lines.append(f"• Нашли студента: {len(ready)}")
    with_services = sum(1 for row in ready if row.get("services"))
    if with_services:
        lines.append(f"• С отметками ПКР/сервисов: {with_services}")
    details = []
    if counts.get("ok_short_fio"):
        details.append(f"короткое ФИО — {counts['ok_short_fio']}")
    if counts.get("ok_contacts"):
        details.append(f"по контактам — {counts['ok_contacts']}")
    if counts.get("ok_institution"):
        details.append(f"по заведению — {counts['ok_institution']}")
    if details:
        lines.append("  (" + ", ".join(details) + ")")
    for status, title in (
        ("ambiguous", "Однофамильцы, угадывать не буду"),
        ("not_found", "Студент не найден"),
        ("empty_action", "Работа не заполнена"),
        ("no_student", "Не понятно, о ком речь"),
    ):
        if counts.get(status):
            lines.append(f"• {title}: {counts[status]}")

    examples = ready[:8]
    if examples:
        lines += ["", "Что запишу (примеры):"]
        lines += [
            f"• {_short(row.get('matched_fio') or row.get('fio'), 42)} — {_work_row_summary(row, 60)}"
            for row in examples
        ]
    problems = [row for row in rows if row.get("status") in ("not_found", "ambiguous")][:10]
    if problems:
        lines += ["", "Проверьте руками:"]
        for row in problems:
            if row.get("status") == "ambiguous":
                variants = "; ".join(_short(v, 40) for v in (row.get("candidates") or []))
                lines.append(f"• {_short(row.get('fio'), 40)} — однофамильцы: {variants}")
            else:
                lines.append(f"• {_short(row.get('fio'), 40)} — не найден")
    lines += [
        "",
        f"Отправьте «загрузить», чтобы записать {len(ready)} записей, или «отмена».",
    ]
    message = "\n".join(lines)
    if len(message) > WORK_IMPORT_TEXT_LIMIT:
        message = message[:WORK_IMPORT_TEXT_LIMIT - 1] + "…"
    return message


def _work_import_from_documents(admin_id, documents, draft):
    """Файл из сообщения: скачать, разобрать и показать предпросмотр."""
    errors = []
    for doc in documents:
        try:
            title, data = _download_document(doc)
            rows, meta = work_import.parse_file(title, data)
        except Exception as exc:
            log.warning("Загрузка работы: файл %r не разобран (%s)", doc.get("title"), exc)
            errors.append(f"«{_short(doc.get('title'), 40)}»: {exc}")
            continue
        if not rows:
            errors.append(f"«{_short(title, 40)}»: строк с ФИО не нашлось")
            continue
        if not meta.get("work_filled"):
            errors.append(
                f"«{_short(title, 40)}»: колонки «Какая работа проведена» и ПКР/сервисов "
                f"пустые (прочитано строк: {len(rows)})"
            )
            continue
        new_draft = {"mode": "awaiting", "source": title, "rows": _prepare_work_rows(rows)}
        _save_work_draft(admin_id, new_draft)
        log.info(
            "Загрузка работы: admin=%s файл=%r строк=%s (в базе: %s)",
            admin_id, title, len(new_draft["rows"]), len(work_import.ready_rows(new_draft["rows"]))
        )
        send_message(admin_id, _work_import_preview(new_draft), KB_WORK_IMPORT)
        return True
    send_message(
        admin_id,
        "Не смог прочитать файл:\n• " + "\n• ".join(errors) + "\n\n" + _work_import_help_text(),
        KB_WORK_IMPORT
    )
    return True


def _work_row_key(row):
    """Ключ строки черновика: одна и та же работа по одному студенту не дублируется."""
    return (
        tuple(
            str(row.get(field) or "").strip().casefold()
            for field in ("fio", "contacts", "institution", "action")
        )
        + (
            tuple(sorted(
                (str(key), str(value or "").strip().casefold())
                for key, value in (row.get("services") or {}).items()
            )),
        )
    )


def _work_import_from_text(admin_id, text, draft):
    """Строки «ФИО | что сделано» из сообщения: добавить к черновику."""
    raw_rows = work_import.rows_from_text(text)
    if not raw_rows:
        send_message(
            admin_id,
            "Не увидел строк вида «ФИО | что сделано». Пример:\n"
            "Иванов Иван Иванович | отправлено письмо в техникум\n\n"
            "Или пришлите файлом .xlsx/.csv.",
            KB_WORK_IMPORT
        )
        return True
    rows = list((draft or {}).get("rows") or [])
    seen = {_work_row_key(row) for row in rows}
    added = 0
    for row in _prepare_work_rows(raw_rows):
        key = _work_row_key(row)
        if key in seen:
            continue
        seen.add(key)
        rows.append(row)
        added += 1
    new_draft = {
        "mode": "awaiting",
        "source": (draft or {}).get("source") or "строки из VK",
        "rows": rows[:WORK_IMPORT_MAX_ROWS],
    }
    _save_work_draft(admin_id, new_draft)
    send_message(admin_id, _work_import_preview(new_draft, added=added), KB_WORK_IMPORT)
    return True


def _apply_work_import(draft):
    """Записать привязанные строки в outreach_actions и work_services.

    Возвращает (записано, дубли): дубли считаются только по тексту работы,
    отметки «да/нет» обновляются, если значение изменилось.
    """
    ready = work_import.ready_rows(draft.get("rows") or [])[:WORK_IMPORT_MAX_ROWS]
    if not ready:
        return 0, 0
    conn = get_db()
    try:
        c = conn.cursor()
        user_ids = sorted({row["user_id"] for row in ready})
        c.execute(
            "SELECT user_id, action FROM outreach_actions WHERE user_id = ANY(%s)", (user_ids,)
        )
        existing = {
            (user_id, str(action or "").strip().casefold()) for user_id, action in c.fetchall()
        }
        current_services = {}
        services_available = True
        try:
            c.execute(
                "SELECT user_id, pkr_plan, pkr_any, pkr_full, internship, practice, "
                "target_education FROM work_services WHERE user_id = ANY(%s)",
                (user_ids,)
            )
            for record in c.fetchall():
                current_services[record[0]] = {
                    key: str(value or "").strip().casefold()
                    for key, value in zip(DISTRICT_SERVICE_KEYS, record[1:])
                }
        except Exception:
            # Таблицы может не быть на старой базе — историю работы всё равно пишем.
            services_available = False
            conn.rollback()
            log.warning("work_services недоступна — отметки ПКР/сервисов пропущены")

        inserts = []
        duplicates = 0
        service_updates = {}
        service_inserts = 0
        service_duplicates = 0
        for row in ready:
            action = str(row.get("action") or "").strip()
            services = {
                key: str(value or "").strip()
                for key, value in (row.get("services") or {}).items()
                if str(value or "").strip()
            }
            if services and services_available:
                service_updates.setdefault(row["user_id"], {}).update(services)
                current = current_services.get(row["user_id"], {})
                if any(current.get(key) != value.casefold() for key, value in services.items()):
                    service_inserts += 1
                elif not action:
                    service_duplicates += 1
            if not action:
                continue
            key = (row["user_id"], action.casefold())
            if key in existing:
                duplicates += 1
                continue
            existing.add(key)
            inserts.append((
                row["user_id"], row.get("city"), WORK_IMPORT_CHANNEL, action,
                row.get("date") or None
            ))
        if inserts:
            c.executemany(
                "INSERT INTO outreach_actions (user_id, city, channel, action, created_at) "
                "VALUES (%s,%s,%s,%s, COALESCE(%s::timestamp, now()))",
                inserts
            )
        if services_available:
            for user_id, services in service_updates.items():
                values = [services.get(key) for key in DISTRICT_SERVICE_KEYS]
                c.execute(
                    "INSERT INTO work_services "
                    "(user_id, pkr_plan, pkr_any, pkr_full, internship, practice, "
                    "target_education, updated_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s, now()) "
                    "ON CONFLICT (user_id) DO UPDATE SET "
                    "pkr_plan=COALESCE(EXCLUDED.pkr_plan, work_services.pkr_plan), "
                    "pkr_any=COALESCE(EXCLUDED.pkr_any, work_services.pkr_any), "
                    "pkr_full=COALESCE(EXCLUDED.pkr_full, work_services.pkr_full), "
                    "internship=COALESCE(EXCLUDED.internship, work_services.internship), "
                    "practice=COALESCE(EXCLUDED.practice, work_services.practice), "
                    "target_education=COALESCE(EXCLUDED.target_education, "
                    "work_services.target_education), "
                    "updated_at=now()",
                    (user_id, *values)
                )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        release_db(conn)
    return len(inserts) + service_inserts, duplicates + service_duplicates


def _handle_work_import_command(user_id, text, text_lower, normalized, attachments):
    """Диалог загрузки истории работы. True — сообщение обработано здесь."""
    documents = _message_documents(attachments)
    is_admin = user_id in ADMIN_IDS

    parts = text.strip().split(maxsplit=1)
    head = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""

    if work_import is None:
        # Модуль разбора не попал в сборку: команда отвечает честно, остальное живёт как раньше.
        if head in WORK_IMPORT_COMMANDS:
            send_message(
                user_id,
                "⚠️ Загрузка истории работы сейчас недоступна: на сервере нет файла "
                "work_import.py. Остальное бот делает как обычно."
                if is_admin else MESSAGES["admin_only"]
            )
            return True
        return False

    draft = _get_work_draft(user_id) if is_admin else None

    if not is_admin:
        if head in WORK_IMPORT_COMMANDS:
            send_message(user_id, MESSAGES["admin_only"])
            return True
        return False

    if head in WORK_IMPORT_COMMANDS:
        if documents:
            return _work_import_from_documents(user_id, documents, None)
        if rest:
            return _work_import_from_text(user_id, rest, None)
        _save_work_draft(user_id, {"mode": "awaiting", "source": "", "rows": []})
        send_message(user_id, _work_import_help_text(), KB_WORK_IMPORT)
        return True

    if documents:
        if draft is not None:
            return _work_import_from_documents(user_id, documents, draft)
        send_message(
            user_id,
            "Файл получил, но сейчас я не жду загрузку. Отправьте «/работа» и пришлите файл ещё раз."
        )
        return True

    if normalized in WORK_IMPORT_CONFIRM and draft and draft.get("rows"):
        try:
            inserted, duplicates = _apply_work_import(draft)
        except Exception:
            log.exception("Не удалось записать историю работы admin=%s", user_id)
            send_message(
                user_id, "Не получилось записать: ошибка базы. Черновик сохранил, попробуйте ещё раз."
            )
            return True
        counts = work_import.count_statuses(draft.get("rows") or [])
        _clear_work_draft(user_id)
        report = ["✅ История работы записана.", f"• Новых записей: {inserted}"]
        if duplicates:
            report.append(f"• Пропущено как уже записанное: {duplicates}")
        if counts.get("not_found"):
            report.append(f"• Студент не найден: {counts['not_found']} (эти строки не записаны)")
        if counts.get("ambiguous"):
            report.append(f"• Однофамильцы: {counts['ambiguous']} (не записаны)")
        report += [
            "",
            "Смотреть колонку «Какая работа проведена»: «/Ижевск» или «/выгрузить».",
        ]
        log.info(
            "Загрузка работы: admin=%s записано=%s дублей=%s не найдено=%s",
            user_id, inserted, duplicates, counts.get("not_found", 0)
        )
        send_message(user_id, "\n".join(report))
        return True

    if normalized in WORK_IMPORT_CANCEL and draft is not None:
        _clear_work_draft(user_id)
        send_message(user_id, "Отменил: ничего не записал.")
        return True

    # Обычный текст админа ловим только в режиме загрузки: «не беспокоить» и другие
    # команды подписки должны доходить до своей обработки как раньше.
    if normalized in OPT_OUT_COMMANDS or normalized in OPT_IN_COMMANDS:
        return False
    if draft is not None and text and not text_lower.startswith("/"):
        return _work_import_from_text(user_id, text, draft)
    return False


def _broadcast_city(admin_id, city, message, channels, inbox_id=None):
    """Разослать свой текст прошедшим анкету из города — в VK и/или в MAX."""
    if not _broadcast_guard.acquire(blocking=False):
        _queue_export_reply(
            admin_id, "📣 Другая рассылка уже идёт — дождитесь её окончания.", inbox_id
        )
        return
    try:
        channels = [ch for ch in channels if ch in BROADCAST_CHANNELS] or ["vk"]
        vk_targets, max_targets, stats = _fetch_city_recipients(city)
        if "vk" not in channels:
            vk_targets = []
        if "max" not in channels:
            max_targets = []
        total = len(vk_targets) + len(max_targets)
        if not total:
            filter_note = _broadcast_filter_note(stats)
            details = ""
            if filter_note:
                details = (
                    f"\n\nПросмотрено анкет: {stats.get('candidates', 0)}\n{filter_note}"
                )
            _queue_export_reply(
                admin_id,
                f"В «{city}» нет подходящих получателей: нужны завершённая анкета, согласие "
                f"на обработку данных, баллы больше {BROADCAST_MIN_SCORE} и интерес хотя бы "
                f"к одному сервису кадрового центра.{details}",
                inbox_id
            )
            return
        max_note = ""
        if "max" in channels and not _max_is_configured():
            max_note = "\n\n⚠️ MAX_TOKEN не задан — сообщения в MAX отправляться не будут."
        log.info(
            "Рассылка по городу: admin=%s city=%s vk=%s max=%s channels=%s",
            admin_id, city, len(vk_targets), len(max_targets), channels
        )
        _queue_export_reply(
            admin_id,
            f"📣 Рассылка по городу «{city}» запущена.\n"
            f"• VK: {len(vk_targets)} чел.\n"
            f"• MAX: {len(max_targets)} чел.{max_note}",
            inbox_id
        )
        vk_sent = vk_failed = 0
        max_sent = max_failed = max_skipped = 0
        processed = 0
        for target in vk_targets:
            processed += 1
            _wait_while_live_messages()
            user_id = target["user_id"]
            try:
                with _lock_user(user_id):
                    try:
                        if is_opted_out(user_id):
                            vk_failed += 0
                            _log_broadcast(admin_id, city, "vk", user_id, "skipped", "opt_out")
                            continue
                    except Exception:
                        log.exception("Рассылка: не удалось проверить «не беспокоить» user=%s", user_id)
                    result = send_message(user_id, message)
                if result:
                    vk_sent += 1
                    _log_broadcast(admin_id, city, "vk", user_id, "sent")
                    record_outreach_action(user_id, city, "vk", "отправлено письмо в ВК")
                else:
                    vk_failed += 1
                    _log_broadcast(admin_id, city, "vk", user_id, "failed", "VK отклонил отправку")
            except Exception as exc:
                vk_failed += 1
                log.exception("Рассылка по городу: не удалось написать в VK user=%s", user_id)
                _log_broadcast(admin_id, city, "vk", user_id, "failed", str(exc))
            if processed % BROADCAST_PROGRESS_EVERY == 0:
                _queue_export_reply(
                    admin_id,
                    f"📣 Рассылка «{city}»: VK — {processed} из {len(vk_targets)} "
                    f"(отправлено {vk_sent}, ошибок {vk_failed})…",
                    inbox_id
                )
            time.sleep(BROADCAST_DELAY)
        for target in max_targets:
            processed += 1
            user_id = target["user_id"]
            try:
                if is_opted_out(user_id):
                    max_skipped += 1
                    _log_broadcast(admin_id, city, "max", user_id, "skipped", "opt_out")
                    continue
            except Exception:
                log.exception("Рассылка: не удалось проверить «не беспокоить» user=%s", user_id)
            result = _send_max_message(
                message, target.get("max_chat_id"), target.get("max_user_id")
            )
            if result is True:
                max_sent += 1
                _log_broadcast(admin_id, city, "max", user_id, "sent")
                record_outreach_action(user_id, city, "max", "отправлено письмо в Макс")
            elif result is None:
                max_skipped += 1
                _log_broadcast(admin_id, city, "max", user_id, "skipped", "MAX_TOKEN не задан")
            else:
                max_failed += 1
                _log_broadcast(admin_id, city, "max", user_id, "failed", "MAX отклонил отправку")
            time.sleep(BROADCAST_DELAY)
        summary = (
            f"📣 Рассылка по городу «{city}» завершена.\n\n"
            f"• VK: отправлено {vk_sent}, не доставлено {vk_failed} "
            f"(из {len(vk_targets)})\n"
            f"• MAX: отправлено {max_sent}, не доставлено {max_failed}, "
            f"пропущено {max_skipped} (из {len(max_targets)})"
        )
        log.info(
            "Рассылка по городу завершена admin=%s city=%s vk_sent=%s vk_failed=%s "
            "max_sent=%s max_failed=%s max_skipped=%s",
            admin_id, city, vk_sent, vk_failed, max_sent, max_failed, max_skipped
        )
        _queue_export_reply(admin_id, summary, inbox_id)
    except Exception:
        log.exception("Рассылка по городу упала admin=%s city=%s", admin_id, city)
        try:
            _queue_export_reply(
                admin_id,
                "❌ Рассылка по городу прервалась из-за ошибки. Подробности в журнале.",
                inbox_id
            )
        except Exception:
            log.exception("Не удалось сообщить об ошибке рассылки по городу admin=%s", admin_id)
    finally:
        _broadcast_guard.release()


def _submit_city_broadcast(admin_id, city, message, channels, inbox_id=None):
    try:
        if _executor_heavy is None:
            raise RuntimeError("Фоновый исполнитель рассылки ещё не запущен")
        _executor_heavy.submit(_broadcast_city, admin_id, city, message, channels, inbox_id)
        log.info(
            "Задача рассылки по городу поставлена в очередь admin=%s city=%s channels=%s",
            admin_id, city, channels
        )
    except Exception:
        log.exception("Не удалось запустить рассылку по городу admin=%s", admin_id)
        try:
            _queue_export_reply(
                admin_id, "❌ Не удалось запустить рассылку. Попробуйте позже.", inbox_id
            )
        except Exception:
            log.exception("Не удалось сообщить о сбое запуска рассылки admin=%s", admin_id)


def _schedule_city_broadcast(admin_id, city, message, channels):
    context = _current_inbox_context()
    if context is not None:
        context["city_broadcasts"].append(
            (admin_id, city, message, channels, context["inbox_id"])
        )
        return
    _submit_city_broadcast(admin_id, city, message, channels)


def _save_broadcast_draft(admin_id, city, message, channels):
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute(
            "INSERT INTO broadcast_drafts (admin_id, city, message, channels, created_at) "
            "VALUES (%s,%s,%s,%s, now()) "
            "ON CONFLICT (admin_id) DO UPDATE SET city=EXCLUDED.city, "
            "message=EXCLUDED.message, channels=EXCLUDED.channels, created_at=now()",
            (admin_id, city, message, ",".join(channels))
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        release_db(conn)


def _get_broadcast_draft(admin_id):
    conn = get_db()
    try:
        c = conn.cursor(cursor_factory=RealDictCursor)
        c.execute(
            "SELECT admin_id, city, message, channels, created_at FROM broadcast_drafts "
            "WHERE admin_id=%s",
            (admin_id,)
        )
        return c.fetchone()
    finally:
        release_db(conn)


def _clear_broadcast_draft(admin_id):
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute("DELETE FROM broadcast_drafts WHERE admin_id=%s", (admin_id,))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        release_db(conn)


def _broadcast_preview(admin_id, draft, inbox_id=None):
    """Предпросмотр: сколько получателей и что именно уйдёт."""
    channels = [ch for ch in (draft["channels"] or "vk").split(",") if ch in BROADCAST_CHANNELS]
    if not channels:
        channels = ["vk"]
    vk_targets, max_targets, stats = _fetch_city_recipients(draft["city"])
    vk_count = len(vk_targets) if "vk" in channels else 0
    max_count = len(max_targets) if "max" in channels else 0
    max_note = ""
    if "max" in channels:
        if not _max_is_configured():
            max_note = "\n⚠️ MAX_TOKEN не задан — отправка в MAX не сработает."
        elif not max_count:
            max_note = (
                "\n⚠️ Связи с MAX нет ни у кого: попросите людей написать MAX-боту "
                "(тогда связь появится автоматически)."
            )
    filter_note = _broadcast_filter_note(stats)
    if filter_note:
        skipped = (
            stats.get("no_consent", 0) + stats.get("low_score", 0) + stats.get("no_interest", 0)
        )
        filter_note = (
            f"\n• Не подошли ({skipped} из {stats.get('candidates', 0)}):\n{filter_note}"
        )
    _queue_export_reply(
        admin_id,
        "📣 Предпросмотр рассылки\n\n"
        f"• Город: {draft['city']}\n"
        f"• Каналы: {', '.join(ch.upper() for ch in channels)}\n"
        f"• Получателей: VK — {vk_count}, MAX — {max_count}{max_note}\n"
        f"• Условия: согласие на обработку данных, баллы больше {BROADCAST_MIN_SCORE}, "
        "интерес к сервисам кадрового центра"
        f"{filter_note}\n\n"
        "Текст:\n"
        f"{draft['message']}\n\n"
        "Отправьте «отправить», чтобы запустить, или «отмена», чтобы отказаться.",
        inbox_id
    )


def _broadcast_help_text():
    cities = ", ".join(DISTRICTS_UNIVERSITIES)
    return (
        "📣 Рассылка по городу со своим текстом\n\n"
        "1. «/рассылка_город Ижевск» — выбрать город.\n"
        "2. Следующим сообщением — текст рассылки.\n"
        "3. Проверить предпросмотр и отправить «отправить».\n\n"
        f"Города: {cities}.\n"
        "Кому уйдёт: тем, кто полностью заполнил анкету, дал согласие на обработку данных, "
        f"набрал больше {BROADCAST_MIN_SCORE} баллов и выбрал хотя бы один сервис кадрового "
        "центра в вопросе «Нужная помощь», из заведений выбранного города и не просил "
        "больше не беспокоить.\n"
        "Каналы: «/каналы вк», «/каналы макс», «/каналы оба»."
    )


def _handle_city_broadcast_command(user_id, text_lower, text, normalized):
    """Диалог рассылки по городу. True — сообщение обработано этой командой."""
    parts = text.strip().split(maxsplit=1)
    head = parts[0].lower() if parts else ""

    if head in BROADCAST_CITY_COMMANDS or head.startswith(BROADCAST_CITY_PREFIXES):
        if user_id not in ADMIN_IDS:
            send_message(user_id, MESSAGES["admin_only"])
            return True
        if head in BROADCAST_CITY_COMMANDS:
            raw_city = parts[1].strip() if len(parts) > 1 else ""
        else:
            for prefix in BROADCAST_CITY_PREFIXES:
                if head.startswith(prefix):
                    raw_city = parts[0][len(prefix):].strip()
                    break
            else:
                raw_city = ""
        city = _resolve_city(raw_city)
        if not city:
            send_message(user_id, "Не узнал город.\n\n" + _broadcast_help_text())
            return True
        _save_broadcast_draft(user_id, city, "", "vk")
        send_message(
            user_id,
            f"📣 Город: {city}.\n\nТеперь отправьте текст рассылки одним сообщением."
        )
        return True

    if head in ("/каналы", "/канал"):
        if user_id not in ADMIN_IDS:
            send_message(user_id, MESSAGES["admin_only"])
            return True
        draft = _get_broadcast_draft(user_id)
        if not draft:
            send_message(user_id, "Сначала выберите город: «/рассылка_город Ижевск».")
            return True
        choice = " ".join(parts[1:]).strip().lower() if len(parts) > 1 else ""
        mapping = {
            "вк": ["vk"], "vk": ["vk"], "вконтакте": ["vk"],
            "макс": ["max"], "max": ["max"], "мессенджер макс": ["max"],
            "оба": ["vk", "max"], "все": ["vk", "max"], "both": ["vk", "max"],
        }
        channels = mapping.get(choice)
        if not channels:
            send_message(user_id, "Укажите канал: «/каналы вк», «/каналы макс» или «/каналы оба».")
            return True
        _save_broadcast_draft(user_id, draft["city"], draft["message"], channels)
        send_message(
            user_id,
            f"Каналы: {', '.join(ch.upper() for ch in channels)}."
            + ("" if draft["message"] else "\n\nТеперь отправьте текст рассылки.")
        )
        return True

    draft = _get_broadcast_draft(user_id)
    if not draft:
        return False

    if normalized in ("отмена", "/отмена", "cancel"):
        _clear_broadcast_draft(user_id)
        send_message(user_id, "Рассылка отменена, черновик удалён.")
        return True

    if normalized in ("отправить", "отправляй", "/отправить", "send"):
        if user_id not in ADMIN_IDS:
            send_message(user_id, MESSAGES["admin_only"])
            return True
        if not draft["message"].strip():
            send_message(user_id, "Сначала пришлите текст рассылки.")
            return True
        channels = [ch for ch in (draft["channels"] or "vk").split(",") if ch in BROADCAST_CHANNELS]
        if not channels:
            channels = ["vk"]
        _clear_broadcast_draft(user_id)
        _schedule_city_broadcast(user_id, draft["city"], draft["message"], channels)
        return True

    # Любой другой текст от админа с открытым черновиком считаем текстом рассылки.
    if user_id not in ADMIN_IDS:
        return False
    message = text.strip()
    if not message:
        return False
    if len(message) > BROADCAST_MAX_TEXT:
        send_message(
            user_id,
            f"Текст слишком длинный ({len(message)} символов). "
            f"Сократите до {BROADCAST_MAX_TEXT}."
        )
        return True
    _save_broadcast_draft(user_id, draft["city"], message, draft["channels"])
    _broadcast_preview(user_id, {**draft, "message": message})
    return True


def _schedule_broadcast(admin_id):
    context = _current_inbox_context()
    if context is not None:
        context["broadcasts"].append((admin_id, context["inbox_id"]))
        return
    _submit_broadcast(admin_id)


ACTIVE_WINDOW_HOURS = int(os.getenv("ACTIVE_WINDOW_HOURS", "30"))
ACTIVE_BROADCAST_LIMIT = int(os.getenv("ACTIVE_BROADCAST_LIMIT", "5000"))
ACTIVE_BROADCAST_TEXT = (
    "Здравствуйте! В работе бота были ошибки — теперь всё исправлено. "
    "Приносим извинения за неудобства. Если анкета не отправилась или бот не отвечал, "
    "попробуйте пройти её снова: нажмите кнопку ниже или отправьте /restart."
)

def _fetch_recent_active(limit=ACTIVE_BROADCAST_LIMIT):
    """Пользователи, которые писали боту за последние ACTIVE_WINDOW_HOURS часов."""
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute(
            "SELECT DISTINCT m.user_id FROM bot_inbox m "
            "LEFT JOIN opt_out o ON o.user_id = m.user_id "
            "WHERE m.received_at >= now() - make_interval(hours => %s) "
            "AND m.user_id > 0 AND o.user_id IS NULL "
            "ORDER BY m.user_id LIMIT %s",
            (ACTIVE_WINDOW_HOURS, limit)
        )
        return [row[0] for row in c.fetchall()]
    finally:
        release_db(conn)

def _broadcast_active(admin_id, inbox_id=None):
    if not _broadcast_guard.acquire(blocking=False):
        _queue_export_reply(admin_id, "Рассылка уже идёт — подождите её окончания.", inbox_id)
        return
    try:
        targets = _fetch_recent_active()
        if not targets:
            _queue_export_reply(admin_id, "Рассылка: активных за последние %s ч. нет." % ACTIVE_WINDOW_HOURS, inbox_id)
            return
        log.info("Рассылка активным запущена admin=%s targets=%s", admin_id, len(targets))
        _queue_export_reply(admin_id, "Рассылка запущена: %s получателей." % len(targets), inbox_id)
        sent = 0
        failed = 0
        skipped = 0
        for index, user_id in enumerate(targets, start=1):
            _wait_while_live_messages()
            try:
                with _lock_user(user_id):
                    try:
                        if is_opted_out(user_id):
                            skipped += 1
                            continue
                    except Exception:
                        log.exception("Не удалось проверить opt-out user=%s", user_id)
                    result = send_message(user_id, ACTIVE_BROADCAST_TEXT, KB_START)
                if result:
                    sent += 1
                    record_outreach_action(user_id, None, "vk", "Рассылка: ошибки исправлены")
                else:
                    failed += 1
            except Exception:
                log.exception("Рассылка активным: не удалось отправить user=%s", user_id)
                failed += 1
            if index % REMINDER_BROADCAST_PROGRESS_EVERY == 0:
                log.info("Рассылка активным: обработано %s из %s (успешно %s, ошибок %s)", index, len(targets), sent, failed)
            time.sleep(REMINDER_BROADCAST_DELAY)
        summary = (
            "Рассылка активным завершена." + NL + NL
            + "Всего: %s" + NL + NL
            + "Отправлено: %s" + NL + NL
            + "Не доставлено: %s" + NL + NL
            + "Пропущено (отписались): %s"
        ) % (len(targets), sent, failed, skipped)
        log.info("Рассылка активным завершена admin=%s targets=%s sent=%s failed=%s skipped=%s", admin_id, len(targets), sent, failed, skipped)
        _queue_export_reply(admin_id, summary, inbox_id)
    except Exception:
        log.exception("Рассылка активным упала admin=%s", admin_id)
        try:
            _queue_export_reply(admin_id, "Рассылка прервана из-за ошибки. Попробуйте ещё раз.", inbox_id)
        except Exception:
            log.exception("Не удалось отправить отчёт по рассылке admin=%s", admin_id)
    finally:
        _broadcast_guard.release()

def _submit_active_broadcast(admin_id, inbox_id=None):
    try:
        if _executor_heavy is None:
            raise RuntimeError("Тяжёлый исполнитель не готов")
        _executor_heavy.submit(_broadcast_active, admin_id, inbox_id)
        log.info("Запуск рассылки активным поставлен в очередь admin=%s", admin_id)
    except Exception:
        log.exception("Не удалось поставить рассылку активным в очередь admin=%s", admin_id)
        try:
            _queue_export_reply(admin_id, "Не удалось запустить рассылку. Повторите позже.", inbox_id)
        except Exception:
            log.exception("Не удалось отправить ответ об ошибке рассылки admin=%s", admin_id)

def _schedule_active_broadcast(admin_id):
    context = _current_inbox_context()
    if context is not None:
        context["broadcasts"].append((admin_id, context["inbox_id"]))
        return
    _submit_active_broadcast(admin_id)

# ----------------- ОСНОВНАЯ ЛОГИКА -----------------

_USER_LOCKS = {}
_USER_LOCKS_GUARD = threading.Lock()

@contextmanager
def _lock_user(user_id):
    with _USER_LOCKS_GUARD:
        entry = _USER_LOCKS.get(user_id)
        if entry is None:
            entry = {"lock": threading.RLock(), "users": 0}
            _USER_LOCKS[user_id] = entry
        entry["users"] += 1
    waiting = time.monotonic()
    try:
        with entry["lock"]:
            yield time.monotonic() - waiting
    finally:
        with _USER_LOCKS_GUARD:
            entry["users"] -= 1
            if entry["users"] == 0 and _USER_LOCKS.get(user_id) is entry:
                del _USER_LOCKS[user_id]

def _serialize_user_messages(func):
    def wrapped(user_id, text, attachments=None):
        with _lock_user(user_id) as lock_wait:
            if lock_wait >= 0.05:
                log.warning(
                    "Ожидание блокировки пользователя peer=%s duration=%.3fs",
                    user_id, lock_wait
                )
            return func(user_id, text, attachments)
    return wrapped

@_serialize_user_messages
def handle_message(user_id, text, attachments=None):
    t0 = time.time()
    if not user_id:
        return
    text = (text or "").strip()
    text_lower = text.lower()
    normalized = " ".join(text_lower.split())

    # Загрузка истории работы админом («/работа», файл или строки «ФИО | что сделано»)
    # проверяется до всего остального: сообщение с одним вложением приходит без текста,
    # и обычный разбор пустого текста его бы съел.
    if _handle_work_import_command(user_id, text, text_lower, normalized, attachments):
        t_total = time.time() - t0
        log_msg(f"handle_message user={user_id} step=work_import duration={t_total:.3f}s")
        return

    if not text:
        step_index, uni_page, started = get_progress_cached(user_id)
        if started == 0:
            send_message(user_id, MESSAGES["welcome"], KB_START)
        elif started == 2 or step_index >= len(STEPS):
            send_message(user_id, MESSAGES["already_finished"], KB_RESTART)
        else:
            ask_step(user_id, STEPS[max(0, step_index)], uni_page)
        return

    # «Не беспокоить» и возврат в рассылки — до всех остальных команд.
    if normalized in OPT_OUT_COMMANDS:
        newly = register_opt_out(user_id)
        log.info("Команда «не беспокоить» user=%s new=%s", user_id, newly)
        if newly:
            record_outreach_action(user_id, None, "vk", "попросил больше не беспокоить")
        send_message(
            user_id,
            MESSAGES["opt_out_done"] if newly else MESSAGES["opt_out_already"]
        )
        return

    if normalized in OPT_IN_COMMANDS:
        restored = unregister_opt_out(user_id)
        log.info("Возврат в рассылки user=%s restored=%s", user_id, restored)
        if restored:
            record_outreach_action(user_id, None, "vk", "вернулся в рассылки")
        send_message(user_id, MESSAGES["opt_out_resumed"])
        return

    if text_lower in ["/export", "/выгрузить"]:
        is_admin = user_id in ADMIN_IDS
        log.info("Команда выгрузки user=%s is_admin=%s", user_id, is_admin)
        if is_admin:
            send_message(user_id, "📊 Запрос на выгрузку принят. Подготавливаю файл…")
            _schedule_export(user_id, False)
        else:
            send_message(user_id, MESSAGES["admin_only"])
        return

    # «/Ижевск» и другие города: выгрузка только по этому городу (лист города
    # плюс лист «Анкеты»), с колонкой «Какая работа проведена».
    if _is_city_export_command(text):
        is_admin = user_id in ADMIN_IDS
        city = _city_from_export_command(text)
        if not is_admin:
            send_message(user_id, MESSAGES["admin_only"])
            return
        try:
            period = _parse_export_period(text)
        except ValueError as exc:
            send_message(
                user_id,
                f"❌ Не понял период: {exc}.\n\n" + _city_export_help_text()
            )
            return
        date_from, date_to = period or (None, None)
        log.info(
            "Команда выгрузки по городу user=%s city=%s period=%s",
            user_id, city, _period_label(date_from, date_to)
        )
        if not city:
            send_message(user_id, "Не узнал город.\n\n" + _city_export_help_text())
        else:
            label = _period_label(date_from, date_to)
            period_note = f" за {label}" if label else ""
            send_message(
                user_id,
                f"📊 Запрос на выгрузку по городу «{city}»{period_note} принят. "
                f"Подготавливаю файл…"
            )
            _schedule_export(
                user_id, False, city=city, date_from=date_from, date_to=date_to
            )
        return

    if text_lower in ["/export today", "/выгрузить сегодня", "/выгрузить_сегодня"]:
        is_admin = user_id in ADMIN_IDS
        log.info("Команда выгрузки за сегодня user=%s is_admin=%s", user_id, is_admin)
        if is_admin:
            send_message(user_id, "📊 Запрос на выгрузку за сегодня принят. Подготавливаю файл…")
            _schedule_export(user_id, True)
        else:
            send_message(user_id, MESSAGES["admin_only"])
        return

    # «/выгрузить 05.11.2026», «/выгрузить 01.10.2026-15.10.2026»,
    # «/выгрузить с 01.10 по 15.10», «/выгрузить вчера» — за день или период.
    if text_lower.split(maxsplit=1)[0] in ("/export", "/выгрузить", "/выгрузка"):
        is_admin = user_id in ADMIN_IDS
        if not is_admin:
            send_message(user_id, MESSAGES["admin_only"])
            return
        try:
            period = _parse_export_period(text)
        except ValueError as exc:
            send_message(
                user_id, f"❌ Не понял период: {exc}.\n\n" + _export_help_text()
            )
            return
        if period is None:
            send_message(user_id, _export_help_text())
            return
        date_from, date_to = period
        label = _period_label(date_from, date_to)
        log.info("Команда выгрузки за период user=%s period=%s", user_id, label)
        send_message(
            user_id,
            f"📊 Запрос на выгрузку за {label} принят. Подготавливаю файл…"
        )
        _schedule_export(user_id, False, date_from=date_from, date_to=date_to)
        return

    if text_lower in ["/отчет", "/отчёт", "/report"]:
        is_admin = user_id in ADMIN_IDS
        log.info("Команда отчёта по форме user=%s is_admin=%s", user_id, is_admin)
        if is_admin:
            send_message(
                user_id,
                "📋 Запрос на отчёт по форме принят. Подготавливаю файл…"
            )
            _schedule_report(user_id, False)
        else:
            send_message(user_id, MESSAGES["admin_only"])
        return

    if text_lower in ["/отчет сегодня", "/отчёт сегодня", "/report today"]:
        is_admin = user_id in ADMIN_IDS
        log.info("Команда отчёта по форме за сегодня user=%s is_admin=%s", user_id, is_admin)
        if is_admin:
            send_message(
                user_id,
                "📋 Запрос на отчёт по форме за сегодня принят. Подготавливаю файл…"
            )
            _schedule_report(user_id, True)
        else:
            send_message(user_id, MESSAGES["admin_only"])
        return

    # Рассылка по городу со своим текстом: диалог «город → текст → предпросмотр».
    # Стоит выше остальных команд, потому что перехватывает и обычный текст,
    # пока у админа открыт черновик.
    if _handle_city_broadcast_command(user_id, text_lower, text, normalized):
        t_total = time.time() - t0
        log_msg(f"handle_message user={user_id} step=city_broadcast duration={t_total:.3f}s")
        return

    if text_lower in ["/рассылка", "/рассылка всем", "/напомнить всем", "/broadcast"]:
        is_admin = user_id in ADMIN_IDS
        log.info("Команда рассылки незавершённым user=%s is_admin=%s", user_id, is_admin)
        if is_admin:
            send_message(
                user_id,
                "📣 Запускаю рассылку: повторю последний вопрос всем, кто не завершил анкету. "
                "О ходе и итогах сообщу отдельными сообщениями."
            )
            _schedule_broadcast(user_id)
        else:
            send_message(user_id, MESSAGES["admin_only"])
        return

    if text_lower in ["/активные", "/active"]:
        is_admin = user_id in ADMIN_IDS
        log.info("Запрошена рассылка активным user=%s is_admin=%s", user_id, is_admin)
        if is_admin:
            send_message(user_id, "Запускаю рассылку активным за последние %s ч." % ACTIVE_WINDOW_HOURS)
            _schedule_active_broadcast(user_id)
        else:
            send_message(user_id, MESSAGES["admin_only"])
        return

    if text_lower == "/restart":
        set_progress_cached(user_id, 0, 0, 0)
        send_message(user_id, "Анкета сброшена. Нажмите «Начать анкету».", KB_START)
        return

    if text == "🔄 Пройти заново":
        set_progress_cached(user_id, 0, 0, 0)
        send_message(user_id, MESSAGES["welcome"], KB_START)
        return

    t_db_start = time.time()
    step_index, uni_page, started = get_progress_cached(user_id)
    t_db_read = time.time() - t_db_start
    step_index = step_index if isinstance(step_index, int) else 0
    uni_page = uni_page if isinstance(uni_page, int) else 0
    started = started if isinstance(started, int) else 0

    if started == 0:
        if text == "Начать анкету":
            set_progress_cached(user_id, 0, 0, 1)
            ask_step(user_id, STEPS[0])
        else:
            send_message(user_id, MESSAGES["welcome"], KB_START)
        t_total = time.time() - t0
        log_msg(f"handle_message user={user_id} step=welcome duration={t_total:.3f}s db={t_db_read:.3f}s")
        return

    if started == 2 or step_index >= len(STEPS):
        send_message(user_id, MESSAGES["already_finished"], KB_RESTART)
        t_total = time.time() - t0
        log_msg(f"handle_message user={user_id} step=finished duration={t_total:.3f}s db={t_db_read:.3f}s")
        return

    step_key = STEPS[step_index]
    fio_text = None

    if step_key == "fio":
        ok, value = validate_fio(text)
        if ok:
            fio_text = value
            save_and_advance(user_id, "fio", value, step_index, 0, fio_text)
        else:
            send_message(user_id, value)
        t_total = time.time() - t0
        log_msg(f"handle_message user={user_id} step={step_key} duration={t_total:.3f}s db={t_db_read:.3f}s")
        return

    if step_key == "institution":
        if text.lower() in ["далее", ">", "следующий"]:
            max_page = (len(UNIVERSITIES) - 1) // ITEMS_PER_PAGE
            if uni_page < max_page:
                set_progress_cached(user_id, step_index, uni_page + 1, 1)
                ask_university_page(user_id, uni_page + 1)
            else:
                send_message(user_id, "Это последняя страница.")
                ask_university_page(user_id, uni_page)
            t_total = time.time() - t0
            log_msg(f"handle_message user={user_id} step={step_key} duration={t_total:.3f}s db={t_db_read:.3f}s")
            return
        elif text.lower() in ["назад", "<", "←"]:
            if uni_page > 0:
                set_progress_cached(user_id, step_index, uni_page - 1, 1)
                ask_university_page(user_id, uni_page - 1)
            else:
                send_message(user_id, "Это первая страница.")
                ask_university_page(user_id, uni_page)
            t_total = time.time() - t0
            log_msg(f"handle_message user={user_id} step={step_key} duration={t_total:.3f}s db={t_db_read:.3f}s")
            return
        if text.isdigit():
            idx = int(text) - 1
            if 0 <= idx < len(UNIVERSITIES):
                save_and_advance(user_id, "institution", UNIVERSITIES[idx], step_index, uni_page)
                t_total = time.time() - t0
                log_msg(f"handle_message user={user_id} step={step_key} duration={t_total:.3f}s db={t_db_read:.3f}s")
                return
        send_message(user_id, "Пожалуйста, введите номер учебного заведения из списка или используйте «далее» / «назад».")
        ask_university_page(user_id, uni_page)
        t_total = time.time() - t0
        log_msg(f"handle_message user={user_id} step={step_key} duration={t_total:.3f}s db={t_db_read:.3f}s")
        return

    if step_key == "contacts":
        ok, value = validate_contacts(text)
        if ok:
            save_and_advance(user_id, "contacts", value, step_index)
        else:
            send_message(user_id, MESSAGES["invalid_contact"])
        t_total = time.time() - t0
        log_msg(f"handle_message user={user_id} step={step_key} duration={t_total:.3f}s db={t_db_read:.3f}s")
        return

    if step_key in OPTIONS:
        opts = OPTIONS[step_key]
        if step_key == "consent":
            n = parse_single_number(text, len(opts))
            if n is None:
                send_message(user_id, MESSAGES["invalid_number"].format(len(opts)))
                t_total = time.time() - t0
                log_msg(f"handle_message user={user_id} step={step_key} duration={t_total:.3f}s db={t_db_read:.3f}s")
                return
            is_consent = (n == 1)
            save_and_advance(user_id, "consent_status", is_consent, step_index)
            t_total = time.time() - t0
            log_msg(f"handle_message user={user_id} step={step_key} duration={t_total:.3f}s db={t_db_read:.3f}s")
            return

        if step_key in MULTI_STEPS:
            nums = parse_multi_numbers(text, len(opts))
            if nums is None:
                send_message(user_id, MESSAGES["invalid_multi"].format(len(opts)))
                t_total = time.time() - t0
                log_msg(f"handle_message user={user_id} step={step_key} duration={t_total:.3f}s db={t_db_read:.3f}s")
                return
            label = "; ".join(opts[n - 1] for n in nums)
            save_and_advance(user_id, STEP_TO_DB[step_key], label, step_index)
        else:
            n = parse_single_number(text, len(opts))
            if n is None:
                send_message(user_id, MESSAGES["invalid_number"].format(len(opts)))
                t_total = time.time() - t0
                log_msg(f"handle_message user={user_id} step={step_key} duration={t_total:.3f}s db={t_db_read:.3f}s")
                return
            save_and_advance(user_id, STEP_TO_DB[step_key], opts[n - 1], step_index)
        t_total = time.time() - t0
        log_msg(f"handle_message user={user_id} step={step_key} duration={t_total:.3f}s db={t_db_read:.3f}s")
        return

    if step_key not in ["post_plans", "help_needed"]:
        if len(text) < 2:
            send_message(user_id, "Пожалуйста, введите более развёрнутый ответ.")
            t_total = time.time() - t0
            log_msg(f"handle_message user={user_id} step={step_key} duration={t_total:.3f}s db={t_db_read:.3f}s")
            return

    save_and_advance(user_id, STEP_TO_DB[step_key], text, step_index)
    t_total = time.time() - t0
    log_msg(f"handle_message user={user_id} step={step_key} duration={t_total:.3f}s db={t_db_read:.3f}s")

# ==================== ОЧЕРЕДИ ОБРАБОТКИ ====================

MAX_INBOX_ATTEMPTS = 8
INBOX_WORKERS = 20
OUTBOX_WORKERS = 12
OUTBOX_MAX_ATTEMPTS = 12
_inbox_executor = None
_outbox_executor = None
_executor_heavy = None
_inbox_slots = threading.BoundedSemaphore(INBOX_WORKERS)
_outbox_slots = threading.BoundedSemaphore(OUTBOX_WORKERS)


def _apply_progress_updates(context):
    if not context["progress_updates"]:
        return
    with cache_lock:
        progress_cache.update(context["progress_updates"])


def _retry_inbox(inbox_id, error):
    conn = None
    try:
        conn = db_pool.getconn()
        c = conn.cursor()
        c.execute(
            "SELECT attempts, peer_id FROM bot_inbox WHERE id=%s AND status='pending' FOR UPDATE",
            (inbox_id,)
        )
        row = c.fetchone()
        if row:
            attempts = row[0] + 1
            if attempts >= MAX_INBOX_ATTEMPTS:
                c.execute(
                    "UPDATE bot_inbox SET status='failed', attempts=%s, last_error=%s WHERE id=%s",
                    (attempts, str(error)[:2000], inbox_id)
                )
                c.execute(
                    "INSERT INTO bot_outbox "
                    "(inbox_id, sequence, peer_id, message, random_id) "
                    "VALUES (%s,0,%s,%s,%s) ON CONFLICT (inbox_id, sequence) DO NOTHING",
                    (inbox_id, row[1],
                     "Извините, не получилось обработать ваш ответ. Пожалуйста, отправьте его ещё раз.",
                     get_random_id())
                )
                conn.commit()
                _outbox_wake.set()
                log.error("inbox_id=%s marked failed after %s attempts", inbox_id, attempts)
            else:
                delay = min(60, 2 ** min(attempts, 6))
                c.execute(
                    "UPDATE bot_inbox SET attempts=%s, available_at=now() + (%s * interval '1 second'), "
                    "last_error=%s WHERE id=%s AND status='pending'",
                    (attempts, delay, str(error)[:2000], inbox_id)
                )
                conn.commit()
    except Exception:
        if conn:
            conn.rollback()
        log.exception("Не удалось запланировать повтор inbox_id=%s", inbox_id)
    finally:
        if conn:
            db_pool.putconn(conn)
    _inbox_wake.set()


def _process_one_inbox():
    conn = None
    context = None
    inbox_id = None
    failure = None
    try:
        conn = db_pool.getconn()
        c = conn.cursor()
        c.execute("""
            SELECT m.id, m.user_id, m.text, m.attachments
            FROM bot_inbox m
            WHERE m.status='pending' AND m.available_at <= now()
              AND NOT EXISTS (
                  SELECT 1 FROM bot_inbox older
                  WHERE older.user_id=m.user_id
                    AND older.peer_id=m.peer_id
                    AND older.status='pending'
                    AND older.available_at <= now()
                    AND (older.vk_date < m.vk_date
                         OR (older.vk_date=m.vk_date AND older.vk_message_id<m.vk_message_id)
                         OR (older.vk_date=m.vk_date AND older.vk_message_id=m.vk_message_id AND older.id<m.id))
              )
            ORDER BY m.vk_date, m.vk_message_id, m.id
            FOR UPDATE SKIP LOCKED
            LIMIT 1
        """)
        row = c.fetchone()
        if not row:
            conn.rollback()
            return False

        inbox_id, user_id, text, attachments = row
        context = {
            "inbox_id": inbox_id,
            "borrowed_connection": _BorrowedConnection(conn),
            "progress_updates": {},
            "replies": [],
            "exports": [],
            "reports": [],
            "broadcasts": [],
            "city_broadcasts": []
        }
        _inbox_context.current = context
        with _lock_user(user_id):
            handle_message(user_id, text, attachments)

            c = conn.cursor()
            for sequence, reply in enumerate(context["replies"]):
                c.execute(
                    "INSERT INTO bot_outbox "
                    "(inbox_id, sequence, peer_id, message, keyboard, attachment, random_id) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (inbox_id, sequence) DO NOTHING",
                    (inbox_id, sequence, reply["peer_id"], reply["message"],
                     reply["keyboard"], reply["attachment"], get_random_id())
                )
            c.execute(
                "UPDATE bot_inbox SET status='done', last_error=NULL WHERE id=%s",
                (inbox_id,)
            )
            conn.commit()
            _apply_progress_updates(context)
            if context["replies"]:
                _outbox_wake.set()
            for export_job in context["exports"]:
                _submit_export(*export_job)
            for report_job in context["reports"]:
                _submit_report(*report_job)
            for broadcast_job in context["broadcasts"]:
                _submit_broadcast(*broadcast_job)
            for city_job in context["city_broadcasts"]:
                _submit_city_broadcast(*city_job)
            log.info("inbox_done id=%s user=%s replies=%s", inbox_id, user_id, len(context["replies"]))
        return True
    except Exception as e:
        failure = e
        if conn:
            conn.rollback()
        log.exception("Ошибка обработки inbox_id=%s", inbox_id)
    finally:
        if hasattr(_inbox_context, "current"):
            del _inbox_context.current
        if conn:
            db_pool.putconn(conn)
    if inbox_id is not None and failure is not None:
        _retry_inbox(inbox_id, failure)
        return True
    return False


def _process_one_outbox():
    conn = None
    row = None
    try:
        conn = db_pool.getconn()
        c = conn.cursor()
        c.execute("""
            SELECT o.id, o.peer_id, o.message, o.keyboard, o.attachment, o.random_id, o.attempts
            FROM bot_outbox o
            WHERE o.status='pending' AND o.available_at <= now()
              AND NOT EXISTS (
                  SELECT 1 FROM bot_outbox older
                  WHERE older.peer_id=o.peer_id AND older.id<o.id
                    AND older.status IN ('pending','sending')
              )
            ORDER BY o.id
            FOR UPDATE SKIP LOCKED
            LIMIT 1
        """)
        row = c.fetchone()
        if not row:
            conn.rollback()
            return False
        outbox_id, peer_id, message, keyboard, attachment, random_id, attempts = row
        c.execute(
            "UPDATE bot_outbox SET status='sending', attempts=attempts+1, locked_at=now() WHERE id=%s",
            (outbox_id,)
        )
        conn.commit()
    except Exception:
        if conn:
            conn.rollback()
        log.exception("Ошибка получения сообщения из outbox")
        return False
    finally:
        if conn:
            db_pool.putconn(conn)

    if attachment:
        log.info(
            "outbox_send id=%s peer=%s attachment=%s attempts=%s",
            outbox_id, peer_id, attachment, attempts + 1
        )
    _take_last_send_error()
    sent = send_message(peer_id, message, keyboard, attachment, random_id=random_id)
    conn = None
    try:
        conn = db_pool.getconn()
        c = conn.cursor()
        if sent is True:
            c.execute(
                "UPDATE bot_outbox SET status='sent', sent_at=now(), locked_at=NULL, last_error=NULL "
                "WHERE id=%s",
                (outbox_id,)
            )
            if attachment:
                log.info("outbox_sent id=%s peer=%s attachment=%s", outbox_id, peer_id, attachment)
        elif sent is None:
            c.execute(
                "UPDATE bot_outbox SET status='undeliverable', locked_at=NULL, "
                "last_error='VK ApiError 901: user has not allowed community messages' "
                "WHERE peer_id=%s AND status IN ('pending','sending')",
                (peer_id,)
            )
            log.warning(
                "Отклонены ожидающие сообщения peer=%s: VK ApiError 901; "
                "пользователь должен разрешить сообщения сообщества",
                peer_id
            )
        else:
            delay = min(60, 2 ** min(attempts + 1, 6))
            error_text = _take_last_send_error() or "VK send failed"
            if attempts + 1 >= OUTBOX_MAX_ATTEMPTS:
                # Старая "отравленная" строка раньше ретраилась бесконечно и блокировала
                # все последующие сообщения этому peer — теперь она уходит в failed.
                c.execute(
                    "UPDATE bot_outbox SET status='failed', locked_at=NULL, last_error=%s "
                    "WHERE id=%s",
                    (error_text, outbox_id)
                )
                log.error(
                    "outbox_failed id=%s peer=%s attempts=%s error=%s — строка снята с очереди, "
                    "следующие сообщения больше не ждут",
                    outbox_id, peer_id, attempts + 1, error_text
                )
            else:
                c.execute(
                    "UPDATE bot_outbox SET status='pending', locked_at=NULL, "
                    "available_at=now() + (%s * interval '1 second'), last_error=%s "
                    "WHERE id=%s",
                    (delay, error_text, outbox_id)
                )
                log.warning(
                    "outbox_retry id=%s peer=%s attempts=%s delay=%ss error=%s",
                    outbox_id, peer_id, attempts + 1, delay, error_text
                )
        conn.commit()
    except Exception:
        if conn:
            conn.rollback()
        log.exception("Ошибка обновления outbox_id=%s", outbox_id)
        return True
    finally:
        if conn:
            db_pool.putconn(conn)
    _outbox_wake.set()
    return True


def _count_ready_inbox():
    conn = db_pool.getconn()
    try:
        c = conn.cursor()
        c.execute("""
            SELECT count(*) FROM bot_inbox m
            WHERE m.status='pending' AND m.available_at <= now()
              AND NOT EXISTS (
                  SELECT 1 FROM bot_inbox older
                  WHERE older.user_id=m.user_id
                    AND older.peer_id=m.peer_id
                    AND older.status='pending'
                    AND older.available_at <= now()
                    AND (older.vk_date < m.vk_date
                         OR (older.vk_date=m.vk_date AND older.vk_message_id<m.vk_message_id)
                         OR (older.vk_date=m.vk_date AND older.vk_message_id=m.vk_message_id AND older.id<m.id))
              )
        """)
        return c.fetchone()[0]
    finally:
        conn.rollback()
        db_pool.putconn(conn)


def _count_ready_outbox():
    conn = db_pool.getconn()
    try:
        c = conn.cursor()
        c.execute(
            "UPDATE bot_outbox SET status='pending', locked_at=NULL, available_at=now(), "
            "last_error='Recovered stale sending lease' "
            "WHERE status='sending' AND locked_at < now() - interval '2 minutes'"
        )
        c.execute("""
            SELECT count(*) FROM bot_outbox o
            WHERE o.status='pending' AND o.available_at <= now()
              AND NOT EXISTS (
                  SELECT 1 FROM bot_outbox older
                  WHERE older.peer_id=o.peer_id AND older.id<o.id
                    AND older.status IN ('pending','sending')
              )
        """)
        count = c.fetchone()[0]
        conn.commit()
        return count
    except Exception:
        conn.rollback()
        raise
    finally:
        db_pool.putconn(conn)


def _queue_task_done(future, slots, wake, queue_name):
    try:
        if future.result():
            wake.set()
    except Exception:
        log.exception("Необработанная ошибка worker %s", queue_name)
    finally:
        slots.release()


def _queue_dispatcher(wake, slots, executor, counter, worker, queue_name):
    while True:
        # Clear before checking the queue so a concurrent wake-up is never lost.
        wake.clear()
        try:
            pending = counter()
        except Exception:
            log.exception("Ошибка проверки очереди %s", queue_name)
            wake.wait(timeout=1.0)
            continue
        while pending > 0 and slots.acquire(blocking=False):
            try:
                future = executor.submit(worker)
            except Exception:
                slots.release()
                log.exception("Не удалось запустить worker %s", queue_name)
                break
            future.add_done_callback(
                lambda done, s=slots, w=wake, n=queue_name: _queue_task_done(done, s, w, n)
            )
            pending -= 1
        wake.wait(timeout=1.0)

# ==================== FASTAPI ====================

app = FastAPI()
_executor_heavy = None
_inbox_executor = None
_outbox_executor = None

@app.on_event("startup")
async def startup_event():
    global _inbox_executor, _outbox_executor, _executor_heavy
    _inbox_executor = concurrent.futures.ThreadPoolExecutor(max_workers=INBOX_WORKERS)
    _outbox_executor = concurrent.futures.ThreadPoolExecutor(max_workers=OUTBOX_WORKERS)
    _executor_heavy = concurrent.futures.ThreadPoolExecutor(max_workers=3)
    init_db_pool()
    init_db()
    preload_progress_cache()
    threading.Thread(
        target=_queue_dispatcher,
        args=(_inbox_wake, _inbox_slots, _inbox_executor, _count_ready_inbox, _process_one_inbox, "inbox"),
        daemon=True
    ).start()
    threading.Thread(
        target=_queue_dispatcher,
        args=(_outbox_wake, _outbox_slots, _outbox_executor, _count_ready_outbox, _process_one_outbox, "outbox"),
        daemon=True
    ).start()
    _inbox_wake.set()
    _outbox_wake.set()
    print("Бот запущен", flush=True)
    log_msg("Бот запущен; очереди inbox/outbox готовы.")
    threading.Thread(target=_unread_recovery_worker, daemon=True).start()
    threading.Thread(target=_reminder_worker, daemon=True).start()

@app.post("/")
async def vk_callback(request: Request):
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    event_type = data.get("type")
    if not event_type:
        raise HTTPException(status_code=400, detail="No event type")

    if event_type == "confirmation":
        return PlainTextResponse(CALLBACK_CONFIRM_TOKEN)

    if event_type == "message_new":
        obj = data.get("object", {})
        msg = obj.get("message", {})
        user_id = msg.get("from_id") or msg.get("peer_id")
        peer_id = msg.get("peer_id") or user_id
        message_id = msg.get("id") or msg.get("conversation_message_id")
        text = (msg.get("text") or "").strip()

        if not user_id:
            return PlainTextResponse("ok")
        if not message_id:
            raise HTTPException(status_code=400, detail="Message ID is required")

        try:
            await asyncio.to_thread(
                enqueue_incoming, user_id, peer_id, message_id, text, msg.get("date"),
                _attachments_json(msg.get("attachments"))
            )
        except Exception:
            log.exception("Не удалось сохранить callback peer=%s id=%s", peer_id, message_id)
            raise HTTPException(status_code=503, detail="Message queue unavailable")
        return PlainTextResponse("ok")

    return PlainTextResponse("ok")

@app.post("/voximplant/call")
async def voximplant_call_result(request: Request):
    """Результат звонка из сценария Voximplant — в колонку «Какая работа проведена».

    Токен необязателен: если задан VOXIMPLANT_WEBHOOK_TOKEN, ждём его в заголовке
    X-Webhook-Token или в параметре ?token=.
    """
    if VOXIMPLANT_WEBHOOK_TOKEN:
        token = (
            request.headers.get("X-Webhook-Token")
            or request.query_params.get("token")
            or ""
        )
        if token != VOXIMPLANT_WEBHOOK_TOKEN:
            raise HTTPException(status_code=403, detail="Invalid token")

    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    try:
        return await asyncio.to_thread(record_call_result, data)
    except Exception:
        log.exception("Не удалось записать результат звонка")
        raise HTTPException(status_code=503, detail="Call result not stored")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
