from pathlib import Path
from fastapi import APIRouter, Request, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from app.web.deps import templates

router = APIRouter()
media = Path(__file__).resolve().parents[3] / 'private_exercises'

@router.get('/exercises', response_class=HTMLResponse)
async def exercise_page(request: Request):
    return templates.TemplateResponse(request, 'exercises.html', {})

@router.get('/exercises/media/{name}')
async def exercise_clip(name: str):
    if name not in {'neck.mp4', 'cover.jpg', 'frambini.jpg', 'frambini.mp4'}:
        raise HTTPException(404)
    return FileResponse(media / name, headers={'Cache-Control': 'private, no-store'})
