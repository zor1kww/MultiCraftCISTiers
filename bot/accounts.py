# -*- coding: utf-8 -*-
"""
Общие правила кабинета игрока: Retired, регион, аудит. Единая точка для чата
(handlers.py) и сайта (API): правила не должны расходиться между двумя путями.

Не знает ни про Discord, ни про Flask. Все функции принимают conn первым
аргументом, как db.py. Публичные операции коммитят сами; "внутренние"
(release_retired, touch_test_activity, log_action) НЕ коммитят - их вызывает
код, который коммитит в конце своей операции (например, tiertest._count_round).

RETIRED
  Вход: по желанию (\\retire КИТ в чате или кабинет) либо автоматически по
  неактивности (sweep_inactive_retired). Возможен только на рангах HT3 и выше.
  Повторный вход по желанию - не раньше чем через 30 дней после выхода.
  Выход: \\unretire КИТ, кабинет, либо участие в засчитанном раунде тиртеста
  на этом ките (тестируемый и соперник, при любом исходе) - см. tiertest.py.

НЕАКТИВНОСТЬ
  Кит на HT3+ уходит в Retired, если с последнего события по нему прошло
  больше 60 дней. Событие = максимум из: set_date (смена ранга), retired_changed_at
  (выход/вход в Retired), last_test_at (участие в раунде тиртеста), finished_at
  последнего завершённого (passed/failed) тиртеста игрока на ките.

АУДИТ
  Каждое изменение пишется в admin_log: admin_id = "источник:ник"
  (chat:Ник, web:Ник, tiertest:Ник, auto).
"""

import json
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urlsplit, urlunsplit

import db
import tiertest_config as C
from regions import WORLD_REGIONS, normalize_region


LADDER = C.TIERS_LOW_TO_HIGH            # от слабого к сильному: LT5 ... HT1

RETIRE_MIN_TIER = "HT3"                 # Retired возможен на этом ранге и выше
RETIRE_ELIGIBLE_TIERS = tuple(LADDER[LADDER.index(RETIRE_MIN_TIER):])
RETIRE_COOLDOWN_DAYS = 30               # повторный уход в Retired по желанию
RETIRED_INACTIVITY_DAYS = 60            # неактивность до авто-Retired

# Ключ в settings: когда впервые запускался авто-Retired (по нему определяем "первый прогон").
SWEEP_STARTED_KEY = "retired_auto_started_at"

# Каталог скинов: файлы assets/skins/skin1.png ... skinN.png. Сервер не видит репозиторий,
# поэтому верхний номер N задаётся здесь (или переменной окружения SKIN_MAX_ID на Render).
SKIN_MAX_ID = int(os.environ.get("SKIN_MAX_ID", "18"))
SKIN_DIR = "assets/skins"

# Ссылки в кабинете: только https и точные домены (без поддоменов-сюрпризов).
LINK_HOSTS = {
    "youtube": ("youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"),
    "telegram": ("t.me",),
}
LINK_MAX_LENGTH = 200
PROFILE_FIELDS = ("region", "skin", "youtube", "telegram")


# ==========================================
# ВСПОМОГАТЕЛЬНОЕ
# ==========================================

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _parse(value: str) -> datetime:
    """ISO-строка (с временем или только дата YYYY-MM-DD) -> datetime с UTC."""
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def resolve_kit(raw: str) -> Optional[str]:
    """Название кита из команды/запроса -> каноническое (без учёта регистра и пробелов)."""
    key = "".join(str(raw).lower().split())
    for kit in C.ALL_KITS:
        if "".join(kit.lower().split()) == key:
            return kit
    return None


def is_retire_eligible(tier: Optional[str]) -> bool:
    return tier in RETIRE_ELIGIBLE_TIERS


# Посты о Retired, которые породил САЙТ (из чата пост публикует discord_bot по исходу команды).
# Заполняется в потоке БД, забирается им же через pop_retire_posts() (см. discord_bot.admin_exec_loop).
_retire_posts: list = []


