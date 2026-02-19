#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import base64
import json
import os
import socket
import threading
import time
import urllib.parse
import urllib.error
import urllib.request
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4


def load_env_file(env_path: Path = Path(".env")):
    if not env_path.exists():
        return

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue

        if line.startswith("export "):
            line = line[7:].strip()

        if "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()

        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]

        if key:
            os.environ.setdefault(key, value)


load_env_file()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
HTTP_HOST = os.getenv("HOST", "127.0.0.1").strip()
HTTP_PORT = int(os.getenv("PORT", "8080"))
DATA_FILE = Path(os.getenv("DATA_FILE", "bot_data.json").strip())
FORM_FILE = Path(__file__).with_name("standalone-form.html")
INSTANCE_LOCK_PORT = int(os.getenv("BOT_INSTANCE_LOCK_PORT", "18473"))
ADMIN_CHAT_IDS = [
    item.strip() for item in os.getenv("ADMIN_CHAT_IDS", "").split(",") if item.strip()
]

TG_BASE = f"https://api.telegram.org/bot{BOT_TOKEN}"
DB_LOCK = threading.Lock()
CHAT_UI_LOCK = threading.Lock()
LAST_BOT_MESSAGE_IDS = {}
LAST_BOT_PHOTO_IDS = {}

DEFAULT_DB = {
    "applications": [],
    "admins": [],
    "last_update_id": 0,
}

FORM_FIELDS = [
    "fullName",
    "birthDateAge",
    "phone",
    "telegramId",
    "address",
    "addressRegistered",
    "passportSeriesNumber",
    "passportIssuedBy",
    "education",
    "experience",
    "skills",
    "motivation",
    "schedule",
    "photoDataUrl",
    "photoName",
    "filledDate",
]

TEXT = {
    "new_prefix": "Новые",
    "refresh": "Обновить",
    "accepted": "Принятые",
    "main_menu": "Главное меню",
}

POLL_TIMEOUT_SECONDS = 25
POLL_REQUEST_TIMEOUT_SECONDS = 55
SHORT_API_TIMEOUT_SECONDS = 12
CALLBACK_TIMEOUT_SECONDS = 8
DELETE_TIMEOUT_SECONDS = 4
TELEGRAM_RETRIES = 2
TELEGRAM_RETRY_BASE_DELAY_SECONDS = 0.35
TRANSIENT_POLL_BACKOFF_SECONDS = 0.2
ERROR_POLL_BACKOFF_SECONDS = 1.0


def utc_now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


INSTANCE_LOCK_SOCKET = None


def ensure_single_instance():
    global INSTANCE_LOCK_SOCKET
    lock_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    lock_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        lock_socket.bind(("127.0.0.1", INSTANCE_LOCK_PORT))
        lock_socket.listen(1)
    except OSError:
        lock_socket.close()
        raise SystemExit(
            f"Another bot instance is already running (lock port {INSTANCE_LOCK_PORT})."
        )
    INSTANCE_LOCK_SOCKET = lock_socket


def ensure_db_exists():
    if DATA_FILE.exists():
        return
    write_db(DEFAULT_DB.copy())


def normalize_db(db):
    return {
        "applications": db.get("applications", []) if isinstance(db.get("applications"), list) else [],
        "admins": [str(x) for x in db.get("admins", [])] if isinstance(db.get("admins"), list) else [],
        "last_update_id": int(db.get("last_update_id", 0) or 0),
    }


def read_db():
    ensure_db_exists()
    try:
        raw = DATA_FILE.read_text(encoding="utf-8")
        parsed = json.loads(raw)
        return normalize_db(parsed)
    except Exception:
        return normalize_db(DEFAULT_DB)


