"""Jev-категоризация: словарь вариантов и порог уверенности.

Модель настоящая тут не зовётся — решения подставляем сами, проверяем обвязку:
какие категории попадают в варианты, что делаем с «не определить» и с низкой
вероятностью. Ответ Jev — типизированный: choice + confidence.
"""
import pytest
from sqlalchemy import select

from app.services import jev_client
from app.services.jev_category_service import (
    MIN_CONFIDENCE,
    REFUSE,
    _leaf_categories,
    build_questions,
    classify_title,
    pick_examples,
)

CATEGORIES = [
    {"id": 1, "parent_id": None, "name": "Работа", "is_global": 1},
    {"id": 2, "parent_id": None, "name": "Личное", "is_global": 1},
    {"id": 3, "parent_id": None, "name": "Личный бренд", "is_global": 1},
    {"id": 155, "parent_id": None, "name": "Архив", "is_global": 0},
    {"id": 25, "parent_id": 1, "name": "СБТ", "is_global": 0},
    {"id": 33, "parent_id": 1, "name": "Тендеры", "is_global": 0},
    {"id": 35, "parent_id": 2, "name": "Дом", "is_global": 0},
    {"id": 158, "parent_id": 35, "name": "Косметолог", "is_global": 0},
    {"id": 16, "parent_id": 2, "name": "Пет-проекты", "is_global": 0},
]


def test_only_leaves_that_can_hold_tasks():
    leaves = _leaf_categories(CATEGORIES)
    names = {c["name"] for c in leaves}

    assert names == {"СБТ", "Тендеры", "Пет-проекты", "Косметолог"}
    # глобальные контейнеры, «Архив» и родитель с детьми задачам не достаются
    assert "Работа" not in names
    assert "Архив" not in names
    assert "Дом" not in names


def test_questions_have_label_per_leaf_and_refusal_option():
    by_id = {c["id"]: c for c in CATEGORIES}
    questions = build_questions(_leaf_categories(CATEGORIES), by_id)
    criteria = questions["category"]["criteria"]

    assert "Работа → СБТ" in criteria
    assert "Дом → Косметолог" in criteria
    assert REFUSE in criteria


def _answer(label: str, confidence: float):
    return {
        "answers": {
            "category": {
                "type": "choice",
                "choice": label,
                "confidence": confidence,
                "probabilities": {label: confidence},
            }
        }
    }


@pytest.mark.asyncio
async def test_confident_answer_sets_category(monkeypatch):
    monkeypatch.setattr(jev_client, "decide", lambda state, questions, timeout=0, retries=0: _answer("Работа → Тендеры", 0.92))

    guess = await classify_title("Собрать смету по тендеру", CATEGORIES)

    assert guess is not None
    assert guess["category_id"] == 33


@pytest.mark.asyncio
async def test_low_confidence_keeps_task_uncategorized(monkeypatch):
    monkeypatch.setattr(
        jev_client,
        "decide",
        lambda state, questions, timeout=0, retries=0: _answer("Работа → СБТ", MIN_CONFIDENCE - 0.2),
    )

    assert await classify_title("позвонить", CATEGORIES) is None


@pytest.mark.asyncio
async def test_refusal_keeps_task_uncategorized(monkeypatch):
    monkeypatch.setattr(jev_client, "decide", lambda state, questions, timeout=0, retries=0: _answer(REFUSE, 0.95))

    assert await classify_title("формат", CATEGORIES) is None


@pytest.mark.asyncio
async def test_threshold_boundary(monkeypatch):
    """Порог 0.70: 0.69 — оставляем без категории, 0.70 — ставим."""
    monkeypatch.setattr(
        jev_client, "decide",
        lambda state, questions, timeout=0, retries=0: _answer("Работа → Тендеры", 0.69),
    )
    assert await classify_title("смета", CATEGORIES) is None

    monkeypatch.setattr(
        jev_client, "decide",
        lambda state, questions, timeout=0, retries=0: _answer("Работа → Тендеры", MIN_CONFIDENCE),
    )
    guess = await classify_title("смета", CATEGORIES)
    assert guess is not None and guess["category_id"] == 33


