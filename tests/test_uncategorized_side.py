"""Задача без категории: работа или личное?

Решение Веры 24.11.2026: быстрый ввод обычно про работу, поэтому задача без
категории, созданная в рабочее окно (пн–пт, 10:00–19:00), попадает в рабочую
половину бэклога. Вне окна — в личную. Признак считается по времени СОЗДАНИЯ,
поэтому половина задачи не меняется задним числом.

Заодно проверяем, что половины не пересекаются: раньше задача без категории
висела в обеих сразу (фильтр личного включал `category_id IS NULL`, а фильтр
работы её не исключал).
"""
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models.category import Category
from app.models.task import Task
from app.web.deps import not_work_task_filter, work_task_filter

LOCAL_TZ = datetime.now().astimezone().tzinfo
# Окно в коде считается в МСК жёстко (+3 часа от UTC), поэтому и тесты строят
# время от МСК, а не от зоны машины: иначе при TZ=UTC «08:00 до работы» тихо
# превращалось в 11:00 МСК и проверка врала.
MSK_OFFSET = timedelta(hours=3)


def _utc_naive_for_local(year: int, month: int, day: int, hour: int) -> datetime:
    """МСК-время → наивный UTC, как его хранит база."""
    return datetime(year, month, day, hour, 0) - MSK_OFFSET


async def _seed(db, title: str, created_at: datetime, category_id=None):
    task = Task(
        title=title,
        category_id=category_id,
        created_at=created_at,
        status="новая",
        source="web",
        item_kind="task",
    )
    db.add(task)
    await db.commit()
    return task


async def _titles(db, condition):
    rows = await db.execute(select(Task.title).where(condition))
    return {row[0] for row in rows.all()}


@pytest.mark.asyncio
async def test_uncategorized_created_on_weekday_midday_is_work(db):
    # 23.11.2026 — понедельник, 12:00
    await _seed(db, "Понедельник полдень", _utc_naive_for_local(2026, 11, 23, 12))

    assert "Понедельник полдень" in await _titles(db, work_task_filter())
    assert "Понедельник полдень" not in await _titles(db, not_work_task_filter())


@pytest.mark.asyncio
async def test_uncategorized_created_on_weekend_is_personal(db):
    # 21.11.2026 — суббота, 12:00
    await _seed(db, "Суббота полдень", _utc_naive_for_local(2026, 11, 21, 12))

    assert "Суббота полдень" in await _titles(db, not_work_task_filter())
    assert "Суббота полдень" not in await _titles(db, work_task_filter())


@pytest.mark.asyncio
async def test_uncategorized_created_weekday_evening_is_personal(db):
    # 23.11.2026 — понедельник, 21:00 — рабочее окно закрыто
    await _seed(db, "Понедельник вечер", _utc_naive_for_local(2026, 11, 23, 21))

    assert "Понедельник вечер" in await _titles(db, not_work_task_filter())
    assert "Понедельник вечер" not in await _titles(db, work_task_filter())


@pytest.mark.asyncio
async def test_uncategorized_created_before_workday_is_personal(db):
    # 23.11.2026 — понедельник, 08:00 — до начала дня
    await _seed(db, "Раннее утро", _utc_naive_for_local(2026, 11, 23, 8))

    assert "Раннее утро" in await _titles(db, not_work_task_filter())
    assert "Раннее утро" not in await _titles(db, work_task_filter())


@pytest.mark.asyncio
async def test_category_beats_work_window(db):
    """Явная категория важнее времени создания: личная задача днём остаётся личной."""
    work_parent = Category(name="Работа", type="task", is_global=1)
    personal = Category(name="Личное", type="task", is_global=1)
    db.add_all([work_parent, personal])
    await db.flush()
    personal_sub = Category(name="Дом", parent_id=personal.id, type="task", is_global=0)
    work_sub = Category(name="СБТ", parent_id=work_parent.id, type="task", is_global=0)
    db.add_all([personal_sub, work_sub])
    await db.commit()

    created = _utc_naive_for_local(2026, 11, 23, 12)
    await _seed(db, "Купить лампы", created, category_id=personal_sub.id)
    await _seed(db, "Отчёт СБТ", created, category_id=work_sub.id)

    work_titles = await _titles(db, work_task_filter())
    personal_titles = await _titles(db, not_work_task_filter())

    assert "Отчёт СБТ" in work_titles and "Отчёт СБТ" not in personal_titles
    assert "Купить лампы" in personal_titles and "Купить лампы" not in work_titles


@pytest.mark.asyncio
async def test_work_hours_boundaries(db):
    """Границы окна: 10:00 — работа, 09:59 и 19:00 — уже личное."""
    created = _utc_naive_for_local(2026, 11, 23, 10)
    await _seed(db, "Ровно десять", created)
    nine_fifty_nine = _utc_naive_for_local(2026, 11, 23, 9) + timedelta(minutes=59)
    await _seed(db, "Без минуты десять", nine_fifty_nine)
    await _seed(db, "Ровно девятнадцать", _utc_naive_for_local(2026, 11, 23, 19))

    work = await _titles(db, work_task_filter())
    personal = await _titles(db, not_work_task_filter())

    assert "Ровно десять" in work and "Ровно десять" not in personal
    assert "Без минуты десять" in personal and "Без минуты десять" not in work
    assert "Ровно девятнадцать" in personal and "Ровно девятнадцать" not in work


@pytest.mark.asyncio
async def test_work_hours_constants_match_decision(db):
    """Окно задано решением Веры: 10:00–19:00."""
    from app.web import deps

    assert (deps.WORK_START_HOUR, deps.WORK_END_HOUR) == (10, 19)


@pytest.mark.asyncio
async def test_null_created_at_task_lands_in_personal(db):
    """Задача без даты создания не должна исчезать: NULL-сравнения её теряли."""
    from sqlalchemy import text

    task = await _seed(db, "Без даты создания", _utc_naive_for_local(2026, 11, 23, 12))
    await db.execute(text("UPDATE tasks SET created_at = NULL WHERE id = :i"), {"i": task.id})
    await db.commit()

    assert "Без даты создания" in await _titles(db, not_work_task_filter())
    assert "Без даты создания" not in await _titles(db, work_task_filter())


@pytest.mark.asyncio
async def test_backlog_marks_uncategorized_task(client, db):
    """Задача без категории помечена в списке и посчитана над половинами."""
    await _seed(db, "Пометить меня", _utc_naive_for_local(2026, 11, 23, 12))

    page = await client.get("/backlog")

    assert page.status_code == 200
    assert "без категории" in page.text
    assert "Без категории" in page.text
