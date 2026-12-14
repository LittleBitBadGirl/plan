from collections import Counter
from datetime import date
from typing import Optional

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.database import async_session
from app.models.task import Task, task_is_active
from app.services.recurring_carryover import is_carry_over
from app.services.recurring_completion_service import (
    find_template_for_task,
    record_missed,
)
from app.services.recurring_schedule import get_recurring_templates_for_date


async def _generate_impl(db: AsyncSession, today: Optional[date] = None):
    """Создать задачи из периодических шаблонов на сегодня.

    Пропуск пишем в журнал только дневным шаблонам. У недельных и месячных
    вхождение не сгорает: оно остаётся висящим на дашборде, пока его не
    закроют (см. ``recurring_carryover``). Помечать его missed значило бы
    закрыть ему глаза навсегда.
    """
    today = today or date.today()

    # Просроченные recurring-вхождения → архив + журнал пропусков
    overdue_result = await db.execute(
        select(Task).where(
            Task.source == "recurring",
            Task.due_date < today,
            task_is_active(),
        )
    )
    for overdue_task in overdue_result.scalars().all():
        template = await find_template_for_task(
            db, overdue_task.title, overdue_task.category_id,
            recurring_task_id=overdue_task.recurring_task_id, day=overdue_task.due_date,
        )
        if template and overdue_task.due_date and not is_carry_over(template):
            await record_missed(db, template, overdue_task.due_date)

    await db.execute(
        update(Task)
        .where(
            Task.source == "recurring",
            Task.due_date < today,
            task_is_active(),
        )
        .values(is_archived=True)
    )

    templates = await get_recurring_templates_for_date(db, today, exclude_completed=False)
    created_count = 0
    rows = (await db.execute(
        select(Task).where(
            Task.source == "recurring", Task.due_date == today, task_is_active(),
        )
    )).scalars().all()
    existing_ids = {row.recurring_task_id for row in rows if row.recurring_task_id is not None}
    legacy = Counter((row.title, row.category_id) for row in rows if row.recurring_task_id is None)

    # Сначала отдаём карточки без ссылки тем, кому не нужен перенос.
    for template in sorted(templates, key=lambda t: (is_carry_over(t), t.id)):
        if template.id in existing_ids:
            continue
        key = (template.title, template.category_id)
        # Каждая карточка без ссылки заменяет одно вхождение на эту дату.
        if legacy[key] > 0:
            legacy[key] -= 1
            continue

        task = Task(
            title=template.title,
            description=template.description,
            category_id=template.category_id,
            priority=template.priority,
            due_date=today,
            source="recurring",
            item_kind="task",
            recurring_task_id=template.id,
        )
        db.add(task)
        created_count += 1

    await db.flush()

    return {"created": created_count}


async def generate_recurring_tasks(db: AsyncSession = None):
    """Генерация периодических задач (для APScheduler)"""
    if db is None:
        async with async_session() as db:
            result = await _generate_impl(db)
            await db.commit()
            return result
    return await _generate_impl(db)
