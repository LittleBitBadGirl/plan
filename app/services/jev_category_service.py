"""Категоризация задач через Jev (TypeSafe System One) на OpenRouter.

Зачем: быстрый ввод на дашборде создаёт задачу без категории, и до ответа
категоризатора она висела в «личной» половине бэклога (задача без категории
считалась личной). Решение Веры 24.11.2026: категорию ставит Jev, а пока он
не ответил, задача без категории идёт в рабочую половину, если создана в
рабочее окно.

Почему Jev, а не чат-модель: это decision-модель — на вход словарь, на выход
выбор из словаря с вероятностью. Ответ типизированный (не JSON в прозе),
вызов ~1 секунда и стоит копейки, поэтому его можно звать на каждую задачу.
Описания вариантов — это и есть качество: модель выбирает по описаниям, а не
по своим знаниям о проектах Веры.
"""

import asyncio
import re
from typing import Dict, List, Optional

from sqlalchemy import exists, select, update
from sqlalchemy.orm import aliased
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.category import Category
from app.models.task import Task
from app.services import jev_client
from app.utils.logger import app_logger

# Ниже этой вероятности категорию не ставим: задача остаётся без категории и
# живёт в половине бэклога по правилу рабочего окна (см. deps.WORK_START_HOUR).
MIN_CONFIDENCE = 0.7

# Категории, которые задачу получить не могут: глобальные контейнеры Веры
# (в них задач не кладут) и «Архив» — это склад, а не тема.
NEVER_CATEGORIES = {"Работа", "Личное", "Личный бренд", "Архив"}

# «Вариант-отказ» есть всегда, но описан как последнее средство: Jev тянется
# к такому варианту, если дать ему волю (проверено на разборе «Читать»).
REFUSE = "не определить"

# Сколько твоих размеченных задач показываем модели как примеры. Jev видит
# `state` целиком, поэтому примеры работают как обучение на лету: «вот так
# Вера раскладывала похожие». Больше десяти смысла нет — растёт вход, а
# прирост уже не виден.
EXAMPLE_LIMIT = 8
# Слова короче не считаем совпадением: «на», «для», «план» есть везде.
EXAMPLE_MIN_WORD = 4
# Один общий общий глагол или предлог — ещё не «похожая задача». Пример
# подходит, если совпало минимум два слова или одно длинное (≥7 букв).
EXAMPLE_STRONG_WORD = 7
# Бюджет подсказки: длинные заголовки в state не тащим, иначе примеры съедают
# контекст и цену без пользы.
EXAMPLE_TITLE_CHARS = 90
EXAMPLE_BLOCK_CHARS = 900