def pop_retire_posts() -> list:
    items = _retire_posts[:]
    _retire_posts.clear()
    return items


def log_action(conn, source: str, actor: Optional[str], action: str, details: dict,
               now: Optional[datetime] = None) -> None:
    """Запись в admin_log. НЕ коммитит."""
    admin_id = f"{source}:{actor}" if actor else source
    conn.execute(
        "INSERT INTO admin_log (ts, admin_id, action, details) VALUES (?, ?, ?, ?)",
        (_iso(now or _now()), admin_id, action, json.dumps(details, ensure_ascii=False)),
    )


# ==========================================
# RETIRED: по желанию (чат и кабинет)
# ==========================================

def set_retired(conn, player_name: str, kit_raw: str, retire: bool, source: str,
                actor: Optional[str] = None, now: Optional[datetime] = None):
    """
    Уход в Retired (retire=True) или выход из него (retire=False) по желанию игрока.
    source - 'chat' или 'web' (для аудита). Возвращает (код, детали); коды те же,
    что раньше выдавал handlers: retired_set, unretired, retire_already,
    unretire_not_retired, retire_kit_invalid, retire_no_rating, retire_tier_too_high
    (ранг ниже HT3), retire_cooldown.
    """
    now = now or _now()
    base = {"player": player_name, "kit": kit_raw}
    kit = resolve_kit(kit_raw)
    if kit is None:
        return "retire_kit_invalid", base

    player_id = db.find_player_id(conn, player_name)
    row = None
    if player_id is not None:
        row = conn.execute(
            "SELECT tier, retired, retired_changed_at FROM pts_ratings WHERE player_id = ? AND kit = ?",
            (player_id, kit),
        ).fetchone()
    if row is None:
        return "retire_no_rating", {**base, "kit": kit}

    tier, retired, changed_at = row["tier"], bool(row["retired"]), row["retired_changed_at"]
    detail = {**base, "kit": kit, "tier": tier}

    if retire:
        if retired:
            return "retire_already", detail
        if not is_retire_eligible(tier):
            return "retire_tier_too_high", detail
        if changed_at and (now - _parse(changed_at)).days < RETIRE_COOLDOWN_DAYS:
            detail["available_at"] = _iso(_parse(changed_at) + timedelta(days=RETIRE_COOLDOWN_DAYS))
            return "retire_cooldown", detail
        conn.execute(
            "UPDATE pts_ratings SET retired = 1, retired_changed_at = ? WHERE player_id = ? AND kit = ?",
            (_iso(now), player_id, kit),
        )
        log_action(conn, source, actor or player_name, "retire", {"player": player_name, "kit": kit, "tier": tier}, now)
        conn.commit()
        if source != "chat":
            _retire_posts.append({"player": player_name, "kit": kit, "tier": tier, "entering": True})
        return "retired_set", detail

    # Выход разрешён всегда (в том числе если ранг уже ниже HT3 - не держим в Retired).
    if not retired:
        return "unretire_not_retired", detail
    conn.execute(
        "UPDATE pts_ratings SET retired = 0, retired_changed_at = ? WHERE player_id = ? AND kit = ?",
        (_iso(now), player_id, kit),
    )
    log_action(conn, source, actor or player_name, "unretire", {"player": player_name, "kit": kit, "tier": tier}, now)
    conn.commit()
    if source != "chat":
        _retire_posts.append({"player": player_name, "kit": kit, "tier": tier, "entering": False})
    return "unretired", detail


# ==========================================
# RETIRED: выход через тиртест (зовёт tiertest.py, сам не коммитит)
# ==========================================

