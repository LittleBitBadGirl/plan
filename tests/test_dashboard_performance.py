"""Perf/regression tests for dashboard hot path."""
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from app.models.task import Task
from app.web.deps import (
    _today_roots_with_sub_completions,
    append_today_stats_oob,
    get_dashboard_day_stats,
)


@pytest.mark.asyncio
async def test_dashboard_html_does_not_auto_sync_calendar(client):
    """На load дашборда не должно быть hx-trigger load → calendar sync."""
    called = {"sync": False}

    async def fake_refresh(*args, **kwargs):
        called["sync"] = True
        return {"upserted": 0}

    with patch(
        "app.services.calendar_sync_service.refresh_calendar_events",
        side_effect=fake_refresh,
    ):
        resp = await client.get("/")

    assert resp.status_code == 200
    assert 'hx-trigger="load' not in resp.text
    assert called["sync"] is False


@pytest.mark.asyncio
async def test_dashboard_calendar_sync_only_via_manual_button(client):
    """Sync endpoint вызывается только явным POST, не GET /."""
    mock_refresh = AsyncMock(return_value={"fetched": 0, "upserted": 0})

    with patch("app.web.routes.calendar.refresh_calendar_events", mock_refresh):
        await client.get("/")
        assert mock_refresh.await_count == 0

        resp = await client.post("/api/calendar/sync")
        assert resp.status_code == 200
        assert mock_refresh.await_count == 1


@pytest.mark.asyncio
async def test_today_roots_ignores_old_completed_subtasks(db):
    """Родитель не подтягивается из подзадачи, закрытой месяц назад."""
    today = date.today()
    old = datetime.now(timezone.utc) - timedelta(days=30)

    parent = Task(title="Old parent", due_date=today - timedelta(days=30), status="новая", source="web")
    db.add(parent)
    await db.flush()

    db.add(Task(
        title="Old sub",
        parent_task_id=parent.id,
        status="выполнена",
        completed_at=old,
        source="web",
    ))
    for i in range(50):
        p = Task(title=f"P{i}", due_date=today - timedelta(days=60), status="новая", source="web")
        db.add(p)
        await db.flush()
        db.add(Task(
            title=f"S{i}",
            parent_task_id=p.id,
            status="выполнена",
            completed_at=old,
            source="web",
        ))
    await db.commit()

    roots = await _today_roots_with_sub_completions(db, today)
    root_ids = {r.id for r in roots}
    assert parent.id not in root_ids


@pytest.mark.asyncio
async def test_today_roots_includes_sub_completed_today(db):
    """Родитель подтягивается, если подзадача закрыта сегодня."""
    today = date.today()
    parent = Task(title="Parent", due_date=today, status="новая", source="web")
    db.add(parent)
    await db.flush()
    db.add(Task(
        title="Sub today",
        parent_task_id=parent.id,
        status="выполнена",
        completed_at=datetime.now(timezone.utc),
        source="web",
    ))
    await db.commit()

    roots = await _today_roots_with_sub_completions(db, today)
    assert parent.id in {r.id for r in roots}


@pytest.mark.asyncio
async def test_complete_task_returns_oob_not_full_list(client, db):
    """Complete root task — OOB hide + stats, без re-render всего списка."""
    today = date.today()
    task = Task(title="Complete me", planned_for=today, status="новая", source="web")
    db.add(task)
    await db.commit()
    await db.refresh(task)

    resp = await client.post(
        f"/tasks/{task.id}/complete",
        headers={"HX-Target": f"task-{task.id}"},
    )
    assert resp.status_code == 200
    assert "Нет задач на сегодня" not in resp.text
    assert 'hx-swap-oob="true"' in resp.text
    assert f'id="task-{task.id}"' in resp.text
    assert 'id="today-stats-counter"' in resp.text


@pytest.mark.asyncio
async def test_delete_task_returns_oob_not_full_list(client, db):
    """Delete root task с дашборда — OOB hide, без full list."""
    today = date.today()
    task = Task(title="Delete me", due_date=today, status="новая", source="web")
    db.add(task)
    await db.commit()
    await db.refresh(task)

    resp = await client.request(
        "DELETE",
        f"/tasks/{task.id}",
        headers={"HX-Target": f"task-{task.id}"},
    )
    assert resp.status_code == 200
    assert "Нет задач на сегодня" not in resp.text
    assert f'id="task-{task.id}"' in resp.text
    assert 'hx-swap-oob="true"' in resp.text


@pytest.mark.asyncio
async def test_dashboard_day_stats_loads_recurring_once(db):
    """Bundle stats — один запрос recurring templates за проход."""
    today = date.today()
    parent = Task(title="Bundle parent", planned_for=today, status="новая", source="web")
    db.add(parent)
    await db.flush()
    for i in range(3):
        db.add(Task(title=f"Sub {i}", parent_task_id=parent.id, status="новая", source="web"))
    await db.commit()

    with patch(
        "app.services.recurring_schedule.load_active_recurring_templates",
        wraps=__import__(
            "app.services.recurring_schedule", fromlist=["load_active_recurring_templates"]
        ).load_active_recurring_templates,
    ) as mock_load:
        bundle = await get_dashboard_day_stats(db, today)
        assert mock_load.await_count == 1
        assert bundle.subtask_progress["parent_total"] == 1
        assert bundle.subtask_progress["subtask_total"] == 3


