# -*- coding: utf-8 -*-
"""
Elo для китов поверх рангов PTS.

Включается переменной окружения ELO_KITS=on. При первом запуске один раз:
копия базы (pts_backup), затем player_ratings заполняется из pts_ratings
(нижняя граница тира, LT5 = 900). Отметка об этом - в settings.
Пока отметки нет, Elo не считается (active() = False), даже если переменная стоит.

После этого каждая дуэль меняет эло, а ранг в pts_ratings выводится из эло.
Дуэль считается активностью на ките и снимает Retired.
Данные тиртестов не удаляются и не меняются - тесты просто не запускаются.
"""

import os
from datetime import datetime, timezone

import accounts
import elo
import pts_backup

SEEDED_KEY = "elo_kits_seeded"
LT5_START = 900


def requested() -> bool:
    return os.environ.get("ELO_KITS", "").strip().lower() == "on"


def active(conn) -> bool:
    if not requested():
        return False
    return conn.execute("SELECT 1 FROM settings WHERE key = ?", (SEEDED_KEY,)).fetchone() is not None


def start_elo(tier) -> float:
    if tier == "LT5":
        return float(LT5_START)
    for lower_bound, name, _k in elo.TIER_TABLE:
        if name == tier:
            return float(lower_bound)
    return float(elo.STARTING_ELO)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def seed(conn) -> int:
    """Одна транзакция: очистить старые эло, заполнить из PTS, поставить отметку."""
    try:
        conn.execute("DELETE FROM disconnect_timers")
        conn.execute("UPDATE matches SET status = 'cancelled' WHERE status = 'active'")
        conn.execute("DELETE FROM player_ratings")
        rows = conn.execute("SELECT player_id, kit, tier FROM pts_ratings").fetchall()
        for r in rows:
            conn.execute(
                "INSERT INTO player_ratings (player_id, kit, elo, updated_at) VALUES (?, ?, ?, ?)",
                (r["player_id"], r["kit"], start_elo(r["tier"]), _now()),
            )
        conn.execute("INSERT INTO settings (key, value) VALUES (?, ?)", (SEEDED_KEY, _now()))
        conn.commit()
    except Exception:
        conn._raw.rollback()
        raise
    conn.sync()
    return len(rows)


def run_from_env(conn) -> None:
    """Вызывается при старте бота."""
    if not requested() or active(conn):
        return
    token = os.environ.get("TG_TOKEN", "").strip()
    chat_id = os.environ.get("TG_BACKUP_CHAT_ID", "").strip()

    def tell(text: str) -> None:
        print(f"[elo-kits] {text}")
        if token and chat_id:
            pts_backup._notify_safely(token, chat_id, text)

    try:
        backup = pts_backup.create_backup(conn)
        if token and chat_id:
            try:
                pts_backup._send_document(
                    token, chat_id, f"pts_before_elo_{backup['stamp']}.json", backup["payload"],
                    f"Состояние перед включением Elo: {backup['stamp']}",
                )
            except Exception as e:  # noqa: BLE001
                print(f"[elo-kits] файл копии не отправлен: {e}")
        count = seed(conn)
        tell(f"Elo для китов включено. Рангов переведено: {count}. Копия перед включением: {backup['stamp']}")
    except Exception as e:  # noqa: BLE001
        tell(f"Elo НЕ включено, данные не изменены: {e}")


def sync_tier(conn, player_id: int, kit: str, played: bool) -> None:
    """Записывает в PTS ранг, соответствующий эло. played=True - была дуэль:
    отмечается активность (колонка last_test_at) и снимается Retired."""
    row = conn.execute(
        "SELECT elo FROM player_ratings WHERE player_id = ? AND kit = ?", (player_id, kit)
    ).fetchone()
    if row is None:
        return
    tier = elo.get_tier(row["elo"])
    now = datetime.now(timezone.utc)
    current = conn.execute(
        "SELECT tier FROM pts_ratings WHERE player_id = ? AND kit = ?", (player_id, kit)
    ).fetchone()
    if current is None:
        conn.execute(
            "INSERT INTO pts_ratings (player_id, kit, tier, set_date) VALUES (?, ?, ?, ?)",
            (player_id, kit, tier, now.date().isoformat()),
        )
    elif current["tier"] != tier:
        conn.execute(
            "UPDATE pts_ratings SET tier = ?, set_date = ? WHERE player_id = ? AND kit = ?",
            (tier, now.date().isoformat(), player_id, kit),
        )
    if played:
        accounts.touch_test_activity(conn, player_id, kit, now)
        accounts.release_retired(conn, player_id, kit, source="duel", now=now)
    conn.commit()
