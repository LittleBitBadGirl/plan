"""Перенос длинных регулярных задач: висят, пока не сделаны + статистика."""
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import select

from app.models.recurring import RecurringTask
from app.models.recurring_completion import RecurringCompletion
from app.models.task import Task
from app.services.recurring_carryover import (
    is_carry_over,
    load_carryover_view,
)
from app.services.recurring_service import _generate_impl

TODAY = date(2026, 12, 10)  # четверг


class _FixedToday(date):
    """Дата «сегодня» для эндпоинта: код берёт date.today(), а тест — фиксированную."""

    @classmethod
    def today(cls):
        return TODAY


def _template(**kwargs) -> RecurringTask:
    defaults = {
        "title": "Отчёт Алене",
        "recurrence_type": "weekly",
        "recurrence_days": ["mon"],
        "start_date": date(2026, 11, 2),
        "is_active": True,
    }
    defaults.update(kwargs)
    return RecurringTask(**defaults)


async def _add(db, template: RecurringTask) -> RecurringTask:
    db.add(template)
    await db.flush()
    return template


def test_daily_is_not_carried_over():
    daily = _template(recurrence_type="daily", recurrence_days=None)
    weekly = _template()
    monthly = _template(recurrence_type="monthly", recurrence_days=None)
    custom_short = _template(recurrence_type="custom", recurrence_days=None, recurrence_interval=3)
    custom_long = _template(recurrence_type="custom", recurrence_days=None, recurrence_interval=14)

    assert is_carry_over(daily) is False
    assert is_carry_over(weekly) is True
    assert is_carry_over(monthly) is True
    assert is_carry_over(custom_short) is False
    assert is_carry_over(custom_long) is True


def _occurred_task(template: RecurringTask, day: date, archived: bool = True) -> Task:
    """Вхождение, которое генератор реально создал в тот день."""
    return Task(
        title=template.title,
        category_id=template.category_id,
        due_date=day,
        source="recurring",
        item_kind="task",
        status="новая",
        is_archived=archived,
        recurring_task_id=template.id,
    )


@pytest.mark.asyncio
async def test_weekly_missed_occurrence_is_pending(db):
    weekly = await _add(db, _template())
    await _add(db, _template(title="Каждый день", recurrence_type="daily", recurrence_days=None))
    db.add(_occurred_task(weekly, date(2026, 12, 7)))
    await db.commit()

    view = await load_carryover_view(db, TODAY)

    assert [p.occurrence_date for p in view.pending] == [date(2026, 12, 7)]
    item = view.pending[0]
    assert item.template.id == weekly.id
    assert item.days == 3
    assert item.days_text == "3 дня"
    assert item.label == "07.12"
    assert item.weekday == "пн"
    assert item.card_id == f"recurring-{weekly.id}-2026-12-07"


@pytest.mark.asyncio
async def test_completed_or_old_missed_occurrence_is_closed(db):
    weekly = await _add(db, _template())
    db.add(_occurred_task(weekly, date(2026, 12, 7)))
    db.add(
        RecurringCompletion(
            recurring_task_id=weekly.id,
            occurrence_date=date(2026, 12, 7),
            status="completed",
            completed_at=datetime(2026, 12, 8, 9, 0),
        )
    )
    previous = await _add(db, _template(title="Месячная", recurrence_type="monthly", recurrence_days=None))
    db.add(_occurred_task(previous, date(2026, 11, 10)))
    db.add(
        RecurringCompletion(
            recurring_task_id=previous.id,
            occurrence_date=date(2026, 11, 10),
            status="missed",
        )
    )
    await db.commit()

    view = await load_carryover_view(db, TODAY)

    assert view.pending == []
    # Старые пропуски не воскресаем, но и в статистику опозданий не идут.
    assert view.stats[previous.id].delayed_count == 0


