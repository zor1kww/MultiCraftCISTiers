# -*- coding: utf-8 -*-
"""
Привязка аккаунта к нику через игровой чат и сессии сайта. Не знает ни про
Discord, ни про Flask; все функции принимают conn первым аргументом (поток БД).

ПОТОК
  1. Сайт: start_link(ник) -> {code, secret}. Публичный КОД (6 символов) игрок
     пишет в игровой чат: "Ник: \\link КОД". ПРИВАТНЫЙ secret остаётся только в
     браузере, в БД лежит его sha256.
  2. Бот (чат): confirm_link(отправитель, код) - отправитель должен совпадать с
     ником, на который выдан код (ник в строке релея ставит игровой сервер).
  3. Сайт опрашивает poll_link(код, secret). Токен сессии выдаётся ОДИН раз и только
     тому, кто знает secret: код виден всем в чате, поэтому по одному коду токен
     получить нельзя.
  4. check_session(token) на каждом запросе кабинета. В БД - только sha256 токена,
     срок жизни 30 дней. \\unlink в чате или revoke_session на сайте закрывают сессию.

Токены, secret и коды в журнал и в detail исходов НЕ попадают.
"""

import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta
from typing import Optional

import accounts
import db


LINK_TTL_MINUTES = 10
LINK_MAX_ATTEMPTS = 5            # неверных отправителей на один код, потом код сгорает
SESSION_DAYS = 30
SESSION_TOUCH_MINUTES = 60       # last_used_at обновляем не чаще раза в час (лишние записи в Turso)

# Без похожих символов (0/O, 1/I/L): код вводят руками в игровой чат.
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 6

NICK_MAX_LENGTH = 32
_NICK_RE = re.compile(r"[A-Za-z0-9_\-]+")


# ==========================================
# ВСПОМОГАТЕЛЬНОЕ
# ==========================================

def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def normalize_nick(raw) -> Optional[str]:
    """Ник из поля сайта -> чистый ник или None. Вырезает премиум-значок ⚜️ и пробелы по краям,
    как это делает парсер релея. Допустимы только символы, которые парсер принимает в нике."""
    if not isinstance(raw, str):
        return None
    cleaned = raw.replace("\ufe0f", "").replace("\u269c", "").strip()
    if not cleaned or len(cleaned) > NICK_MAX_LENGTH or not _NICK_RE.fullmatch(cleaned):
        return None
    return cleaned


def normalize_code(raw) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    code = raw.strip().upper()
    return code if code and len(code) <= 12 and code.isalnum() else None


def _player_in_pts(conn, player_id: int) -> bool:
    """Игрок есть в PTS (хотя бы один ранг) и не скрыт/PC - то есть виден на сайте."""
    if db.is_player_excluded(conn, player_id):
        return False
    return conn.execute("SELECT 1 FROM pts_ratings WHERE player_id = ? LIMIT 1", (player_id,)).fetchone() is not None


def _player_name(conn, player_id: int) -> Optional[str]:
    row = conn.execute("SELECT name FROM players WHERE id = ?", (player_id,)).fetchone()
    return row["name"] if row is not None else None


# ==========================================
# 1. СТАРТ (сайт)
# ==========================================

