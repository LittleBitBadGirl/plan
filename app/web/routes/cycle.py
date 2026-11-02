"""Страница цикла для врача и карточка трекера с листанием месяцев."""

import re
from datetime import date

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select

from app.db.database import async_session
from app.models.period_entry import PeriodEntry
from app.web.deps import compute_period_data, templates

router = APIRouter()

MONTH_KEY_RE = re.compile(r"^(\d{4})-(\d{2})$")


def parse_month_key(raw: str | None, today: date) -> date:
    """YYYY-MM → первый день месяца. Мусор и будущее → текущий месяц."""
    if raw:
        match = MONTH_KEY_RE.match(raw.strip())
        if match:
            year, month = int(match.group(1)), int(match.group(2))
            if 1 <= month <= 12 and 2000 <= year <= today.year:
                anchor = date(year, month, 1)
                if anchor <= today.replace(day=1):
                    return anchor
    return today.replace(day=1)


async def _all_period_entries() -> list:
    async with async_session() as db:
        result = await db.execute(select(PeriodEntry).order_by(PeriodEntry.date))
        return list(result.scalars().all())


@router.get("/cycle", response_class=HTMLResponse)
async def cycle_page(request: Request):
    """Накопленные данные цикла: сводка, таблица циклов и текст для врача."""
    entries = await _all_period_entries()
    period_stats = compute_period_data(entries, date.today())

    return templates.TemplateResponse(request, "cycle.html", {
        "request": request,
        "period_stats": period_stats,
    })


@router.get("/period/card", response_class=HTMLResponse)
async def period_card(request: Request, month: str | None = None):
    """Карточка «Месячные» на выбранный месяц — для стрелок и после отметки.

    Вид по умолчанию — текущий месяц; `?month=2026-10` открывает прошлый,
    там отметки можно ставить и снимать так же, как в текущем.
    """
    today = date.today()
    anchor = parse_month_key(month, today)
    entries = await _all_period_entries()
    period_data = compute_period_data(entries, today, month=anchor)

    return templates.TemplateResponse(request, "partials/period_card.html", {
        "request": request,
        "period_data": period_data,
    })
