"""Карточка «Месячные»: листание месяцев, правка прошлого месяца, длинные циклы.

Повод — жалоба Веры 02.11.2026: 1 ноября вид переключился на новый месяц, а
отметить 31 октября было нечем; плюс страница /cycle показывала 2 цикла вместо
шести, потому что отметки мая–августа 2026 были помечены архивом (миграция 028),
а задержка 21.08 → 27.09.2026 (37 дней) считалась разрывом наблюдений.
"""
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, select

from app.models.period_entry import PeriodEntry
from app.web.deps import compute_period_data
from app.web.routes.cycle import parse_month_key

TODAY = date(2026, 11, 2)

# Отметки боевой базы после миграции 031: май–октябрь 2026, всё живое.
# (дата, has_pain, is_spotting) — как в period_entries.
ENTRIES_2026 = [
    ("2026-05-23", 1, 0), ("2026-05-24", 0, 0), ("2026-05-25", 0, 0),
    ("2026-06-22", 0, 1), ("2026-06-23", 0, 0), ("2026-06-24", 0, 0),
    ("2026-06-25", 0, 0), ("2026-06-26", 0, 1),
    ("2026-07-20", 0, 1), ("2026-07-21", 1, 0), ("2026-07-22", 0, 0),
    ("2026-07-23", 0, 0), ("2026-07-24", 0, 0), ("2026-07-25", 0, 1),
    ("2026-07-26", 0, 1),
    ("2026-08-19", 0, 1), ("2026-08-20", 0, 1), ("2026-08-21", 0, 0),
    ("2026-08-22", 0, 0), ("2026-08-23", 0, 0),
    ("2026-09-27", 0, 0), ("2026-09-28", 0, 0), ("2026-09-29", 0, 0),
    ("2026-09-30", 0, 1),
    ("2026-10-26", 0, 1), ("2026-10-27", 0, 1), ("2026-10-28", 0, 0),
    ("2026-10-29", 0, 0),
]


def _entry(iso, pain=False, spotting=False, archival=False):
    return SimpleNamespace(
        date=date.fromisoformat(iso),
        has_pain=pain,
        is_spotting=spotting,
        is_archival=archival,
    )


def entries_2026():
    return [_entry(d, bool(p), bool(s)) for d, p, s in ENTRIES_2026]


def states_by_day(data):
    return {d["day_num"]: d["state"] for d in data["calendar_days"]}


def test_past_month_calendar_shows_marks_and_arrows():
    data = compute_period_data(entries_2026(), TODAY, month=date(2026, 10, 1))

    assert data["month_label"] == "Октябрь 2026"
    assert data["month_key"] == "2026-10"
    assert data["is_current_month"] is False
    assert data["prev_month"] == "2026-09"
    assert data["next_month"] == "2026-11"

    states = states_by_day(data)
    assert states[26] == "spotting"
    assert states[28] == "period"
    assert states[31] == "none", "31 октября было не отмечено — его и надо дать нажать"
    assert states[1] == "none", "в прошлом месяце все дни прошедшие, будущих нет"


def test_current_month_has_no_forward_arrow_and_future_days_locked():
    data = compute_period_data(entries_2026(), TODAY)

    assert data["month_label"] == "Ноябрь 2026"
    assert data["is_current_month"] is True
    assert data["next_month"] is None
    states = states_by_day(data)
    assert states[1] == "none"
    assert states[3] == "future"


def test_month_stats_do_not_depend_on_viewed_month():
    """Листание — это только вид: средние и текущий день цикла те же."""
    current = compute_period_data(entries_2026(), TODAY)
    past = compute_period_data(entries_2026(), TODAY, month=date(2026, 7, 1))

    assert past["avg_cycle"] == current["avg_cycle"]
    assert past["avg_period"] == current["avg_period"]
    assert past["current_cycle_day"] == current["current_cycle_day"]
    assert [c["start"] for c in past["cycles_history"]] == [
        c["start"] for c in current["cycles_history"]
    ]


def test_archival_days_are_visible_but_not_editable():
    entries = entries_2026() + [
        _entry("2024-03-22", archival=True),
        _entry("2024-03-23", archival=True),
    ]
    data = compute_period_data(entries, TODAY, month=date(2024, 3, 1))

    states = states_by_day(data)
    assert states[22] == "archival"
    assert states[23] == "archival"
    assert states[24] == "none"


