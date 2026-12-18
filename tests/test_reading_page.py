"""Страница «Читать»: полки категорий, карточки и фильтры."""

import pytest

from app.models.shopping import ShoppingItem


@pytest.mark.asyncio
async def test_reading_page_renders_shelves_and_filter_chips(client, db):
    db.add(ShoppingItem(title="Бизнес по-русски", item_kind="reading", reading_status="reading"))
    db.add(ShoppingItem(title="Русская модель управления", item_kind="reading"))
    await db.commit()

    resp = await client.get("/reading")
    assert resp.status_code == 200
    html = resp.text

    # обе книги на месте, добавление, фильтры и попап «подробнее» тоже
    assert "Бизнес по-русски" in html
    assert "Русская модель управления" in html
    assert 'hx-post="/api/reading/create"' in html
    assert 'id="reading-list"' in html
    assert 'id="reading-filters"' in html
    assert 'id="reading-popup-overlay"' in html
    # на странице есть категории чтения и полка для записей без категории
    assert "Менеджмент и команда" in html
    assert "без категории" in html
    assert "readings" not in html  # старых надписей дашборда нет


@pytest.mark.asyncio
async def test_reading_page_shows_pdf_viewer_for_pdf_links(client, db):
    db.add(
        ShoppingItem(
            title="http://example.com/book.pdf",
            item_kind="reading",
            reading_status="reading",
        )
    )
    await db.commit()

    html = (await client.get("/reading")).text
    assert "читать здесь" in html
    assert "reading-pdf__frame" in html or "reading-pdf__box" in html


@pytest.mark.asyncio
async def test_reading_jump_outside_filter_and_first_page(client, db):
    book = ShoppingItem(title="Якорь", item_kind="reading", reading_status="reading")
    db.add_all([book, ShoppingItem(title="Атлас", item_kind="reading")])
    await db.commit()
    url = f"/reading?focus={book.id}#reading-{book.id}"
    hidden = (await client.get('/reading?status=arch')).text
    assert f'href="{url}"' in hidden
    assert f'id="reading-{book.id}"' not in hidden
    page = await client.get(f'/reading?sort=title&limit=1&focus={book.id}')
    assert page.text.count(f'id="reading-{book.id}"') == 1


@pytest.mark.asyncio
async def test_all_retellings_for_one_book(client, db):
    from app.models.retelling import Retelling, RetellingThought

    book = ShoppingItem(title="Книга", item_kind="reading", reading_status="reading")
    other = ShoppingItem(title="Другая", item_kind="reading")
    db.add_all([book, other])
    await db.flush()
    db.add_all([
        Retelling(book_item_id=book.id, recorded_at="2026-10-01 14:10",
                  summary="Первый пересказ", notes="Заметка", transcript="<b>Текст</b>",
                  thoughts=[RetellingThought(position=2, thought="Вторая мысль"),
                            RetellingThought(position=1, thought="Первая мысль", quote="Цитата")]),
        Retelling(book_item_id=book.id, recorded_at="2026-10-02 12:00", transcript="Вторая запись"),
        Retelling(book_item_id=other.id, recorded_at="2026-10-03 10:00", summary="Чужой пересказ"),
    ])
    await db.commit()
    url = f"/reading/{book.id}/retellings"
    for path in ("/", "/reading", "/reading/list"):
        assert f'href="{url}"' in (await client.get(path)).text
    html = (await client.get(url)).text
    assert html.index("Вторая запись") < html.index("Первый пересказ")
    assert html.index("Первая мысль") < html.index("Вторая мысль")
    assert "Чужой пересказ" not in html
    assert "01.10.2026 14:10" in html and "&lt;b&gt;Текст&lt;/b&gt;" in html
    assert "Заметка" in html and "Цитата" in html
    assert (await client.get('/reading/999999/retellings')).status_code == 404


@pytest.mark.asyncio
async def test_reading_page_lead_counts(client, db):
    db.add(ShoppingItem(title="Читаю сейчас", item_kind="reading", reading_status="reading"))
    db.add(ShoppingItem(title="В очереди", item_kind="reading"))
    await db.commit()

    html = (await client.get("/reading")).text
    assert "Найдено 2 из 2" in html
    assert "Читаю сейчас: 1" in html


@pytest.mark.asyncio
async def test_dashboard_has_reading_now_not_list(client, db):
    db.add(ShoppingItem(title="Книга на дашборде", item_kind="reading", reading_status="reading"))
    await db.commit()

    html = (await client.get("/")).text
    # книги, которые читаю сейчас, остаются блоком в правой колонке
    assert 'id="reading-now"' in html
    assert "Книга на дашборде" in html
    # плашки «Читать» в шапке больше нет (Вера, 02.12.2026)
    assert "reading-shortcut" not in html
    # тесного списка внизу дашборда тоже нет
    assert 'id="reading-list"' not in html
    assert 'hx-post="/api/reading/create"' not in html


@pytest.mark.asyncio
async def test_nav_links_to_reading(client):
    html = (await client.get("/")).text
    assert 'href="/reading"' in html


@pytest.mark.asyncio
async def test_reading_pages_editable_from_dashboard(client, db):
    """Страницы правятся прямо на дашборде: ответ — блок «Читаю сейчас», не список."""
    item = ShoppingItem(
        title="Книга на дашборде", item_kind="reading", reading_status="reading",
        pages_read=10, pages_total=100,
    )
    db.add(item)
    await db.commit()

    html = (await client.get("/")).text
    assert 'name="pages_read"' in html          # поле есть прямо на дашборде
    assert 'id="reading-now"' in html           # блок «Читаю сейчас» на месте

    resp = await client.post(
        f"/api/reading/{item.id}/pages",
        data={"pages_read": "42", "surface": "dashboard"},
    )
    assert resp.status_code == 200
    body = resp.text
    assert 'id="reading-now"' in body           # вернулся блок дашборда
    assert "42/100" in body
    assert "reading-shortcut" not in body       # плашки «Читать» больше нет
