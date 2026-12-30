from fastapi import APIRouter, Request, Form, HTTPException, Query, BackgroundTasks
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, Response
from sqlalchemy import select, func, delete
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession
from datetime import date, datetime, time, timedelta, timezone
from typing import List, Optional, cast
import re
import json

from app.db.database import async_session
from app.models.task import Task, normalize_status, task_is_active
from app.models.category import Category
from app.models.recurring import RecurringTask
from app.models.shopping import ShoppingItem
from app.models.report import AIReport
from app.models.finance import Transaction
from app.config import settings

from app.services.day_pool_service import take_to_day, return_to_backlog
from app.services.day_win_service import sync_day_win
from app.services.task_delete_service import delete_tasks_hard
from app.services.category_memory_service import remember_category
from app.services.jev_category_service import categorize_task_by_id

from app.web.deps import (
    templates,
    compute_period_data,
    get_categories_list,
    get_today_stats,
    get_tasks_today,
    append_today_stats_oob,
    _strip_emoji,
    _render_shopping_list,
    _shopping_stats_oob,
    _shopping_list_response,
)

router = APIRouter()


def _safe_next(value: Optional[str], fallback: str = "/") -> str:
    """Куда вернуть человека после сохранения формы.

    ``next`` приходит из адреса страницы, поэтому пропускаем только локальный
    путь: иначе параметром можно увести на чужой сайт (`//evil.com`) или в
    `javascript:`-ссылку. Пустое или подозрительное значение — дашборд, как
    было раньше.
    """
    raw = (value or "").strip()
    if not raw.startswith("/") or raw.startswith("//") or "\\" in raw or "://" in raw:
        return fallback
    return raw


def _parse_ddmm(value: str) -> tuple[int, int]:
    """Парсит ДД.ММ или DDMM (например 06.06 или 0606)."""
    raw = (value or "").strip()
    if "." in raw:
        day_str, month_str = raw.split(".", 1)
    elif len(raw) == 4 and raw.isdigit():
        day_str, month_str = raw[:2], raw[2:]
    else:
        raise ValueError("invalid date format")
    day, month = int(day_str), int(month_str)
    if not (1 <= day <= 31 and 1 <= month <= 12):
        raise ValueError("invalid date values")
    return day, month


def _parse_due_date_form(value: str) -> Optional[date]:
    """Парсит дату из формы: пусто, ISO (YYYY-MM-DD) или ДД.ММ / DDMM."""
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
            return date.fromisoformat(raw)
        day, month = _parse_ddmm(raw)
        today = date.today()
        return date(today.year, month, day)
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail="Неверный формат даты (ДД.ММ)") from exc

from app.services.ai_service import ai_service
from app.services.postpones_service import apply_manual_plan



@router.get("/tasks/strategy-2027", response_class=HTMLResponse)
async def strategy_2027(request: Request):
    return templates.TemplateResponse(request, "strategy27.html", {}, headers={"Cache-Control": "private, no-store"})

@router.get("/tasks", response_class=HTMLResponse)
async def tasks_page(request: Request, status: Optional[str] = None):
    """Все задачи"""
    async with async_session() as db:
        filters = [task_is_active(), Task.due_date != None]
        if status:
            filters.append(Task.status == status)
        else:
            # Закрытое не «мелькает» в списке: место закрытой задачи — Архив.
            # Явный фильтр по статусу остаётся рабочим — можно посмотреть
            # «выполнена» осознанно.
            filters.append(Task.completed_at.is_(None))
        result = await db.execute(
            select(Task)
            .options(selectinload(Task.category))
            .where(*filters)
            .order_by(Task.due_date.asc())
        )
        tasks = result.scalars().all()
        categories = await get_categories_list()

    return templates.TemplateResponse(request, "tasks.html", {
        "request": request,
        "tasks": tasks,
        "categories": categories,
        "total": len(tasks),
        "status_filter": status,
        "category_id_filter": None,
        "from_date_filter": None,
        "to_date_filter": None,
        "has_prev": False,
        "has_next": False,
        "prev_offset": 0,
        "next_offset": 0,
    })


# ---- Web CRUD form-data (перед {task_id} роутами!) ----