@pytest.mark.asyncio
async def test_stats_count_late_completions_in_moscow_time(db):
    weekly = await _add(db, _template())
    # Вхождение 07.12 закрыто 09.12 в 01:00 МСК (22:00 UTC 08.12): по UTC это
    # ещё 8-е, и без пересчёта в МСК опоздание было бы 1 день вместо 2.
    db.add(
        RecurringCompletion(
            recurring_task_id=weekly.id,
            occurrence_date=date(2026, 12, 7),
            status="completed",
            completed_at=datetime(2026, 12, 8, 22, 0),
        )
    )
    db.add(
        RecurringCompletion(
            recurring_task_id=weekly.id,
            occurrence_date=date(2026, 12, 1),
            status="completed",
            completed_at=datetime(2026, 12, 1, 12, 0),
        )
    )
    await db.commit()

    view = await load_carryover_view(db, TODAY)
    stat = view.stats[weekly.id]

    assert stat.delayed_count == 1
    assert stat.delayed_days == 2
    assert stat.max_delay == 2
    assert view.delayed_total == 1
    assert view.delayed_days_total == 2


@pytest.mark.asyncio
async def test_pending_accumulates_and_ignores_future(db):
    weekly = await _add(db, _template())
    db.add(_occurred_task(weekly, date(2026, 12, 7)))
    db.add(_occurred_task(weekly, date(2026, 12, 14)))
    await db.commit()

    view = await load_carryover_view(db, date(2026, 12, 15))  # вторник, след. неделя

    assert [p.occurrence_date for p in view.pending] == [
        date(2026, 12, 7),
        date(2026, 12, 14),
    ]
    assert view.stats[weekly.id].pending_count == 2


@pytest.mark.asyncio
async def test_generator_does_not_mark_long_period_missed(db):
    weekly = await _add(db, _template())
    daily = await _add(db, _template(title="Каждый день", recurrence_type="daily", recurrence_days=None))
    db.add(
        Task(
            title=weekly.title,
            category_id=weekly.category_id,
            due_date=date(2026, 12, 9),
            source="recurring",
            item_kind="task",
            status="новая",
        )
    )
    db.add(
        Task(
            title=daily.title,
            category_id=daily.category_id,
            due_date=date(2026, 12, 9),
            source="recurring",
            item_kind="task",
            status="новая",
        )
    )
    await db.flush()

    await _generate_impl(db, today=TODAY)
    await db.flush()

    rows = (await db.execute(select(RecurringCompletion))).scalars().all()
    statuses = {(r.recurring_task_id, r.occurrence_date): r.status for r in rows}

    assert (weekly.id, date(2026, 12, 9)) not in statuses
    assert statuses[(daily.id, date(2026, 12, 9))] == "missed"
    assert weekly.missed_count == 0
    assert daily.missed_count == 1


@pytest.mark.asyncio
async def test_dashboard_shows_pending_block(client, db):
    """Висящее вхождение реально попадает на дашборд, с подписью сколько висит."""
    from datetime import timedelta

    yesterday = date.today() - timedelta(days=1)
    weekly = await _add(db, _template(start_date=yesterday, recurrence_days=["mon"]))
    db.add(_occurred_task(weekly, yesterday))
    await db.commit()

    html = (await client.get("/")).text

    assert "Висит с прошлых дней" in html
    assert "висит 1 день" in html
    assert f'id="recurring-{weekly.id}-{yesterday.isoformat()}"' in html
    assert f"occurrence_date={yesterday.isoformat()}" in html


@pytest.mark.asyncio
async def test_complete_endpoint_closes_old_occurrence(client, db, monkeypatch):
    import app.api.recurring as recurring_api

    monkeypatch.setattr(recurring_api, "date", _FixedToday)
    weekly = await _add(db, _template())
    occurrence = _occurred_task(weekly, date(2026, 12, 7))
    db.add(occurrence)
    await db.commit()

    response = await client.post(
        f"/api/recurring/{weekly.id}/complete?occurrence_date=2026-12-07"
    )

    assert response.status_code == 200
    assert f'id="recurring-{weekly.id}-2026-12-07"' in response.text

    await db.commit()
    await db.refresh(occurrence)
    rows = (await db.execute(select(RecurringCompletion))).scalars().all()
    assert [(r.occurrence_date, r.status) for r in rows] == [(date(2026, 12, 7), "completed")]
    assert occurrence.status == "выполнена"
    assert occurrence.recurring_task_id == weekly.id

    view = await load_carryover_view(db, TODAY)
    assert view.pending == []


