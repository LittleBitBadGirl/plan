"""Стабильная связь вхождения регулярной задачи с её шаблоном.

Зачем: перенос длинных регулярных задач (недельные/месячные) ищет вхождение
по названию и категории шаблона. Название и категорию можно поменять, а два
шаблона с одинаковым названием и категорией — завести (API проверяет только
тип). Тогда перенос терялся или доставался чужому шаблону.

Колонка tasks.recurring_task_id пишется генератором с этого дня и используется
при расчёте висящих и при закрытии вхождения. Старые строки остаются с NULL —
их разрешаем по названию/категории, только если кандидат один и дата входит в
его расписание (см. recurring_carryover).

Revision ID: 032_task_recurring_link
Revises: 031_period_new_era
Create Date: 2026-12-02

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

from migration_utils import column_exists, table_exists

revision: str = "032_task_recurring_link"
down_revision: Union[str, None] = "031_period_new_era"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

INDEX_NAME = "ix_tasks_recurring_task_id"


def _index_exists(index_name: str) -> bool:
    bind = op.get_bind()
    return index_name in {i["name"] for i in sa.inspect(bind).get_indexes("tasks")}


def upgrade() -> None:
    if not table_exists("tasks"):
        return
    if not column_exists("tasks", "recurring_task_id"):
        # Без ForeignKey: SQLite не умеет добавлять FK к существующей таблице
        # через ALTER (Alembic бросает NotImplementedError). На чистой базе
        # ограничение создаёт сам create_all из модели, на живой связь держит
        # приложение — SQLite внешние ключи всё равно не проверяет.
        op.add_column(
            "tasks",
            sa.Column("recurring_task_id", sa.Integer(), nullable=True),
        )
    if not _index_exists(INDEX_NAME):
        op.create_index(INDEX_NAME, "tasks", ["recurring_task_id"])


def downgrade() -> None:
    if not table_exists("tasks"):
        return
    if _index_exists(INDEX_NAME):
        op.drop_index(INDEX_NAME, table_name="tasks")
    if column_exists("tasks", "recurring_task_id"):
        op.drop_column("tasks", "recurring_task_id")