def start_link(conn, nick_raw, now: Optional[datetime] = None) -> dict:
    """
    {"status": "ok", "code", "secret", "expires_at", "player"} либо
    {"status": "invalid_nick"} / {"status": "player_not_found"}.
    Новый запрос заменяет прежние неиспользованные коды этого игрока.
    """
    now = now or accounts._now()
    nick = normalize_nick(nick_raw)
    if nick is None:
        return {"status": "invalid_nick"}
    player_id = db.find_player_id(conn, nick)
    if player_id is None or not _player_in_pts(conn, player_id):
        return {"status": "player_not_found"}

    secret = secrets.token_urlsafe(24)
    expires_at = accounts._iso(now + timedelta(minutes=LINK_TTL_MINUTES))
    code = None
    for _ in range(20):                    # коллизия при 31^6 вариантов практически невозможна, но проверим
        candidate = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
        if conn.execute("SELECT 1 FROM link_codes WHERE code = ?", (candidate,)).fetchone() is None:
            code = candidate
            break
    if code is None:
        return {"status": "busy"}

    # Уборка: просроченные строки не копим (с запасом в сутки), прежние попытки игрока заменяем новой.
    conn.execute("DELETE FROM link_codes WHERE expires_at < ?", (accounts._iso(now - timedelta(days=1)),))
    conn.execute("DELETE FROM link_codes WHERE player_id = ? AND status IN ('pending', 'confirmed')", (player_id,))
    conn.execute(
        "INSERT INTO link_codes (code, player_id, secret_hash, created_at, expires_at, attempts, status) "
        "VALUES (?, ?, ?, ?, ?, 0, 'pending')",
        (code, player_id, _hash(secret), accounts._iso(now), expires_at),
    )
    conn.commit()
    return {"status": "ok", "code": code, "secret": secret, "expires_at": expires_at,
            "player": _player_name(conn, player_id)}


# ==========================================
# 2. ПОДТВЕРЖДЕНИЕ (игровой чат)
# ==========================================

def confirm_link(conn, sender: str, code_raw, now: Optional[datetime] = None):
    """
    Команда "\\link КОД" от sender. Возвращает (action, detail); detail не содержит кода.
    link_confirmed | link_code_unknown | link_code_expired | link_code_used |
    link_wrong_player | link_player_not_found
    """
    now = now or accounts._now()
    code = normalize_code(code_raw)
    base = {"player": sender}
    row = conn.execute("SELECT * FROM link_codes WHERE code = ?", (code,)).fetchone() if code else None
    if row is None:
        return "link_code_unknown", base
    if row["status"] != "pending":
        return "link_code_used", base
    if accounts._parse(row["expires_at"]) < now:
        return "link_code_expired", base

    sender_id = db.find_player_id(conn, sender)
    if sender_id is None or sender_id != row["player_id"]:
        # Чужой код: считаем попытку, после LINK_MAX_ATTEMPTS код сгорает.
        attempts = row["attempts"] + 1
        status = "consumed" if attempts >= LINK_MAX_ATTEMPTS else "pending"
        conn.execute("UPDATE link_codes SET attempts = ?, status = ? WHERE code = ?", (attempts, status, code))
        conn.commit()
        return "link_wrong_player", base
    if not _player_in_pts(conn, sender_id):
        return "link_player_not_found", base

    conn.execute("UPDATE link_codes SET status = 'confirmed' WHERE code = ?", (code,))
    accounts.log_action(conn, "chat", _player_name(conn, sender_id), "link_confirm",
                        {"player": _player_name(conn, sender_id)}, now)
    conn.commit()
    return "link_confirmed", {"player": _player_name(conn, sender_id)}


# ==========================================
# 3. ОПРОС И ВЫДАЧА ТОКЕНА (сайт)
# ==========================================

