"""Описание задачи видно из планера целиком и правится из формы.

Сценарий Веры (03.12.2026): в описание задачи записали контекст и ссылки на
артефакты (1049 символов), а в интерфейсе выводилась одна обрезанная строка
`truncate max-w-xs` — дальше ~30 символов текст был недоступен, ссылки не
кликались. Поле описания из формы правки тоже убрали, так что дописать или
поправить текст было нечем.

Проверяем: в списках описание выводится (двумя строками) и раскрывается
целиком, ссылки внутри кликабельные, короткое описание выводится без
переключателя, форма правки показывает поле и сохраняет его.
"""
from datetime import date, datetime

import pytest
from sqlalchemy import select

from app.models.task import Task

LONG_DESCRIPTION = (
    "Артефакты и контекст: бриф от клиента https://disk.yandex.ru/d/abc123, "
    "смета в таблице https://docs.google.com/spreadsheets/d/xyz/edit — "
    "сверить часы с подрядчиком до пятницы, иначе не успеваем к демо. "
    "Созвон с Ларой в 15:00, вопросы собраны в заметке."
)

SHORT_DESCRIPTION = "Позвонить Ларе, обсудить смету"


async def _make_task(db, title: str = "Задача с описанием", description: str = "") -> Task:
    task = Task(
        title=title,
        description=description,
        status="новая",
        priority="средний",
        source="web",
        item_kind="task",
        # Страница «Все задачи» показывает только задачи с датой: без неё
        # задача живёт в бэклоге и в этом списке не появляется.
        due_date=date.today(),
        created_at=datetime.utcnow(),
    )
    db.add(task)
    await db.commit()
    await db.refresh(task)
    return task


@pytest.mark.asyncio
async def test_tasks_page_shows_long_description_expandable(client, db):
    task = await _make_task(db, description=LONG_DESCRIPTION)

    body = (await client.get("/tasks")).text

    # Длинное описание: две строки + переключатель, а не одна обрезанная строка.
    assert 'class="tdesc"' in body
    assert "весь текст" in body
    assert "свернуть" in body
    assert "truncate max-w-xs" not in body
    # Начало и конец текста доходят до страницы целиком.
    assert "Артефакты и контекст" in body
    assert "вопросы собраны в заметке" in body


@pytest.mark.asyncio
async def test_links_inside_description_are_clickable(client, db):
    await _make_task(db, description=LONG_DESCRIPTION)

    body = (await client.get("/tasks")).text

    assert 'href="https://disk.yandex.ru/d/abc123"' in body
    assert 'href="https://docs.google.com/spreadsheets/d/xyz/edit"' in body
    assert 'target="_blank"' in body


@pytest.mark.asyncio
async def test_short_description_has_no_toggle(client, db):
    await _make_task(db, description=SHORT_DESCRIPTION)

    body = (await client.get("/tasks")).text

    assert SHORT_DESCRIPTION in body
    assert 'class="tdesc"' not in body
    assert "весь текст" not in body


@pytest.mark.asyncio
async def test_description_is_escaped(client, db):
    await _make_task(db, description="<script>alert(1)</script> и ещё немного текста")

    body = (await client.get("/tasks")).text

    assert "<script>alert(1)</script>" not in body
    assert "&lt;script&gt;" in body


@pytest.mark.asyncio
async def test_backlog_row_shows_description(client, db):
    await _make_task(db, description=LONG_DESCRIPTION)

    body = (await client.get("/backlog")).text

    assert "весь текст" in body
    assert 'href="https://disk.yandex.ru/d/abc123"' in body


@pytest.mark.asyncio
async def test_edit_form_returns_description_field(client, db):
    task = await _make_task(db, description=LONG_DESCRIPTION)

    body = (await client.get(f"/tasks/{task.id}/edit")).text

    assert 'name="description"' in body
    assert "Артефакты и контекст" in body
    assert "вопросы собраны в заметке" in body


@pytest.mark.asyncio
async def test_edit_form_saves_description(client, db):
    task = await _make_task(db, description="старое")

    response = await client.post(
        f"/tasks/web/{task.id}/edit",
        data={"title": task.title, "description": LONG_DESCRIPTION, "category_id": ""},
        follow_redirects=False,
    )

    assert response.status_code == 303
    await db.refresh(task)
    assert task.description == LONG_DESCRIPTION


@pytest.mark.asyncio
async def test_create_form_saves_description(client, db):
    response = await client.post(
        "/tasks/web/create",
        data={
            "title": "Новая задача с контекстом",
            "description": LONG_DESCRIPTION,
            "where": "backlog",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    stored = (
        await db.execute(select(Task).where(Task.title == "Новая задача с контекстом"))
    ).scalar_one()
    assert stored.description == LONG_DESCRIPTION


@pytest.mark.asyncio
async def test_dashboard_card_shows_description(client, db):
    """Карточка задачи дня на дашборде (task_card.html) тоже несёт описание."""
    task = Task(
        title="Задача в дне",
        description=LONG_DESCRIPTION,
        status="новая",
        priority="средний",
        source="web",
        item_kind="task",
        planned_for=date.today(),
        created_at=datetime.utcnow(),
    )
    db.add(task)
    await db.commit()

    body = (await client.get("/")).text

    assert 'class="tdesc"' in body
    assert "весь текст" in body
    assert 'href="https://disk.yandex.ru/d/abc123"' in body