def touch_test_activity(conn, player_id: int, kit: str, now: Optional[datetime] = None) -> None:
    """Отмечает участие игрока в засчитанном раунде тиртеста на ките. НЕ коммитит.
    Если рейтинга на ките ещё нет - ничего не делает."""
    conn.execute(
        "UPDATE pts_ratings SET last_test_at = ? WHERE player_id = ? AND kit = ?",
        (_iso(now or _now()), player_id, kit),
    )


def release_retired(conn, player_id: int, kit: str, source: str = "tiertest",
                    now: Optional[datetime] = None) -> Optional[dict]:
    """Снимает Retired у игрока на ките, если он был. Возвращает
    {"player", "kit", "tier"} (для поста в Telegram) или None, если он не был в Retired.
    retired_changed_at = сейчас: от этого момента идёт и 30-дневный запрет на возврат
    по желанию, и отсчёт 60 дней неактивности. НЕ коммитит."""
    now = now or _now()
    row = conn.execute(
        "SELECT r.tier, r.retired, p.name FROM pts_ratings r JOIN players p ON p.id = r.player_id "
        "WHERE r.player_id = ? AND r.kit = ?",
        (player_id, kit),
    ).fetchone()
    if row is None or not row["retired"]:
        return None
    conn.execute(
        "UPDATE pts_ratings SET retired = 0, retired_changed_at = ? WHERE player_id = ? AND kit = ?",
        (_iso(now), player_id, kit),
    )
    info = {"player": row["name"], "kit": kit, "tier": row["tier"]}
    log_action(conn, source, row["name"], "unretire", info, now)
    return info


# ==========================================
# RETIRED: автоматически по неактивности
# ==========================================

def _last_event(set_date, retired_changed_at, last_test_at, last_finished_test) -> Optional[datetime]:
    """Последнее событие по киту для отсчёта неактивности (см. модульный docstring)."""
    parsed = [_parse(x) for x in (set_date, retired_changed_at, last_test_at, last_finished_test) if x]
    return max(parsed) if parsed else None


def sweep_inactive_retired(conn, now: Optional[datetime] = None):
    """
    Переводит в Retired киты на HT3+, по которым не было событий больше
    RETIRED_INACTIVITY_DAYS дней (см. модульный docstring). PC-игроки и скрытые
    админом пропускаются (их нет на сайте).

    Возвращает (изменения, первый_прогон). Изменения - список
    {"player", "kit", "tier"}. При ПЕРВОМ прогоне (в settings нет SWEEP_STARTED_KEY)
    вызывающий код не должен публиковать посты: так переводятся игроки, которые
    на сайте и так уже показывались как Retired.
    """
    now = now or _now()
    first_run = conn.execute("SELECT 1 FROM settings WHERE key = ?", (SWEEP_STARTED_KEY,)).fetchone() is None

    marks = ",".join("?" for _ in RETIRE_ELIGIBLE_TIERS)
    rows = conn.execute(
        "SELECT r.player_id, p.name, r.kit, r.tier, r.set_date, r.retired_changed_at, r.last_test_at "
        "FROM pts_ratings r JOIN players p ON p.id = r.player_id "
        f"WHERE r.retired = 0 AND r.tier IN ({marks}) "
        "AND COALESCE(p.device, '') != 'PC' AND p.removed = 0",
        RETIRE_ELIGIBLE_TIERS,
    ).fetchall()
    tested = {
        (t["player_id"], t["kit"]): t["f"]
        for t in conn.execute(
            "SELECT player_id, kit, MAX(finished_at) AS f FROM tiertests "
            "WHERE status IN ('passed', 'failed') GROUP BY player_id, kit"
        ).fetchall()
    }

    limit = timedelta(days=RETIRED_INACTIVITY_DAYS)
    changed = []
    for r in rows:
        last_event = _last_event(r["set_date"], r["retired_changed_at"], r["last_test_at"],
                                 tested.get((r["player_id"], r["kit"])))
        if last_event is None:
            continue                      # дат нет совсем - не гадаем
        if now - last_event <= limit:
            continue
        conn.execute(
            "UPDATE pts_ratings SET retired = 1, retired_changed_at = ? WHERE player_id = ? AND kit = ?",
            (_iso(now), r["player_id"], r["kit"]),
        )
        info = {"player": r["name"], "kit": r["kit"], "tier": r["tier"]}
        log_action(conn, "auto", None, "retire_auto", {**info, "last_event": _iso(last_event)}, now)
        changed.append(info)

    if first_run:
        conn.execute("INSERT INTO settings (key, value) VALUES (?, ?)", (SWEEP_STARTED_KEY, _iso(now)))
    conn.commit()
    return changed, first_run