def poll_link(conn, code_raw, secret, now: Optional[datetime] = None) -> dict:
    """
    {"status": "pending"} - ждём \\link в чате;
    {"status": "ok", "token", "player", "expires_at"} - один раз, после подтверждения;
    {"status": "expired"} - срок кода вышел (только для знающего secret);
    {"status": "invalid"} - код неизвестен, secret не подходит или токен уже выдан.
    Неверный secret попыток не расходует: подобрать 192-битный secret нельзя, а считать
    такие запросы значило бы дать любому, кто увидел код в чате, сжечь чужую привязку.
    Лимит запросов по IP - в API.
    """
    now = now or accounts._now()
    code = normalize_code(code_raw)
    if code is None or not isinstance(secret, str) or not secret:
        return {"status": "invalid"}
    row = conn.execute("SELECT * FROM link_codes WHERE code = ?", (code,)).fetchone()
    if row is None or not hmac.compare_digest(row["secret_hash"], _hash(secret)):
        return {"status": "invalid"}
    if row["status"] == "consumed":
        return {"status": "invalid"}
    if accounts._parse(row["expires_at"]) < now:
        return {"status": "expired"}
    if row["status"] == "pending":
        return {"status": "pending"}

    # confirmed -> выдаём токен и гасим код (повторный опрос получит invalid)
    token = secrets.token_urlsafe(32)
    expires_at = accounts._iso(now + timedelta(days=SESSION_DAYS))
    conn.execute("UPDATE link_codes SET status = 'consumed' WHERE code = ? AND status = 'confirmed'", (code,))
    conn.execute(
        "INSERT INTO sessions (token_hash, player_id, created_at, expires_at, last_used_at) VALUES (?, ?, ?, ?, ?)",
        (_hash(token), row["player_id"], accounts._iso(now), expires_at, accounts._iso(now)),
    )
    name = _player_name(conn, row["player_id"])
    accounts.log_action(conn, "web", name, "login", {"player": name}, now)
    conn.commit()
    return {"status": "ok", "token": token, "player": name, "expires_at": expires_at}


# ==========================================
# 4. СЕССИИ
# ==========================================

def check_session(conn, token, now: Optional[datetime] = None) -> Optional[dict]:
    """{"player_id", "name"} для действующего токена, иначе None."""
    now = now or accounts._now()
    if not isinstance(token, str) or not token:
        return None
    row = conn.execute(
        "SELECT s.player_id, s.expires_at, s.last_used_at, p.name FROM sessions s "
        "JOIN players p ON p.id = s.player_id WHERE s.token_hash = ?",
        (_hash(token),),
    ).fetchone()
    if row is None or accounts._parse(row["expires_at"]) < now:
        return None
    last = accounts._parse(row["last_used_at"]) if row["last_used_at"] else None
    if last is None or now - last > timedelta(minutes=SESSION_TOUCH_MINUTES):
        conn.execute("UPDATE sessions SET last_used_at = ? WHERE token_hash = ?", (accounts._iso(now), _hash(token)))
        conn.commit()
    return {"player_id": row["player_id"], "name": row["name"]}


def revoke_session(conn, token, now: Optional[datetime] = None) -> bool:
    """Кнопка "выйти" на сайте: закрывает эту сессию."""
    session = check_session(conn, token, now)
    if session is None:
        return False
    conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_hash(token),))
    accounts.log_action(conn, "web", session["name"], "logout", {"player": session["name"]}, now)
    conn.commit()
    return True


def unlink_player(conn, name: str, source: str = "chat", now: Optional[datetime] = None):
    """Команда "\\unlink": закрывает ВСЕ сессии игрока. Возвращает (action, detail):
    unlinked | unlink_none (сессий не было) | unlink_no_player."""
    player_id = db.find_player_id(conn, name)
    if player_id is None:
        return "unlink_no_player", {"player": name}
    count = conn.execute("SELECT COUNT(*) AS n FROM sessions WHERE player_id = ?", (player_id,)).fetchone()["n"]
    # Неиспользованные коды тоже гасим: после \unlink старую попытку входа продолжить нельзя.
    conn.execute("DELETE FROM link_codes WHERE player_id = ? AND status IN ('pending', 'confirmed')", (player_id,))
    if not count:
        conn.commit()
        return "unlink_none", {"player": name}
    conn.execute("DELETE FROM sessions WHERE player_id = ?", (player_id,))
    accounts.log_action(conn, source, _player_name(conn, player_id), "unlink",
                        {"player": _player_name(conn, player_id), "sessions": count}, now)
    conn.commit()
    return "unlinked", {"player": _player_name(conn, player_id), "sessions": count}
