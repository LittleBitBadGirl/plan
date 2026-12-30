import asyncio
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from pathlib import Path

from app.utils.logger import app_logger
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from app.db.database import init_db, async_session
from app.db.seed import seed_categories, seed_reading_categories
from app.api.tasks import router as tasks_router
from app.api.categories import router as categories_router
from app.api.recurring import router as recurring_router
from app.api.habits import router as habits_router
from app.api.period import router as period_router
from app.api.ai import router as ai_router
from app.api.screenshot import router as screenshot_router
from app.api.offline import router as offline_router
from app.web.pages import router as web_router
from app.web.auth_routes import router as auth_router
from app.config import settings
from app.middleware import ApiAuthMiddleware
from app.services.rollover_service import rollover_overdue_tasks
from app.services.recurring_service import generate_recurring_tasks
from app.services.backup_service import create_backup
from app.services.calendar_sync_service import sync_calendar_events


async def _link_retellings_job() -> None:
    """Связать пересказы с книгами из «Читать» — ночной догоняющий прогон.

    Голосовые с мыслями Вера пишет днём, серверный Hermes связывает их сразу.
    Ночью догоняем то, что не связалось: например, книгу добавили в список
    «Читать» уже после записи.
    """
    from app.services.retelling_service import link_retellings

    try:
        async with async_session() as db:
            report = await link_retellings(db)
    except Exception as exc:  # noqa: BLE001 — связка не важнее остальных задач
        app_logger.warning(f"Retellings link skipped: {exc}")
        return
    if report.linked or report.unmatched:
        app_logger.info(
            f"Пересказы: связано {len(report.linked)}, без книги {len(report.unmatched)}"
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifespan: инициализация БД и seed категорий"""
    app_logger.info("🚀 Запуск планировщика задач...")

    # Пустой API_TOKEN выключает всю авторизацию — на VPS это недопустимо.
    # В тестах/локально токена нет намеренно, поэтому только предупреждение.
    if not settings.api_token.strip():
        app_logger.warning("API_TOKEN не задан — веб и API без авторизации")
    
    # Startup
    await init_db()

    # Seed категорий, если БД пуста
    async with async_session() as db:
        await seed_categories(db)
        # Категории чтения досеиваются всегда: если их удалили, они вернутся.
        await seed_reading_categories(db)
        await db.commit()

    # Сделать бэкап при запуске
    await create_backup()

    # Перенос просроченных задач при запуске
    rollover_result = await rollover_overdue_tasks()

    # Догоняющая генерация периодических: если в 00:05 сервер спал, вхождения
    # на сегодня не создались бы до следующего года… точнее, до завтра.
    try:
        await generate_recurring_tasks()
    except Exception as e:
        app_logger.warning(f"Recurring generation on startup skipped: {e}")

    # APScheduler — фоновые задачи
    scheduler = AsyncIOScheduler()

    # Бэкап БД ежедневно в 00:01
    scheduler.add_job(
        create_backup,
        CronTrigger(hour=0, minute=1),
        id="backup_db",
        name="Резервное копирование БД",
    )

    # Генерация периодических задач ежедневно в 00:05
    scheduler.add_job(
        generate_recurring_tasks,
        CronTrigger(hour=0, minute=5),
        id="generate_recurring",
        name="Генерация периодческих задач",
    )

    # Перенос просроченных задач ежедневно в 00:10
    scheduler.add_job(
        rollover_overdue_tasks,
        CronTrigger(hour=0, minute=10),
        id="rollover_tasks",
        name="Перенос просроченных задач",
    )

    # Связка пересказов с книгами в «Читать» ежедневно в 23:50
    scheduler.add_job(
        _link_retellings_job,
        CronTrigger(hour=23, minute=50),
        id="link_retellings",
        name="Связка пересказов с книгами",
    )

    calendar_active = settings.calendar_sync_enabled or (
        settings.google_calendar_sync_enabled and settings.google_calendar_ical_url
    )
    if calendar_active:
        scheduler.add_job(
            sync_calendar_events,
            IntervalTrigger(minutes=30),
            id="calendar_sync",
            name="Синхронизация календарей",
        )

    scheduler.start()
    app_logger.info("📅 APScheduler запущен")
    app_logger.info("✅ Планировщик запущен")

    async def _startup_calendar_sync() -> None:
        if not calendar_active:
            return
        try:
            await asyncio.wait_for(sync_calendar_events(), timeout=45.0)
        except Exception as e:
            app_logger.warning(f"Calendar sync on startup skipped: {e}")

    asyncio.create_task(_startup_calendar_sync())

    yield

    # Shutdown
    app_logger.info("🛑 Остановка планировщика...")
    scheduler.shutdown()


app = FastAPI(
    title="Task Planner",
    description="Персональный планировщик задач",
    version="0.1.0",
    lifespan=lifespan,
)

app.add_middleware(ApiAuthMiddleware)

# CORS: интерфейс живёт на том же домене, чужим origin'ам хватает чтения без
# cookie. Раньше стояло allow_origins=["*"] + allow_credentials=True — браузеры
# такой набор отклоняют, а по смыслу это раздача входа кому угодно.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "HEAD", "OPTIONS"],
    allow_headers=["*"],
)

# Статические файлы (веб-интерфейс)
static_dir = Path(__file__).parent / "web" / "static"
app.mount("/web/static", StaticFiles(directory=str(static_dir)), name="web_static")

# Статические файлы (загрузки)
uploads_dir = Path(__file__).parent.parent / "uploads"
uploads_dir.mkdir(exist_ok=True)
app.mount("/uploads", StaticFiles(directory=str(uploads_dir)), name="uploads")

# Офлайн-слой PWA. Отдаём ровно нужные файлы, а не весь каталог: в pwa/ лежат
# ещё ARCHITECTURE.md и README.md, и они не должны быть публичными.
pwa_dir = Path(__file__).parent.parent / "pwa"


def _pwa_file(name: str, media_type: str):
    """Отдать файл офлайн-слоя без кэширования (иначе обновления не доедут)."""
    path = pwa_dir / name
    if not path.exists():
        return JSONResponse(status_code=404, content={"detail": f"{name} не найден"})
    return FileResponse(
        path,
        media_type=media_type,
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.get("/sw.js", include_in_schema=False)
async def service_worker():
    """Service worker отдаётся из корня, иначе его область — только /pwa/.

    Заголовок Service-Worker-Allowed нужен, чтобы воркер управлял всем сайтом,
    а не только своим каталогом.
    """
    response = _pwa_file("sw.js", "application/javascript")
    if isinstance(response, FileResponse):
        response.headers["Service-Worker-Allowed"] = "/"
    return response


@app.get("/pwa/offline.js", include_in_schema=False)
async def pwa_offline_script():
    """Клиентский офлайн-слой: срез задач, очередь правок, слияние."""
    return _pwa_file("offline.js", "application/javascript")


@app.get("/pwa/offline.html", include_in_schema=False)
async def pwa_offline_page():
    """Заглушка «нет сети» со списком сохранённых страниц."""
    return _pwa_file("offline.html", "text/html")


# Роуты
app.include_router(tasks_router)
app.include_router(categories_router)
app.include_router(recurring_router)
app.include_router(habits_router)
app.include_router(period_router)
app.include_router(ai_router)
app.include_router(screenshot_router)
app.include_router(offline_router)
app.include_router(auth_router)
app.include_router(web_router)

# Личная библиотека файлов (книги для «Читать»): вне /uploads, под токеном.
from app.web.routes.library import router as library_router
app.include_router(library_router)


@app.get("/api/health")
async def health():
    """Проверка здоровья"""
    return {"status": "ok", "version": "0.1.0"}


@app.get("/api/ping")
async def ping():
    """Проверка: какая версия кода задеплоена."""
    import subprocess, os
    try:
        sha = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, cwd=os.path.dirname(__file__) + "/.."
        ).stdout.strip()
    except Exception:
        sha = "unknown"
    return {"status": "ok", "commit": sha, "note": "debug handler active"}


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    """Глобальный обработчик ошибок — пишет в файл для отладки."""
    import traceback, os
    tb = traceback.format_exc()
    msg = f"{type(exc).__name__}: {exc}"
    app_logger.error(f"Ошибка: {exc}", exc_info=True)
    
    # Write to debug file
    try:
        debug_dir = os.path.join(os.path.dirname(__file__), "..", "uploads")
        os.makedirs(debug_dir, exist_ok=True)
        with open(os.path.join(debug_dir, "last_error.txt"), "w") as f:
            f.write(f"URL: {request.url}\n")
            f.write(f"Method: {request.method}\n")
            f.write(f"Error: {msg}\n")
            f.write(f"Traceback:\n{tb}\n")
    except Exception:
        pass
    
    # Наружу — только факт ошибки. Трейсбек и путь к debug-файлу остаются
    # в логе и в uploads/last_error.txt (uploads теперь под авторизацией).
    return JSONResponse(
        status_code=500,
        content={"detail": "Внутренняя ошибка сервера"},
    )


@app.exception_handler(404)
async def not_found_handler(request: Request, exc: Exception):
    return JSONResponse(
        status_code=404,
        content={"detail": "Не найдено"},
    )