# ==========================================
# РЕГИОН (чат и кабинет)
# ==========================================

def set_region(conn, target_name: str, region_raw: str, source: str, actor: Optional[str] = None,
               now: Optional[datetime] = None):
    """
    Ставит регион игроку (создаёт игрока, если его ещё нет - регион не должен
    потеряться, пока он не сыграл). Права (кто кому может ставить) проверяет
    вызывающий код. Возвращает (код, детали): region_set или region_invalid.
    """
    actor = actor or target_name
    region = normalize_region(region_raw)
    if region is None:
        return "region_invalid", {"player": actor, "region": region_raw}

    player_id = db.get_or_create_player(conn, target_name)
    row = conn.execute("SELECT region FROM players WHERE id = ?", (player_id,)).fetchone()
    previous = row["region"] if row is not None else None
    conn.execute("UPDATE players SET region = ? WHERE id = ?", (region, player_id))
    if previous != region:
        log_action(conn, source, actor, "set_region",
                   {"player": target_name, "old": previous, "new": region}, now)
    conn.commit()
    return "region_set", {"player": target_name, "set_by": actor, "region": region, "previous": previous}


# ==========================================
# КАБИНЕТ: скин, ссылки, профиль
# ==========================================

_SKIN_RE = re.compile(r"skin([1-9][0-9]{0,2})")
_URL_FORBIDDEN = set("\"'<>`\\")


def normalize_skin(value):
    """(ok, id). Пусто -> (True, None): вернуть скин по умолчанию. Допустим только 'skinN',
    1 <= N <= SKIN_MAX_ID; произвольные пути и ссылки не принимаются."""
    if value is None or value == "":
        return True, None
    if not isinstance(value, str):
        return False, None
    m = _SKIN_RE.fullmatch(value.strip().lower())
    if not m or int(m.group(1)) > SKIN_MAX_ID:
        return False, None
    return True, f"skin{int(m.group(1))}"


def skin_path(skin_id) -> Optional[str]:
    """Путь к картинке для сайта (или None, если id недопустим)."""
    ok, normalized = normalize_skin(skin_id)
    return f"{SKIN_DIR}/{normalized}.png" if ok and normalized else None


def normalize_link(kind: str, value):
    """(ok, url). Пусто -> (True, None). Только https, точный домен из LINK_HOSTS[kind],
    без логина, порта и пробелов; на выходе - собранный заново адрес."""
    hosts = LINK_HOSTS.get(kind)
    if hosts is None:
        return False, None
    if value is None or (isinstance(value, str) and not value.strip()):
        return True, None
    if not isinstance(value, str):
        return False, None
    url = value.strip()
    if len(url) > LINK_MAX_LENGTH or not re.fullmatch(r"[\x21-\x7e]+", url) or _URL_FORBIDDEN & set(url):
        return False, None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False, None
    if parts.scheme != "https" or parts.username or parts.password or port is not None:
        return False, None
    host = (parts.hostname or "").lower()
    if host not in hosts or len(parts.path) < 2:      # "https://t.me/" без имени - не ссылка
        return False, None
    return True, urlunsplit(("https", host, parts.path, parts.query, parts.fragment))