def write_db(db):
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = DATA_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(normalize_db(db), ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(DATA_FILE)


def add_admin(chat_id):
    chat_id = str(chat_id)
    with DB_LOCK:
        db = read_db()
        if chat_id in db["admins"]:
            return False
        db["admins"].append(chat_id)
        write_db(db)
    return True


def add_admins(chat_ids):
    for chat_id in chat_ids:
        add_admin(chat_id)


def get_admins():
    with DB_LOCK:
        db = read_db()
        return list(db["admins"])


def get_new_count():
    with DB_LOCK:
        db = read_db()
        return len([x for x in db["applications"] if x.get("status") == "new"])


def get_next_new():
    with DB_LOCK:
        db = read_db()
        new_apps = [x for x in db["applications"] if x.get("status") == "new"]
        new_apps.sort(key=lambda x: x.get("createdAt", ""))
        return new_apps[0] if new_apps else None


def get_accepted(limit=None):
    with DB_LOCK:
        db = read_db()
        rows = [x for x in db["applications"] if x.get("status") == "accepted"]
        rows.sort(key=lambda x: x.get("createdAt", ""), reverse=True)
        if limit is None:
            return rows
        return rows[:limit]


def update_status(app_id, status):
    with DB_LOCK:
        db = read_db()
        for item in db["applications"]:
            if item.get("id") == app_id:
                if item.get("status") != "new":
                    return None
                item["status"] = status
                item["updatedAt"] = utc_now_iso()
                write_db(db)
                return item
    return None


def delete_application(app_id, expected_status=None):
    with DB_LOCK:
        db = read_db()
        for index, item in enumerate(db["applications"]):
            if item.get("id") != app_id:
                continue

            if expected_status and item.get("status") != expected_status:
                return None

            removed = db["applications"].pop(index)
            write_db(db)
            return removed
    return None


def create_application(payload):
    form = {}
    for field in FORM_FIELDS:
        form[field] = str(payload.get(field, "") or "").strip()
    if not form["filledDate"]:
        form["filledDate"] = date.today().isoformat()

    missing = [x for x in FORM_FIELDS if not form.get(x)]
    if missing:
        return None, missing

    app = {
        "id": str(uuid4()),
        "status": "new",
        "createdAt": utc_now_iso(),
        "updatedAt": utc_now_iso(),
        "form": form,
    }

    with DB_LOCK:
        db = read_db()
        db["applications"].append(app)
        write_db(db)

    return app, []


def get_last_update_id():
    with DB_LOCK:
        db = read_db()
        return int(db.get("last_update_id", 0))


def set_last_update_id(value):
    with DB_LOCK:
        db = read_db()
        if int(value) > int(db.get("last_update_id", 0)):
            db["last_update_id"] = int(value)
            write_db(db)


def parse_tg_response(raw):
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Telegram API returned invalid JSON") from exc

    if not payload.get("ok"):
        raise RuntimeError(payload.get("description", "Telegram API error"))
    return payload.get("result")


def tg_request(method, params=None, timeout=45):
    params = params or {}
    data = urllib.parse.urlencode(params).encode("utf-8")
    req = urllib.request.Request(f"{TG_BASE}/{method}", data=data)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore")
        message = body or exc.reason or "HTTP error"
        raise RuntimeError(f"HTTP {exc.code}: {message}") from exc
    except (urllib.error.URLError, TimeoutError, socket.timeout) as exc:
        raise RuntimeError(f"NetworkError: {exc}") from exc

    return parse_tg_response(raw)


def build_multipart_body(fields, files):
    boundary = f"----CodexBoundary{uuid4().hex}"
    body = bytearray()

    for key, value in (fields or {}).items():
        body.extend(f"--{boundary}\r\n".encode("utf-8"))
        body.extend(f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode("utf-8"))
        body.extend(str(value).encode("utf-8"))
        body.extend(b"\r\n")

    for field_name, filename, content_type, content in files:
        body.extend(f"--{boundary}\r\n".encode("utf-8"))
        body.extend(
            f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'.encode("utf-8")
        )
        body.extend(f"Content-Type: {content_type}\r\n\r\n".encode("utf-8"))
        body.extend(content)
        body.extend(b"\r\n")

    body.extend(f"--{boundary}--\r\n".encode("utf-8"))
    return boundary, bytes(body)


def tg_request_multipart(method, fields, files, timeout=45):
    boundary, body = build_multipart_body(fields, files)
    req = urllib.request.Request(
        f"{TG_BASE}/{method}",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore")
        message = body or exc.reason or "HTTP error"
        raise RuntimeError(f"HTTP {exc.code}: {message}") from exc
    except (urllib.error.URLError, TimeoutError, socket.timeout) as exc:
        raise RuntimeError(f"NetworkError: {exc}") from exc

    return parse_tg_response(raw)


def is_transient_telegram_error(message: str):
    text = str(message).lower()
    tokens = [
        "networkerror",
        "timed out",
        "timeout",
        "unexpected eof",
        "ssl",
        "connection reset",
        "temporarily unavailable",
        "bad gateway",
        "gateway timeout",
        "http 429",
        "http 500",
        "http 502",
        "http 503",
        "http 504",
    ]
    return any(token in text for token in tokens)


def tg_request_with_retry(method, params=None, timeout=SHORT_API_TIMEOUT_SECONDS, retries=TELEGRAM_RETRIES):
    last_exc = None
    for attempt in range(retries + 1):
        try:
            return tg_request(method, params=params, timeout=timeout)
        except Exception as exc:
            last_exc = exc
            if attempt >= retries or not is_transient_telegram_error(exc):
                break
            delay = TELEGRAM_RETRY_BASE_DELAY_SECONDS * (2**attempt)
            time.sleep(delay)
    raise last_exc


def tg_request_multipart_with_retry(
    method,
    fields=None,
    files=None,
    timeout=SHORT_API_TIMEOUT_SECONDS,
    retries=TELEGRAM_RETRIES,
):
    last_exc = None
    for attempt in range(retries + 1):
        try:
            return tg_request_multipart(method, fields=fields or {}, files=files or [], timeout=timeout)
        except Exception as exc:
            last_exc = exc
            if attempt >= retries or not is_transient_telegram_error(exc):
                break
            delay = TELEGRAM_RETRY_BASE_DELAY_SECONDS * (2**attempt)
            time.sleep(delay)
    raise last_exc


def main_keyboard():
    return {
        "keyboard": [[f"{TEXT['new_prefix']} ({get_new_count()})", TEXT["refresh"], TEXT["accepted"]]],
        "resize_keyboard": True,
    }


def app_actions(app_id):
    return {
        "inline_keyboard": [
            [
                {"text": "Принять", "callback_data": f"accept:{app_id}"},
                {"text": "Отклонить", "callback_data": f"reject:{app_id}"},
            ],
            [{"text": TEXT["main_menu"], "callback_data": "menu"}],
        ]
    }


def accepted_empty_actions():
    return {
        "inline_keyboard": [
            [{"text": TEXT["main_menu"], "callback_data": "menu"}],
        ]
    }


def accepted_actions(app_id, index, total):
    nav_row = []
    if index > 0:
        nav_row.append({"text": "Назад", "callback_data": f"accnav:{index - 1}"})
    if index < total - 1:
        nav_row.append({"text": "Вперед", "callback_data": f"accnav:{index + 1}"})

    rows = []
    if nav_row:
        rows.append(nav_row)

    rows.append([{"text": "Удалить анкету", "callback_data": f"accdel:{app_id}:{index}"}])
    rows.append([{"text": TEXT["main_menu"], "callback_data": "menu"}])
    return {"inline_keyboard": rows}


def send_message(chat_id, text, reply_markup=None):
    params = {"chat_id": str(chat_id), "text": text}
    if reply_markup is not None:
        params["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
    try:
        return tg_request_with_retry("sendMessage", params, timeout=SHORT_API_TIMEOUT_SECONDS)
    except Exception as exc:
        print(f"[sendMessage] chat={chat_id} error={exc}")
        return None


def decode_photo_data_url(data_url):
    raw = str(data_url or "").strip()
    if not raw or "," not in raw:
        return None, None

    header, encoded = raw.split(",", 1)
    if not header.startswith("data:") or ";base64" not in header:
        return None, None

    mime_type = header[5:].split(";", 1)[0].strip() or "application/octet-stream"
    try:
        payload = base64.b64decode(encoded, validate=True)
    except Exception:
        return None, None

    if not payload:
        return None, None
    return payload, mime_type


def send_photo(chat_id, photo_bytes, filename, mime_type, caption=None):
    fields = {"chat_id": str(chat_id)}
    if caption:
        fields["caption"] = caption

    files = [("photo", str(filename or "photo.jpg"), str(mime_type or "image/jpeg"), photo_bytes)]
    try:
        return tg_request_multipart_with_retry("sendPhoto", fields=fields, files=files, timeout=SHORT_API_TIMEOUT_SECONDS)
    except Exception as exc:
        print(f"[sendPhoto] chat={chat_id} error={exc}")
        return None


def edit_message(chat_id, message_id, text, reply_markup=None):
    params = {"chat_id": str(chat_id), "message_id": str(message_id), "text": text}
    if reply_markup is not None:
        params["reply_markup"] = json.dumps(reply_markup, ensure_ascii=False)
    try:
        return tg_request_with_retry("editMessageText", params, timeout=SHORT_API_TIMEOUT_SECONDS)
    except Exception as exc:
        print(f"[editMessageText] chat={chat_id} msg={message_id} error={exc}")
        return None


def answer_callback(query_id, text):
    try:
        tg_request_with_retry(
            "answerCallbackQuery",
            {"callback_query_id": query_id, "text": text},
            timeout=CALLBACK_TIMEOUT_SECONDS,
            retries=1,
        )
    except Exception as exc:
        msg = str(exc)
        # Иногда query успевает устареть; это не критичная ошибка.
        if "HTTP 400" in msg:
            return
        print(f"[answerCallbackQuery] error={exc}")


def delete_message(chat_id, message_id):
    params = {"chat_id": str(chat_id), "message_id": str(message_id)}
    try:
        return tg_request_with_retry(
            "deleteMessage",
            params,
            timeout=DELETE_TIMEOUT_SECONDS,
            retries=1,
        )
    except Exception as exc:
        print(f"[deleteMessage] chat={chat_id} msg={message_id} error={exc}")
        return None


def remember_last_bot_message(chat_id, message_id):
    if message_id is None:
        return
    with CHAT_UI_LOCK:
        LAST_BOT_MESSAGE_IDS[str(chat_id)] = int(message_id)


def get_last_bot_message(chat_id):
    with CHAT_UI_LOCK:
        return LAST_BOT_MESSAGE_IDS.get(str(chat_id))


def clear_last_bot_message(chat_id, message_id=None):
    key = str(chat_id)
    with CHAT_UI_LOCK:
        current = LAST_BOT_MESSAGE_IDS.get(key)
        if current is None:
            return
        if message_id is None or int(current) == int(message_id):
            LAST_BOT_MESSAGE_IDS.pop(key, None)


def remember_last_photo_message(chat_id, message_id):
    if message_id is None:
        return
    with CHAT_UI_LOCK:
        LAST_BOT_PHOTO_IDS[str(chat_id)] = int(message_id)


def get_last_photo_message(chat_id):
    with CHAT_UI_LOCK:
        return LAST_BOT_PHOTO_IDS.get(str(chat_id))


def clear_last_photo_message(chat_id, message_id=None):
    key = str(chat_id)
    with CHAT_UI_LOCK:
        current = LAST_BOT_PHOTO_IDS.get(key)
        if current is None:
            return
        if message_id is None or int(current) == int(message_id):
            LAST_BOT_PHOTO_IDS.pop(key, None)


def delete_message_async(chat_id, message_id):
    def _worker():
        delete_message(chat_id, message_id)
        clear_last_bot_message(chat_id, message_id)

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()


def delete_photo_message_async(chat_id, message_id):
    def _worker():
        delete_message(chat_id, message_id)
        clear_last_photo_message(chat_id, message_id)

    thread = threading.Thread(target=_worker, daemon=True)
    thread.start()


def send_managed_message(chat_id, text, reply_markup=None, delete_previous=True):
    previous_id = get_last_bot_message(chat_id) if delete_previous else None
    sent = send_message(chat_id, text, reply_markup)
    if isinstance(sent, dict):
        new_message_id = sent.get("message_id")
        remember_last_bot_message(chat_id, new_message_id)
        if delete_previous and previous_id and int(previous_id) != int(new_message_id):
            delete_message_async(chat_id, previous_id)
    return sent


def clear_current_photo_preview(chat_id):
    previous_id = get_last_photo_message(chat_id)
    if previous_id:
        clear_last_photo_message(chat_id, previous_id)
        delete_photo_message_async(chat_id, previous_id)


def send_application_photo(chat_id, app, delete_previous=True):
    previous_id = get_last_photo_message(chat_id) if delete_previous else None
    form = app.get("form", {})
    photo_bytes, mime_type = decode_photo_data_url(form.get("photoDataUrl", ""))

    if not photo_bytes:
        if delete_previous and previous_id:
            delete_photo_message_async(chat_id, previous_id)
        return None

    caption_name = str(form.get("fullName", "") or "").strip()
    caption = f"Фото кандидата: {caption_name}" if caption_name else "Фото кандидата"
    sent = send_photo(
        chat_id=chat_id,
        photo_bytes=photo_bytes,
        filename=form.get("photoName", "photo.jpg"),
        mime_type=mime_type,
        caption=caption,
    )

    if isinstance(sent, dict):
        new_message_id = sent.get("message_id")
        remember_last_photo_message(chat_id, new_message_id)
        if delete_previous and previous_id and int(previous_id) != int(new_message_id):
            delete_photo_message_async(chat_id, previous_id)
        return sent

    if delete_previous and previous_id:
        delete_photo_message_async(chat_id, previous_id)
    return None


def format_application(app):
    form = app.get("form", {})
    schedule = str(form.get("schedule", "") or "").strip()
    if schedule and "\n" in schedule:
        schedule_line = f"13. Удобный график работы:\n{schedule}"
    else:
        schedule_line = f"13. Удобный график работы: {schedule}"

    photo_name = str(form.get("photoName", "") or "").strip()
    if photo_name:
        photo_line = f"14. Своё фото: приложено ({photo_name})"
    else:
        photo_line = "14. Своё фото: приложено"

    lines = [
        "Анкета кандидата на должность администратора / аниматора",
        f"1. ФИО: {form.get('fullName', '')}",
        f"2. Дата рождения (возраст): {form.get('birthDateAge', '')}",
        f"3. Контактный телефон: {form.get('phone', '')}",
        f"4. Telegram id: {form.get('telegramId', '')}",
        f"5. Фактический адрес проживания: {form.get('address', '')}",
        f"6. Адрес проживания по прописке: {form.get('addressRegistered', '')}",
        f"7. Паспорт (серия, номер): {form.get('passportSeriesNumber', '')}",
        f"8. Кем выдан паспорт: {form.get('passportIssuedBy', '')}",
        f"9. Образование: {form.get('education', '')}",
        f"10. Опыт работы: {form.get('experience', '')}",
        f"11. Навыки: {form.get('skills', '')}",
        f"12. Почему хотите работать у нас: {form.get('motivation', '')}",
        schedule_line,
        photo_line,
        f"Дата заполнения: {form.get('filledDate', '')}",
        "",
    ]
    return "\n".join(lines)


def send_main_menu(chat_id, text="Выберите действие:"):
    clear_current_photo_preview(chat_id)
    send_managed_message(chat_id, text, main_keyboard())


def send_next_new(chat_id):
    app = get_next_new()
    if not app:
        send_main_menu(chat_id, "Анкет пока нет.")
        return

    send_application_photo(chat_id, app, delete_previous=True)
    send_managed_message(
        chat_id,
        f"{TEXT['new_prefix']} ({get_new_count()})\n\n{format_application(app)}",
        app_actions(app["id"]),
    )


def send_accepted(chat_id):
    send_accepted_page(chat_id, index=0)


def send_accepted_page(chat_id, index=0, message_id=None):
    clear_current_photo_preview(chat_id)
    rows = get_accepted(limit=None)
    if not rows:
        empty_text = "Принятых анкет пока нет."
        if message_id is not None:
            edit_message(chat_id, message_id, empty_text, accepted_empty_actions())
            return
        send_main_menu(chat_id, empty_text)
        return

    index = max(0, min(index, len(rows) - 1))
    current = rows[index]
    text = f"Принятые ({index + 1}/{len(rows)})\n\n{format_application(current)}\n\nСтатус: ✅ Принята"
    markup = accepted_actions(current["id"], index, len(rows))

    if message_id is not None:
        edit_message(chat_id, message_id, text, markup)
        remember_last_bot_message(chat_id, message_id)
        return

    send_managed_message(chat_id, text, markup)


def notify_new_application(app):
    admins = get_admins()
    if not admins:
        return

    form = app.get("form", {})
    text = "\n".join(
        [
            "🔔 Поступила новая анкета.",
            f"Сейчас новых: {get_new_count()}.",
            "",
            f"{form.get('fullName', '')} - {form.get('phone', '')}",
            "Нажмите «Новые», чтобы открыть.",
        ]
    )

    for chat_id in admins:
        send_message(chat_id, text, main_keyboard())


def handle_message(msg):
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    text = str(msg.get("text", "")).strip()
    if not chat_id:
        return

    add_admin(chat_id)

    if text == "/start":
        send_main_menu(chat_id, "Бот включен. Используйте кнопки ниже.")
        return

    if text.startswith(TEXT["new_prefix"]):
        send_next_new(chat_id)
        return

    if text == TEXT["refresh"]:
        send_main_menu(chat_id, f"Список обновлен. Новых анкет: {get_new_count()}.")
        return

    if text == TEXT["accepted"]:
        send_accepted(chat_id)
        return

    if text.startswith("/"):
        send_main_menu(chat_id)
        return

    send_main_menu(chat_id, "Команда не распознана. Используйте кнопки.")


def handle_callback(cb):
    query_id = cb.get("id")
    data = str(cb.get("data", "")).strip()
    message = cb.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    message_id = message.get("message_id")

    if not query_id or not chat_id or not message_id:
        return

    remember_last_bot_message(chat_id, message_id)

    if data.startswith("accept:"):
        app_id = data.split(":", 1)[1]
        updated = update_status(app_id, "accepted")
        if not updated:
            answer_callback(query_id, "Эта анкета уже обработана.")
            return

        answer_callback(query_id, "Анкета принята.")
        edit_message(chat_id, message_id, f"{format_application(updated)}\n\nСтатус: ✅ Принята")
        send_next_new(chat_id)
        return

    if data.startswith("reject:"):
        app_id = data.split(":", 1)[1]
        updated = update_status(app_id, "rejected")
        if not updated:
            answer_callback(query_id, "Эта анкета уже обработана.")
            return

        answer_callback(query_id, "Анкета отклонена.")
        edit_message(chat_id, message_id, f"{format_application(updated)}\n\nСтатус: ❌ Отклонена")
        send_next_new(chat_id)
        return

    if data.startswith("accnav:"):
        try:
            index = int(data.split(":", 1)[1])
        except Exception:
            answer_callback(query_id, "Некорректная страница.")
            return

        answer_callback(query_id, "Открываю анкету.")
        send_accepted_page(chat_id, index=index, message_id=message_id)
        return

    if data.startswith("accdel:"):
        parts = data.split(":", 2)
        if len(parts) != 3:
            answer_callback(query_id, "Некорректные данные.")
            return

        app_id = parts[1]
        try:
            index = int(parts[2])
        except Exception:
            answer_callback(query_id, "Некорректная позиция.")
            return

        deleted = delete_application(app_id, expected_status="accepted")
        if not deleted:
            answer_callback(query_id, "Анкета уже удалена.")
            send_accepted_page(chat_id, index=index, message_id=message_id)
            return

        answer_callback(query_id, "Анкета удалена.")
        send_accepted_page(chat_id, index=index, message_id=message_id)
        return

    if data == "menu":
        answer_callback(query_id, "Открываю главное меню.")
        send_main_menu(chat_id)
        return

    answer_callback(query_id, "Неизвестное действие.")


def is_transient_poll_error(message: str):
    text = str(message).lower()
    tokens = [
        "timed out",
        "timeout",
        "networkerror",
        "unexpected eof",
        "ssl",
        "connection reset",
        "temporarily unavailable",
        "bad gateway",
        "gateway timeout",
    ]
    return any(token in text for token in tokens)


def poll_updates():
    offset = get_last_update_id() + 1
    print("[BOT] polling started")
    transient_errors = 0

    while True:
        try:
            result = tg_request(
                "getUpdates",
                {
                    "offset": offset,
                    "timeout": POLL_TIMEOUT_SECONDS,
                    "allowed_updates": json.dumps(["message", "callback_query"], ensure_ascii=False),
                },
                timeout=POLL_REQUEST_TIMEOUT_SECONDS,
            )
            transient_errors = 0

            for upd in result:
                update_id = int(upd.get("update_id", 0))
                # Защита от дублей при повторной доставке одного и того же update.
                if update_id < offset:
                    continue

                offset = update_id + 1
                set_last_update_id(update_id)

                try:
                    if "message" in upd:
                        handle_message(upd["message"])
                    elif "callback_query" in upd:
                        handle_callback(upd["callback_query"])
                except Exception as handler_exc:
                    print(f"[BOT] update handler error: {handler_exc}")
        except Exception as exc:
            if is_transient_poll_error(exc):
                transient_errors += 1
                if transient_errors % 20 == 0:
                    print(f"[BOT] transient polling issue x{transient_errors}: {exc}")
                time.sleep(TRANSIENT_POLL_BACKOFF_SECONDS)
                continue

            transient_errors = 0
            print(f"[BOT] polling error: {exc}")
            time.sleep(ERROR_POLL_BACKOFF_SECONDS)


class ApiHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def _set_json_headers(self, status=200):
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.end_headers()

    def _send_json(self, status, payload):
        self._set_json_headers(status)
        self.wfile.write(json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def _send_html(self, file_path: Path):
        if not file_path.exists():
            self._send_json(404, {"ok": False, "message": "Form file not found"})
            return

        content = file_path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    def _read_body(self):
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length else b""
        ctype = (self.headers.get("Content-Type") or "").lower()

        if "application/json" in ctype:
            return json.loads(raw.decode("utf-8")) if raw else {}

        if "application/x-www-form-urlencoded" in ctype:
            parsed = urllib.parse.parse_qs(raw.decode("utf-8"), keep_blank_values=True)
            return {k: (v[0] if isinstance(v, list) and v else "") for k, v in parsed.items()}

        return {}

    def do_OPTIONS(self):
        self._set_json_headers(204)

    def do_GET(self):
        path = self.path.split("?", 1)[0]

        if path in ("/", "/index.html"):
            self._send_html(FORM_FILE)
            return

        if path == "/health":
            self._send_json(200, {"ok": True, "new_count": get_new_count()})
            return

        self._send_json(404, {"ok": False, "message": "Not found"})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path not in ("/api/applications", "/submit"):
            self._send_json(404, {"ok": False, "message": "Not found"})
            return

        try:
            payload = self._read_body()
        except Exception:
            self._send_json(400, {"ok": False, "message": "Неверный JSON"})
            return

        app, missing = create_application(payload)
        if not app:
            self._send_json(
                400,
                {
                    "ok": False,
                    "message": "Заполните все поля анкеты.",
                    "missing": missing,
                },
            )
            return

        notify_new_application(app)
        self._send_json(201, {"ok": True, "id": app["id"]})


def run_http_server():
    server = ThreadingHTTPServer((HTTP_HOST, HTTP_PORT), ApiHandler)
    print(f"[HTTP] listening on http://{HTTP_HOST}:{HTTP_PORT}")
    server.serve_forever()


def main():
    if not BOT_TOKEN:
        raise SystemExit("Set BOT_TOKEN in .env and restart.")

    ensure_single_instance()
    ensure_db_exists()
    add_admins(ADMIN_CHAT_IDS)

    thread = threading.Thread(target=poll_updates, daemon=True)
    thread.start()

    run_http_server()


if __name__ == "__main__":
    main()
