from datetime import date,timedelta
from fastapi import APIRouter,Request,HTTPException,Header
from fastapi.responses import HTMLResponse
from app.web.deps import templates,get_flow_data
from app.db.database import async_session
from app.services import insights as ins
from starlette.concurrency import run_in_threadpool
router=APIRouter()

def report(start,end):
    with ins.db() as c:
        c.execute('begin')
        return ins.stats(c,str(start),str(end))

@router.get('/stats')
def stats_page(request:Request,start:date=None,end:date=None):
    end=end or date.today()-timedelta(days=1);start=start or end-timedelta(days=29)
    data=report(start,end)
    return templates.TemplateResponse(request,'stats.html',{'request':request,'z':data},headers={'Cache-Control':'private, no-store'})

@router.post('/stats/morning')
def morning(x_planner:str=Header()):return ins.lock_day()

@router.get('/stats/morning')
def current_morning():
    with ins.db() as c:
        r=c.execute('select ids from insight_days where day=?',(str(date.today()),)).fetchone()
        return {'day':str(date.today()),'count':len(ins.json.loads(r[0])) if r else None}

@router.post('/stats/mark')
def mark(day:date,tid:int,extra:int,x_planner:str=Header()):
    plans=report(day,day)['plans']
    if not plans or tid not in plans[0]['left'] or (extra and extra not in plans[0]['extra']):raise HTTPException(422)
    with ins.db() as c:c.execute('insert or replace into insight_links values(?,?,?)',(str(day),tid,extra))
    return {'ok':True}

@router.post('/stats/explain')
async def ai(start:date,end:date,x_planner:str=Header(),tid:int=0):
    return await ins.explain(await run_in_threadpool(report,start,end),tid)

@router.get("/api/stats/flow", response_class=HTMLResponse)
async def get_stats_flow(request: Request, period: str = "month"):
    """Блок «Поток задач» целиком — период переключается кнопками в шапке блока."""
    if period not in ("week", "month", "year"):
        period = "month"
    async with async_session() as db:
        flow = await get_flow_data(db, period)

    return templates.TemplateResponse(request, "partials/stats_flow.html", {
        "request": request,
        "flow": flow,
    })