@pytest.mark.asyncio
async def test_pending_survives_template_rename(client, db):
    """Название и категорию шаблона можно поменять — перенос остаётся его."""
    from app.models.category import Category

    weekly = await _add(db, _template())
    db.add(_occurred_task(weekly, date(2026, 12, 7)))
    cat = Category(name="Новая категория", type="task")
    db.add(cat)
    await db.flush()
    await db.commit()

    weekly.title = "Отчёт Алене (новое)"
    weekly.category_id = cat.id
    await db.commit()

    view = await load_carryover_view(db, TODAY)
    assert [p.occurrence_date for p in view.pending] == [date(2026, 12, 7)]
    assert view.pending[0].template.id == weekly.id


@pytest.mark.asyncio
async def test_legacy_daily_occurrence_not_taken_by_weekly(db):
    """Строка без ссылки не достаётся длинному шаблону, если на дату есть и daily."""
    weekly = await _add(db, _template())  # понедельники
    # Тот же текст, но ежедневный шаблон: в понедельник претендуют оба.
    await _add(
        db,
        _template(title=weekly.title, recurrence_type="daily", recurrence_days=None),
    )
    db.add(
        Task(
            title=weekly.title,
            category_id=weekly.category_id,
            due_date=date(2026, 12, 7),
            source="recurring",
            item_kind="task",
            status="новая",
            is_archived=True,
        )
    )
    await db.commit()

    view = await load_carryover_view(db, TODAY)
    assert view.pending == []


@pytest.mark.asyncio
async def test_legacy_occurrence_unique_owner_is_pending(db):
    """Если кандидат один и дата его расписания — старую строку показываем."""
    weekly = await _add(db, _template())
    db.add(
        Task(
            title=weekly.title,
            category_id=weekly.category_id,
            due_date=date(2026, 12, 7),
            source="recurring",
            item_kind="task",
            status="новая",
            is_archived=True,
        )
    )
    await db.commit()

    view = await load_carryover_view(db, TODAY)
    assert [p.occurrence_date for p in view.pending] == [date(2026, 12, 7)]


@pytest.mark.asyncio
async def test_legacy_history_before_rule_is_not_resurrected(db):
    """Архивные строки до 02.12.2026 не воскресаем, даже без записи журнала."""
    weekly = await _add(db, _template(start_date=date(2026, 5, 1)))
    legacy = date(2026, 11, 30)  # понедельник до включения правила
    db.add(
        Task(
            title=weekly.title,
            category_id=weekly.category_id,
            due_date=legacy,
            source="recurring",
            item_kind="task",
            status="новая",
            is_archived=True,
        )
    )
    await db.commit()

    view = await load_carryover_view(db, TODAY)
    assert view.pending == []


@pytest.mark.asyncio
async def test_pending_has_no_age_limit(db):
    weekly = await _add(db, _template(start_date=date(2024, 9, 1)))
    old = date(2026, 12, 10) - timedelta(days=801)
    db.add(_occurred_task(weekly, old, archived=True))
    await db.commit()

    view = await load_carryover_view(db, TODAY)
    assert [p.occurrence_date for p in view.pending] == [old]


@pytest.mark.asyncio
async def test_endpoint_does_not_touch_ordinary_task(client, db, monkeypatch):
    import app.api.recurring as recurring_api

    monkeypatch.setattr(recurring_api, "date", _FixedToday)
    weekly = await _add(db, _template())
    ordinary = Task(
        title=weekly.title,
        category_id=weekly.category_id,
        due_date=date(2026, 12, 7),
        source="web",
        item_kind="task",
        status="новая",
    )
    db.add(ordinary)
    await db.commit()

    response = await client.post(
        f"/api/recurring/{weekly.id}/complete?occurrence_date=2026-12-07"
    )

    assert response.status_code == 400
    await db.refresh(ordinary)
    assert ordinary.status == "новая"
    rows = (await db.execute(select(RecurringCompletion))).scalars().all()
    assert rows == []


