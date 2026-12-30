"""Portfolio import and analytics helpers."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.goal import FinancialGoal
from app.models.investment import InvestmentFlow, InvestmentSnapshot
from app.models.portfolio import ImportLog, Instrument, Portfolio, PortfolioGoal, Position
from app.services.instrument_normalize import (
    core_issuer_token,
    display_name_from_description,
    instrument_match_needles,
    is_isin,
    isins_in_text,
    normalize_name,
    resolve_instrument,
)
from app.services.ofz_calendar import effective_bond_maturity

VALID_FLOW_TYPES = {
    "deposit",
    "withdrawal",
    "coupon",
    "dividend",
    "tax",
    "commission",
    "redemption",
    "pif_accrual",
    "sale",
}


class PortfolioNotFoundError(ValueError):
    """Raised when portfolio_id does not exist."""


class InvalidImportPayloadError(ValueError):
    """Raised when import payload is missing required fields."""


@dataclass
class ImportResult:
    ok: bool
    import_id: int
    positions_upserted: int
    flows_inserted: int
    flows_skipped_duplicate: int
    duplicate: bool = False


def _parse_date(value: str | date, field_name: str) -> date:
    if isinstance(value, date):
        return value
    if not value:
        raise InvalidImportPayloadError(f"{field_name} is required")
    try:
        return date.fromisoformat(str(value))
    except ValueError as exc:
        raise InvalidImportPayloadError(f"Invalid date for {field_name}: {value}") from exc


def _payload_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _flow_description(description: str | None) -> str:
    return (description or "").strip()


async def _get_portfolio(db: AsyncSession, portfolio_id: int) -> Portfolio:
    portfolio = (
        await db.execute(select(Portfolio).where(Portfolio.id == portfolio_id))
    ).scalar_one_or_none()
    if portfolio is None:
        raise PortfolioNotFoundError(f"Portfolio {portfolio_id} not found")
    return portfolio


async def _find_duplicate_import(
    db: AsyncSession,
    portfolio_id: int,
    report_date: date,
    payload_hash: str,
) -> ImportLog | None:
    result = await db.execute(
        select(ImportLog).where(
            ImportLog.portfolio_id == portfolio_id,
            ImportLog.report_date == report_date,
            ImportLog.payload_hash == payload_hash,
            ImportLog.status == "ok",
        )
    )
    return result.scalar_one_or_none()


async def _upsert_snapshot(
    db: AsyncSession,
    portfolio: Portfolio,
    snapshot_date: date,
    total_balance: float,
) -> None:
    existing = (
        await db.execute(
            select(InvestmentSnapshot).where(
                InvestmentSnapshot.portfolio_id == portfolio.id,
                InvestmentSnapshot.date == snapshot_date,
            )
        )
    ).scalar_one_or_none()

    if existing:
        existing.total_balance = total_balance
        existing.goal_id = portfolio.legacy_goal_id
        return

    db.add(
        InvestmentSnapshot(
            portfolio_id=portfolio.id,
            goal_id=portfolio.legacy_goal_id,
            date=snapshot_date,
            total_balance=total_balance,
        )
    )


async def _sync_portfolio_goal_amounts(
    db: AsyncSession,
    portfolio_id: int,
    total_balance: float,
) -> None:
    """Keep portfolio_goals.current_amount aligned with NAV."""
    goals = (
        await db.execute(
            select(PortfolioGoal).where(PortfolioGoal.portfolio_id == portfolio_id)
        )
    ).scalars().all()
    for goal in goals:
        goal.current_amount = total_balance


async def sync_manual_balance_to_portfolio(
    db: AsyncSession,
    goal_id: int,
    new_amount: float,
    *,
    as_of: date | None = None,
) -> Portfolio | None:
    """Write-through from /finance goal edit into portfolio analytics tables.

    Upserts today's (or as_of) InvestmentSnapshot and syncs PortfolioGoal rows.
    No-op when the goal is not linked to a Portfolio via legacy_goal_id.
    """
    portfolio = await get_portfolio_by_legacy_goal_id(db, goal_id)
    if portfolio is None:
        return None

    snapshot_date = as_of or date.today()
    await _upsert_snapshot(db, portfolio, snapshot_date, float(new_amount))
    await _sync_portfolio_goal_amounts(db, portfolio.id, float(new_amount))
    return portfolio


async def sync_snapshot_to_goals(
    db: AsyncSession,
    portfolio: Portfolio,
) -> None:
    """Reverse sync: LATEST snapshot → financial_goals + portfolio_goals.

    Always uses the newest snapshot by date (not the just-imported one), so
    backfilling historical reports never rolls current_amount backwards.
    Does not write GoalHistory (import is bulk/authoritative; history stays
    for manual edits on /finance).
    """
    latest_balance = (
        await db.execute(
            select(InvestmentSnapshot.total_balance)
            .where(InvestmentSnapshot.portfolio_id == portfolio.id)
            .order_by(InvestmentSnapshot.date.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if latest_balance is None:
        return

    amount = float(latest_balance)
    if portfolio.legacy_goal_id is not None:
        goal = (
            await db.execute(
                select(FinancialGoal).where(FinancialGoal.id == portfolio.legacy_goal_id)
            )
        ).scalar_one_or_none()
        if goal is not None:
            goal.current_amount = amount

    await _sync_portfolio_goal_amounts(db, portfolio.id, amount)


async def _upsert_position(
    db: AsyncSession,
    portfolio_id: int,
    instrument_id: int,
    snapshot_date: date,
    quantity: float,
    market_value: float,
    avg_price: float | None,
    weight_pct: float | None,
) -> bool:
    existing = (
        await db.execute(
            select(Position).where(
                Position.portfolio_id == portfolio_id,
                Position.instrument_id == instrument_id,
                Position.snapshot_date == snapshot_date,
            )
        )
    ).scalar_one_or_none()

    if existing:
        existing.quantity = quantity
        existing.market_value = market_value
        existing.avg_price = avg_price
        existing.weight_pct = weight_pct
        return True

    db.add(
        Position(
            portfolio_id=portfolio_id,
            instrument_id=instrument_id,
            snapshot_date=snapshot_date,
            quantity=quantity,
            avg_price=avg_price,
            market_value=market_value,
            weight_pct=weight_pct,
        )
    )
    return True


async def _flow_exists(
    db: AsyncSession,
    portfolio_id: int,
    flow_date: date,
    flow_type: str,
    amount: float,
    description: str,
) -> bool:
    result = await db.execute(
        select(InvestmentFlow.id).where(
            InvestmentFlow.portfolio_id == portfolio_id,
            InvestmentFlow.date == flow_date,
            InvestmentFlow.type == flow_type,
            InvestmentFlow.amount == amount,
            InvestmentFlow.description == description,
        )
    )
    return result.scalar_one_or_none() is not None


async def _flow_count(
    db: AsyncSession,
    portfolio_id: int,
    flow_date: date,
    flow_type: str,
    amount: float,
    description: str,
) -> int:
    """Сколько таких же операций уже лежит в базе (одинаковые в один день — не редкость)."""
    result = await db.execute(
        select(func.count()).select_from(InvestmentFlow).where(
            InvestmentFlow.portfolio_id == portfolio_id,
            InvestmentFlow.date == flow_date,
            InvestmentFlow.type == flow_type,
            InvestmentFlow.amount == amount,
            InvestmentFlow.description == description,
        )
    )
    return int(result.scalar() or 0)


async def import_report(
    db: AsyncSession,
    portfolio_id: int,
    payload: dict[str, Any],
    *,
    source: str = "hermes",
) -> ImportResult:
    """Import Hermes broker report JSON into portfolio tables."""
    portfolio = await _get_portfolio(db, portfolio_id)

    report_date = _parse_date(payload.get("report_date"), "report_date")
    snapshot_payload = payload.get("snapshot") or {}
    if not snapshot_payload:
        raise InvalidImportPayloadError("snapshot is required")

    snapshot_date = _parse_date(snapshot_payload.get("date"), "snapshot.date")
    total_balance = float(snapshot_payload["total_balance"])
    digest = _payload_hash(payload)

    duplicate = await _find_duplicate_import(db, portfolio_id, report_date, digest)
    if duplicate:
        return ImportResult(
            ok=True,
            import_id=duplicate.id,
            positions_upserted=0,
            flows_inserted=0,
            flows_skipped_duplicate=0,
            duplicate=True,
        )

    await _upsert_snapshot(db, portfolio, snapshot_date, total_balance)
    await db.flush()
    await sync_snapshot_to_goals(db, portfolio)

    # Отчёт за дату — это полный снимок. Исправленный отчёт с той же датой
    # заменяет позиции дня: иначе бумаги, исчезнувшие из отчёта, оставались бы.
    await db.execute(
        delete(Position).where(
            Position.portfolio_id == portfolio.id,
            Position.snapshot_date == snapshot_date,
        )
    )

    positions_payload = payload.get("positions") or []
    total_market_value = sum(float(item.get("market_value") or 0) for item in positions_payload)
    positions_upserted = 0

    for item in positions_payload:
        name = item.get("name") or item.get("ticker") or item.get("isin")
        if not name:
            continue

        maturity_raw = item.get("maturity_date")
        maturity_date = _parse_date(maturity_raw, "positions.maturity_date") if maturity_raw else None
        instrument = await resolve_instrument(
            db,
            name=str(name),
            ticker=item.get("ticker"),
            isin=item.get("isin"),
            asset_type=item.get("asset_type") or "other",
            maturity_date=maturity_date,
            coupon_rate=item.get("coupon_rate"),
        )
        market_value = float(item["market_value"])
        weight_pct = (
            (market_value / total_market_value) * 100.0 if total_market_value else None
        )
        await _upsert_position(
            db,
            portfolio_id=portfolio.id,
            instrument_id=instrument.id,
            snapshot_date=snapshot_date,
            quantity=float(item["quantity"]),
            market_value=market_value,
            avg_price=item.get("avg_price"),
            weight_pct=weight_pct,
        )
        positions_upserted += 1

    flows_inserted = 0
    flows_skipped_duplicate = 0
    seen_in_payload: Counter = Counter()

    for item in payload.get("flows") or []:
        flow_type = item.get("type")
        if flow_type not in VALID_FLOW_TYPES:
            raise InvalidImportPayloadError(f"Unsupported flow type: {flow_type}")

        flow_date = _parse_date(item.get("date"), "flows.date")
        amount = float(item["amount"])
        description = _flow_description(item.get("description"))

        # Одинаковые операции в один день (два одинаковых купона) — не дубли
        # при повторном импорте. Сравниваем количество, а не «есть ли такая».
        key = (flow_date, flow_type, amount, description)
        seen_in_payload[key] += 1
        if seen_in_payload[key] <= await _flow_count(db, portfolio_id, flow_date, flow_type, amount, description):
            flows_skipped_duplicate += 1
            continue

        instrument_name = item.get("name")
        if not instrument_name and item.get("instrument"):
            instrument_name = str(item["instrument"])
        if not instrument_name and (item.get("isin") or flow_type in CLOSED_EXIT_TYPES):
            instrument_name = display_name_from_description(item.get("description"))
        if not instrument_name and item.get("isin"):
            instrument_name = str(item["isin"])

        if instrument_name or item.get("ticker") or item.get("isin") or item.get("instrument"):
            await resolve_instrument(
                db,
                name=str(instrument_name or item.get("instrument") or item.get("isin") or "Unknown"),
                ticker=item.get("ticker"),
                isin=item.get("isin"),
                instrument_ref=item.get("instrument"),
                asset_type=item.get("asset_type") or "other",
            )

        db.add(
            InvestmentFlow(
                portfolio_id=portfolio.id,
                goal_id=portfolio.legacy_goal_id,
                date=flow_date,
                type=flow_type,
                amount=amount,
                description=description,
            )
        )
        flows_inserted += 1

    import_log = ImportLog(
        portfolio_id=portfolio.id,
        report_date=report_date,
        source=source,
        payload_hash=digest,
        status="ok",
        created_at=datetime.utcnow(),
    )
    db.add(import_log)
    await db.flush()

    return ImportResult(
        ok=True,
        import_id=import_log.id,
        positions_upserted=positions_upserted,
        flows_inserted=flows_inserted,
        flows_skipped_duplicate=flows_skipped_duplicate,
    )


CASHFLOW_FLOW_TYPES = (
    "coupon",
    "dividend",
    "deposit",
    "withdrawal",
    "tax",
    "pif_accrual",
    "redemption",
)

INCOME_FLOW_TYPES = ("coupon", "dividend", "pif_accrual", "redemption")

# Облигации → акции → прочее. Внутри группы — по сумме, затем по имени.
INCOME_TYPE_SORT_ORDER = {
    "coupon": 0,
    "dividend": 1,
    "pif_accrual": 2,
    "redemption": 3,
}

SUMMARY_TYPE_MAP = {
    "deposit": "deposits",
    "withdrawal": "withdrawals",
    "coupon": "coupons",
    "dividend": "dividends",
    "tax": "taxes",
}


def primary_income_type(type_amounts: dict[str, int]) -> str:
    """Тип с наибольшей суммой; при равенстве — более ранний в INCOME_TYPE_SORT_ORDER."""
    if not type_amounts:
        return "other"
    return max(
        type_amounts,
        key=lambda flow_type: (
            type_amounts[flow_type],
            -INCOME_TYPE_SORT_ORDER.get(flow_type, 9),
        ),
    )


def sort_cashflow_instruments(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Облигации (купоны), затем акции (дивиденды), затем ПИФ/погашения."""
    return sorted(
        items,
        key=lambda item: (
            INCOME_TYPE_SORT_ORDER.get(item.get("type") or "", 9),
            -(item.get("total") or 0),
            item.get("name") or "",
        ),
    )


