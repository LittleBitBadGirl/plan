"""Личная библиотека файлов: книги и документы для «Читать».

Положить файл в /uploads нельзя — этот префикс публичный (см. app/auth.py),
и тогда книга раздавалась бы кому угодно без логина. Здесь файлы лежат вне
публичных путей, а маршрут закрыт тем же токеном, что и остальной планер.
"""

from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

router = APIRouter()

LIBRARY_DIR = Path(__file__).resolve().parents[3] / "library"

MEDIA_TYPES = {
    ".epub": "application/epub+zip",
    ".fb2": "application/x-fictionbook+xml",
    ".pdf": "application/pdf",
    ".mobi": "application/x-mobipocket-ebook",
    ".djvu": "image/vnd.djvu",
    ".zip": "application/zip",
}


@router.get("/library/{name}")
async def library_file(name: str):
    """Отдать файл из библиотеки. Только по имени, без вложенных путей."""
    if "/" in name or "\\" in name or name.startswith("."):
        raise HTTPException(status_code=404, detail="Файл не найден")
    path = (LIBRARY_DIR / name).resolve()
    if path.parent != LIBRARY_DIR.resolve() or not path.is_file():
        raise HTTPException(status_code=404, detail="Файл не найден")
    suffix = path.suffix.lower()
    return FileResponse(
        path,
        media_type=MEDIA_TYPES.get(suffix, "application/octet-stream"),
        filename=path.name,
    )
