from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from datetime import date, datetime
from typing import Optional
from pydantic import BaseModel, ConfigDict, field_validator

from app.api.dependencies import get_db_session, verify_token
from app.models.task import Task, normalize_status, task_is_active
from app.models.category import Category

router = APIRouter(prefix="/api/tasks", tags=["tasks"], dependencies=[Depends(verify_token)])


class TaskResponse(BaseModel):
    """Pydantic схема для сериализации задачи"""
    model_config = ConfigDict(from_attributes=True)

    id: int
    title: str
    description: Optional[str] = None
    category_id: Optional[int]
    status: str = "новая"
    priority: str = "средний"
    due_date: Optional[date]
    deadline: Optional[date]
    created_at: Optional[datetime] = None
    completed_at: Optional[datetime]
    source: str = "web"
    parent_task_id: Optional[int]
    is_archived: bool = False
    sort_order: int = 0
    needs_review: bool = False
    message_hash: Optional[str]
    postpones: int = 0
    chronic_task: Optional[bool]
    chronic_reviewed: Optional[bool]
    tags: Optional[str] = None
    size: Optional[str] = None  # L / XL / None

    @field_validator("is_archived", "needs_review", mode="before")
    @classmethod
    def _empty_bool_means_no(cls, value):
        """Колонка может остаться незаполненной (задачи от интеграции) — читаем как «нет».

        Без этого список задач падал с 500 на первой же строке с пустым
        is_archived: bool-поле не принимает None.
        """
        return bool(value)

    @field_validator("source", "status", "priority", mode="before")
    @classmethod
    def _empty_string_means_default(cls, value, info):
        defaults = {"source": "web", "status": "новая", "priority": "средний"}
        return defaults[info.field_name] if value is None else value

    @field_validator("sort_order", "postpones", mode="before")
    @classmethod
    def _empty_int_means_zero(cls, value):
        return 0 if value is None else value


class MessageResponse(BaseModel):
    """Ответ операций без тела задачи (архивация, удаление)."""

    message: str


class TaskCreate(BaseModel):
    title: str
    parent_task_id: Optional[int] = None  # Добавлено для подзадач

    def model_post_init(self, __context):
        if not self.title.strip():
            raise ValueError("Title cannot be empty")

    description: str = ""
    category_id: Optional[int] = None
    priority: str = "средний"
    due_date: Optional[date] = None
    deadline: Optional[date] = None
    source: str = "web"
    tags: Optional[str] = None
    size: Optional[str] = None  # L / XL


class TaskUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    category_id: Optional[int] = None
    status: Optional[str] = None
    priority: Optional[str] = None
    due_date: Optional[date] = None
    deadline: Optional[date] = None
    size: Optional[str] = None  # L / XL / None (пустая строка = сброс)

    @field_validator("status", mode="before")
    @classmethod
    def _normalize_status(cls, value):
        """Чужое слово в статусе (`open`, `done`) — в словарь приложения.

        Так в базе однажды появился статус `open`: задача попала в счётчик дня,
        но пропала из списка (список фильтрует по известным статусам).
        """
        return normalize_status(value)


@router.get("", response_model=list[TaskResponse])
async def list_tasks(
    db: AsyncSession = Depends(get_db_session),
    status: Optional[str] = None,
    category_id: Optional[int] = None,
    parent_id: Optional[int] = None,  # Фильтр для подзадач
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    limit: int = Query(50, le=200),
    offset: int = 0,
):
    """Получить список задач с фильтрацией"""
    query = select(Task).where(task_is_active())

    if status:
        query = query.where(Task.status == normalize_status(status))
    if category_id:
        query = query.where(Task.category_id == category_id)
    if parent_id is not None:
        # Если parent_id=None, ищем корневые задачи. Если int — ищем детей.
        query = query.where(Task.parent_task_id == parent_id)
    if from_date:
        query = query.where(Task.due_date >= from_date)
    if to_date:
        query = query.where(Task.due_date <= to_date)

    query = query.order_by(Task.due_date.asc(), Task.sort_order.asc())
    query = query.offset(offset).limit(limit)

    result = await db.execute(query)
    return result.scalars().all()


@router.post("", response_model=TaskResponse)
async def create_task(
    task_data: TaskCreate,
    db: AsyncSession = Depends(get_db_session),
):
    """Создать задачу (в т.ч. подзадачу, если указан parent_task_id)"""
    task = Task(
        title=task_data.title,
        description=task_data.description,
        category_id=task_data.category_id,
        priority=task_data.priority,
        due_date=task_data.due_date,
        deadline=task_data.deadline,
        source=task_data.source,
        parent_task_id=task_data.parent_task_id,
        tags=task_data.tags,
        size=task_data.size,
    )
    db.add(task)
    await db.flush()
    await db.refresh(task)
    return task


@router.get("/archive", response_model=list[TaskResponse])
async def get_archive(
    db: AsyncSession = Depends(get_db_session),
    limit: int = Query(50, le=200),
    offset: int = 0,
):
    """Получить архив задач"""
    query = (
        select(Task)
        .where(Task.is_archived == True)
        .order_by(Task.completed_at.desc())
        .offset(offset)
        .limit(limit)
    )
    result = await db.execute(query)
    return result.scalars().all()


