"""Вес: чтение ряда и запись точки.

Дашборд показывает последний вес, дельту к предыдущему замеру и спарклайн
последних замеров. Считаем на сервере, чтобы цифры на экране не расходились
с базой.
"""

from datetime import date
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.weight import WeightLog


def fmt_kg(value: float) -> str:
    return f"{value:.1f}".replace(".", ",")


def fmt_delta(value: float) -> str:
    sign = "−" if value < 0 else "+"
    return f"{sign}{abs(value):.1f}".replace(".", ",")


def days_word(days: int) -> str:
    if days % 10 == 1 and days % 100 != 11:
        return "день"
    if days % 10 in (2, 3, 4) and days % 100 not in (12, 13, 14):
        return "дня"
    return "дней"


async def load_weight_context(db: AsyncSession, limit: int = 14) -> dict:
    """Последние замеры (по возрастанию даты) и всё, что нужно блоку."""
    result = await db.execute(
        select(WeightLog).order_by(WeightLog.day.desc()).limit(limit)
    )
    rows = list(reversed(list(result.scalars().all())))
    if not rows:
        return {
            "entries": [],
            "current": None,
            "current_raw": None,
            "delta": None,
            "delta_label": None,
            "delta_class": "",
            "last_label": None,
            "bars": [],
            "avg": None,
        }

    current = rows[-1]
    prev = rows[-2] if len(rows) > 1 else None

    delta: Optional[float] = None
    delta_label = None
    days_between = None
    if prev is not None:
        delta = round(current.weight_kg - prev.weight_kg, 1)
        days_between = (current.day - prev.day).days
        if days_between <= 0:
            days_between = 1
        delta_label = f"{fmt_delta(delta)} за {days_between} {days_word(days_between)}"

    # Спарклайн: высоты в процентах от размаха, чтобы линия не была плоской.
    values = [r.weight_kg for r in rows]
    lo, hi = min(values) - 0.3, max(values) + 0.3
    span = (hi - lo) or 1.0
    bars = [
        {
            "h": round(12 + 88 * (r.weight_kg - lo) / span),
            "label": r.day.strftime("%d.%m"),
            "value": fmt_kg(r.weight_kg),
        }
        for r in rows
    ]

    return {
        "entries": [
            {"day": r.day, "label": r.day.strftime("%d.%m"), "value": fmt_kg(r.weight_kg)}
            for r in rows
        ],
        "current": fmt_kg(current.weight_kg),
        "current_raw": current.weight_kg,
        "delta": delta,
        "delta_label": delta_label,
        "delta_class": "is-down" if (delta is not None and delta < 0) else "is-up",
        "last_label": current.day.strftime("%d.%m"),
        "bars": bars,
        "avg": fmt_kg(round(sum(values) / len(values), 1)),
    }


async def save_weight(db: AsyncSession, day: date, weight_kg: float) -> WeightLog:
    """Один замер в день: повторная запись перезаписывает, а не плодит дубли."""
    result = await db.execute(select(WeightLog).where(WeightLog.day == day))
    row = result.scalars().first()
    if row is None:
        row = WeightLog(day=day, weight_kg=weight_kg)
        db.add(row)
    else:
        row.weight_kg = weight_kg
    await db.flush()
    return row