def test_parse_month_key_clamps_garbage_and_future():
    assert parse_month_key("2026-10", TODAY) == date(2026, 10, 1)
    assert parse_month_key(" 2026-07 ", TODAY) == date(2026, 7, 1)
    assert parse_month_key(None, TODAY) == date(2026, 11, 1)
    assert parse_month_key("2026-13", TODAY) == date(2026, 11, 1)
    assert parse_month_key("zzz", TODAY) == date(2026, 11, 1)
    assert parse_month_key("2026-12", TODAY) == date(2026, 11, 1), "будущее не открываем"


def test_long_delay_stays_a_cycle():
    """Задержка 21.08 → 27.09.2026 (37 дней) — обычный цикл, а не разрыв."""
    data = compute_period_data(entries_2026(), TODAY)
    lengths = [c["length"] for c in data["cycles_history"]]

    assert lengths == [31, 28, 31, 37, 31, None]
    assert data["cycles_history"][3]["start"] == "21.08.2026"
    assert data["cycles_history"][3]["length"] == 37
    assert (data["cycle_min"], data["cycle_max"]) == (28, 37)


def test_gap_up_to_half_year_is_still_a_cycle_and_longer_is_break():
    up_to_limit = compute_period_data(
        [_entry("2026-01-05"), _entry("2026-04-15")], date(2026, 5, 1)
    )
    assert up_to_limit["cycles_history"][0]["length"] == 100

    break_between_apps = compute_period_data(
        [_entry("2024-03-22", archival=True), _entry("2026-05-23", archival=True)],
        TODAY,
    )
    assert break_between_apps["archive"]["cycles"][0]["length"] is None
    assert break_between_apps["archive"]["avg_cycle"] is None


def test_length_after_break_does_not_shift_to_the_previous_cycle():
    """Разрыв в истории не сдвигает длины: у цикла после разрыва своя длина.

    Старое построение (отфильтрованный список + индекс группы) приписывало
    длину следующего цикла предыдущему, а цикл перед разрывом выглядел
    «текущим».
    """
    entries = [
        _entry("2026-01-05"),
        _entry("2026-07-24"),  # разрыв 200 дней — перерыв в наблюдениях
        _entry("2026-08-25"),
    ]
    data = compute_period_data(entries, date(2026, 9, 1))
    cycles = data["cycles_history"]

    assert [c["length"] for c in cycles] == [None, 32, None]
    assert [c["is_current"] for c in cycles] == [False, False, True]
    assert data["avg_cycle"] == 32


@pytest.mark.asyncio
async def test_future_day_is_rejected_by_api(client, db):
    await db.execute(delete(PeriodEntry))
    await db.commit()

    tomorrow = date.today() + timedelta(days=1)
    resp = await client.post("/api/period/toggle", json={"date": tomorrow.isoformat()})

    assert resp.status_code == 400
    left = await db.execute(select(PeriodEntry).where(PeriodEntry.date == tomorrow))
    assert left.scalar_one_or_none() is None, "будущая отметка не должна сохраняться"


@pytest.mark.asyncio
async def test_card_partial_renders_past_month(client, db):
    await db.execute(delete(PeriodEntry))
    db.add_all([
        PeriodEntry(date=date(2026, 10, 28), has_pain=False, is_spotting=False),
        PeriodEntry(date=date(2026, 10, 31), has_pain=False, is_spotting=False),
    ])
    await db.commit()

    try:
        resp = await client.get("/period/card?month=2026-10")
        assert resp.status_code == 200
        html = resp.text
        assert "Октябрь" in html
        assert "togglePeriodDay('2026-10-31'" in html, "день прошлого месяца должен нажиматься"
        assert "/period/card?month=2026-11" in html, "стрелка вперёд ведёт к ноябрю"
        assert "data-period-month=\"2026-10\"" in html
    finally:
        await db.execute(delete(PeriodEntry))
        await db.commit()


@pytest.mark.asyncio
async def test_card_partial_defaults_to_current_month(client, db):
    await db.execute(delete(PeriodEntry))
    await db.commit()

    resp = await client.get("/period/card")

    assert resp.status_code == 200
    today = date.today()
    assert f"data-period-month=\"{today.year:04d}-{today.month:02d}\"" in resp.text
