from fastapi import APIRouter, Request, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, Response
from sqlalchemy import select, func, delete, or_
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession
from datetime import date, datetime, time, timedelta
from typing import List, Optional
import re
import json

from app.db.database import async_session
from app.models.task import Task, task_is_active, task_is_open
from app.models.category import Category
from app.models.recurring import RecurringTask
from app.models.shopping import ShoppingItem
from app.models.report import AIReport
from app.models.finance import Transaction
from app.models.weight import WeightLog
from app.services.weight_service import load_weight_context, save_weight
from app.config import settings

from app.web.deps import (
    templates,
    compute_period_data,
    load_period_entries_for_dashboard,
    get_categories_list,
    get_dashboard_day_stats,
    get_tasks_today,
    get_day_taken_subtasks,
    build_day_pool_context,
    append_today_stats_oob,
    load_subtasks_map,
    repair_archived_subtasks,
    load_today_day_state,
    day_win_view,
    dashboard_task_order_by,
    _strip_emoji,
    _render_shopping_list,
    _shopping_stats_oob,
    _shopping_list_response,
    books_in_progress,
    is_weekend,
    not_work_task_filter,
    work_task_filter,
)

router = APIRouter()

from app.services.ai_service import ai_service

@router.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    """Дашборд — задачи на сегодня"""
    from app.models.recurring import RecurringTask
    from app.api.habits import (
        build_habit_cycle_grid,
        days_label,
        is_monthly,
        load_habit_logs_map,
        sync_monthly_cycle,
    )
    from app.models.habit import Habit

    today = date.today()

    # На выходных рабочие задачи не показываем: Вера не хочет возвращаться в работу.
    # Кнопка «Показать рабочие» ставит cookie show_work=1 — тогда показываем снова.
    show_work = request.cookies.get("show_work") == "1"
    hide_work = is_weekend(today) and not show_work

    async with async_session() as db:
        habits_result = await db.execute(
            select(Habit).where(Habit.is_active == True, Habit.is_archived == False)
        )
        habits = list(habits_result.scalars().all())
        # Непрерывный трекер переводится сам вместе с календарным месяцем.
        # Синхронизируем номер цикла до чтения отметок: сетка и галочки должны
        # говорить про один и тот же цикл (пишется только при расхождении).
        for h in habits:
            sync_monthly_cycle(h, today)
        logs_map = await load_habit_logs_map(db, habits)

        habits_data = []
        for h in habits:
            grid = build_habit_cycle_grid(h, today)
            h_logs = logs_map.get(h.id, set())
            monthly = is_monthly(h)
            target_days = grid["target_days"]
            cycle_over = grid["end"] < today
            # Продлевать есть что только с последнего дня окна: раньше кнопка
            # уводила старт нового цикла в будущее и трекер выглядел сломанным.
            can_extend = grid["end"] <= today
            habits_data.append({
                "habit": h,
                "dates": grid["dates"],
                "logs": h_logs,
                "progress": len(h_logs),
                "start_weekday": grid["start_weekday"],
                "target_days": target_days,
                "is_monthly": monthly,
                # Окно цикла кончилось: карточка сама показывает «Продлить» и
                # архив — что делать дальше, Вера решает сама.
                "cycle_over": cycle_over,
                "can_extend": can_extend,
                "cycle_label": "по месяцам" if monthly else days_label(target_days),
                "window_label": (
                    f"{grid['start'].strftime('%d.%m')} – "
                    f"{grid['end'].strftime('%d.%m')}"
                ),
                # Текст вопроса кнопки считаем здесь: в шаблоне не собрать
                # «21 день» / «30 дней» без склонения на месте.
                "next_promise": (
                    f"Начать новый цикл на {days_label(target_days)}?"
                    if cycle_over
                    else f"Начать следующие {days_label(target_days)}?"
                ),
            })

        # Period tracker: вся неархивная история — средние считаются по ней,
        # а не по окну в 120 дней (иначе карточка расходилась с /cycle).
        period_entries = await load_period_entries_for_dashboard(db, today)
        period_data = compute_period_data(period_entries, today)

        # Обычные задачи (только корневые). День собирается руками: в списке
        # ровно то, что Вера взяла из бэклога. На выходных ритуала нет —
        # показываем весь личный хвост из бэклога.
        day_scope = Task.planned_for == today
        if is_weekend(today):
            day_scope = or_(Task.planned_for == today, Task.planned_for.is_(None))
        base_task_filters = [
            day_scope,
            task_is_active(),
            task_is_open(),
            Task.parent_task_id == None,
            Task.source.is_distinct_from("recurring"),
            Task.item_kind == "task",
        ]
        task_filters = list(base_task_filters)
        if hide_work:
            task_filters.append(not_work_task_filter())

        result = await db.execute(
            select(Task)
            .options(selectinload(Task.category).selectinload(Category.parent))
            .where(*task_filters)
            .order_by(*dashboard_task_order_by())
        )
        tasks = list(result.scalars().all())

        # Сколько рабочих задач спрятано — чтобы кнопка говорила правду.
        hidden_work_count = 0
        if is_weekend(today):
            hidden_result = await db.execute(
                select(func.count(Task.id)).where(
                    *base_task_filters,
                    work_task_filter(),
                )
            )
            hidden_work_count = hidden_result.scalar() or 0

        await repair_archived_subtasks(db)
        subtasks_map = await load_subtasks_map(db, [t.id for t in tasks])
        # Память о дне без хвоста пишется тем же коммитом: пока planned_for у
        # сегодняшних задач на месте, состояние дня честное (ночная зачистка
        # стирает его у незакрытых, и задним числом день выглядел бы закрытым).
        # На выходном дня как ритуала нет: там на экране весь личный бэклог, и
        # «ты закрыла все задачи на сегодня» — неправда и не достижение (Вера
        # 11.10.2026: «может быть только если я весь бэклог закрою — лучше не
        # показывать вообще»), поэтому ни поздравления, ни записи в аналитику.
        from app.services.day_win_service import sync_day_win

        day_state = await load_today_day_state(db, hide_work)
        if not is_weekend(today):
            await sync_day_win(db, today, day_state)
        await db.commit()

        # Разделяем задачи: с подзадачами и standalone
        tasks_with_subtasks = [t for t in tasks if subtasks_map.get(t.id)]
        standalone_tasks = [t for t in tasks if not subtasks_map.get(t.id)]

        from app.services.shopping_service import load_active_shopping

        bundle = await get_dashboard_day_stats(db, today, hide_work=hide_work)
        recurring_today = bundle.recurring_today
        recurring_pending = bundle.recurring_pending
        completed, total = bundle.completed, bundle.total

        # Сводка дня и взятые подзадачи — блок считается сервером, чтобы числа
        # не разъезжались с тем, что на экране.
        # Числа прогресса — из уже посчитанного bundle: полоса в сводке показывает
        # ровно тот же прогресс, что уходит в OOB-подмену.
        day_pool = await build_day_pool_context(
            db, request, today, progress=(completed, total)
        )
        taken_subtasks = await get_day_taken_subtasks(db, today, hide_work=hide_work)

        shopping_items = await load_active_shopping(db)
        # Книги, которые читаю сейчас: в блоке видно прогресс по страницам и
        # пересказы по каждой. Отложенные («не читаю») на дашборде не показываем —
        # они живут большим блоком вверху страницы «Читать».
        reading_now, _reading_paused = await books_in_progress(db)
        watching_now, _ = await books_in_progress(db, "watch")

        # Мероприятия: блок «ближайшая неделя» в правой колонке и переход
        # в календарь мероприятий. Считает сервис — тот же код, что отдаёт
        # ответы на смену статуса.
        from app.services.event_service import week_block as events_week_block

        events_week = await events_week_block(db, today)

        # Менеджеры: блок обратной связи (рендер сервером, без hx-trigger load)
        from app.services.manager_feedback_service import build_widget_context

        managers_widget = await build_widget_context(db)

        # Вес: последний замер, дельта к предыдущему и спарклайн —
        # компактный блок в правой колонке дашборда.
        weight_ctx = await load_weight_context(db)

        # Категории для формы — только задачные, финансовые не смешиваем
        cats_result = await db.execute(
            select(Category)
            .where(Category.type == 'task')
            .order_by(Category.is_global.desc(), Category.name)
        )
        categories = cats_result.scalars().all()

        calendar_events = []
        calendar_personal_events = []
        from app.services.calendar_sync_service import (
            calendar_sync_active,
            get_visible_events_grouped,
        )

        calendar_events = []
        calendar_personal_events = []
        try:
            calendar_events, calendar_personal_events = await get_visible_events_grouped(
                db, today
            )
        except Exception as exc:
            from app.utils.logger import app_logger
            app_logger.warning(f"Calendar events skipped: {exc}")

    return templates.TemplateResponse(request, "dashboard.html", {
        "request": request,
        "tasks": tasks,
        "weekend_hide_work": hide_work,
        "weekend_show_work": is_weekend(today) and show_work,
        "hidden_work_count": hidden_work_count,
        "tasks_with_subtasks": tasks_with_subtasks,
        "standalone_tasks": standalone_tasks,
        "subtasks_map": subtasks_map,
        "day_pool": day_pool,
        "taken_subtasks": taken_subtasks,
        "recurring_tasks": recurring_today,
        "recurring_pending": recurring_pending,
        "categories": categories,
        "completed": completed,
        "total": total,
        "today": today,
        "habits_data": habits_data,
        "period_data": period_data,
        "shopping_items": shopping_items,
        "reading_now": reading_now,
        "watching_now": watching_now,
        "shop_stats": {
            "total": len(shopping_items),
            "remaining": len(shopping_items),
        },
        "calendar_events": calendar_events,
        "calendar_personal_events": calendar_personal_events,
        "calendar_sync_active": calendar_sync_active(),
        "managers_widget": managers_widget,
        "weight": weight_ctx,
        "day_win": None if is_weekend(today) else day_win_view(day_state),
        **events_week,
    })


