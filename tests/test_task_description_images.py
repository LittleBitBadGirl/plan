"""Картинки в описании задачи: ![подпись](/uploads/…) → <img> на карточке."""
from datetime import date

import pytest

from app.web.deps import _strip_images, _task_desc


class TestTaskDescFilter:
    def test_renders_upload_image(self):
        html = str(
            _task_desc(
                "Часть 1\n![Часть 1: Shortcuts](/uploads/tasks/1729/part1.png)\nконец"
            )
        )
        assert (
            '<img class="tdesc__img" src="/uploads/tasks/1729/part1.png" '
            'alt="Часть 1: Shortcuts" loading="lazy">' in html
        )
        assert "![" not in html
        assert "Часть 1" in html and "конец" in html

    def test_keeps_links_and_newlines_around_image(self):
        html = str(
            _task_desc(
                "Инструкция: https://helpnotes.org/docs/x/\n"
                "![схема](/uploads/tasks/1729/part2.png)"
            )
        )
        assert 'href="https://helpnotes.org/docs/x/"' in html
        assert 'src="/uploads/tasks/1729/part2.png"' in html

    def test_two_adjacent_images(self):
        html = str(_task_desc("![A](/uploads/tasks/1/a.png)![B](/uploads/tasks/1/b.png)"))
        assert html.count("<img") == 2
        assert 'src="/uploads/tasks/1/a.png"' in html
        assert 'src="/uploads/tasks/1/b.png"' in html

    def test_cyrillic_and_uppercase_extension(self):
        html = str(_task_desc("![схема](/uploads/tasks/1/Схема.PNG)"))
        assert 'src="/uploads/tasks/1/Схема.PNG"' in html
        assert "<img" in html

    @pytest.mark.parametrize(
        "src",
        [
            "/uploads/../tickets/a.png",
            "/uploads/tasks/../../tickets/a.png",
            "/uploads/./a.png",
            "/uploads/a.png?x=1",
            "/uploads/a.png#x.png",
            "/uploads/file.pdf#a.png",
            "/uploads/%2e%2e/tickets/a.png",
            "/uploads\\..\\tickets\\a.png",
            "/UPLOADS/a.png",
            "/uploads//a.png",
            "/uploads/a.pdf",
            "/uploads/a",
            "/uploads/.png",
            "/uploads/tasks/1729/.png",
        ],
    )
    def test_path_outside_uploads_not_rendered(self, src):
        html = str(_task_desc(f"![x]({src})"))
        assert "<img" not in html

    def test_external_image_stays_text(self):
        html = str(_task_desc("![x](https://evil.example/track.png)"))
        assert "<img" not in html
        assert "https://evil.example/track.png" in html

    def test_other_internal_path_not_rendered(self):
        html = str(_task_desc("![x](/tickets/1729/a.png)"))
        assert "<img" not in html

    def test_alt_with_quotes_and_tags_escaped(self):
        html = str(
            _task_desc('![<script>alert(1)</script>" onerror="x](/uploads/tasks/1/a.png)')
        )
        assert "<script>" not in html
        assert 'alt="&lt;script&gt;alert(1)&lt;/script&gt;&#34; onerror=&#34;x"' in html
        # src всегда ровно один: лишний атрибут через кавычки не пролез
        assert html.count('src="') == 1

    def test_plain_text_escaped(self):
        html = str(_task_desc("<b>жирный</b>"))
        assert "<b>" not in html

    def test_strip_images_for_preview(self):
        text = "Схема: ![Часть 2](/uploads/tasks/1729/part2.png)\nПроверить VPN"
        plain = _strip_images(text)
        assert "/uploads/" not in plain
        assert "Схема:" in plain and "Проверить VPN" in plain

    def test_strip_images_keeps_words_apart(self):
        assert _strip_images("До![](/uploads/a.png)После").strip() == "До После"

    def test_strip_images_ignores_invalid_paths(self):
        text = "![x](/uploads/../tickets/a.png)"
        assert _strip_images(text) == text

    def test_strip_images_empty_for_only_image(self):
        assert _strip_images("![x](/uploads/tasks/1/a.png)").strip() == ""


class TestTaskCardShowsImage:
    pytestmark = pytest.mark.asyncio

    async def test_short_description_with_image_renders_on_dashboard(self, client, db):
        from app.models.task import Task

        db.add(
            Task(
                title="Хоткей для VPN",
                description="Схема: ![Часть 2](/uploads/tasks/1729/part2.png)",
                planned_for=date.today(),
                status="новая",
                source="web",
            )
        )
        await db.commit()

        html = (await client.get("/")).text
        assert (
            '<img class="tdesc__img" src="/uploads/tasks/1729/part2.png" '
            'alt="Часть 2" loading="lazy">' in html
        )

    async def test_only_image_description_is_not_collapsed(self, client, db):
        from app.models.task import Task

        db.add(
            Task(
                title="Одна картинка",
                description="![схема](/uploads/tasks/1729/part1.png)",
                planned_for=date.today(),
                status="новая",
                source="web",
            )
        )
        await db.commit()

        html = (await client.get("/")).text
        card_start = html.index("Одна картинка")
        card = html[card_start:card_start + 1500]
        assert '<details class="tdesc">' not in card
        assert '<p class="tdesc__full"><img class="tdesc__img"' in card

    async def test_long_description_preview_has_no_markup_and_image_in_full(self, client, db):
        from app.models.task import Task

        long_text = "Длинное пояснение " * 10
        db.add(
            Task(
                title="Длинная задача с картинкой",
                description=long_text + "\n![Схема](/uploads/tasks/1729/part1.png)",
                planned_for=date.today(),
                status="новая",
                source="web",
            )
        )
        await db.commit()

        html = (await client.get("/")).text
        card_start = html.index("Длинная задача с картинкой")
        card = html[card_start:card_start + 4000]
        # Длинное описание свёрнуто, картинка — в полном блоке, в превью разметки нет.
        assert '<details class="tdesc">' in card
        summary = card[card.index("<summary"):card.index("</summary>")]
        assert "![" not in summary
        assert "/uploads/" not in summary
        full = card[card.index('class="tdesc__full"'):]
        assert (
            '<img class="tdesc__img" src="/uploads/tasks/1729/part1.png" '
            'alt="Схема" loading="lazy">' in full
        )

    async def test_short_text_with_long_image_path_is_not_collapsed(self, client, db):
        from app.models.task import Task

        long_src = "/uploads/tasks/1729/" + ("a" * 130) + ".png"
        db.add(
            Task(
                title="Короткий текст, длинный путь",
                description=f"Схема: ![x]({long_src})",
                planned_for=date.today(),
                status="новая",
                source="web",
            )
        )
        await db.commit()

        html = (await client.get("/")).text
        card_start = html.index("Короткий текст, длинный путь")
        card = html[card_start:card_start + 2000]
        assert '<details class="tdesc">' not in card
        assert f'src="{long_src}"' in card

    async def test_backlog_list_renders_image(self, client, db):
        from app.models.task import Task

        db.add(
            Task(
                title="Хоткей для VPN на Mac",
                description="![Часть 1](/uploads/tasks/1729/part1.png)",
                planned_for=None,
                status="новая",
                source="web",
            )
        )
        await db.commit()

        html = (await client.get("/backlog")).text
        assert 'src="/uploads/tasks/1729/part1.png"' in html