@pytest.mark.asyncio
async def test_repeat_completion_is_idempotent(client, db, monkeypatch):
    import app.api.recurring as recurring_api

    monkeypatch.setattr(recurring_api, "date", _FixedToday)
    weekly = await _add(db, _template())
    db.add(_occurred_task(weekly, date(2026, 12, 7)))
    await db.commit()

    url = f"/api/recurring/{weekly.id}/complete?occurrence_date=2026-12-07"
    assert (await client.post(url)).status_code == 200
    await db.commit()
    first = (await db.execute(select(RecurringCompletion))).scalars().one()
    first_at = first.completed_at
    await db.refresh(weekly)
    completed_count = weekly.completed_count

    assert (await client.post(url)).status_code == 200
    await db.commit()
    rows = (await db.execute(select(RecurringCompletion))).scalars().all()
    assert len(rows) == 1
    assert rows[0].completed_at == first_at
    await db.refresh(weekly)
    assert weekly.completed_count == completed_count == 1


@pytest.mark.asyncio
async def test_today_card_does_not_close_ordinary_task(client, db, monkeypatch):
    """Сегодняшняя галочка не трогает обычную задачу с тем же названием."""
    import app.api.recurring as recurring_api

    monkeypatch.setattr(recurring_api, "date", _FixedToday)  # четверг
    weekly = await _add(db, _template(recurrence_days=["thu"]))
    ordinary = Task(
        title=weekly.title,
        category_id=weekly.category_id,
        due_date=TODAY,
        source="web",
        item_kind="task",
        status="новая",
    )
    db.add(ordinary)
    await db.commit()

    response = await client.post(f"/api/recurring/{weekly.id}/complete")

    assert response.status_code == 200
    await db.refresh(ordinary)
    assert ordinary.status == "новая"
    rows = (await db.execute(select(RecurringCompletion))).scalars().all()
    assert [(r.occurrence_date, r.status) for r in rows] == [(TODAY, "completed")]


@pytest.mark.asyncio
async def test_deferred_occurrence_can_be_closed(client, db, monkeypatch):
    """«Отложена» — ещё не сделана: галочка закрывает её, а не теряет."""
    import app.api.recurring as recurring_api

    monkeypatch.setattr(recurring_api, "date", _FixedToday)
    weekly = await _add(db, _template())
    occurrence = _occurred_task(weekly, date(2026, 12, 7))
    occurrence.status = "отложена"
    db.add(occurrence)
    await db.commit()

    response = await client.post(
        f"/api/recurring/{weekly.id}/complete?occurrence_date=2026-12-07"
    )

    assert response.status_code == 200
    await db.refresh(occurrence)
    assert occurrence.status == "выполнена"


@pytest.mark.asyncio
async def test_deleting_template_leaves_occurrences_without_owner(client, db):
    weekly = await _add(db, _template())
    occurrence = _occurred_task(weekly, date(2026, 12, 7))
    db.add(occurrence)
    await db.commit()

    response = await client.delete(f"/api/recurring/{weekly.id}")

    assert response.status_code == 200
    await db.refresh(occurrence)
    assert occurrence.recurring_task_id is None
    assert (await db.execute(select(RecurringCompletion))).scalars().all() == []


@pytest.mark.asyncio
async def test_paused_template_keeps_stats(db):
    weekly = await _add(db, _template(is_active=False))
    db.add(
        RecurringCompletion(
            recurring_task_id=weekly.id,
            occurrence_date=date(2026, 12, 7),
            status="completed",
            completed_at=datetime(2026, 12, 9, 9, 0),
        )
    )
    await db.commit()

    view = await load_carryover_view(db, TODAY)

    assert view.pending == []
    assert view.stats[weekly.id].delayed_count == 1
    assert view.stats[weekly.id].delayed_days == 2