@router.delete("/tasks/{task_id}/subtask", response_class=HTMLResponse)
async def delete_subtask(request: Request, task_id: int, ctx: str = Query("day")):
    """Удалить подзадачу и вернуть обновленный список.

    ``ctx`` едет в query (``?ctx=backlog``) потому что кнопка удаления живёт в
    кнопке без формы и тела запроса: без него ряд, оставшийся после удаления,
    терял бэклоговые действия «⋯» и «взять на день».
    """
    async with async_session() as db:
        result = await db.execute(select(Task).where(Task.id == task_id))
        task = result.scalar_one_or_none()
        
        if task:
            parent_id = task.parent_task_id
            await delete_tasks_hard(db, task)
            await db.commit()

            subtasks_result = await db.execute(
                select(Task).where(Task.parent_task_id == parent_id).order_by(Task.created_at.asc())
            )
            subtasks = subtasks_result.scalars().all()

            return templates.TemplateResponse(request, "partials/subtasks.html", {
                "request": request,
                "subtasks": subtasks,
                "parent_id": parent_id,
                "today": date.today(),
                "subtask_context": "backlog" if ctx == "backlog" else "day",
            })
            
    return HTMLResponse("Ошибка удаления")


@router.post("/tasks/web/create", response_class=HTMLResponse)
async def task_web_create(
    request: Request,
    background_tasks: BackgroundTasks,
    title: str = Form(...),
    description: str = Form(""),
    category_id: str = Form(""),
    category_name: str = Form(""),  # Новое поле для имени подкатегории
    priority: str = Form("средний"),
    due_date: str = Form(""),
    deadline: str = Form(""),
    status: str = Form("новая"),
    is_milestone: bool = Form(False),
    impact_notes: str = Form(""),
    size: str = Form(""),
    where: str = Form("backlog"),
):
    """Web: создать задачу из формы (form-data)"""
    async with async_session() as db:
        final_cat_id = None

        # 1. Если передан ID категории
        if category_id:
            final_cat_id = int(category_id)
        # 2. Если передано имя (например, "Созвоны" из модалки)
        elif category_name:
            # Ищем подкатегорию по имени
            cat_res = await db.execute(
                select(Category).where(Category.name == category_name)
            )
            cat = cat_res.scalar_one_or_none()
            if cat:
                final_cat_id = cat.id

        task = Task(
            title=title,
            description=description,
            category_id=final_cat_id,
            priority=priority,
            due_date=_parse_due_date_form(due_date),
            deadline=_parse_due_date_form(deadline),
            status=normalize_status(status) or "новая",
            is_milestone=is_milestone,
            impact_notes=impact_notes,
            size=size if size in ("L", "XL") else None,
            # Выбор «Сегодня» в форме кладёт задачу сразу в день (planned_for),
            # «В бэклог» — оставляет ждать. Даты выполнения в форме нет, поэтому
            # это единственный способ завести задачу в день руками.
            planned_for=date.today() if where == "today" else None,
            source="web",
        )
        db.add(task)
        await db.commit()
        await db.refresh(task)
        # Полная форма тоже умеет создавать задачу без категории — фон ставим
        # и здесь, иначе «новые задачи» категоризуются только из быстрых форм.
        if final_cat_id is None:
            background_tasks.add_task(categorize_task_by_id, task.id)

    # Редирект на дашборд
    from fastapi.responses import RedirectResponse
    return RedirectResponse(url="/", status_code=303)


