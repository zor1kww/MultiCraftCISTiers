# -*- coding: utf-8 -*-
"""
Резервная копия данных (PTS, эло-таблицы, игроки, настройки) и отправка
файла в Telegram.

Что делает PTS_BACKUP=create при старте бота:
  1. Копирует таблицы в новые таблицы <имя>_bak_<дата_время> внутри Turso.
     Рабочие таблицы не трогаются, старые копии не перезаписываются.
  2. Синхронизируется с облаком и сверяет число строк копии с оригиналом.
  3. Отправляет JSON со всеми строками копии в личку Telegram.
  4. Пишет запись в admin_log.

Переменные окружения (Render):
  PTS_BACKUP=create       - включить (после одного запуска удалить)
  TG_TOKEN                - токен бота (тот же, что у публикации результатов)
  TG_BACKUP_CHAT_ID       - id получателя (личный чат с ботом)

Откат здесь не реализован: отдельный шаг.
"""

import json
import os
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone

BACKUP_TABLES = (
    "players",
    "pts_ratings",
    "pts_penalties",
    "pts_history",
    "player_ratings",
    "matches",
    "disconnect_timers",
    "settings",
)

# Лимит Telegram Bot API на отправку файла.
TELEGRAM_FILE_LIMIT_BYTES = 50 * 1024 * 1024


class BackupError(Exception):
    pass


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")


def _copy_name(table: str, stamp: str) -> str:
    # Имя берётся только из BACKUP_TABLES, поэтому подстановка в SQL безопасна.
    if table not in BACKUP_TABLES:
        raise BackupError(f"таблица не в списке копирования: {table!r}")
    return f"{table}_bak_{stamp}"


def _count(conn, table: str) -> int:
    return conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]


def _drop_copies(conn, created) -> None:
    for name in created:
        try:
            conn.execute(f"DROP TABLE IF EXISTS {name}")
        except Exception as e:  # noqa: BLE001
            print(f"[pts-backup] не удалось удалить незавершённую копию {name}: {e}")
    try:
        conn.commit()
    except Exception as e:  # noqa: BLE001
        print(f"[pts-backup] не удалось зафиксировать удаление копий: {e}")


