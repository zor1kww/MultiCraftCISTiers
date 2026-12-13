# -*- coding: utf-8 -*-
"""
API кабинета игрока (Flask). Сайт и API живут на разных доменах, поэтому cookie не
используются: токен сессии передаётся в заголовке "Authorization: Bearer <токен>".

МАРШРУТЫ
  POST /api/link/start    {nick}                -> {code, secret, expiresAt, player}
  POST /api/link/status   {code, secret}        -> {status: pending|ok|expired|invalid, ...}
                          (POST, а не GET: secret не должен попадать в URL и логи)
  GET  /api/me                                  -> профиль и ранги по китам
  PATCH /api/me           {region?, skin?, youtube?, telegram?}  -> профиль
  POST /api/me/retire     {kit, retire: true|false}              -> профиль
  POST /api/me/logout                           -> {ok: true}

КАК РАБОТАЕТ С БД
  Соединение с Turso принадлежит потоку Discord-бота, Flask к нему не ходит (см.
  api_snapshot.py). Каждый запрос превращается в функцию fn(conn), которую поток
  Discord выполняет раз в секунду через db_executor. Токен проверяется ВНУТРИ той же
  функции, что и действие: проверка и правка не могут разойтись. Правки идут с
  mutates=True - бот после них пересобирает снимки для сайта; чтения (mutates=False)
  снимки не трогают.

БЕЗОПАСНОСТЬ
  - Правила (Retired, регион, скин, ссылки) проверяет сервер в accounts.py; фронт не источник правды.
  - Игрок меняет только свою запись: player_id берётся из токена, а не из запроса.
  - Лимиты по IP (в памяти процесса). За прокси Render IP берётся из X-Forwarded-For;
    TRUSTED_PROXY_HOPS (по умолчанию 1) - сколько прокси стоит перед сервисом.
  - Тела ошибок не содержат текст исключений; токены, secret и коды в лог не пишутся.
  - CORS: переменная SITE_ORIGINS (через запятую, например https://user.github.io);
    если не задана - "*" (cookie нет, поэтому чужой сайт без токена ничего не получит).
"""

import os
import threading
import time

from flask import jsonify, request

import accounts
import link_auth


ACCOUNT_PREFIXES = ("/api/link/", "/api/me")
MAX_BODY_BYTES = 16 * 1024
DB_TIMEOUT_SECONDS = 20.0

# (попыток, окно в секундах) на один IP
LIMITS = {
    "start":  (6, 600),
    "status": (90, 60),
    "read":   (60, 60),
    "write":  (30, 60),
}

RETIRE_STATUS = {
    "retired_set": 200, "unretired": 200,
    "retire_kit_invalid": 400,
    "retire_no_rating": 404,
    "retire_already": 409, "unretire_not_retired": 409,
    "retire_tier_too_high": 409, "retire_cooldown": 409,
}