@router.post("/tasks/web/{task_id}/edit", response_class=HTMLResponse)
async def task_web_edit(
    request: Request,
    task_id: int,
    title: str = Form(...),
    # Поля, которых нет в форме, приходят как None и НЕ трогаются. Иначе каждое
    # сохранение из формы сбрасывало приоритет на «средний», статус на «новую»
    # и стирало описание с заметками — просто потому, что форма их не содержит.
    description: str = Form(None),
    category_id: str = Form(None),
    priority: str = Form(None),
    due_date: str = Form(None),
    deadline: str = Form(None),
    status: str = Form(None),
    is_milestone: bool = Form(None),
    impact_notes: str = Form(None),
    size: str = Form(None),
    where: str = Form(None),
    next: str = Form(None),
):
    """Web: редактировать задачу из формы (form-data)"""
    async with async_session() as db:
        result = await db.execute(select(Task).where(Task.id == task_id))
        task = result.scalar_one_or_none()
        if not task:
            return HTMLResponse(status_code=404, content="Задача не найдена")

        task.title = title
        if description is not None:
            task.description = description
        if category_id is not None:
            previous_category_id = cast("Optional[int]", task.category_id)
            task.category_id = int(category_id) if category_id else None
            # Регулярная задача: категорию запоминаем в шаблоне, иначе следующее
            # вхождение снова родится «без категории» и вернётся в ревью.
            await remember_category(db, task, previous_category_id)
        if priority is not None:
            task.priority = priority
        if due_date is not None:
            task.due_date = _parse_due_date_form(due_date)
        if deadline is not None:
            task.deadline = _parse_due_date_form(deadline)
        if is_milestone is not None:
            task.is_milestone = is_milestone
        if impact_notes is not None:
            task.impact_notes = impact_notes
        if size is not None:
            task.size = size if size in ("L", "XL") else None
        if where is not None:
            # Перевод между днём и бэклогом из формы редактирования.
            task.planned_for = date.today() if where == "today" else None

        if status is not None:
            # Форму можно прислать руками: чужое слово (`open`, `done`) — в
            # словарь приложения, иначе задача выпадет из списков дня и бэклога.
            status = normalize_status(status) or "новая"
            # Переоткрытие — это переход из закрытого статуса. Иначе правка
            # удалённой задачи (DELETE ставит архив, не трогая статус) вернула
            # бы её в списки.
            was_completed = task.status == "выполнена"
            task.status = status
            if status == "выполнена" and not task.completed_at:
                task.completed_at = datetime.utcnow()
                task.is_archived = True
                task.item_kind = "task"
                task.overdue_since = None
            elif status != "выполнена":
                task.completed_at = None
                # Задачу вернули в работу — отсчёт просрочки начинается заново.
                task.overdue_since = None
                if was_completed:
                    # Закрытие ставит архив, поэтому настоящее переоткрытие его
                    # снимает: иначе задача со статусом «новая» осталась бы
                    # невидимой.
                    task.is_archived = False
        await db.commit()

    # Возвращаем туда, откуда пришли: из бэклога (с его фильтром) — в бэклог,
    # а не на дашборд. Без `next` — прежнее поведение, дашборд.
    return RedirectResponse(url=_safe_next(next), status_code=303)


# ---- Подзадачи (Subtasks) ----

@router.get("/tasks/{task_id}/subtasks", response_class=HTMLResponse)
async def get_subtasks_htmx(request: Request, task_id: int, ctx: str = Query("day")):
    """HTMX: загрузить список подзадач для родителя"""
    async with async_session() as db:
        result = await db.execute(
            select(Task).where(Task.parent_task_id == task_id).order_by(Task.created_at.asc())
        )
        subtasks = result.scalars().all()

    return templates.TemplateResponse(request, "partials/subtasks.html", {
        "request": request,
        "subtasks": subtasks,
        "parent_id": task_id,
        "subtask_context": "backlog" if ctx == "backlog" else "day",
    })


@router.post("/tasks/{task_id}/subtasks", response_class=HTMLResponse)
async def create_subtask_htmx(
    request: Request,
    task_id: int,
    title: str = Form(...),
    deadline: str = Form(""),
    subtask_context: str = Form("day"),
):
    """HTMX: создать подзадачу с опциональным дедлайном (DL).

    Контекст («день» или «бэклог») приходит скрытым полем формы: от него зависит
    набор действий у строки — «взять на день» и «⋯» есть только в бэклоге.
    """
    async with async_session() as db:
        parsed_dl = _parse_due_date_form(deadline) if deadline.strip() else None
        subtask = Task(
            title=title,
            parent_task_id=task_id,
            source="web",
            status="новая",
            deadline=parsed_dl,
        )
        db.add(subtask)
        await db.commit()
        await _sync_parent(db, task_id)

        # Вернуть обновленный список
        result = await db.execute(
            select(Task).where(Task.parent_task_id == task_id).order_by(Task.created_at.asc())
        )
        subtasks = result.scalars().all()

    return templates.TemplateResponse(request, "partials/subtasks.html", {
        "request": request,
        "subtasks": subtasks,
        "parent_id": task_id,
        "today": date.today(),
        "subtask_context": "backlog" if subtask_context == "backlog" else "day",
    })