# Описания для модели. Короткие и на языке Веры: по ним модель и выбирает.
CATEGORY_HINTS: Dict[str, str] = {
    # Работа
    "АИЖ": "клиент АИЖ: задачи по проекту, согласования, правки, отчёты для этого клиента",
    "АТОЛ": "клиент Атол: задачи по проекту, встречи, ретроспективы, карта рисков, отчёты",
    "Документы": "договоры, акты, счета, закрывающие документы, приложения и спецификации к договорам",
    "ЗМ": "проект ЗМ: задачи по этому проекту, его команда, правки и согласования",
    "Команда": "люди в подчинении: найм, собеседования, 1-1, ИС, адаптация, аттестация, отпуска и загрузка сотрудников",
    "Майоли": "клиент Майоли: задачи по проекту, согласования, отчёты",
    "Мелкие проекты": "небольшие клиенты и разовые задачи вне крупных проектов",
    "Ресурсное планирование": "планирование загрузки людей по проектам, ресурсный план, распределение часов",
    "СБТ": "СберМобайл (СБТ): отчёты, тендеры, спецификации и задачи по этому клиенту",
    "СМ Б24": "СберМаркетинг на Битрикс24: задачи, сделки, отчёты в этой системе",
    "Тендеры": "тендерные заявки, сметы, коммерческие предложения, конкурсная документация",
    "PR (пиар)": "публикации, PR-материалы, репутация компании, тексты для внешних площадок",
    # Личное
    "Авто": "машина и мотоцикл: ТО, ремонт, страховка, шины, документы на транспорт",
    "Бытовое": "бытовые дела и покупки для дома: уборка, вещи, посуда, мелкий ремонт",
    "Даня": "сын Даня: школа, занятия, врачи, вещи и поездки для него",
    "Дом": "квартира: ремонт, коммуналка, мебель, бытовая техника",
    "Здоровье и забота": "врачи, анализы, лечение, спорт, сон, витамины, здоровье в целом",
    "Косметолог": "косметологические процедуры и уход за лицом",
    "Пет-проекты": "свои сервисы, боты, сайты и эксперименты с AI: разработка, домен, хостинг, SEO, контент своего сайта",
    "Развлечения": "кино, концерты, поездки, отдых, игры, подписки на развлечения",
    "Социум": "встречи с друзьями и роднёй, подарки, дни рождения, поздравления",
    "Финансы и покупки": "платежи, вклады, инвестиции, крупные покупки, разбор трат",
    # Личный бренд
    "Карьера": "карьерный рост: резюме, поиск работы, LinkedIn, нетворкинг, повышение",
    "Конференции": "выступления на конференциях, заявки и слайды для них, посещение чужих конференций",
    "Курсы": "обучение: курсы, книги по делу, английский, сертификации",
}


def _leaf_categories(categories: List[Dict]) -> List[Dict]:
    """Категории-листья, в которые можно класть задачи.

    Глобальные категории и «Архив» — контейнеры, им задачи не достаются.
    Категория с детьми тоже контейнер: Вера держит задачи только в листьях.
    """
    parents = {c["parent_id"] for c in categories if c.get("parent_id")}
    return [
        c
        for c in categories
        if not c.get("is_global")
        and c["name"] not in NEVER_CATEGORIES
        and c["id"] not in parents
    ]


def _label(category: Dict, by_id: Dict[int, Dict]) -> str:
    """Подпись варианта: «Работа → АТОЛ», как в интерфейсе бэклога."""
    parent_id = category.get("parent_id")
    parent = by_id.get(parent_id) if parent_id else None
    if parent:
        return f"{parent['name']} → {category['name']}"
    return category["name"]


def _labels(leaves: List[Dict], by_id: Dict[int, Dict]) -> Dict[int, str]:
    """Подписи вариантов, уникальные по схеме.

    Одинаковые подписи возможны (одноимённые подкатегории у разных родителей):
    тогда к подписи добавляется id, иначе словарь критериев отправит одно
    описание, а разбор ответа возьмёт первую попавшуюся категорию.
    """
    base = {c["id"]: _label(c, by_id) for c in leaves}
    counts: Dict[str, int] = {}
    for label in base.values():
        counts[label] = counts.get(label, 0) + 1
    return {
        cid: (label if counts[label] == 1 else f"{label} [{cid}]")
        for cid, label in base.items()
    }


def _hint(category: Dict) -> str:
    return CATEGORY_HINTS.get(category["name"], f"задачи по теме «{category['name']}»")


def build_questions(leaves: List[Dict], by_id: Dict[int, Dict]) -> Dict:
    labels = _labels(leaves, by_id)
    criteria = {labels[c["id"]]: _hint(c) for c in leaves}
    criteria[REFUSE] = (
        "сюда — только если данных правда не хватает: заголовок из одного слова "
        "без контекста и ни одна тема не подходит"
    )
    return {
        "category": {
            "type": "choice",
            "instructions": (
                "К какой категории Планера относится задача? Выбирай по описаниям "
                "категорий. Одна категория, ровно одна. Рабочие задачи Веры — это "
                "клиентские проекты, тендеры, документы и команда; личные — дом, "
                "здоровье, Даня, быт."
            ),
            "criteria": criteria,
        }
    }