@router.get("/date/{task_date}", response_model=list[TaskResponse])
async def get_tasks_by_date(
    task_date: date,
    db: AsyncSession = Depends(get_db_session),
):
    """Получить задачи на конкретную дату.

    Закрытые в календарь не отдаём: закрытая задача навсегда остаётся со своей
    датой, и день, в котором что-то делалось, выглядел как свалка закрытых
    подзадач (их в базе сотни — они держатся у родителя для прогресса «N/M»).
    """
    query = (
        select(Task)
        .where(
            Task.due_date == task_date,
            task_is_active(),
            Task.completed_at.is_(None),
        )
        .order_by(Task.due_date.asc(), Task.sort_order.asc())
    )
    result = await db.execute(query)
    return result.scalars().all()


@router.get("/{task_id}", response_model=TaskResponse)
async def get_task(
    task_id: int,
    db: AsyncSession = Depends(get_db_session),
):
    """Получить задачу по ID"""
    result = await db.execute(select(Task).where(Task.id == task_id))
    task = result.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


@router.put("/{task_id}", response_model=TaskResponse)
async def update_task(
    task_id: int,
    task_data: TaskUpdate,
    db: AsyncSession = Depends(get_db_session),
):
    """Обновить задачу"""
    result = await db.execute(select(Task).where(Task.id == task_id))
    task = result.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    update_data = task_data.model_dump(exclude_unset=True)
    new_status = update_data.get("status")
    # Переоткрытие — это ПЕРЕХОД из закрытого статуса, а не любая передача
    # открытого. Удалённая задача (DELETE ставит архив, не трогая статус) иначе
    # возвращалась бы в списки от обычной правки с тем же статусом.
    was_completed = task.status == "выполнена"
    for key, value in update_data.items():
        setattr(task, key, value)

    if new_status is not None:
        # Перевод статуса через API обязан закрывать те же поля, что и веб-ручка.
        # Иначе «выполнена» без completed_at остаётся в знаменателе дня и при
        # этом пропадает из списка — ровно тот баг, из-за которого счётчик врал.
        if new_status == "выполнена" and not task.completed_at:
            task.completed_at = datetime.utcnow()
            task.overdue_since = None
            task.item_kind = "task"
            if task.parent_task_id:
                task.is_archived = False
            else:
                task.is_archived = True
        elif new_status != "выполнена":
            task.completed_at = None
            # Задачу вернули в работу — отсчёт просрочки начинается заново.
            task.overdue_since = None
            if was_completed:
                # Настоящее переоткрытие: снимаем архив, иначе задача со
                # статусом «новая» осталась бы невидимой (все списки идут через
                # task_is_active). Так же делает оффлайн-очередь при возврате.
                task.is_archived = False
                if task.planned_for and task.planned_for < date.today():
                    task.planned_for = None  # прошлый день — в бэклог

    await db.flush()
    await db.refresh(task)
    return task


@router.delete("/{task_id}", response_model=MessageResponse)
async def delete_task(
    task_id: int,
    db: AsyncSession = Depends(get_db_session),
):
    """Soft delete задачи (архивирование)"""
    result = await db.execute(select(Task).where(Task.id == task_id))
    task = result.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    task.is_archived = True
    task.item_kind = "task"
    await db.flush()
    return {"message": "Task archived"}


@router.post("/{task_id}/complete", response_model=TaskResponse)
async def complete_task(
    task_id: int,
    db: AsyncSession = Depends(get_db_session),
):
    """Отметить задачу выполненной (каскадно для подзадач и родителя)"""
    result = await db.execute(select(Task).where(Task.id == task_id))
    task = result.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    task.status = "выполнена"
    task.completed_at = datetime.utcnow()
    if task.parent_task_id is None:
        task.is_archived = True
        task.item_kind = "task"
    else:
        task.is_archived = False

    # 1. Если это родительская задача — закрываем всех детей
    if task.parent_task_id is None:
        children_result = await db.execute(
            select(Task).where(Task.parent_task_id == task.id, Task.status != "выполнена")
        )
        children = children_result.scalars().all()
        for child in children:
            child.status = "выполнена"
            child.completed_at = datetime.utcnow()

    # 2. Если это подзадача — только отметить выполненной, родитель не трогаем
    await db.flush()
    return task


@router.post("/{task_id}/subtasks", response_model=TaskResponse)
async def add_subtask(
    task_id: int,
    task_data: TaskCreate,
    db: AsyncSession = Depends(get_db_session),
):
    """Добавить подзадачу"""
    result = await db.execute(select(Task).where(Task.id == task_id))
    parent = result.scalar_one_or_none()
    if not parent:
        raise HTTPException(status_code=404, detail="Task not found")

    subtask = Task(
        title=task_data.title,
        description=task_data.description,
        category_id=task_data.category_id or parent.category_id,
        parent_task_id=task_id,
        source=task_data.source,
        due_date=task_data.due_date,
        deadline=task_data.deadline,
        status="новая",
    )
    db.add(subtask)
    await db.flush()
    await db.refresh(subtask)
    return subtask


@router.post("/{task_id}/archive", response_model=MessageResponse)
async def archive_task(
    task_id: int,
    db: AsyncSession = Depends(get_db_session),
):
    """Архивировать задачу"""
    result = await db.execute(select(Task).where(Task.id == task_id))
    task = result.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    task.is_archived = True
    task.item_kind = "task"
    await db.flush()
    return {"message": "Task archived"}