def update_profile(conn, player_id: int, fields: dict, source: str, actor: Optional[str] = None,
                   now: Optional[datetime] = None):
    """
    Меняет поля кабинета (region, skin, youtube, telegram) одним действием: либо все
    проверки проходят и всё пишется, либо ничего. Возвращает ("ok", [изменённые поля]) или
    ("invalid", {поле: код_ошибки}). Коды: unknown_field, invalid_region, invalid_skin,
    invalid_link, empty_request. Каждое реально изменённое поле - отдельная строка admin_log.
    """
    if not isinstance(fields, dict) or not fields:
        return "invalid", {"_": "empty_request"}
    errors, new_values = {}, {}
    for key, value in fields.items():
        if key == "region":
            region = normalize_region(value) if value else None
            if region is None:
                errors[key] = "invalid_region"
            else:
                new_values[key] = region
        elif key == "skin":
            ok, normalized = normalize_skin(value)
            if ok:
                new_values[key] = normalized
            else:
                errors[key] = "invalid_skin"
        elif key in LINK_HOSTS:
            ok, normalized = normalize_link(key, value)
            if ok:
                new_values[key] = normalized
            else:
                errors[key] = "invalid_link"
        else:
            errors[str(key)[:30]] = "unknown_field"
    if errors:
        return "invalid", errors

    row = conn.execute("SELECT name, region, skin, youtube, telegram FROM players WHERE id = ?", (player_id,)).fetchone()
    if row is None:
        return "invalid", {"_": "no_player"}
    changed = []
    for key, new in new_values.items():
        old = row[key]
        if old == new:
            continue
        conn.execute(f"UPDATE players SET {key} = ? WHERE id = ?", (new, player_id))
        log_action(conn, source, actor or row["name"], f"set_{key}",
                   {"player": row["name"], "old": old, "new": new}, now)
        changed.append(key)
    conn.commit()
    return "ok", changed


def get_profile(conn, player_id: int, now: Optional[datetime] = None) -> Optional[dict]:
    """Данные кабинета: профиль, ранги по китам и что с Retired можно сделать прямо сейчас."""
    now = now or _now()
    row = conn.execute("SELECT name, region, skin, youtube, telegram FROM players WHERE id = ?", (player_id,)).fetchone()
    if row is None:
        return None
    tested = {
        t["kit"]: t["f"]
        for t in conn.execute(
            "SELECT kit, MAX(finished_at) AS f FROM tiertests WHERE player_id = ? "
            "AND status IN ('passed', 'failed') GROUP BY kit", (player_id,)
        ).fetchall()
    }
    kits = []
    for r in conn.execute(
        "SELECT kit, tier, set_date, retired, retired_changed_at, last_test_at FROM pts_ratings "
        "WHERE player_id = ? ORDER BY kit", (player_id,)
    ).fetchall():
        retired = bool(r["retired"])
        eligible = is_retire_eligible(r["tier"])
        available_at = None
        if not retired and eligible and r["retired_changed_at"]:
            ready = _parse(r["retired_changed_at"]) + timedelta(days=RETIRE_COOLDOWN_DAYS)
            if ready > now:
                available_at = _iso(ready)
        auto_at = None
        if not retired and eligible:
            last = _last_event(r["set_date"], r["retired_changed_at"], r["last_test_at"], tested.get(r["kit"]))
            if last is not None:
                auto_at = _iso(last + timedelta(days=RETIRED_INACTIVITY_DAYS))
        kits.append({
            "kit": r["kit"], "tier": r["tier"], "retired": retired, "eligible": eligible,
            "canRetire": (not retired) and eligible and available_at is None,
            "canUnretire": retired,
            "retireAvailableAt": available_at,
            "autoRetireAt": auto_at,
        })
    return {
        "name": row["name"], "region": row["region"] or None, "skin": row["skin"],
        "youtube": row["youtube"], "telegram": row["telegram"],
        "kits": kits,
        "regions": list(WORLD_REGIONS), "skinMax": SKIN_MAX_ID,
    }
