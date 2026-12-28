# -*- coding: utf-8 -*-
"""
Discord-клиент эло-системы: слушает канал #релей, превращает сообщения
в события (relay_parser.py) и действия в БД (handlers.py) через
relay_bot_core.process_message.

ВАЖНО: этот файл, в отличие от elo.py/relay_parser.py/db.py/handlers.py/
relay_bot_core.py, НЕ покрыт тестами в этом чате - здесь нет сети и
нет библиотеки discord.py, чтобы по-настоящему подключиться и
проверить. Вся логика, которую можно было протестировать без реального
Discord-соединения, вынесена в relay_bot_core.py и проверена там. Этот
файл - тонкая, насколько получилось, обвязка поверх неё: подписка на
канал и два фоновых цикла. Проверить его можно только вживую, с
реальным токеном бота и реальным каналом.

Переменные окружения (по аналогии с TG_TOKEN/GH_TOKEN в main.py):
    DISCORD_BOT_TOKEN        - токен Discord-бота (developer portal)
    DISCORD_RELAY_CHANNEL_ID - id канала #релей (число)
    TURSO_DATABASE_URL       - URL базы Turso (libsql://...)
    TURSO_AUTH_TOKEN         - токен доступа к ней
    ELO_REPLICA_PATH         - (необязательно) путь локального файла-реплики
    ELO_DB_PATH              - только для локального запуска БЕЗ Turso
                               (см. db.connect_from_env)

Кроме приёма событий бот держит в памяти снимок данных для сайта и
пересобирает его после каждой завершённой дуэли (api_snapshot.py);
Flask в main.py отдаёт этот снимок по GET /api/players.

Требуются библиотеки discord.py и libsql (`pip install discord.py libsql`) -
в этой среде их нет, поэтому настоящее подключение здесь не проверялось.
"""

import os

import discord
from discord.ext import tasks

import accounts
import api_snapshot
import db
import export
import handlers
import kits_elo
import pts_backup
import pts_migration
import pts_restore

try:
    import tiertest
except Exception as _e:  # noqa: BLE001
    tiertest = None
    print(f"[discord] tiertest не подключён: {_e}")
from relay_bot_core import extract_texts, process_message
from relay_parser import RelaysdfgdsfParser

# Публикация итогов в Telegram необязательна: если модуль не подключился,
# бот работает как раньше, просто без постов.
try:
    import telegram_results
except Exception as _e:  # noqa: BLE001
    telegram_results = None
    print(f"[discord] telegram_results не подключён: {_e}")


# Админ-панель эло (Telegram) ходит в БД через этот поток - см. db_executor.
try:
    import db_executor
    import elo_admin_actions
except Exception as _e:  # noqa: BLE001
    db_executor = None
    elo_admin_actions = None
    print(f"[discord] админ-панель эло не подключена: {_e}")


def _publish_result(conn, match_id) -> None:
    if telegram_results is not None and match_id is not None:
        telegram_results.publish_match_result(conn, match_id)


DISCORD_TOKEN = os.environ.get("DISCORD_BOT_TOKEN")
RELAY_CHANNEL_ID_RAW = os.environ.get("DISCORD_RELAY_CHANNEL_ID")

# Раз в сколько секунд проверяем просроченные (>3 мин) таймеры дисконнекта.
TIMER_SWEEP_INTERVAL_SECONDS = 20
# Как часто проверяем, не пора ли пересобрать снимок данных для сайта
# (сама пересборка идёт только если после дуэли что-то изменилось).
SNAPSHOT_CHECK_INTERVAL_SECONDS = 5

# Как часто проверять неактивность для авто-Retired (accounts.sweep_inactive_retired).
RETIRED_SWEEP_INTERVAL_SECONDS = 3600
# Порог "подвисшего" активного матча при старте бота - см. handlers.sweep_stale_matches.
STALE_MATCH_THRESHOLD_MINUTES = 60

intents = discord.Intents.default()
intents.message_content = True  # без этого on_message не увидит текст сообщения


