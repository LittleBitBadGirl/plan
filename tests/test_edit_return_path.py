"""Правка карточки возвращает на ту страницу, откуда её открыли.

Сценарий Веры (01.12.2026): в бэклоге у задач без категории янтарная метка
«без категории» ведёт в форму правки — там выбирается категория. После
сохранения человека выбрасывало на дашборд: приходилось заново открывать
бэклог и искать, на чём остановился. Теперь форма несёт в себе адрес
страницы-источника и возвращает туда же (вместе с фильтром).

Проверяем три вещи: ссылка из бэклога несёт адрес возврата, форма кладёт его
в скрытое поле, сохранение ведёт обратно. И что параметром нельзя увести на
чужой сайт.
"""
from datetime import datetime

import pytest
from sqlalchemy import select

from app.models.category import Category
from app.models.task import Task


async def _make_task(db, title: str = "Задача без категории", category_id=None) -> Task:
    task = Task(
        title=title,
        category_id=category_id,
        status="новая",
        source="web",
        item_kind="task",
        created_at=datetime.utcnow(),
    )
    db.add(task)
    await db.commit()
    return task


async def _any_leaf_category_id(db) -> int:
    """Лист дерева задач — та категория, которую реально можно поставить."""
    result = await db.execute(
        select(Category.id).where(Category.type == "task", Category.parent_id.isnot(None)).limit(1)
    )
    return result.scalar_one()


@pytest.mark.asyncio
async def test_badge_edit_link_keeps_backlog_with_filter(client, db):
    task = await _make_task(db)

    page = (await client.get("/backlog?filter=uncat")).text

    # urlencode оставляет «/» как есть, а «?» и «=» кодирует — так адрес
    # возврата не превращается в лишний query-параметр формы.
    link = f"/tasks/{task.id}/edit?next=/backlog%3Ffilter%3Duncat"
    assert link in page
    # Обе точки входа в форму — янтарная метка и пункт «Редактировать» в «⋯» —
    # должны помнить страницу, а не только метка.
    assert page.count(link) == 2


@pytest.mark.asyncio
async def test_edit_form_carries_next_hidden_field(client, db):
    task = await _make_task(db)

    response = await client.get(f"/tasks/{task.id}/edit", params={"next": "/backlog"})

    assert response.status_code == 200
    body = response.text
    assert 'name="next" value="/backlog"' in body
    # «Назад» и «Отмена» ведут туда же, а не на дашборд.
    assert 'href="/backlog"' in body
    assert "← Назад" in body
    assert "← Назад к дашборду" not in body


@pytest.mark.asyncio
async def test_save_returns_to_backlog_with_filter(client, db):
    task = await _make_task(db)

    response = await client.post(
        f"/tasks/web/{task.id}/edit",
        data={"title": "Задача без категории", "category_id": "", "next": "/backlog?filter=uncat"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/backlog?filter=uncat"


@pytest.mark.asyncio
async def test_save_still_returns_to_dashboard_without_next(client, db):
    task = await _make_task(db)

    response = await client.post(
        f"/tasks/web/{task.id}/edit",
        data={"title": "Задача без категории", "category_id": ""},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_next",
    ["//evil.com", "http://evil.com/x", "javascript:alert(1)", "\\\\evil.com", "backlog"],
)
async def test_next_cannot_redirect_off_site(client, db, bad_next):
    task = await _make_task(db)

    response = await client.post(
        f"/tasks/web/{task.id}/edit",
        data={"title": "Задача без категории", "category_id": "", "next": bad_next},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/"


@pytest.mark.asyncio
async def test_htmx_rerender_keeps_backlog_next(client, db):
    """Список, перерисованный htmx-действием, тоже помнит страницу.

    У htmx-ответа request.url — адрес ЧАСТИЧНОГО запроса, поэтому адрес
    возврата берётся из заголовка HX-Current-URL. Иначе метка, обновлённая
    после «взять на день», вела бы в `/backlog/1/plan-today`.
    """
    task = await _make_task(db, "Задача для перерисовки")

    response = await client.post(
        f"/backlog/{task.id}/plan-date",
        data={"planned_for": ""},
        headers={"HX-Current-URL": "http://test/backlog?filter=uncat"},
    )

    assert response.status_code == 200
    assert f"/tasks/{task.id}/edit?next=/backlog%3Ffilter%3Duncat" in response.text


@pytest.mark.asyncio
async def test_htmx_rerender_without_header_falls_back_to_dashboard(client, db):
    """Частичный ответ без HX-Current-URL не подставляет в next адрес действия.

    Если htmx-заголовка нет, request.url — это адрес POST-роута
    (`/backlog/1/plan-date`). Возврат туда после сохранения дал бы 405,
    поэтому без заголовка считаем источником дашборд.
    """
    task = await _make_task(db, "Задача без заголовка")

    response = await client.post(
        f"/backlog/{task.id}/plan-date",
        data={"planned_for": ""},
    )

    assert response.status_code == 200
    # Адрес действия не должен утечь в next — иначе сохранение вернёт на POST-роут.
    assert f"next=/backlog/{task.id}/plan-date" not in response.text
    assert f'/tasks/{task.id}/edit?next=/"' in response.text


@pytest.mark.asyncio
async def test_category_saved_and_task_leaves_uncat_list(client, db):
    """Полный сценарий: метка → форма → категория → снова бэклог, задачи в списке нет."""
    task = await _make_task(db, "Разобрать смету")
    category_id = await _any_leaf_category_id(db)

    response = await client.post(
        f"/tasks/web/{task.id}/edit",
        data={"title": "Разобрать смету", "category_id": str(category_id), "next": "/backlog?filter=uncat"},
        follow_redirects=False,
    )
    assert response.headers["location"] == "/backlog?filter=uncat"

    saved = await db.get(Task, task.id)
    await db.refresh(saved)
    assert saved.category_id == category_id

    page = (await client.get("/backlog?filter=uncat")).text
    assert "Разобрать смету" not in page