def create_backup(conn) -> dict:
    """Копирует таблицы в Turso и проверяет копии. Возвращает stamp, counts и payload (JSON-байты).
    При ошибке копирования или сверки созданные копии удаляются."""
    stamp = _stamp()
    created = []
    try:
        for table in BACKUP_TABLES:
            name = _copy_name(table, stamp)
            conn.execute(f"CREATE TABLE {name} AS SELECT * FROM {table}")
            created.append(name)
        conn.commit()
        conn.sync()  # облако -> локальная реплика, чтобы сверка видела записанное

        counts, data = {}, {}
        for table in BACKUP_TABLES:
            copy_rows = conn.execute(f"SELECT * FROM {_copy_name(table, stamp)}").fetchall()
            original_n = _count(conn, table)
            if len(copy_rows) != original_n:
                raise BackupError(f"{table}: в копии {len(copy_rows)} строк, в оригинале {original_n}")
            counts[table] = len(copy_rows)
            data[table] = [dict(r) for r in copy_rows]
    except Exception:
        _drop_copies(conn, created)
        raise

    payload = json.dumps(
        {
            "stamp": stamp,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "counts": counts,
            "tables": data,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    return {"stamp": stamp, "counts": counts, "payload": payload}


def _log(conn, stamp: str, counts: dict, sent: bool) -> None:
    try:
        conn.execute(
            "INSERT INTO admin_log (ts, admin_id, action, details) VALUES (?, ?, ?, ?)",
            (
                datetime.now(timezone.utc).isoformat(),
                "system",
                "pts_backup_create",
                json.dumps({"stamp": stamp, "counts": counts, "sent": sent}, ensure_ascii=False),
            ),
        )
        conn.commit()
    except Exception as e:  # noqa: BLE001
        print(f"[pts-backup] запись в admin_log не сделана: {e}")


# ==========================================
# ОТПРАВКА В TELEGRAM (без сторонних библиотек)
# ==========================================

def _telegram_call(token: str, method: str, body: bytes, content_type: str) -> None:
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=body,
        headers={"Content-Type": content_type},
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            answer = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:200]
        raise BackupError(f"Telegram HTTP {e.code}: {detail}")
    except urllib.error.URLError as e:
        raise BackupError(f"Telegram недоступен: {e.reason}")
    if not answer.get("ok"):
        raise BackupError(f"Telegram: {answer.get('description', 'неизвестная ошибка')}")


def _send_message(token: str, chat_id: str, text: str) -> None:
    body = json.dumps({"chat_id": chat_id, "text": text}, ensure_ascii=False).encode("utf-8")
    _telegram_call(token, "sendMessage", body, "application/json")


def _send_document(token: str, chat_id: str, filename: str, payload: bytes, caption: str) -> None:
    if len(payload) > TELEGRAM_FILE_LIMIT_BYTES:
        raise BackupError(f"файл {len(payload)} байт больше лимита Telegram (50 МБ)")
    boundary = uuid.uuid4().hex.encode()
    crlf = b"\r\n"
    parts = []
    for name, value in (("chat_id", str(chat_id)), ("caption", caption)):
        parts.append(b"--" + boundary + crlf)
        parts.append(f'Content-Disposition: form-data; name="{name}"'.encode("utf-8") + crlf + crlf)
        parts.append(value.encode("utf-8") + crlf)
    parts.append(b"--" + boundary + crlf)
    parts.append(f'Content-Disposition: form-data; name="document"; filename="{filename}"'.encode("utf-8") + crlf)
    parts.append(b"Content-Type: application/json" + crlf + crlf)
    parts.append(payload + crlf)
    parts.append(b"--" + boundary + b"--" + crlf)
    _telegram_call(
        token, "sendDocument", b"".join(parts),
        f"multipart/form-data; boundary={boundary.decode()}",
    )


def _notify_safely(token: str, chat_id: str, text: str) -> None:
    try:
        _send_message(token, chat_id, text)
    except Exception as e:  # noqa: BLE001
        print(f"[pts-backup] сообщение в Telegram не отправлено: {e}")


# ==========================================
# ЗАПУСК ИЗ discord_bot.py
# ==========================================

def run_from_env(conn) -> None:
    """Вызывается при старте бота. Без PTS_BACKUP=create ничего не делает.
    Ошибки не роняют бота, о них приходит сообщение в Telegram."""
    if os.environ.get("PTS_BACKUP", "").strip().lower() != "create":
        return
    token = os.environ.get("TG_TOKEN", "").strip()
    chat_id = os.environ.get("TG_BACKUP_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("[pts-backup] не заданы TG_TOKEN или TG_BACKUP_CHAT_ID - копия не создана")
        return

    try:
        result = create_backup(conn)
    except Exception as e:  # noqa: BLE001
        print(f"[pts-backup] ошибка создания копии: {e}")
        _notify_safely(token, chat_id, f"Резервная копия НЕ создана: {e}")
        return

    stamp, counts = result["stamp"], result["counts"]
    summary = ", ".join(f"{t} {n}" for t, n in counts.items())
    print(f"[pts-backup] копия в Turso создана: {stamp}; {summary}")

    try:
        _send_document(
            token, chat_id, f"pts_backup_{stamp}.json", result["payload"],
            f"Резервная копия {stamp}\n{summary}",
        )
    except Exception as e:  # noqa: BLE001
        print(f"[pts-backup] файл не отправлен: {e}")
        _log(conn, stamp, counts, sent=False)
        _notify_safely(token, chat_id, f"Копия в Turso создана ({stamp}), но файл не отправлен: {e}")
        return

    _log(conn, stamp, counts, sent=True)
    print("[pts-backup] файл отправлен в Telegram")
