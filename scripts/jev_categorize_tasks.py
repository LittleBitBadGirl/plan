#!/usr/bin/env python3
"""Разложить задачи без категории по категориям через Jev.

Запускается внутри контейнера планера, потому что использует его код и env:

    docker exec -i task_planner python3 - < scripts/jev_categorize_tasks.py
    docker exec -e APPLY=1 -i task_planner python3 - < scripts/jev_categorize_tasks.py

`-e APPLY=1` обязателен: переменная, выставленная перед `docker exec`,
внутрь контейнера не попадает.

Порядок: первый прогон только печатает решения и складывает их в
/tmp/jev_decisions.json; второй (`APPLY=1`) читает ЭТОТ файл и пишет ровно
показанное — модель при записи не вызывается. Перед `APPLY=1` снять бэкап
базы на хосте через sqlite backup API.
"""

import asyncio
import json
import os
import sys

from sqlalchemy import exists, select, update

from app.db.database import async_session
from app.models.category import Category
from app.models.task import Task, task_is_active
from app.services import jev_category_service as jcs


async def load_categories(db):
    result = await db.execute(select(Category).where(Category.type == "task"))
    return [
        {"id": c.id, "parent_id": c.parent_id, "name": c.name, "is_global": c.is_global}
        for c in result.scalars().all()
    ]


async def main() -> int:
    apply = os.environ.get("APPLY") == "1"
    decisions_file = os.environ.get("DECISIONS_FILE", "/tmp/jev_decisions.json")

    if apply:
        return await apply_decisions(decisions_file)

    async with async_session() as db:
        categories = await load_categories(db)
        rows = (
            await db.execute(
                select(Task)
                .where(
                    Task.category_id.is_(None),
                    task_is_active(),
                    Task.completed_at.is_(None),
                )
                .order_by(Task.created_at)
            )
        ).scalars().all()

        print(f"задач без категории: {len(rows)}; режим: показ (запись — APPLY=1)")
        if not rows:
            return 0

        labels_allowed = set(
            jcs._labels(jcs._leaf_categories(categories), {c["id"]: c for c in categories}).values()
        )
        try:
            labelled = await jcs.load_labelled_tasks(db)
        except Exception as error:  # noqa: BLE001
            print(f"  примеры не собрались ({error}), категоризуем без них")
            labelled = []

        skipped = 0
        decisions = []
        for task in rows:
            title = (task.title or "").strip()
            created = task.created_at.strftime("%d.%m %H:%M") if task.created_at else "?"
            try:
                guess = await jcs.classify_title(
                    title,
                    categories,
                    examples=jcs.pick_examples(title, labelled, allowed_labels=labels_allowed),
                )
            except Exception as error:  # noqa: BLE001
                print(f"  {task.id:>5} | {created} | ОШИБКА: {error} | {title[:60]}")
                skipped += 1
                continue

            if not guess:
                print(f"  {task.id:>5} | {created} | не определить | {title[:60]}")
                skipped += 1
                continue

            print(
                f"  {task.id:>5} | {created} | {guess['label']} ({guess['confidence']:.2f})"
                f" | {title[:60]}"
            )
            decisions.append(
                {"id": task.id, "category_id": guess["category_id"], "title": task.title}
            )

    with open(decisions_file, "w", encoding="utf-8") as handle:
        json.dump(decisions, handle, ensure_ascii=False, indent=1)

    print(
        f"\nбез записи: определено {len(decisions)}, не определено {skipped};"
        f" решения сохранены в {decisions_file}"
    )
    print("применить ровно этот список: docker exec -e APPLY=1 -i task_planner …")
    return 0


async def apply_decisions(decisions_file: str) -> int:
    """Записать решения, которые человек уже видел. Модель здесь не вызывается."""
    if not os.path.exists(decisions_file):
        print(f"нет файла решений {decisions_file}: сначала прогон без APPLY")
        return 2

    with open(decisions_file, encoding="utf-8") as handle:
        decisions = json.load(handle)
    if not decisions:
        print("решений нет — писать нечего")
        return 0

    written = 0
    async with async_session() as db:
        for item in decisions:
            changed = await db.execute(
                update(Task)
                .where(
                    Task.id == item["id"],
                    Task.category_id.is_(None),
                    Task.title == item["title"],
                    exists().where(Category.id == item["category_id"]),
                )
                .values(category_id=item["category_id"])
            )
            written += changed.rowcount or 0
        await db.commit()

    print(f"записано категорий: {written} из {len(decisions)} (остальные уже размечены или изменились)")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
