"""Миграция 031: отметки 2026 года — новый Планер, а не старое приложение.

Миграция 028 помечала архивом всё раньше 01.09.2026, и живые отметки мая–августа
2026 выпали из средних (страница /cycle показывала 2 цикла вместо шести).
Здесь проверяем правило пометки и обратимость.
"""
import importlib.util
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Как в боевой базе: 2023–2024 — импорт старого приложения (один batch),
# май–август 2026 — свои отметки, ошибочно помеченные архивом, сентябрь–октябрь — живые.
ROWS = [
    ("2023-09-12", 1), ("2024-03-25", 1),
    ("2026-05-23", 1), ("2026-06-24", 1), ("2026-07-21", 1), ("2026-08-23", 1),
    ("2026-09-27", 0), ("2026-10-29", 0),
]


def _migration_module():
    spec = importlib.util.spec_from_file_location(
        "m031_period_new_era",
        ROOT / "alembic" / "versions" / "031_period_new_era.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _connect():
    conn = sqlite3.connect(":memory:")
    conn.execute('CREATE TABLE period_entries (id INTEGER PRIMARY KEY, "date" TEXT, is_archival INTEGER)')
    conn.executemany(
        'INSERT INTO period_entries ("date", is_archival) VALUES (?, ?)', ROWS
    )
    return conn


def test_upgrade_unmarks_2026_and_keeps_old_app_archived():
    migration = _migration_module()
    conn = _connect()

    conn.executescript(migration.UNMARK_NEW_ERA_SQL + ";")

    archived = [row[0] for row in conn.execute(
        'SELECT "date" FROM period_entries WHERE is_archival = 1 ORDER BY "date"'
    )]
    assert archived == ["2023-09-12", "2024-03-25"]
    live = [row[0] for row in conn.execute(
        'SELECT "date" FROM period_entries WHERE is_archival = 0 AND "date" >= \'2026-01-01\' '
        'ORDER BY "date"'
    )]
    assert live == ["2026-05-23", "2026-06-24", "2026-07-21", "2026-08-23", "2026-09-27", "2026-10-29"]


def test_upgrade_is_idempotent():
    migration = _migration_module()
    conn = _connect()

    conn.executescript(migration.UNMARK_NEW_ERA_SQL + ";")
    first = conn.execute("SELECT count(*) FROM period_entries WHERE is_archival = 1").fetchone()[0]
    conn.executescript(migration.UNMARK_NEW_ERA_SQL + ";")
    second = conn.execute("SELECT count(*) FROM period_entries WHERE is_archival = 1").fetchone()[0]

    assert first == second == 2


def test_downgrade_restores_rule_of_028():
    migration = _migration_module()
    conn = _connect()

    conn.executescript(migration.UNMARK_NEW_ERA_SQL + ";")
    conn.executescript(migration.REMARK_OLD_APP_SQL + ";")

    archived = [row[0] for row in conn.execute(
        'SELECT "date" FROM period_entries WHERE is_archival = 1 ORDER BY "date"'
    )]
    assert archived == [
        "2023-09-12", "2024-03-25", "2026-05-23", "2026-06-24", "2026-07-21", "2026-08-23",
    ]