async def load_labelled_tasks(db: AsyncSession, limit: int = 400) -> List[tuple]:
    """Твои разметки как материал для примеров: (заголовок, «Родитель → Категория»).

    Берём активные и архивные задачи с категорией — это и есть накопленное
    распределение. Свежие первыми: привычки меняются, старьё должно уступать.
    """
    parent = aliased(Category)
    rows = await db.execute(
        select(Task.title, Category.name, parent.name)
        .join(Category, Category.id == Task.category_id)
        .outerjoin(parent, parent.id == Category.parent_id)
        .where(
            Task.category_id.isnot(None),
            Task.item_kind == "task",
            Task.title.isnot(None),
            Category.name.notin_(list(NEVER_CATEGORIES)),
        )
        .order_by(Task.created_at.desc())
        .limit(limit)
    )
    labelled = []
    for title, name, parent_name in rows.all():
        label = f"{parent_name} → {name}" if parent_name else name
        labelled.append((title, label))
    return labelled


def pick_examples(
    title: str,
    labelled: List[tuple],
    limit: int = EXAMPLE_LIMIT,
    allowed_labels: Optional[set] = None,
) -> str:
    """Примеры «заголовок → категория», похожие на новую задачу по словам.

    Без эмбеддингов и векторной базы: пересечение слов от четырёх букв, но
    совпадения одного короткого слова мало — иначе «смета на ремонт» из личного
    подмешивалась бы к рабочей смете и уводила модель в чужую тему.
    Примеры с категорией вне допустимых вариантов (контейнеры, удалённые,
    битые ссылки) не показываем: модель не должна учиться на том, чего нет в
    словаре. Заголовки режем по длине и держим общий бюджет блока.
    """
    target = _words(title)
    if not target:
        return ""

    picked = []
    seen = set()
    for position, (example_title, label) in enumerate(labelled):
        if allowed_labels is not None and label not in allowed_labels:
            continue
        key = (example_title or "").strip().lower()
        if not key or key in seen:
            continue
        shared = target & _words(example_title)
        if len(shared) < 2 and not any(len(word) >= EXAMPLE_STRONG_WORD for word in shared):
            continue
        seen.add(key)
        picked.append((-len(shared), position, example_title, label))

    picked.sort()
    lines = [
        f"- {example_title[:EXAMPLE_TITLE_CHARS]} → {label}"
        for _, _, example_title, label in picked[:limit]
    ]
    return "\n".join(lines)[:EXAMPLE_BLOCK_CHARS]


def _words(text: str) -> set:
    """Слова для сравнения: строчные, от EXAMPLE_MIN_WORD букв."""
    return {
        word
        for word in re.findall(r"\w+", (text or "").lower())
        if len(word) >= EXAMPLE_MIN_WORD
    }


async def classify_title(
    title: str, categories: List[Dict], examples: str = ""
) -> Optional[Dict]:
    """Категория для заголовка задачи. None — если модель не уверена или не смогла."""
    leaves = _leaf_categories(categories)
    if not leaves:
        return None

    by_id = {c["id"]: c for c in categories}
    questions = build_questions(leaves, by_id)
    state = {"задача": title.strip()}
    if examples:
        state["как_вера_раскладывала_похожие"] = examples

    try:
        response = await asyncio.to_thread(jev_client.decide, state, questions, 20)
    except jev_client.JevError as error:
        app_logger.warning(f"категоризация Jev недоступна: {error}")
        return None
    except Exception as error:  # noqa: BLE001 — категоризация не должна ломать создание задачи
        app_logger.error(f"категоризация Jev: {error}")
        return None

    answer = (response.get("answers") or {}).get("category") or {}
    if answer.get("type") != "choice":
        return None
    label = answer.get("choice") or ""
    if label == REFUSE:
        return None

    confidence = answer.get("confidence") or 0
    labels = _labels(leaves, by_id)
    for category in leaves:
        if labels[category["id"]] == label:
            if confidence < MIN_CONFIDENCE:
                app_logger.info(
                    "категоризация Jev: «%s» → %s с уверенностью %.2f, ниже порога",
                    title[:60], label, confidence,
                )
                return None
            return {
                "category_id": category["id"],
                "label": _label(category, by_id),
                "confidence": confidence,
            }
    return None