@pytest.mark.asyncio
async def test_append_today_stats_oob_uses_single_bundle(db):
    """HTMX OOB — один bundle вместо каскада stats-вызовов."""
    today = date.today()
    db.add(Task(title="Leaf", planned_for=today, status="новая", source="web"))
    await db.commit()

    with patch("app.web.deps.get_dashboard_day_stats", wraps=get_dashboard_day_stats) as mock_bundle:
        html = await append_today_stats_oob("", db)
        assert mock_bundle.await_count == 1
        assert 'id="today-stats-counter"' in html
        assert 'id="today-subtask-stats-block"' in html
        assert 'id="ai-warning-block"' in html


@pytest.mark.asyncio
async def test_load_period_entries_for_dashboard_covers_full_history(db):
    """Дашборд считает средние по всей истории, а не по окну в 120 дней.

    С окном в ноябре 2026 из средних выпадали циклы мая–июля, и карточка
    расходилась с /cycle. Узкая выборка теперь только явным window_days.
    """
    from app.models.period_entry import PeriodEntry
    from app.web.deps import PERIOD_DASHBOARD_WINDOW_DAYS, load_period_entries_for_dashboard

    today = date.today()
    old_day = today - timedelta(days=PERIOD_DASHBOARD_WINDOW_DAYS + 10)
    recent_day = today - timedelta(days=5)
    db.add(PeriodEntry(date=old_day, has_pain=False))
    db.add(PeriodEntry(date=recent_day, has_pain=True))
    await db.commit()

    default_dates = {e.date for e in await load_period_entries_for_dashboard(db, today)}
    assert recent_day in default_dates
    assert old_day in default_dates, "вся история: отметки старше окна тоже нужны"

    narrow_dates = {
        e.date
        for e in await load_period_entries_for_dashboard(
            db, today, window_days=PERIOD_DASHBOARD_WINDOW_DAYS
        )
    }
    assert recent_day in narrow_dates
    assert old_day not in narrow_dates


@pytest.mark.asyncio
async def test_load_habit_logs_map_batch(db):
    """Batch habit logs — один запрос на все привычки текущего цикла."""
    from app.api.habits import load_habit_logs_map
    from app.models.habit import Habit
    from app.models.habit_log import HabitLog

    today = date.today()
    habits = []
    for i in range(5):
        h = Habit(title=f"Habit {i}", start_date=today, current_cycle=1 if i < 3 else 2)
        db.add(h)
        habits.append(h)
    await db.flush()

    for h in habits[:3]:
        db.add(HabitLog(habit_id=h.id, cycle_number=1, date=today - timedelta(days=1)))
    for h in habits[3:]:
        db.add(HabitLog(habit_id=h.id, cycle_number=2, date=today))
    await db.commit()

    logs_map = await load_habit_logs_map(db, habits)
    assert len(logs_map) == 5
    assert (today - timedelta(days=1)).isoformat() in logs_map[habits[0].id]
    assert today.isoformat() in logs_map[habits[3].id]
    assert today.isoformat() not in logs_map[habits[0].id]


@pytest.mark.asyncio
async def test_dashboard_does_not_run_rollover_on_get(client):
    """GET / не вызывает rollover — только startup + cron."""
    mock_rollover = AsyncMock(return_value={"moved": 0})

    with patch("app.services.rollover_service.rollover_overdue_tasks", mock_rollover):
        resp = await client.get("/")

    assert resp.status_code == 200
    assert mock_rollover.await_count == 0


@pytest.mark.asyncio
async def test_dashboard_habits_use_batch_logs(db):
    """5 привычек — habits + один batch logs, без N+1."""
    from app.api.habits import load_habit_logs_map
    from app.models.habit import Habit
    from app.models.habit_log import HabitLog
    from sqlalchemy.ext.asyncio import AsyncSession

    today = date.today()
    habits = []
    for i in range(5):
        h = Habit(title=f"H{i}", start_date=today)
        db.add(h)
        habits.append(h)
    await db.flush()
    for h in habits:
        db.add(HabitLog(habit_id=h.id, cycle_number=1, date=today))
    await db.commit()

    execute_calls = {"n": 0}
    original_execute = AsyncSession.execute

    async def counting_execute(self, *args, **kwargs):
        execute_calls["n"] += 1
        return await original_execute(self, *args, **kwargs)

    with patch.object(AsyncSession, "execute", counting_execute):
        await load_habit_logs_map(db, habits)

    assert execute_calls["n"] == 1


@pytest.mark.asyncio
async def test_jinja_template_cache_enabled():
    """Шаблоны кэшируются — повторный get_template не читает с диска."""
    from app.web.deps import templates

    assert templates.env.cache is not None
    tpl1 = templates.env.get_template("dashboard.html")
    tpl2 = templates.env.get_template("dashboard.html")
    assert tpl1 is tpl2
