from datetime import date, timedelta

import pytest
from sqlalchemy import select

from app.models.recurring import RecurringTask
from app.models.recurring_completion import RecurringCompletion
from app.models.task import Task
from app.services.day_win_service import recurring_counts_for_day
from app.services.recurring_carryover import find_occurrence_task, load_carryover_view
from app.services.recurring_completion_service import get_completed_today_keys, record_completion
from app.services.recurring_schedule import filter_recurring_templates, get_recurring_templates_for_date
from app.services.recurring_service import _generate_impl

pytestmark = pytest.mark.asyncio
TODAY = date(2026, 12, 10)
YESTERDAY = TODAY - timedelta(days=1)


async def template(db, title="Отчёт", kind="daily"):
    rt = RecurringTask(title=title, recurrence_type=kind, start_date=YESTERDAY)
    db.add(rt)
    await db.flush()
    return rt


async def test_generation_ignores_namesakes_and_survives_duplicates(db):
    first = await template(db)
    second = await template(db)
    db.add_all([Task(title=first.title, due_date=TODAY) for _ in range(2)])
    await db.flush()
    assert await _generate_impl(db, TODAY) == {"created": 2}
    ids = await db.scalars(select(Task.recurring_task_id).where(Task.source == "recurring"))
    assert set(ids) == {first.id, second.id}
    first.title = "Новое имя"
    db.add(Task(title="Старое имя", recurring_task_id=first.id, source="recurring", due_date=TODAY))
    await db.flush()
    assert await _generate_impl(db, TODAY) == {"created": 0}


@pytest.mark.parametrize(
    "legacy, owners, created, total",
    [(1, 1, 0, 1), (1, 2, 1, 2), (2, 1, 0, 2), (0, 2, 2, 2)],
)
async def test_generation_counts_each_legacy_card_once(db, legacy, owners, created, total):
    templates = [await template(db) for _ in range(owners)]
    db.add_all([
        Task(title=templates[0].title, source="recurring", due_date=TODAY)
        for _ in range(legacy)
    ])
    await db.flush()

    assert await _generate_impl(db, TODAY) == {"created": created}
    ids = (await db.scalars(select(Task.recurring_task_id).where(
        Task.source == "recurring", Task.due_date == TODAY,
    ))).all()
    assert len(ids) == total
    assert ids.count(None) == legacy
    assert len(set(ids) & {t.id for t in templates}) == created
    assert await _generate_impl(db, TODAY) == {"created": 0}


@pytest.mark.parametrize("order", [("daily", "weekly"), ("weekly", "daily")])
async def test_generation_reserves_id_for_weekly_namesake(db, order):
    owners = {kind: await template(db, kind=kind) for kind in order}
    daily, weekly = owners["daily"], owners["weekly"]
    weekly.recurrence_days = '["thu"]'
    legacy = Task(title=daily.title, source="recurring", due_date=TODAY)
    db.add(legacy)
    await db.flush()

    assert await _generate_impl(db, TODAY) == {"created": 1}
    cards = (await db.scalars(select(Task).where(Task.due_date == TODAY))).all()
    assert len(cards) == 2
    assert legacy in cards and legacy.recurring_task_id is None
    assert {card.recurring_task_id for card in cards} == {None, weekly.id}
    assert await _generate_impl(db, TODAY) == {"created": 0}


async def test_missed_keeps_owner_after_rename_and_skips_ambiguous_legacy(db):
    owner = await template(db, "Новое имя")
    other = await template(db)
    await template(db)
    db.add_all([
        Task(title=other.title, source="recurring", due_date=YESTERDAY, recurring_task_id=owner.id),
        Task(title=other.title, source="recurring", due_date=YESTERDAY),
        Task(title=other.title, source="recurring", due_date=TODAY),
        Task(title=owner.title, source="recurring", due_date=TODAY),
    ])
    await db.flush()
    # Три шаблона (два тёзки «Отчёт» и переименованный) и две легаси-карточки на
    # сегодня: легаси-карточка закрывает одного претендента, поэтому создаётся
    # ровно одна новая — иначе в дне оказалось бы 4 карточки на 3 шаблона.
    assert await _generate_impl(db, TODAY) == {"created": 1}
    today_cards = (
        await db.scalars(
            select(Task).where(Task.source == "recurring", Task.due_date == TODAY)
        )
    ).all()
    assert len(today_cards) == 3
    missed = (await db.scalars(select(RecurringCompletion))).one()
    assert (missed.recurring_task_id, missed.occurrence_date, missed.status) == (
        owner.id, YESTERDAY, "missed",
    )


@pytest.mark.parametrize("status, visible", [(None, True), ("отложена", True), ("выполнена", False)])
async def test_carryover_list_and_lookup_agree(db, status, visible):
    rt = await template(db, kind="monthly")
    task = Task(title=rt.title, source="recurring", due_date=YESTERDAY, recurring_task_id=rt.id)
    db.add(task)
    await db.flush()
    task.status = status  # После INSERT, чтобы ORM не подставила «новая» вместо NULL.
    await db.flush()
    view = await load_carryover_view(db, TODAY)
    assert [p.template.id for p in view.pending] == ([rt.id] if visible else [])
    assert await find_occurrence_task(db, rt, YESTERDAY) is (task if visible else None)


async def test_completed_namesake_does_not_hide_second_template(db):
    first = await template(db)
    second = await template(db)
    await record_completion(db, first, TODAY)
    remaining = await get_recurring_templates_for_date(db, TODAY, exclude_completed=True)
    assert remaining == [second]
    keys = await get_completed_today_keys(db, TODAY)
    assert recurring_counts_for_day([first, second], TODAY, keys) == (2, 1)
    legacy = {(first.title, first.category_id)}
    assert filter_recurring_templates([first], TODAY, exclude_completed_keys=legacy) == []
