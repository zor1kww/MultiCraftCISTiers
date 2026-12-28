# -*- coding: utf-8 -*-
"""
Откат рангов из копии, сделанной pts_backup.py.

Переменная окружения PTS_RESTORE (читается при старте бота):
  report:20261227_175834   только проверить копию и прислать отчёт, ничего не менять
  20261227_175834          откатить
  20261227_175834#2        повторный откат из той же копии (после уже выполненного)

Откатываются RESTORE_TABLES. Таблицы players и settings НЕ откатываются: игроки,
регионы, скины и сессии, появившиеся после копии, сохраняются.
Перед откатом текущее состояние копируется в новую копию. Сам откат - одна
транзакция: либо применяется целиком, либо не меняется ничего. Отметка в settings
не даёт повторить тот же откат при перезапуске.
"""

import os
import re
from datetime import datetime, timezone

import pts_backup

# Порядок вставки; удаление идёт в обратном (disconnect_timers ссылается на matches).
RESTORE_TABLES = (
    "pts_ratings",
    "pts_penalties",
    "pts_history",
    "player_ratings",
    "matches",
    "disconnect_timers",
)

_VALUE_RE = re.compile(r"^(report:)?(\d{8}_\d{6})(#\d+)?$")


class RestoreError(Exception):
    pass


def _columns(conn, table: str) -> list:
    return [r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def check_copy(conn, stamp: str) -> dict:
    """Проверяет, что все копии существуют и подходят по колонкам.
    Возвращает {таблица: (строк сейчас, строк в копии, колонки)}."""
    result = {}
    for table in RESTORE_TABLES:
        copy = f"{table}_bak_{stamp}"
        copy_cols = _columns(conn, copy)
        if not copy_cols:
            raise RestoreError(f"нет копии {copy}")
        current_cols = _columns(conn, table)
        unknown = [c for c in copy_cols if c not in current_cols]
        if unknown:
            raise RestoreError(f"{table}: в копии есть лишние колонки {unknown}")
        now_n = conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
        copy_n = conn.execute(f"SELECT COUNT(*) AS n FROM {copy}").fetchone()["n"]
        result[table] = (now_n, copy_n, copy_cols)
    return result


def apply_restore(conn, stamp: str, marker: str, plan: dict) -> None:
    try:
        for table in reversed(RESTORE_TABLES):
            conn.execute(f"DELETE FROM {table}")
        for table in RESTORE_TABLES:
            cols = ", ".join(plan[table][2])
            conn.execute(f"INSERT INTO {table} ({cols}) SELECT {cols} FROM {table}_bak_{stamp}")
            n = conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
            if n != plan[table][1]:
                raise RestoreError(f"{table}: восстановлено {n} строк из {plan[table][1]}")
        # После отката Elo при следующем включении заново заполняется из PTS.
        conn.execute("DELETE FROM settings WHERE key = 'elo_kits_seeded'")
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?)",
            (marker, datetime.now(timezone.utc).isoformat()),
        )
        conn.execute(
            "INSERT INTO admin_log (ts, admin_id, action, details) VALUES (?, ?, ?, ?)",
            (datetime.now(timezone.utc).isoformat(), "system", "pts_restore", stamp),
        )
        conn.commit()
    except Exception:
        conn._raw.rollback()
        raise
    conn.sync()


def run_from_env(conn) -> None:
    """Вызывается при старте бота. Без PTS_RESTORE ничего не делает. Ошибки не роняют бота."""
    value = os.environ.get("PTS_RESTORE", "").strip()
    if not value:
        return
    token = os.environ.get("TG_TOKEN", "").strip()
    chat_id = os.environ.get("TG_BACKUP_CHAT_ID", "").strip()

    def tell(text: str) -> None:
        print(f"[pts-restore] {text}")
        if token and chat_id:
            pts_backup._notify_safely(token, chat_id, text)

    try:
        match = _VALUE_RE.match(value)
        if not match:
            tell(f"Откат не выполнен: непонятное значение PTS_RESTORE={value}")
            return
        report_only, stamp = bool(match.group(1)), match.group(2)
        marker = f"pts_restore_done:{value}"
        if not report_only and conn.execute("SELECT 1 FROM settings WHERE key = ?", (marker,)).fetchone():
            tell(f"Откат {value} уже выполнен раньше, повтор пропущен. Удалите PTS_RESTORE.")
            return

        plan = check_copy(conn, stamp)
        summary = "\n".join(f"{t}: сейчас {a}, в копии {b}" for t, (a, b, _) in plan.items())
        if report_only:
            tell(f"Проверка копии {stamp}, ничего не изменено:\n{summary}")
            return

        # Страховка: без копии текущего состояния откат не начинаем.
        safety = pts_backup.create_backup(conn)
        if token and chat_id:
            try:
                pts_backup._send_document(
                    token, chat_id, f"pts_before_restore_{safety['stamp']}.json", safety["payload"],
                    f"Состояние перед откатом: {safety['stamp']}",
                )
            except Exception as e:  # noqa: BLE001
                print(f"[pts-restore] файл страховочной копии не отправлен: {e}")

        apply_restore(conn, stamp, marker, plan)
        tell(f"Откат из копии {stamp} выполнен.\n{summary}\n"
             f"Отменить: PTS_RESTORE={safety['stamp']}. Теперь удалите PTS_RESTORE.")
    except Exception as e:  # noqa: BLE001
        tell(f"Откат НЕ выполнен, данные не изменены: {e}")