class RateLimiter:
    """Скользящее окно в памяти. Достаточно для одного процесса на Render."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._hits = {}
        self._lock = threading.Lock()

    def allow(self, bucket: str, key: str, limit: int, window: int) -> bool:
        now = self._clock()
        with self._lock:
            if len(self._hits) > 20000:                       # защита памяти от перебора IP
                self._hits = {k: v for k, v in self._hits.items() if v and now - v[-1] < 600}
            hits = [t for t in self._hits.get((bucket, key), ()) if now - t < window]
            if len(hits) >= limit:
                self._hits[(bucket, key)] = hits
                return False
            hits.append(now)
            self._hits[(bucket, key)] = hits
            return True


def client_ip() -> str:
    hops = int(os.environ.get("TRUSTED_PROXY_HOPS", "1") or 1)
    forwarded = [p.strip() for p in request.headers.get("X-Forwarded-For", "").split(",") if p.strip()]
    if hops > 0 and len(forwarded) >= hops:
        return forwarded[-hops]          # подделанные клиентом записи стоят левее и не учитываются
    return request.remote_addr or "unknown"


def _allowed_origin():
    configured = [o.strip().rstrip("/") for o in os.environ.get("SITE_ORIGINS", "").split(",") if o.strip()]
    if not configured:
        return "*"
    origin = (request.headers.get("Origin") or "").rstrip("/")
    return origin if origin in configured else configured[0]


def _default_runner(fn, mutates):
    import db_executor
    return db_executor.run_on_db_thread(fn, timeout=DB_TIMEOUT_SECONDS, mutates=mutates)


def register_routes(app, runner=None, limiter=None) -> None:
    """Подключает маршруты кабинета. runner(fn, mutates) выполняет fn(conn) в потоке БД
    (по умолчанию - через db_executor; в тестах подставляется прямой вызов)."""
    run = runner or _default_runner
    rate = limiter or RateLimiter()
    app.config["MAX_CONTENT_LENGTH"] = min(app.config.get("MAX_CONTENT_LENGTH") or MAX_BODY_BYTES, MAX_BODY_BYTES)

    # ---------- общее ----------

    @app.after_request
    def _cors(response):
        if request.path.startswith(ACCOUNT_PREFIXES):
            response.headers["Access-Control-Allow-Origin"] = _allowed_origin()
            response.headers["Vary"] = "Origin"
            response.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type"
            response.headers["Access-Control-Allow-Methods"] = "GET, POST, PATCH, OPTIONS"
            response.headers["Access-Control-Max-Age"] = "600"
            response.headers["Cache-Control"] = "no-store"
        return response

    def reply(payload, status=200):
        return jsonify(payload), status

    def limited(bucket):
        limit, window = LIMITS[bucket]
        if rate.allow(bucket, client_ip(), limit, window):
            return None
        return reply({"error": "rate_limited"}, 429)

    def body():
        data = request.get_json(silent=True, force=True)   # тело приходит как text/plain (см. js/account.js)
        return data if isinstance(data, dict) else None

    def bearer():
        header = request.headers.get("Authorization", "")
        return header[7:].strip() if header[:7].lower() == "bearer " else ""

    def call(fn, mutates):
        """Выполняет fn(conn) в потоке БД. Возвращает (результат, None) или (None, ответ_с_ошибкой)."""
        try:
            return run(fn, mutates), None
        except TimeoutError:
            return None, reply({"error": "busy"}, 503)
        except Exception as e:  # noqa: BLE001 - текст исключения клиенту не отдаём
            print(f"[account_api] ошибка запроса: {type(e).__name__}")
            return None, reply({"error": "internal"}, 500)

    def authed(action, mutates):
        """Проверка токена и действие - одной функцией в потоке БД. action(conn, session)
        возвращает (данные, http_код) - ответ собирается здесь, в потоке запроса: в потоке
        БД нет контекста Flask, jsonify там вызывать нельзя."""
        token = bearer()
        if not token:
            return reply({"error": "unauthorized"}, 401)

        def job(conn):
            session = link_auth.check_session(conn, token)
            if session is None:
                return ("unauthorized", None)
            return ("ok", action(conn, session))

        result, error = call(job, mutates)
        if error is not None:
            return error
        kind, value = result
        if kind == "unauthorized":
            return reply({"error": "unauthorized"}, 401)
        payload, status = value
        return reply(payload, status)

    # ---------- вход ----------

    @app.route("/api/link/start", methods=["POST"])
    def link_start():
        blocked = limited("start")
        if blocked:
            return blocked
        data = body()
        if data is None:
            return reply({"error": "bad_request"}, 400)
        result, error = call(lambda conn: link_auth.start_link(conn, data.get("nick")), True)
        if error is not None:
            return error
        status = result["status"]
        if status == "ok":
            return reply({"code": result["code"], "secret": result["secret"],
                          "expiresAt": result["expires_at"], "player": result["player"]})
        http = {"invalid_nick": 400, "player_not_found": 404}.get(status, 503)
        return reply({"error": status}, http)

    @app.route("/api/link/status", methods=["POST"])
    def link_status():
        blocked = limited("status")
        if blocked:
            return blocked
        data = body()
        if data is None:
            return reply({"error": "bad_request"}, 400)
        result, error = call(lambda conn: link_auth.poll_link(conn, data.get("code"), data.get("secret")), False)
        if error is not None:
            return error
        if result["status"] == "ok":
            return reply({"status": "ok", "token": result["token"], "player": result["player"],
                          "expiresAt": result["expires_at"]})
        return reply({"status": result["status"]})

    # ---------- кабинет ----------

    @app.route("/api/me", methods=["GET"])
    def me_get():
        blocked = limited("read")
        if blocked:
            return blocked
        return authed(lambda conn, s: (accounts.get_profile(conn, s["player_id"]), 200), False)

    @app.route("/api/me", methods=["PATCH"])
    def me_patch():
        blocked = limited("write")
        if blocked:
            return blocked
        data = body()
        if data is None:
            return reply({"error": "bad_request"}, 400)

        def action(conn, session):
            status, detail = accounts.update_profile(conn, session["player_id"], data, source="web", actor=session["name"])
            if status != "ok":
                return {"error": "invalid", "fields": detail}, 400
            return accounts.get_profile(conn, session["player_id"]), 200

        return authed(action, True)

    @app.route("/api/me/retire", methods=["POST"])
    def me_retire():
        blocked = limited("write")
        if blocked:
            return blocked
        data = body()
        if data is None or not isinstance(data.get("kit"), str) or not isinstance(data.get("retire"), bool):
            return reply({"error": "bad_request"}, 400)

        def action(conn, session):
            code, detail = accounts.set_retired(conn, session["name"], data["kit"], data["retire"],
                                                source="web", actor=session["name"])
            http = RETIRE_STATUS.get(code, 409)
            if http != 200:
                payload = {"error": code}
                if detail.get("available_at"):
                    payload["availableAt"] = detail["available_at"]
                return payload, http
            return accounts.get_profile(conn, session["player_id"]), 200

        return authed(action, True)

    @app.route("/api/me/logout", methods=["POST"])
    def me_logout():
        blocked = limited("write")
        if blocked:
            return blocked
        token = bearer()
        if not token:
            return reply({"error": "unauthorized"}, 401)
        result, error = call(lambda conn: link_auth.revoke_session(conn, token), True)
        if error is not None:
            return error
        return reply({"ok": True}) if result else reply({"error": "unauthorized"}, 401)

    # Предзапросы CORS (OPTIONS) Flask отдаёт сам для зарегистрированных маршрутов;
    # заголовки добавляет after_request выше.