@router.get("/dashboard/today-stats", response_class=HTMLResponse)
async def dashboard_today_stats(request: Request):
    """HTMX OOB-фрагмент: счётчики «активно / закрыто сегодня»."""
    async with async_session() as db:
        return HTMLResponse(content=await append_today_stats_oob("", db, request))


@router.post("/weight", response_class=HTMLResponse)
async def add_weight(request: Request, weight: str = Form(...), day: str = Form("")):
    """Записать вес за день (по умолчанию — сегодня).

    Повторная запись за тот же день перезаписывает точку: два замера в один
    день ломают дельту и график.
    """
    from datetime import date as _date

    raw = (weight or "").replace(",", ".").replace(" ", "").strip()
    try:
        value = round(float(raw), 1)
        if not (20 <= value <= 300):
            raise ValueError
    except ValueError:
        async with async_session() as db:
            ctx = await load_weight_context(db)
        return templates.TemplateResponse(
            request, "partials/weight_block.html", {"request": request, "weight": ctx}
        )

    target = _date.fromisoformat(day) if day else date.today()
    async with async_session() as db:
        await save_weight(db, target, value)
        await db.commit()
        ctx = await load_weight_context(db)
    return templates.TemplateResponse(
        request, "partials/weight_block.html", {"request": request, "weight": ctx}
    )