@router.get("/tasks/new", response_class=HTMLResponse)
async def task_form_page(request: Request):
    """Форма создания задачи"""
    categories = await get_categories_list()

    return templates.TemplateResponse(request, "task_form.html", {
        "request": request,
        "categories": categories,
        "task": None,
        "today": date.today(),
    })


@router.get("/tasks/{task_id}/edit", response_class=HTMLResponse)
async def task_edit_page(request: Request, task_id: int, next: str = ""):
    """Форма редактирования задачи.

    ``next`` — адрес страницы, с которой открыли форму. Он уезжает в скрытое
    поле и возвращает человека туда же после сохранения: правка карточки из
    бэклога не должна выбрасывать на дашборд.
    """
    async with async_session() as db:
        result = await db.execute(select(Task).where(Task.id == task_id))
        task = result.scalar_one_or_none()
        if not task:
            raise HTTPException(status_code=404, detail="Задача не найдена")

        categories = await get_categories_list()

    return templates.TemplateResponse(request, "task_form.html", {
        "request": request,
        "categories": categories,
        "task": task,
        "today": date.today(),
        "next_url": _safe_next(next),
    })



@router.get("/tasks/list", response_class=HTMLResponse)
async def tasks_list_htmx(request: Request):
    """HTMX: список задач на сегодня (те же фильтры, что на дашборде)"""
    async with async_session() as db:
        return HTMLResponse(content=await get_tasks_today(db, request))


@router.post("/tasks/create", response_class=HTMLResponse)
async def task_create_htmx(
    request: Request,
    background_tasks: BackgroundTasks,
    title: str = Form(...),
    category_id: str = Form(None),
    where: str = Form("today"),
):
    """HTMX: быстрое создание задачи — в день или в бэклог.

    Куда именно, решает выпадашка после Enter: «Сегодня» — задача сразу в дне,
    «В бэклог» — ждёт в бэклоге, пока её возьмут руками.
    """
    today = date.today()
    to_backlog = where == "backlog"
    
    # Парсинг времени из заголовка (например, "12:00 Задача")
    due_time = None
    time_match = re.match(r'^(\d{1,2}:\d{2})\s+(.*)$', title)
    if time_match:
        try:
            time_str = time_match.group(1)
            title = time_match.group(2)
            # Приводим к формату ЧЧ:ММ (добавляем 0 если надо)
            if len(time_str.split(':')[0]) == 1:
                time_str = '0' + time_str
            due_time = time.fromisoformat(time_str)
        except ValueError:
            pass

    async with async_session() as db:
        # Категория ставится только при явном выборе. Без выбора её подбирает
        # Jev ПОСЛЕ ответа страницы (BackgroundTasks): синхронная категоризация
        # раньше тормозила создание задачи до 25 секунд, а без неё задача висела
        # в личной половине бэклога. Пока Jev не ответил, половину бэклога
        # решает правило рабочего окна (deps.uncategorized_in_work_time).
        final_category_id = int(category_id) if (category_id and category_id.isdigit()) else None

        task = Task(
            title=title,
            category_id=final_category_id,
            due_date=None,
            planned_for=None if to_backlog else today,
            due_time=due_time,
            source="web",
            status="новая",
        )
        db.add(task)
        await db.commit()
        await db.refresh(task)

        if final_category_id is None:
            background_tasks.add_task(categorize_task_by_id, task.id)

        return HTMLResponse(content=await get_tasks_today(db, request))




async def _hide_root_task_oob(db: AsyncSession, task_id: int, request=None) -> str:
    """HTMX: скрыть карточку root-задачи + обновить stats OOB."""
    hide = f'<div id="task-{task_id}" hx-swap-oob="true"></div>'
    return await append_today_stats_oob(hide, db, request)