COMPOSITION_TYPE_SORT_ORDER = {
    "bond": 0,
    "stock": 1,
    "pif": 2,
}


def effective_composition_type(
    asset_type: str | None,
    *,
    maturity_date: date | str | None = None,
    coupon_rate: float | None = None,
    name: str | None = None,
) -> str:
    """Тип для группировки состава: bond / stock / pif / other."""
    known = (asset_type or "").strip().lower()
    if known in COMPOSITION_TYPE_SORT_ORDER:
        return known
    if maturity_date is not None or coupon_rate is not None:
        return "bond"
    lowered = (name or "").lower()
    if "пиф" in lowered:
        return "pif"
    if "облигац" in lowered or "офз" in lowered:
        return "bond"
    if "акци" in lowered:
        return "stock"
    return known or "other"


def sort_composition_positions(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Облигации, затем акции, затем ПИФ. Внутри группы — по доле."""
    return sorted(
        items,
        key=lambda item: (
            COMPOSITION_TYPE_SORT_ORDER.get(item.get("asset_type") or "", 9),
            -(item.get("weight_pct") or 0),
            -(item.get("market_value") or 0),
            item.get("name") or "",
        ),
    )


CLOSED_INCOME_TYPES = ("coupon", "dividend", "pif_accrual", "tax")
CLOSED_EXIT_TYPES = ("redemption", "sale")


def estimate_position_cost(
    quantity: float,
    avg_price: float | None,
    market_value: float | None = None,
) -> float | None:
    """Стоимость покупки. Если avg_price похожа на % от номинала 1000 — переводим в рубли."""
    if not quantity or avg_price is None:
        return None
    naive = avg_price * quantity
    if market_value and naive > 0 and naive * 4 < market_value:
        return round(avg_price / 100.0 * 1000.0 * quantity, 2)
    return round(naive, 2)


def closed_display_name(
    instrument: Instrument | None,
    flows: list[InvestmentFlow],
) -> str:
    parsed = None
    for flow in flows:
        parsed = display_name_from_description(flow.description)
        if parsed:
            break
    if instrument and instrument.name and not is_isin(instrument.name):
        if not instrument.name.lower().startswith("выкуп"):
            return instrument.name
    return parsed or (instrument.name if instrument else "Неизвестный инструмент")


def _closed_exit_kind(exits: list[InvestmentFlow]) -> str:
    if any(flow.type == "redemption" for flow in exits):
        blob = " ".join((flow.description or "") for flow in exits).lower()
        if "выкуп" in blob:
            return "buyback"
        return "redemption"
    return "sale"


def _empty_summary_row() -> dict[str, int]:
    return {"deposits": 0, "withdrawals": 0, "coupons": 0, "dividends": 0, "taxes": 0}


async def get_portfolio_by_legacy_goal_id(
    db: AsyncSession,
    goal_id: int,
) -> Portfolio | None:
    result = await db.execute(
        select(Portfolio).where(Portfolio.legacy_goal_id == goal_id)
    )
    return result.scalar_one_or_none()


async def list_portfolios(db: AsyncSession) -> list[dict[str, Any]]:
    result = await db.execute(
        select(Portfolio)
        .options(selectinload(Portfolio.goals))
        .order_by(Portfolio.sort_order.asc(), Portfolio.id.asc())
    )
    portfolios = result.scalars().all()
    return [
        {
            "id": p.id,
            "name": p.name,
            "slug": p.slug,
            "type": p.type,
            "legacy_goal_id": p.legacy_goal_id,
            "broker_contract": p.broker_contract,
            "goals": [
                {
                    "id": g.id,
                    "name": g.name,
                    "target_amount": g.target_amount,
                    "current_amount": g.current_amount,
                }
                for g in p.goals
            ],
        }
        for p in portfolios
    ]


async def build_portfolio_analytics(
    db: AsyncSession,
    portfolio_id: int,
) -> dict[str, Any]:
    portfolio = await _get_portfolio(db, portfolio_id)

    snap_res = await db.execute(
        select(InvestmentSnapshot.date, InvestmentSnapshot.total_balance)
        .where(InvestmentSnapshot.portfolio_id == portfolio_id)
        .order_by(InvestmentSnapshot.date.asc())
    )
    snapshots = [
        {"date": str(row.date), "balance": row.total_balance}
        for row in snap_res
    ]

    flow_res = await db.execute(
        select(
            InvestmentFlow.date,
            InvestmentFlow.type,
            InvestmentFlow.amount,
            InvestmentFlow.description,
        )
        .where(InvestmentFlow.portfolio_id == portfolio_id)
        .order_by(InvestmentFlow.date.asc())
    )
    flows = [
        {
            "date": str(row.date),
            "type": row.type,
            "amount": row.amount,
            "description": row.description,
        }
        for row in flow_res
    ]

    totals: dict[str, float] = {}
    for flow in flows:
        totals[flow["type"]] = totals.get(flow["type"], 0) + flow["amount"]

    cashflow_res = await db.execute(
        select(
            func.strftime("%Y", InvestmentFlow.date).label("year"),
            func.strftime("%m", InvestmentFlow.date).label("month"),
            InvestmentFlow.type,
            InvestmentFlow.description,
            func.sum(InvestmentFlow.amount).label("total"),
        )
        .where(
            InvestmentFlow.portfolio_id == portfolio_id,
            InvestmentFlow.type.in_(CASHFLOW_FLOW_TYPES),
        )
        .group_by("year", "month", InvestmentFlow.type, InvestmentFlow.description)
        .order_by("year", "month")
    )

    instruments: dict[str, dict[str, int]] = {}
    instrument_types: dict[str, dict[str, int]] = {}
    summary: dict[str, dict[str, int]] = {}

    for row in cashflow_res:
        ym = f"{row.year}-{row.month}"
        amt = round(row.total)
        if ym not in summary:
            summary[ym] = _empty_summary_row()
        summary_key = SUMMARY_TYPE_MAP.get(row.type)
        if summary_key:
            summary[ym][summary_key] += amt
        if row.type in INCOME_FLOW_TYPES and row.description:
            name = row.description
            instruments.setdefault(name, {})
            instruments[name][ym] = instruments[name].get(ym, 0) + amt
            instrument_types.setdefault(name, {})
            instrument_types[name][row.type] = (
                instrument_types[name].get(row.type, 0) + amt
            )

    all_db_instruments = list((await db.execute(select(Instrument))).scalars().all())

    sorted_instruments = sort_cashflow_instruments(
        [
            {
                "name": name,
                "type": primary_income_type(instrument_types.get(name, {})),
                "months": months,
                "total": sum(months.values()),
                "maturity_date": _cashflow_maturity(
                    name,
                    primary_income_type(instrument_types.get(name, {})),
                    all_db_instruments,
                ),
            }
            for name, months in instruments.items()
        ]
    )

    return {
        "portfolio_id": portfolio_id,
        "goal_id": portfolio.legacy_goal_id,
        "snapshots": snapshots,
        "flows": flows,
        "totals": {key: round(value, 2) for key, value in totals.items()},
        "monthly_cashflow": {
            "instruments": sorted_instruments,
            "summary": summary,
        },
    }


async def build_portfolio_composition(
    db: AsyncSession,
    portfolio_id: int,
) -> dict[str, Any]:
    await _get_portfolio(db, portfolio_id)

    latest_date = (
        await db.execute(
            select(func.max(Position.snapshot_date)).where(
                Position.portfolio_id == portfolio_id
            )
        )
    ).scalar_one_or_none()

    if not latest_date:
        return {
            "portfolio_id": portfolio_id,
            "snapshot_date": None,
            "positions": [],
            "upcoming_maturities": [],
            "closed": await build_closed_positions(
                db, portfolio_id, held_instrument_ids=set()
            ),
        }

    result = await db.execute(
        select(Position, Instrument)
        .join(Instrument, Position.instrument_id == Instrument.id)
        .where(
            Position.portfolio_id == portfolio_id,
            Position.snapshot_date == latest_date,
        )
        .order_by(Position.weight_pct.desc().nullslast(), Position.market_value.desc())
    )

    positions = []
    upcoming_maturities = []
    held_ids: set[int] = set()
    today = date.today()

    for position, instrument in result:
        if position.quantity > 0:
            held_ids.add(instrument.id)
        maturity = effective_bond_maturity(
            instrument.maturity_date,
            instrument.name,
            instrument.ticker,
            instrument.aliases,
        )
        item = {
            "ticker": instrument.ticker,
            "name": instrument.name,
            "asset_type": effective_composition_type(
                instrument.asset_type,
                maturity_date=maturity or instrument.maturity_date,
                coupon_rate=instrument.coupon_rate,
                name=instrument.name,
            ),
            "quantity": position.quantity,
            "market_value": position.market_value,
            "weight_pct": position.weight_pct,
            "avg_price": position.avg_price,
            "maturity_date": maturity.isoformat() if maturity else None,
            "coupon_rate": instrument.coupon_rate,
        }
        positions.append(item)
        if maturity and maturity >= today:
            upcoming_maturities.append(
                {
                    "ticker": instrument.ticker,
                    "name": instrument.name,
                    "maturity_date": maturity.isoformat(),
                    "market_value": position.market_value,
                }
            )

    upcoming_maturities.sort(key=lambda row: row["maturity_date"])
    positions = sort_composition_positions(positions)
    closed = await build_closed_positions(db, portfolio_id, held_instrument_ids=held_ids)

    return {
        "portfolio_id": portfolio_id,
        "snapshot_date": latest_date.isoformat(),
        "positions": positions,
        "upcoming_maturities": upcoming_maturities,
        "closed": closed,
    }


async def build_closed_positions(
    db: AsyncSession,
    portfolio_id: int,
    *,
    held_instrument_ids: set[int],
) -> list[dict[str, Any]]:
    """Закрытые бумаги: sale/redemption, которых уже нет в текущем составе.

    Пустой снимок без продажи не закрывает позицию.
    Нет цены покупки → прибыль = все полученные деньги.
    """
    instruments = list((await db.execute(select(Instrument))).scalars().all())
    flows = (
        await db.execute(
            select(InvestmentFlow).where(
                InvestmentFlow.portfolio_id == portfolio_id,
                InvestmentFlow.type.in_(CLOSED_INCOME_TYPES + CLOSED_EXIT_TYPES),
            )
        )
    ).scalars().all()

    exit_flows = [flow for flow in flows if flow.type in CLOSED_EXIT_TYPES]
    if not exit_flows:
        return []

    groups: dict[str, dict[str, Any]] = {}
    for flow in exit_flows:
        instrument = _match_closed_instrument(flow, instruments)
        if instrument and instrument.id in held_instrument_ids:
            continue
        key = (
            f"id:{instrument.id}"
            if instrument
            else f"name:{normalize_name(closed_display_name(None, [flow]))}"
        )
        entry = groups.setdefault(key, {"instrument": instrument, "exits": [], "related": []})
        if instrument and not entry["instrument"]:
            entry["instrument"] = instrument
        entry["exits"].append(flow)

    if not groups:
        return []

    for flow in flows:
        if flow.type not in CLOSED_INCOME_TYPES:
            continue
        instrument = _match_closed_instrument(flow, instruments)
        if instrument:
            key = f"id:{instrument.id}"
            if key in groups:
                groups[key]["related"].append(flow)
            continue
        name_key = f"name:{normalize_name(closed_display_name(None, [flow]))}"
        if name_key in groups:
            groups[name_key]["related"].append(flow)

    holdings = (
        await db.execute(
            select(Position)
            .where(Position.portfolio_id == portfolio_id)
            .order_by(Position.snapshot_date.asc())
        )
    ).scalars().all()
    last_holding: dict[int, Position] = {}
    for position in holdings:
        if position.quantity > 0:
            last_holding[position.instrument_id] = position

    closed = [
        _closed_position_row(entry["instrument"], entry["exits"], entry["related"], last_holding)
        for entry in groups.values()
        if entry["exits"]
    ]
    closed.sort(
        key=lambda row: (row.get("closed_on") or "", -(abs(row.get("result") or 0))),
        reverse=True,
    )
    return closed


def _match_closed_instrument(
    flow: InvestmentFlow,
    instruments: list[Instrument],
) -> Instrument | None:
    hits = [item for item in instruments if _flow_matches_instrument(flow, item)]
    if hits:
        return max(hits, key=lambda item: len(item.name or ""))
    issuer = display_name_from_description(flow.description)
    if not issuer:
        return None
    named = [item for item in instruments if normalize_name(item.name) == normalize_name(issuer)]
    if named:
        return named[0]
    return None


def _closed_position_row(
    instrument: Instrument | None,
    exits: list[InvestmentFlow],
    related: list[InvestmentFlow],
    last_holding: dict[int, Position],
) -> dict[str, Any]:
    income = round(sum(flow.amount for flow in related), 2)
    exit_amount = round(sum(flow.amount for flow in exits), 2)
    last_exit = max(exits, key=lambda flow: flow.date)
    exit_kind = _closed_exit_kind(exits)

    cost = None
    if instrument:
        holding = last_holding.get(instrument.id)
        if holding:
            cost = estimate_position_cost(
                holding.quantity,
                holding.avg_price,
                holding.market_value,
            )

    received = round(income + exit_amount, 2)
    result = received if cost is None else round(received - cost, 2)

    asset_type = "other"
    if instrument:
        asset_type = effective_composition_type(
            instrument.asset_type,
            maturity_date=instrument.maturity_date,
            coupon_rate=instrument.coupon_rate,
            name=instrument.name,
        )
    if asset_type == "other":
        blob = " ".join((flow.description or "") for flow in exits).lower()
        if "выкуп" in blob or "акци" in blob:
            asset_type = "stock"
        elif "погашен" in blob or "облигац" in blob:
            asset_type = "bond"

    return {
        "instrument_id": instrument.id if instrument else None,
        "name": closed_display_name(instrument, exits),
        "ticker": instrument.ticker if instrument else None,
        "asset_type": asset_type,
        "closed_on": last_exit.date.isoformat(),
        "cost": cost,
        "income": income,
        "exit": exit_amount,
        "exit_kind": exit_kind,
        "result": result,
    }


async def _resolve_instrument_filter(
    db: AsyncSession,
    instrument_ref: str,
) -> Instrument | None:
    ref = instrument_ref.strip()
    if not ref:
        return None

    instruments = list((await db.execute(select(Instrument))).scalars().all())
    ref_lower = ref.lower()
    ref_isins = {isin.lower() for isin in isins_in_text(ref)}
    ref_core = (core_issuer_token(ref) or "").lower()

    scored: list[tuple[int, Instrument]] = []
    for instrument in instruments:
        name_lower = (instrument.name or "").lower()
        ticker_lower = (instrument.ticker or "").lower()
        aliases = {str(alias).lower() for alias in (instrument.aliases or []) if alias}

        if ticker_lower and ticker_lower == ref_lower:
            return instrument
        if name_lower == ref_lower or ref_lower in aliases:
            return instrument

        score = 0
        if ref_isins & (aliases | {ticker_lower, name_lower}):
            score = max(score, 100)
        if any(isin in ref_lower for isin in aliases if len(isin) >= 10):
            score = max(score, 90)
        if len(name_lower) >= 5 and name_lower in ref_lower:
            score = max(score, 40 + len(name_lower))
        if len(ref_lower) >= 8 and ref_lower in name_lower:
            score = max(score, 30 + len(ref_lower))
        inst_core = (core_issuer_token(instrument.name) or "").lower()
        if ref_core and inst_core and ref_core == inst_core:
            score = max(score, 50 + len(ref_core))
        if score:
            scored.append((score, instrument))

    if not scored:
        return None
    scored.sort(key=lambda item: item[0], reverse=True)
    return scored[0][1]


def _flow_matches_instrument(flow: InvestmentFlow, instrument: Instrument) -> bool:
    description = (flow.description or "").lower()
    if not description:
        return False
    return any(needle in description for needle in instrument_match_needles(instrument))


def _payment_matches_filter(
    flow: InvestmentFlow,
    instrument_ref: str,
    resolved: Instrument | None,
) -> bool:
    description = flow.description or ""
    if not description:
        return False
    desc_lower = description.lower()
    ref_lower = instrument_ref.strip().lower()
    if desc_lower == ref_lower:
        return True
    if resolved and _flow_matches_instrument(flow, resolved):
        return True
    if any(isin.lower() in desc_lower for isin in isins_in_text(instrument_ref)):
        return True
    core = core_issuer_token(instrument_ref)
    if core and len(core) >= 4 and core.lower() in desc_lower:
        return True
    return False


def _match_instrument_by_name(
    name: str,
    instruments: list[Instrument],
) -> Instrument | None:
    flow = SimpleNamespace(description=name)
    hits = [item for item in instruments if _flow_matches_instrument(flow, item)]
    if not hits:
        return None
    bonds = [item for item in hits if item.asset_type == "bond"]
    pool = bonds or hits
    return max(pool, key=lambda item: len(item.name or ""))


def _cashflow_maturity(
    name: str,
    flow_type: str,
    instruments: list[Instrument],
) -> str | None:
    if flow_type not in {"coupon", "redemption"}:
        return None
    matched = _match_instrument_by_name(name, instruments)
    maturity = effective_bond_maturity(
        matched.maturity_date if matched else None,
        name,
        matched.name if matched else None,
        matched.ticker if matched else None,
        matched.aliases if matched else None,
    )
    return maturity.isoformat() if maturity else None


async def build_portfolio_payments(
    db: AsyncSession,
    portfolio_id: int,
    *,
    instrument: str | None = None,
    year: int | None = None,
) -> dict[str, Any]:
    await _get_portfolio(db, portfolio_id)

    query = (
        select(InvestmentFlow)
        .where(
            InvestmentFlow.portfolio_id == portfolio_id,
            InvestmentFlow.type.in_(INCOME_FLOW_TYPES + ("tax", "sale")),
        )
        .order_by(InvestmentFlow.date.desc())
    )

    if year is not None:
        query = query.where(func.strftime("%Y", InvestmentFlow.date) == f"{year:04d}")

    flows = (await db.execute(query)).scalars().all()

    resolved = None
    if instrument:
        resolved = await _resolve_instrument_filter(db, instrument)
        flows = [
            flow
            for flow in flows
            if _payment_matches_filter(flow, instrument, resolved)
        ]

    payments = [
        {
            "date": flow.date.isoformat(),
            "type": flow.type,
            "amount": flow.amount,
            "description": flow.description,
        }
        for flow in flows
    ]

    return {
        "portfolio_id": portfolio_id,
        "instrument": instrument,
        "instrument_name": resolved.name if resolved else instrument,
        "year": year,
        "payments": payments,
    }
