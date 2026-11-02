"""Отметки цикла 2026 года — это новый Планер, а не старое приложение.

Миграция 028 помечала архивом всё, что раньше 01.09.2026, исходя из того, что
первая отметка нового Планера — 27.09.2026. Это оказалось неверно: Вера ведёт
отметки с 23.05.2026, и все они создавались по дням прямо в Планере — видно по
created_at (22.06 08:59, 23.06 04:45, 20.07 11:35 …). Импортом из старого
приложения пришли только строки 2023–2024 годов: у них один и тот же
created_at (10.10.2026 09:30:34), вся пачка разом.

Из-за ошибки 20 живых отметок мая–августа 2026 выпали из средних, истории
циклов и текста для врача: страница показывала «2 цикла» вместо шести, а
задержка 21.08 → 27.09.2026 выглядела разрывом наблюдений, хотя это обычный
длинный цикл (жалоба Веры 02.11.2026).

Здесь только данные: снимаем архивную пометку с отметок 2026 года. Строки
2023–2024 остаются архивом и по-прежнему считаются отдельным блоком /cycle.

Revision ID: 031_period_new_era
Revises: 030_normalize_task_status
Create Date: 2026-11-02

"""
from typing import Sequence, Union

from alembic import op

revision: str = "031_period_new_era"
down_revision: Union[str, None] = "030_normalize_task_status"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Отметки нового Планера начинаются в 2026 году; старое приложение — 2023–2024.
NEW_ERA_FROM = "2026-01-01"
# Правило миграции 028, к которому возвращает downgrade.
OLD_APP_MARKING_BEFORE = "2026-09-01"

UNMARK_NEW_ERA_SQL = (
    "UPDATE period_entries SET is_archival = 0 "
    "WHERE \"date\" >= '{d}' AND is_archival = 1".format(d=NEW_ERA_FROM)
)
REMARK_OLD_APP_SQL = (
    "UPDATE period_entries SET is_archival = 1 "
    "WHERE \"date\" < '{d}' AND (is_archival IS NULL OR is_archival = 0)".format(
        d=OLD_APP_MARKING_BEFORE
    )
)


def upgrade() -> None:
    op.execute(UNMARK_NEW_ERA_SQL)


def downgrade() -> None:
    # Возвращает ровно то, что сделала 028 (всё раньше 01.09.2026 — архив).
    # Отметки нового Планера за май–август 2026 при откате снова уйдут в архив:
    # отличить их от импортированных по данным больше нечем.
    op.execute(REMARK_OLD_APP_SQL)
