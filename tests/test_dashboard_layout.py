"""Разметка дашборда и разбор задач без категории.

Вера, 24.11.2026: отметила подзадачу выполненной — страница уехала вниз к
месячному трекеру, а до трекера оставалась пустая полоса на пол-экрана.
Плюс попросила убрать плашку «Читать» из шапки на десктопе (блок чтения и так
на первом экране) и дать понятный вход в список задач, которые Джеф не разобрал.

Здесь проверяем то, что видно в готовом HTML: баланс тегов, скрытие плашки на
десктопе, обёртку левой колонки и фильтр `?filter=uncat` в бэклоге.
"""
from html.parser import HTMLParser

import pytest
from sqlalchemy import select

from app.models.category import Category
from app.models.task import Task


class _DivBalance(HTMLParser):
    """Считает вложенность div: незакрытый div ломает всю раскладку."""

    def __init__(self) -> None:
        super().__init__()
        self.depth = 0
        self.min_depth = 0
        self.max_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag == "div":
            self.depth += 1
            self.max_depth = max(self.max_depth, self.depth)

    def handle_endtag(self, tag):
        if tag == "div":
            self.depth -= 1
            self.min_depth = min(self.min_depth, self.depth)


def _balance(page: str) -> _DivBalance:
    parser = _DivBalance()
    parser.feed(page)
    return parser


@pytest.mark.asyncio
async def test_dashboard_divs_are_balanced(client):
    response = await client.get("/")
    assert response.status_code == 200

    parser = _balance(response.text)
    assert parser.depth == 0, f"незакрытых div: {parser.depth}"
    assert parser.min_depth >= 0, "лишний </div>"


@pytest.mark.asyncio
async def test_dashboard_has_left_column_wrapper(client):
    page = (await client.get("/")).text
    assert 'class="dash-left"' in page


@pytest.mark.asyncio
async def test_no_reading_shortcut_on_dashboard(client):
    """Вера 02.12.2026: плашка «Читать» с дашборда убрана совсем."""
    page = (await client.get("/")).text
    assert "reading-shortcut" not in page
    assert "dash-top-strip" not in page


async def _seed_two_tasks(db):
    category = (
        await db.execute(select(Category).where(Category.parent_id.isnot(None)))
    ).scalars().first()
    assert category is not None

    plain = Task(title="Совсем без категории", status="новая", source="web", item_kind="task")
    known = Task(
        title="Разобранная задача",
        status="новая",
        source="web",
        item_kind="task",
        category_id=category.id,
    )
    db.add_all([plain, known])
    await db.commit()
    return plain, known


@pytest.mark.asyncio
async def test_backlog_counter_links_to_uncategorized_list(client, db):
    await _seed_two_tasks(db)

    page = (await client.get("/backlog")).text
    assert 'href="/backlog?filter=uncat"' in page
    assert "Без категории" in page


@pytest.mark.asyncio
async def test_backlog_filter_shows_only_uncategorized(client, db):
    await _seed_two_tasks(db)

    page = (await client.get("/backlog?filter=uncat")).text
    assert "Совсем без категории" in page
    assert "Разобранная задача" not in page
    assert "Показаны только задачи без категории" in page
    assert 'href="/backlog"' in page


@pytest.mark.asyncio
async def test_backlog_filter_without_uncategorized_is_empty_not_broken(client, db):
    category = (
        await db.execute(select(Category).where(Category.parent_id.isnot(None)))
    ).scalars().first()
    db.add(
        Task(
            title="Только разобранная",
            status="новая",
            source="web",
            item_kind="task",
            category_id=category.id,
        )
    )
    await db.commit()

    response = await client.get("/backlog?filter=uncat")
    assert response.status_code == 200
    assert "Только разобранная" not in response.text