async def _sync_parent(db: AsyncSession, parent_id: int):
    subs_res = await db.execute(
        select(Task).where(Task.parent_task_id == parent_id, task_is_active())
    )
    subs = subs_res.scalars().all()
    if not subs:
        return
    parent_res = await db.execute(select(Task).where(Task.id == parent_id))
    parent = parent_res.scalar_one_or_none()
    if not parent:
        return
    active = [s for s in subs if s.status != "выполнена"]
    if not active:
        parent.status = "выполнена"
        parent.completed_at = datetime.utcnow()
        parent.is_archived = True
    await db.commit()


async def _complete_subtask_impl(db: AsyncSession, subtask: Task) -> None:
    """Закрыть подзадачу — остаётся в списке зачёркнутой."""
    subtask.status = "выполнена"
    subtask.completed_at = datetime.now(timezone.utc)
    subtask.is_archived = False
    subtask.overdue_since = None  # закрытая задача больше не «тянется»
    if subtask.parent_task_id:
        await _sync_parent(db, subtask.parent_task_id)


@router.post("/tasks/{task_id}/complete-subtask", response_class=HTMLResponse)
async def complete_subtask_htmx(request: Request, task_id: int):
    """HTMX: отметить подзадачу выполненной (strike-through, без архивации)."""
    async with async_session() as db:
        result = await db.execute(select(Task).where(Task.id == task_id))
        subtask = result.scalar_one_or_none()
        if not subtask or not subtask.parent_task_id:
            raise HTTPException(status_code=404, detail="Subtask not found")

        await _complete_subtask_impl(db, subtask)
        await db.commit()

        # Подзадача могла быть последним незакрытым куском дня — тогда день
        # закрылся именно сейчас, и память о нём пишем сразу.
        await sync_day_win(db, date.today())
        await db.commit()

        row = templates.get_template("partials/subtask_row.html").render({
            "request": request,
            "sub": subtask,
            "parent_id": subtask.parent_task_id,
            "today": date.today(),
        })
        return HTMLResponse(content=await append_today_stats_oob(row, db, request))


@router.post("/tasks/{task_id}/backlog", response_class=HTMLResponse)
async def task_to_backlog(request: Request, task_id: int):
    """HTMX: вернуть задачу из дня в бэклог (крестик в карточке дня).

    Переносы не обнуляем: счётчик означает «сколько раз брал и не доделал» —
    именно по нему видно хронические задачи.
    """
    async with async_session() as db:
        result = await db.execute(select(Task).where(Task.id == task_id))
        task = result.scalar_one_or_none()
        if task:
            await return_to_backlog(db, task)
            await db.commit()
            await sync_day_win(db, date.today())
            await db.commit()
            return HTMLResponse(content=await get_tasks_today(db, request))
    raise HTTPException(status_code=404, detail="Задача не найдена")


@router.post("/tasks/{task_id}/day-complete-subtask", response_class=HTMLResponse)
async def day_complete_subtask_htmx(request: Request, task_id: int):
    """HTMX: закрыть взятую на день подзадачу прямо в списке дня.

    Отдельный вход от ``/complete-subtask``: там ответ — одна строка внутри
    карточки родителя, а здесь строка живёт в списке дня, поэтому надо
    перерисовать день целиком.
    """
    async with async_session() as db:
        result = await db.execute(select(Task).where(Task.id == task_id))
        subtask = result.scalar_one_or_none()
        if not subtask or not subtask.parent_task_id:
            raise HTTPException(status_code=404, detail="Subtask not found")

        await _complete_subtask_impl(db, subtask)
        await db.commit()
        await sync_day_win(db, date.today())
        await db.commit()
        return HTMLResponse(content=await get_tasks_today(db, request))