async def _examples_for(db: AsyncSession, title: str, allowed_labels: set) -> str:
    """Готовый блок примеров для state — или пустая строка, если похожих нет."""
    try:
        labelled = await load_labelled_tasks(db)
    except Exception as error:  # noqa: BLE001 — примеры не должны ронять категоризацию
        app_logger.warning(f"примеры для категоризации не собрались: {error}")
        return ""
    return pick_examples(title, labelled, allowed_labels=allowed_labels)


async def categorize_task(db: AsyncSession, task: Task) -> Optional[int]:
    """Поставить категорию задаче, если её ещё нет. Возвращает id категории.

    Запись атомарная: `UPDATE … WHERE category_id IS NULL AND title = <то же>`.
    Пока Jev думает (это сетевой вызов), Вера может сама выбрать категорию или
    переписать заголовок — тогда ответ модели уже не про тот текст, и его
    нельзя молча применить. Второй фоновый вызов по той же задаче тоже не
    перезапишет первый: условие `category_id IS NULL` не даст.
    """
    if task.category_id is not None:
        return None

    title = (task.title or "").strip()
    result = await db.execute(select(Category).where(Category.type == "task"))
    categories = [
        {
            "id": c.id,
            "parent_id": c.parent_id,
            "name": c.name,
            "is_global": c.is_global,
        }
        for c in result.scalars().all()
    ]

    leaves = _leaf_categories(categories)
    by_id = {c["id"]: c for c in categories}
    allowed_labels = set(_labels(leaves, by_id).values())
    guess = await classify_title(
        title, categories, examples=await _examples_for(db, title, allowed_labels)
    )
    if not guess:
        return None

    if not await _write_category_atomic(db, task, guess["category_id"]):
        return None
    app_logger.info(
        "категоризация: задача %s «%s» → %s (%.2f)",
        task.id, title[:60], guess["label"], guess["confidence"],
    )
    return guess["category_id"]


async def _write_category_atomic(db: AsyncSession, task: Task, category_id: int) -> bool:
    """Записать категорию, только если она всё ещё уместна и существует.

    Три условия одним UPDATE:
    - `category_id IS NULL` — Вера не успела выбрать сама и второй фон не пишет;
    - `title` не изменился — ответ модели относится к тому же тексту;
    - категория ещё существует — иначе задача получила бы битую ссылку
      (внешние ключи в SQLite приложением не включены), выглядела бы
      размеченной и выпала бы из разбора навсегда.
    """
    changed = await db.execute(
        update(Task)
        .where(
            Task.id == task.id,
            Task.category_id.is_(None),
            Task.title == task.title,
            exists().where(Category.id == category_id),
        )
        .values(category_id=category_id)
    )
    await db.commit()
    if changed.rowcount != 1:
        app_logger.info(
            "категоризация: задачу %s уже разметили, переписали или категория удалена — "
            "ответ Jev не применён",
            task.id,
        )
        return False
    return True


async def categorize_task_by_id(task_id: int) -> None:
    """Фоновая категоризация задачи по id — то, что кладут в BackgroundTasks.

    Ошибки гасим в лог: категоризация не должна ронять создание задачи.
    """
    from app.db.database import async_session

    try:
        async with async_session() as db:
            task = await db.get(Task, task_id)
            if task is None:
                return
            await categorize_task(db, task)
    except Exception as error:  # noqa: BLE001
        app_logger.error(f"фоновая категоризация задачи {task_id}: {error}")
