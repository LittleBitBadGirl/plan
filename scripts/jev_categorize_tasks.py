#!/usr/bin/env python3
"""Разложить задачи без категории по категориям через Jev.

Запускается внутри контейнера планера, потому что использует его код и env:

    docker exec -i task_planner python3 - < scripts/jev_categorize_tasks.py
    docker exec -e APPLY=1 -i task_planner python3 - < scripts/jev_categorize_tasks.py

`-e APPLY=1` обязателен: переменная, выставленная перед `docker exec`,
внутрь контейнера не попадает.

Порядок: сначала ВСЕ решения показываются, потом (с APPLY=1) пишутся ровно те,
что были показаны — модель при записи повторно не зовём. Перед APPLY=1 снять
бэкап базы на хосте через sqlite backup API: скрипт пишет только задачи,
которые сам же и напечатал.
"""

import asyncio
import os
import sys

from sqlalchemy import select, update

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

        print(f"задач без категории: {len(rows)}; режим: {'ЗАПИСЬ' if apply else 'только показ'}")
        if not rows:
            return 0

        skipped = 0
        decisions = []  # (task_id, category_id) — то, что показали и что запишем
        labelled = await jcs.load_labelled_tasks(db)
        for task in rows:
            title = (task.title or "").strip()
            created = task.created_at.strftime("%d.%m %H:%M") if task.created_at else "?"
            try:
                guess = await jcs.classify_title(
                    title, categories, examples=jcs.pick_examples(title, labelled)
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
            decisions.append((task.id, guess["category_id"]))

        if apply:
            for task_id, category_id in decisions:
                await db.execute(
                    update(Task)
                    .where(Task.id == task_id, Task.category_id.is_(None))
                    .values(category_id=category_id)
                )
            await db.commit()
            print(f"\nзаписано категорий: {len(decisions)}, оставлено как есть: {skipped}")
        else:
            print(f"\nбез записи: определено {len(decisions)}, не определено {skipped}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