class RelayClient(discord.Client):
    def __init__(self, conn, relay_channel_id: int, **kwargs):
        super().__init__(intents=intents, **kwargs)
        self.conn = conn
        self.relay_channel_id = relay_channel_id
        self.parser = RelayParser()
        # Снимок данных для сайта (GET /api/players, см. api_snapshot.py).
        # Собирается здесь, в потоке бота, потому что только у него есть
        # соединение с БД; Flask лишь отдаёт готовый снимок.
        self.refresher = api_snapshot.SnapshotRefresher(
            lambda: export.build_export_data(self.conn, history_limit=api_snapshot.HISTORY_LIMIT)
        )
        # Второй, независимый снимок - киты (GET /api/pts, таблицы pts_*).
        self.pts_refresher = api_snapshot.SnapshotRefresher(
            lambda: export.build_pts_export(self.conn, history_limit=api_snapshot.HISTORY_LIMIT),
            name="pts",
        )

    async def on_ready(self):
        print(f"[discord] Бот запущен как {self.user}, слушаю канал {self.relay_channel_id}")
        import relay_parser as _rp
        print("[discord] команды: retire/unretire=" + ("да" if hasattr(_rp, "parse_player_command") else "НЕТ (старый relay_parser)")
              + ", tiertest=" + ("да" if tiertest is not None else "НЕТ"))

        # Разовая зачистка подвисших с прошлого запуска матчей - см.
        # docstring handlers.sweep_stale_matches про то, зачем это нужно.
        stale_outcomes = handlers.sweep_stale_matches(self.conn, STALE_MATCH_THRESHOLD_MINUTES)
        for outcome in stale_outcomes:
            print(f"[discord] При старте аннулирован подвисший матч: {outcome.detail}")

        # Настройки, сохранённые из админ-панели (множитель победы,
        # публикация результатов), - применяем сразу при старте.
        if elo_admin_actions is not None:
            try:
                elo_admin_actions.apply_settings(self.conn)
            except Exception as e:
                print(f"[discord] не удалось применить сохранённые настройки: {e}")

        # Первый снимок для сайта - сразу при старте, из данных в Turso
        # (после перезапуска Render память пуста, а база - нет).
        if self.refresher.tick():
            print("[discord] Снимок данных для сайта собран")
        if self.pts_refresher.tick():
            print("[discord] Снимок PTS (киты) для сайта собран")

        # on_ready может сработать повторно при переподключении -
        # не запускаем вторую копию цикла поверх уже идущей.
        if not timer_sweep_loop.is_running():
            timer_sweep_loop.start(self)
        if not snapshot_loop.is_running():
            snapshot_loop.start(self)
        # Авто-Retired по неактивности: первый проход сразу при старте, дальше раз в час.
        if not retired_sweep_loop.is_running():
            retired_sweep_loop.start(self)
        if db_executor is not None and not admin_exec_loop.is_running():
            admin_exec_loop.start(self)

    async def on_message(self, message: discord.Message):
        if message.channel.id != self.relay_channel_id:
            return

        # Свои сообщения НАМЕРЕННО не фильтруем: наш бот в этот канал
        # ничего не пишет, а встроенный релей MultiCraft может публиковать
        # события от имени того же бота-приложения, под токеном которого
        # мы слушаем канал, - фильтр по автору отбросил бы все события.

        # Часть событий (коннект/дисконнект) приходит embed-блоком с
        # пустым content - берём текст и оттуда (см. extract_texts).
        for text in extract_texts(message.content, message.embeds):
            try:
                outcome = process_message(self.conn, self.parser, text)
            except Exception as e:
                # Один кривой/неожиданный текст не должен ронять весь
                # процесс - логируем и едем дальше, как и в остальном боте.
                print(f"[discord] Ошибка обработки сообщения {message.id!r}: {e}")
                continue

            # Одиночные строки старта дуэли, не нашедшие пару (командный блок
            # сработал сам, потерялась строка и т.п.), - в лог.
            for orphan in self.parser.pop_dropped():
                print(f"[discord] осиротевшая строка старта: {orphan!r}")

            if outcome is None:
                # Диагностика: служебные строки UHC, которые парсер не разобрал
                # (строки старта дуэли и ">>"-объявления - норма, их не шумим).
                if (text.startswith("UHC") and ">>" not in text
                        and "игрока" not in text and "игроком" not in text):
                    print(f"[discord] не разобрано: {text!r}")
                # Строки, похожие на смерть, но не распознанные парсером:
                # именно из-за них дуэль может тихо не засчитаться.
                elif text.startswith("\U0001FAA6") or "погиб" in text.lower():
                    print(f"[discord] смерть не разобрана: {text!r}")
                # Команды игроков/админов с обратным слешем, которые парсер не принял:
                # иначе они пропадают бесследно.
                elif "\\" in text:
                    print(f"[discord] команда не разобрана: {text!r}")
            else:
                print(f"[discord] {outcome.action}: {outcome.detail}")
                if outcome.action in ("match_finished", "region_set", "device_set",
                                      "player_removed", "player_restored",
                                      "retired_set", "unretired"):
                    # Эло/история или регион изменились - снимок для сайта устарел
                    self.refresher.mark_dirty()
                    self.pts_refresher.mark_dirty()  # регион/PC/скрытие влияют и на киты
                # Elo-матчи в Telegram больше не публикуются (только итоги тиртестов ниже).
                if telegram_results is not None and outcome.action in ("retired_set", "unretired"):
                    d = outcome.detail
                    telegram_results.publish_retire(
                        d["player"], d["kit"], d["tier"], entering=(outcome.action == "retired_set"),
                    )
                # Тиртесты: завершённые тесты (повышение/провал/понижение) -> итоговый
                # пост в Telegram и обновление снимка PTS для сайта.
                if tiertest is not None:
                    finished_tests = tiertest.pop_finished()
                    if finished_tests:
                        self.pts_refresher.mark_dirty()
                        for test_id in finished_tests:
                            if telegram_results is not None:
                                telegram_results.publish_tiertest(self.conn, test_id)
                    elif outcome.action == "tiertest_started" or outcome.detail.get("tiertest"):
                        self.pts_refresher.mark_dirty()
                    # Раунд засчитанного теста вывел игроков из Retired (тестируемого и/или соперника).
                    for item in tiertest.pop_unretired():
                        self.pts_refresher.mark_dirty()
                        if telegram_results is not None:
                            try:
                                telegram_results.publish_retire(item["player"], item["kit"], item["tier"], entering=False)
                            except Exception as e:  # noqa: BLE001
                                print(f"[discord] пост о выходе из Retired не отправлен: {e}")