@router.post("/tasks/{task_id}/complete", response_class=HTMLResponse)
async def complete_task(request: Request, task_id: int):
    """Отметить задачу выполненной"""
    async with async_session() as db:
        result = await db.execute(select(Task).where(Task.id == task_id))
        task = result.scalar_one_or_none()
        if task:
            if task.parent_task_id:
                await _complete_subtask_impl(db, task)
                await db.commit()
                row = templates.get_template("partials/subtask_row.html").render({
                    "request": request,
                    "sub": task,
                    "parent_id": task.parent_task_id,
                    "today": date.today(),
                })
                return HTMLResponse(content=await append_today_stats_oob(row, db, request))

            # В новой механике «в бэклоге» — это не взятое на день; по дате
            # больше нельзя судить, потому что дат у задач нет.
            is_backlog = task.planned_for is None
            task.status = "выполнена"
            task.completed_at = datetime.utcnow()
            task.overdue_since = None  # закрытая задача больше не «тянется»
            if task.parent_task_id is None:
                task.is_archived = True
                task.item_kind = "task"
                children_result = await db.execute(
                    select(Task).where(
                        Task.parent_task_id == task.id,
                        Task.status != "выполнена",
                    )
                )
                for child in children_result.scalars().all():
                    child.status = "выполнена"
                    child.completed_at = datetime.utcnow()
                    child.is_archived = False
                    child.overdue_since = None  # закрытые дети тоже больше не «тянутся»
            await db.commit()

            # Могла закрыться последняя задача дня: пишем память о дне сразу, а не
            # ждём ночной зачистки — «мы запомнили этот день» обязано быть правдой
            # в ту же минуту (запись нужна и аналитике, не только карточке).
            await sync_day_win(db, date.today())
            await db.commit()

            if is_backlog:
                return HTMLResponse(content="✅ выполнено")

            return HTMLResponse(content=await _hide_root_task_oob(db, task.id, request))
    raise HTTPException(status_code=404, detail="Задача не найдена")


@router.delete("/tasks/{task_id}", response_class=HTMLResponse)
async def delete_task(request: Request, task_id: int):
    """Удалить задачу (soft delete)"""
    async with async_session() as db:
        result = await db.execute(select(Task).where(Task.id == task_id))
        task = result.scalar_one_or_none()
        if task:
            task.is_archived = True
            task.item_kind = "task"
            await db.commit()

            target = request.headers.get("HX-Target", "")
            if target.startswith("task-"):
                return HTMLResponse(content=await _hide_root_task_oob(db, task.id, request))

            return HTMLResponse(content=await get_tasks_today(db, request))
    raise HTTPException(status_code=404, detail="Задача не найдена")


@router.post("/tasks/{task_id}/plan", response_class=HTMLResponse)
async def plan_task(request: Request, task_id: int, due_date: str = Form(None)):
    """Запланировать задачу на дату"""
    from datetime import date
    async with async_session() as db:
        result = await db.execute(select(Task).where(Task.id == task_id))
        task = result.scalar_one_or_none()
        if not task:
            raise HTTPException(status_code=404, detail="Задача не найдена")

        try:
            today = date.today()
            old_due = task.due_date
            if due_date:
                day, month = _parse_ddmm(due_date)
                new_due = date(today.year, month, day)
            else:
                new_due = today

            apply_manual_plan(task, old_due, new_due)
            task.due_date = new_due
            task.status = "новая"
            await db.commit()

            target = request.headers.get("HX-Target", "")
            if target.startswith("task-"):
                return HTMLResponse(content=f"📅 {task.due_date.strftime('%d.%m')}")

            return HTMLResponse(content=await get_tasks_today(db, request))
        except:
            raise HTTPException(status_code=400, detail="Неверный формат даты (ДД.ММ)")


@router.post("/tasks/{task_id}/deadline", response_class=HTMLResponse)
async def set_task_deadline(request: Request, task_id: int, deadline: str = Form("")):
    """Установить дедлайн (DL) — отдельно от даты выполнения."""
    async with async_session() as db:
        result = await db.execute(select(Task).where(Task.id == task_id))
        task = result.scalar_one_or_none()
        if not task:
            raise HTTPException(status_code=404, detail="Задача не найдена")
        try:
            task.deadline = _parse_due_date_form(deadline) if deadline.strip() else None
            await db.commit()

            if task.parent_task_id:
                row = templates.get_template("partials/subtask_row.html").render({
                    "request": request,
                    "sub": task,
                    "parent_id": task.parent_task_id,
                    "today": date.today(),
                })
                return HTMLResponse(content=row)

            return HTMLResponse(content=await get_tasks_today(db, request))
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Неверный формат даты (ДД.ММ)") from exc

from app.web.routes.focus27 import router as focus27_router
router.include_router(focus27_router)
