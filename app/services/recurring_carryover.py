"""Перенос длинных периодических задач: вхождение не сгорает за один день.

Правило Веры (02.12.2026): недельная или месячная регулярная задача, которую
не отметили в день появления, остаётся на дашборде и «мозолит глаза», пока её
не закроют, — и может висеть сколько угодно. Дневные регулярные сюда не входят:
их место завтра занимает следующее вхождение, копить их бессмысленно.

Учёт ведётся по журналу ``recurring_completions``:

* закрытым считается любое вхождение, по которому есть строка журнала
  (completed — сделано, missed — старый пропуск, до 02.12.2026);
* «висит» — созданное генератором вхождение в прошлом без строки журнала;
* «оставалось с опозданием» — completed, у которого дата закрытия позже даты
  вхождения. Это и есть статистика «сколько раз и на сколько дней оставалась».

Владелец вхождения — ``tasks.recurring_task_id`` (миграция 032). Старые строки
без ссылки разрешаем по названию и категории, но только если кандидат один и
дата действительно входит в его расписание: иначе перенос потерялся бы после
переименования шаблона или достался бы чужому шаблону с теми же полями.

Ничего не пишется на диск: и список висящих, и статистика считаются из задач и
журнала. Поэтому повторный вызов ничего не задваивает.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Iterable, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.recurring import RecurringTask
from app.models.recurring_completion import RecurringCompletion
from app.models.task import Task, task_is_open
from app.services.recurring_schedule import recurring_applies_on_date

MOSCOW = ZoneInfo("Europe/Moscow")

# Перенос включается с этого дня. Старые вхождения (до правила) не воскрешаем:
# в базе лежат архивные recurring-строки с мая 2026 без записей журнала, и без
# этой границы дашборд встретил бы Веру полугодовалыми карточками. Ограничение
# касается только строк без стабильной ссылки; новые вхождения (recurring_task_id
# заполнен) висят без срока, как и просили.
CARRYOVER_FROM = date(2026, 12, 2)

WEEKDAY_SHORT = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")


def is_carry_over(template: RecurringTask) -> bool:
    """Длинный период — тот, где пропуск не заменяется завтрашним вхождением."""
    if template.recurrence_type in ("weekly", "monthly"):
        return True
    if template.recurrence_type == "custom":
        return (template.recurrence_interval or 1) >= 7
    return False


def days_word(n: int) -> str:
    """Форма слова «день» для подписи. Без emoji: подписи словами."""
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return "день"
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return "дня"
    return "дней"


@dataclass(frozen=True)
class PendingOccurrence:
    """Незакрытое вхождение длинной регулярной задачи."""

    template: RecurringTask
    occurrence_date: date
    days: int

    @property
    def label(self) -> str:
        return self.occurrence_date.strftime("%d.%m")

    @property
    def weekday(self) -> str:
        return WEEKDAY_SHORT[self.occurrence_date.weekday()]

    @property
    def days_text(self) -> str:
        return f"{self.days} {days_word(self.days)}"

    @property
    def card_id(self) -> str:
        return f"recurring-{self.template.id}-{self.occurrence_date.isoformat()}"


@dataclass(frozen=True)
class CarryoverStat:
    """Статистика переносов по одному шаблону."""

    delayed_count: int = 0
    delayed_days: int = 0
    max_delay: int = 0
    pending_count: int = 0

    @property
    def has_data(self) -> bool:
        return bool(self.delayed_count or self.pending_count)


@dataclass(frozen=True)
class CarryoverView:
    pending: list[PendingOccurrence] = field(default_factory=list)
    stats: dict[int, CarryoverStat] = field(default_factory=dict)

    @property
    def pending_count(self) -> int:
        return len(self.pending)

    @property
    def delayed_total(self) -> int:
        return sum(s.delayed_count for s in self.stats.values())

    @property
    def delayed_days_total(self) -> int:
        return sum(s.delayed_days for s in self.stats.values())


def _local_date(value: Optional[datetime]) -> Optional[date]:
    """Дата закрытия в МСК.

    ``completed_at`` хранится как UTC без зоны (SQLite), а полночь по Москве —
    это ещё вчера по UTC. Без пересчёта вчерашняя отметка выглядела бы как
    сегодняшняя, и «оставалось 1 день» пропадало.
    """
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(MOSCOW).date()


def _resolve_template(
    task: Task,
    by_id: dict[int, RecurringTask],
    by_key: dict[tuple[str, Optional[int]], list[RecurringTask]],
) -> Optional[RecurringTask]:
    """Чей это перенос. Стабильная ссылка важнее названия и категории.

    ``by_key`` — ВСЕ активные шаблоны, не только длинные: если в понедельник с
    weekly совпадает ещё и daily с тем же названием, владелец неоднозначен, и
    строку без ссылки лучше не показывать вовсе.
    """
    if task.recurring_task_id:
        return by_id.get(task.recurring_task_id)
    if task.due_date is None:
        return None
    candidates = [
        t
        for t in by_key.get((task.title, task.category_id), [])
        if recurring_applies_on_date(t, task.due_date)
    ]
    long_candidates = [t for t in candidates if is_carry_over(t)]
    if len(candidates) == 1 and len(long_candidates) == 1:
        return long_candidates[0]
    # Двусмысленность не разрешаем угадыванием: показать чужую задачу хуже,
    # чем не показать никакую.
    return None


# Для повторов «отложена» остаётся доступной для закрытия галочкой.
# Список и поиск при закрытии должны учитывать и такие строки, и NULL.
async def find_occurrence_task(
    db: AsyncSession,
    template: RecurringTask,
    day: date,
) -> Optional[Task]:
    """Вхождение шаблона на дату — то же правило, что у списка висящих.

    Используется закрытием карточки: показ и запись обязаны смотреть на одну и
    ту же строку, иначе POST закроет то, чего на экране не было.
    """
    owner_filter = or_(
        Task.recurring_task_id == template.id,
        and_(
            Task.recurring_task_id.is_(None),
            Task.title == template.title,
            Task.category_id == template.category_id,
        ),
    )
    rows = (
        await db.execute(
            select(Task)
            .where(
                Task.source == "recurring",
                Task.due_date == day,
                or_(task_is_open(), Task.status == "отложена"),
                owner_filter,
            )
            .order_by(Task.id)
        )
    ).scalars().all()

    exact = [row for row in rows if row.recurring_task_id == template.id]
    if exact:
        return exact[0]
    legacy = [
        row
        for row in rows
        if row.recurring_task_id is None and recurring_applies_on_date(template, day)
    ]
    # Legacy-строку закрываем только если она одна: два одинаковых вхождения
    # на одну дату — это неоднозначность, а не повод выбрать первое.
    return legacy[0] if len(legacy) == 1 else None


async def load_carryover_view(
    db: AsyncSession,
    today: Optional[date] = None,
    *,
    templates: Optional[Iterable[RecurringTask]] = None,
    work_category_ids: Optional[Iterable[int]] = None,
    only_pending: bool = False,
    include_pending: bool = True,
) -> CarryoverView:
    """Висящие вхождения + статистика по длинным шаблонам.

    ``templates`` передают, когда дашборд их уже загрузил: второй запрос за
    шаблонами там не нужен. ``work_category_ids`` — чтобы на выходном скрытое
    «Работа» не всплывало в висящих. Статистика считается по всем длинным
    шаблонам, включая приостановленные: пауза не должна стирать историю.
    """
    if today is None:
        today = date.today()

    if templates is None:
        # Статистику показываем и по приостановленным, поэтому грузим все.
        result = await db.execute(select(RecurringTask))
        templates = list(result.scalars().all())

    all_templates = list(templates)
    all_long = [t for t in all_templates if t.id is not None and is_carry_over(t)]
    if not all_long:
        return CarryoverView()

    active_templates = [t for t in all_templates if t.is_active is not False]
    pending_templates = [t for t in active_templates if t.id is not None and is_carry_over(t)]
    if work_category_ids:
        work = set(work_category_ids)
        pending_templates = [t for t in pending_templates if t.category_id not in work]

    ids = [t.id for t in all_long]
    journal_rows = (
        await db.execute(
            select(RecurringCompletion).where(
                RecurringCompletion.recurring_task_id.in_(ids)
            )
        )
    ).scalars().all()

    rows_by_template: dict[int, list[RecurringCompletion]] = {t.id: [] for t in all_long}
    for row in journal_rows:
        rows_by_template.setdefault(row.recurring_task_id, []).append(row)
    closed_dates = {
        template_id: {row.occurrence_date for row in rows}
        for template_id, rows in rows_by_template.items()
    }

    pending: list[PendingOccurrence] = []
    if include_pending and pending_templates:
        by_id = {t.id: t for t in pending_templates}
        by_key: dict[tuple[str, Optional[int]], list[RecurringTask]] = {}
        # Все активные шаблоны, включая дневные: они тоже претендуют на строку
        # с тем же названием и датой, и это надо видеть при разрешении.
        for template in active_templates:
            if template.id is None:
                continue
            by_key.setdefault((template.title, template.category_id), []).append(template)

        # Свежие строки находит ссылка, старые (до миграции 032) — название.
        # Дату вниз не ограничиваем: «могут никогда не исчезать» — это правило,
        # а не пожелание на два года.
        scope = [Task.recurring_task_id.in_(list(by_id))]
        legacy_titles = {title for title, _cat in by_key}
        if legacy_titles:
            scope.append(
                and_(
                    Task.recurring_task_id.is_(None),
                    Task.due_date >= CARRYOVER_FROM,
                    Task.title.in_(legacy_titles),
                )
            )

        task_rows = (
            await db.execute(
                select(Task).where(
                    Task.source == "recurring",
                    Task.due_date.is_not(None),
                    Task.due_date < today,
                    or_(task_is_open(), Task.status == "отложена"),
                    or_(*scope),
                )
            )
        ).scalars().all()

        pending_by_key: dict[tuple[int, date], PendingOccurrence] = {}
        for task in task_rows:
            template = _resolve_template(task, by_id, by_key)
            if template is None:
                continue
            occurrence_date = task.due_date
            if occurrence_date in closed_dates.get(template.id, set()):
                # Журнал уже знает про это вхождение: сделано или старый пропуск.
                continue
            key = (template.id, occurrence_date)
            if key in pending_by_key:
                continue
            pending_by_key[key] = PendingOccurrence(
                template=template,
                occurrence_date=occurrence_date,
                days=(today - occurrence_date).days,
            )
        pending = list(pending_by_key.values())

    pending_per_template: dict[int, int] = {}
    for item in pending:
        pending_per_template[item.template.id] = (
            pending_per_template.get(item.template.id, 0) + 1
        )

    stats: dict[int, CarryoverStat] = {}
    for template in all_long:
        template_rows = rows_by_template.get(template.id, [])
        if only_pending:
            delayed_count = delayed_days = max_delay = 0
        else:
            delays = []
            for row in template_rows:
                if row.status != "completed":
                    continue
                done_on = _local_date(row.completed_at)
                if done_on and done_on > row.occurrence_date:
                    delays.append((done_on - row.occurrence_date).days)
            delayed_count = len(delays)
            delayed_days = sum(delays)
            max_delay = max(delays) if delays else 0

        stats[template.id] = CarryoverStat(
            delayed_count=delayed_count,
            delayed_days=delayed_days,
            max_delay=max_delay,
            pending_count=pending_per_template.get(template.id, 0),
        )

    pending.sort(key=lambda item: (item.occurrence_date, item.template.title))
    return CarryoverView(pending=pending, stats=stats)


async def pending_occurrence_dates(
    db: AsyncSession,
    template: RecurringTask,
    today: Optional[date] = None,
) -> list[date]:
    """Даты висящих вхождений одного шаблона — для проверок и закрытия."""
    view = await load_carryover_view(db, today, templates=[template])
    return [p.occurrence_date for p in view.pending]