@tasks.loop(seconds=TIMER_SWEEP_INTERVAL_SECONDS)
async def timer_sweep_loop(client: RelayClient):
    try:
        outcomes = handlers.sweep_expired_timers(client.conn)
    except Exception as e:
        print(f"[discord] Ошибка свипа таймеров: {e}")
        return
    for outcome in outcomes:
        print(f"[discord] Автопоражение по таймеру: {outcome.detail}")
        _publish_result(client.conn, outcome.detail.get("match_id"))
    if outcomes:
        client.refresher.mark_dirty()
        client.pts_refresher.mark_dirty()


@tasks.loop(seconds=RETIRED_SWEEP_INTERVAL_SECONDS)
async def retired_sweep_loop(client: RelayClient):
    """Автоматический Retired: киты HT3+ без активности больше 60 дней (accounts.py).
    Первый проход после внедрения (в settings нет метки) постов не публикует: эти игроки
    на сайте и так уже показывались как Retired. Дальше каждый автоматический уход
    публикуется так же, как ручной."""
    try:
        changed, first_run = accounts.sweep_inactive_retired(client.conn)
    except Exception as e:  # noqa: BLE001
        print(f"[discord] Ошибка авто-Retired: {e}")
        return
    if not changed:
        return
    print(f"[discord] Авто-Retired: {len(changed)} кит(ов){' (первый проход, без постов)' if first_run else ''}")
    client.pts_refresher.mark_dirty()
    if first_run or telegram_results is None:
        return
    for item in changed:
        try:
            telegram_results.publish_retire(item["player"], item["kit"], item["tier"], entering=True)
        except Exception as e:  # noqa: BLE001
            print(f"[discord] пост об авто-Retired не отправлен: {e}")


@tasks.loop(seconds=SNAPSHOT_CHECK_INTERVAL_SECONDS)
async def snapshot_loop(client: RelayClient):
    try:
        if client.refresher.tick():
            print("[discord] Снимок данных для сайта обновлён")
        if client.pts_refresher.tick():
            print("[discord] Снимок PTS (киты) обновлён")
    except Exception as e:
        print(f"[discord] Ошибка обновления снимка для сайта: {e}")


@tasks.loop(seconds=1)
async def admin_exec_loop(client: RelayClient):
    """Выполняет запросы Telegram-админки к БД в этом (Discord) потоке."""
    try:
        if db_executor.drain(client.conn):
            client.refresher.mark_dirty()  # админ мог поменять данные - обновить снимок сайта
            client.pts_refresher.mark_dirty()
        # Retired, изменённый через сайт: пост в Telegram так же, как для команды из чата.
        for item in accounts.pop_retire_posts():
            if telegram_results is not None:
                try:
                    telegram_results.publish_retire(item["player"], item["kit"], item["tier"], entering=item["entering"])
                except Exception as e:  # noqa: BLE001
                    print(f"[discord] пост о Retired (сайт) не отправлен: {e}")
    except Exception as e:
        print(f"[discord] Ошибка выполнения запросов админ-панели: {e}")


def run():
    if not DISCORD_TOKEN:
        raise RuntimeError("DISCORD_BOT_TOKEN не задан")
    if not RELAY_CHANNEL_ID_RAW:
        raise RuntimeError("DISCORD_RELAY_CHANNEL_ID не задан")
    relay_channel_id = int(RELAY_CHANNEL_ID_RAW)

    # Соединение открывается здесь, В ПОТОКЕ Discord-бота, и используется
    # только в нём (событийный цикл discord.py и tasks.loop - один поток):
    # sqlite3-совместимые драйверы не любят общие соединения между потоками.
    conn = db.connect_from_env()
    db.init_schema(conn)  # CREATE ... IF NOT EXISTS - безопасно повторять
    # Разовый перенос PTS из players.js: PTS_MIGRATE=report|apply (без переменной - ничего).
    pts_migration.run_from_env(conn)
    # Резервная копия PTS/эло: PTS_BACKUP=create (см. pts_backup.py).
    pts_backup.run_from_env(conn)
    # Откат из копии: PTS_RESTORE=... (см. pts_restore.py).
    pts_restore.run_from_env(conn)
    # Elo для китов: ELO_KITS=on (см. kits_elo.py).
    kits_elo.run_from_env(conn)

    client = RelayClient(conn, relay_channel_id)
    client.run(DISCORD_TOKEN)


if __name__ == "__main__":
    run()