@pytest.mark.asyncio
async def test_manual_category_during_call_is_not_overwritten(db, monkeypatch):
    """Вера выбрала категорию, пока Jev думал, — ответ модели не должен её затереть."""
    from app.models.category import Category
    from app.models.task import Task
    from app.services import jev_category_service as service

    work = Category(name="Работа", type="task", is_global=1)
    db.add(work)
    await db.flush()
    tenders = Category(name="Тендеры", parent_id=work.id, type="task", is_global=0)
    dom = Category(name="Дом", type="task", is_global=0)
    db.add_all([tenders, dom])
    await db.flush()

    task = Task(title="Собрать смету", status="новая", source="web", item_kind="task")
    db.add(task)
    await db.commit()

    async def guess_and_vera_answers(title, categories, examples=""):
        # Пока модель «думает», Вера ставит категорию руками.
        await db.execute(
            Task.__table__.update().where(Task.id == task.id).values(category_id=dom.id)
        )
        await db.commit()
        return {"category_id": tenders.id, "label": "Работа → Тендеры", "confidence": 0.95}

    monkeypatch.setattr(service, "classify_title", guess_and_vera_answers)

    applied = await service.categorize_task(db, task)

    assert applied is None
    from sqlalchemy import select as sa_select

    fresh = (
        await db.execute(sa_select(Task.category_id).where(Task.id == task.id))
    ).scalar_one()
    assert fresh == dom.id


@pytest.mark.asyncio
async def test_pick_examples_prefers_overlapping_words():
    labelled = [
        ("смета салини финальная", "Работа → Тендеры"),
        ("купить лампы в дом", "Личное → Дом"),
        ("смета на ремонт", "Личное → Дом"),
    ]

    examples = pick_examples("смета салини новая версия", labelled)

    assert "смета салини финальная → Работа → Тендеры" in examples
    # пример без совпадений не подмешиваем — иначе модель тянет в чужую тему
    assert "купить лампы" not in examples
    # одного общего слова мало: личная «смета на ремонт» к рабочей не идёт
    assert "смета на ремонт" not in examples
    assert examples.splitlines()[0].startswith("- смета салини")


def test_pick_examples_dedupes_and_cuts_length():
    long_title = "смета салини " + "очень длинное продолжение " * 10
    labelled = [
        ("смета салини финальная", "Работа → Тендеры"),
        ("смета салини финальная", "Работа → Тендеры"),
        (long_title, "Работа → Тендеры"),
    ]

    examples = pick_examples("смета салини новая", labelled)

    lines = examples.splitlines()
    assert len(lines) == 2  # дубль схлопнут
    assert all(len(line) <= 130 for line in lines)


def test_pick_examples_skips_unknown_labels():
    """Категория вне словаря (контейнер, удалённая) в примеры не идёт."""
    labelled = [("смета салини финальная", "Работа")]

    assert pick_examples("смета салини новая", labelled, allowed_labels={"Работа → Тендеры"}) == ""


@pytest.mark.asyncio
async def test_examples_go_into_state(monkeypatch):
    seen = {}

    def fake_decide(state, questions, timeout=0, retries=0):
        seen.update(state)
        return _answer("Работа → Тендеры", 0.9)

    monkeypatch.setattr(jev_client, "decide", fake_decide)

    await classify_title("смета", CATEGORIES, examples="- смета салини → Работа → Тендеры")

    assert "как_вера_раскладывала_похожие" in seen
    assert "смета салини" in seen["как_вера_раскладывала_похожие"]


@pytest.mark.asyncio
async def test_deleted_category_is_not_written(db, monkeypatch):
    """Категорию удалили, пока Jev думал: битую ссылку не пишем."""
    from app.models.category import Category
    from app.models.task import Task
    from app.services import jev_category_service as service

    doomed = Category(name="Временная", type="task", is_global=0)
    db.add(doomed)
    await db.flush()
    doomed_id = doomed.id

    task = Task(title="Позвонить", status="новая", source="web", item_kind="task")
    db.add(task)
    await db.commit()

    async def guess_for_deleted(title, categories, examples=""):
        await db.execute(Category.__table__.delete().where(Category.id == doomed_id))
        await db.commit()
        return {"category_id": doomed_id, "label": "Временная", "confidence": 0.95}

    monkeypatch.setattr(service, "classify_title", guess_for_deleted)

    assert await service.categorize_task(db, task) is None

    fresh = (
        await db.execute(select(Task.category_id).where(Task.id == task.id))
    ).scalar_one()
    assert fresh is None


@pytest.mark.asyncio
async def test_provider_error_does_not_break_creation(monkeypatch):
    def boom(state, questions, timeout=0, retries=0):
        raise jev_client.JevError("HTTP 529")

    monkeypatch.setattr(jev_client, "decide", boom)

    assert await classify_title("Планёрка", CATEGORIES) is None
