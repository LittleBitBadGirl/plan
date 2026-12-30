from fastapi import APIRouter,Request,HTTPException
from fastapi.responses import JSONResponse
from app.db.database import async_session
from app.models.task import Task
from sqlalchemy import text,select
from datetime import date,timedelta
import httpx,json,re
router=APIRouter(prefix='/tasks/strategy-2027')
items=[(0, 0, 'Доход', 'Мастермайнд и канал «Больше»', 'Проект', 'Выписать одну идею из записи мастермайнда'), (0, 1, 'Доход', 'Изучить консультации как клиент', 'Проект', 'Сформулировать запрос на пробную консультацию'), (0, 2, 'Доход', 'Собрать предложение', 'Проект', 'Описать один результат консультации'), (0, 3, 'Доход', 'Доделать личный сайт', 'Проект', 'Написать три строки о себе для сайта'), (0, 4, 'Доход', 'Найти клиентов и получить первую оплату', 'Проект', 'Выбрать площадку для первого предложения'), (0, 5, 'Доход', 'Продать первый путеводитель', 'Проект', 'Выбрать первые три точки для гайда'), (0, 6, 'Доход', 'Проверить спрос на мини-приложение', 'Проект', 'Спросить знакомого об одной рутинной задаче'), (0, 7, 'Доход', 'Выйти на 50 000 ₽ в месяц к декабрю', 'Проект', 'Посчитать доход от экспериментов'), (1, 0, 'Финансы', 'Подушка 1 млн ₽', 'Привычка', 'Проверить план пополнения подушки'), (1, 1, 'Финансы', 'Пополнить ИИС на 400 000 ₽', 'Привычка', 'Сверить пополнения ИИС с планом'), (1, 2, 'Финансы', 'Авто: 10 000 ₽ в месяц, решение в июне', 'Проект', 'Выписать сроки погашений к июню'), (1, 3, 'Финансы', 'Сверить портфели со сроками целей', 'Проект', 'Проверить срок одной финансовой цели'), (1, 4, 'Финансы', 'Рассчитать путь к 30–50 млн ₽ за 15 лет', 'Проект', 'Записать исходные данные для расчёта капитала'), (1, 5, 'Финансы', 'Бюджет на беременность и декрет', 'Проект', 'Вынести расходы на няню в отдельную строку'), (1, 6, 'Финансы', 'До 200 000 ₽ на свои проекты', 'Проект', 'Установить лимит на первый эксперимент'), (1, 7, 'Финансы', 'Ежемесячный обзор финансов', 'Привычка', 'Сверить план и расходы месяца'), (2, 0, 'Работа и время', 'Передать БТ менеджеру', 'Проект', 'Составить перечень документов для передачи БТ'), (2, 1, 'Работа и время', 'Запустить сводки Гермеса', 'Проект', 'Выбрать три сигнала для сводки'), (2, 2, 'Работа и время', 'Проверять проекты точечно', 'Привычка', 'Проверить статусы одним блоком'), (2, 3, 'Работа и время', 'Развивать самостоятельность команды', 'Качество', 'Спросить менеджера, какое решение он предлагает'), (2, 4, 'Работа и время', 'Группировать созвоны', 'Привычка', 'Предложить клиентам два соседних слота'), (2, 5, 'Работа и время', 'Тренировать речь и переговоры', 'Качество', 'На встрече начать с главной мысли'), (2, 6, 'Работа и время', 'Освоить продажи SDD', 'Проект', 'Сформулировать пользу SDD для клиента'), (2, 7, 'Работа и время', 'Обсудить индексацию к лету', 'Проект', 'Записать один результат для разговора об индексации'), (3, 0, 'Здоровье', 'Пройти чекап', 'Проект', 'Составить список вопросов для чекапа'), (3, 1, 'Здоровье', 'С 1 января попробовать бросить курить', 'Проект', 'Продумать план на случай, когда рядом курят'), (3, 2, 'Здоровье', 'Зарядка по 5 минут ежедневно', 'Привычка', 'Сделать 5 минут зарядки'), (3, 3, 'Здоровье', 'Падел, теннис или баскетбол', 'Привычка', 'Найти свободный корт на неделю'), (3, 4, 'Здоровье', 'Выносливость, гибкость и осанка', 'Привычка', 'Выбрать упражнение на гибкость'), (3, 5, 'Здоровье', 'Готовая еда дома без готовки', 'Привычка', 'Проверить запас еды без готовки'), (3, 6, 'Здоровье', 'Массаж раз в неделю', 'Привычка', 'Запланировать массаж'), (3, 7, 'Здоровье', 'Беречь сон от ночного скроллинга', 'Привычка', 'Перед сном отложить телефон'), (4, 0, 'Материнство', 'Проверить репродуктивное здоровье', 'Проект', 'Записать вопросы к врачу'), (4, 1, 'Материнство', 'Консультация у Ксюши или по её совету', 'Проект', 'Уточнить у Ксюши возможность консультации'), (4, 2, 'Материнство', 'Уточнить доступность того же донора', 'Проект', 'Уточнить порядок проверки доступности донора'), (4, 3, 'Материнство', 'Согласовать план с врачом', 'Проект', 'Записать следующий согласованный с врачом шаг'), (4, 4, 'Материнство', 'Стоимость процедур, беременности и родов', 'Проект', 'Составить список статей расходов'), (4, 5, 'Материнство', 'Бюджет двух лет с няней', 'Проект', 'Создать черновик бюджета первых двух лет'), (4, 6, 'Материнство', 'Декрет и возвращение к работе', 'Проект', 'Описать вариант гибкого графика'), (4, 7, 'Материнство', 'К концу года решить вопрос о сроках', 'Проект', 'Записать критерии готовности'), (5, 0, 'Даня', 'Выходной вместе, когда мы рядом', 'Привычка', 'Выбрать занятие на выходной'), (5, 1, 'Даня', 'Если переедет — в Москву ежемесячно', 'Привычка', 'Согласовать даты поездки в Москву'), (5, 2, 'Даня', 'Наши традиции', 'Привычка', 'Придумать очередной выпуск своей традиции'), (5, 3, 'Даня', 'Связь на расстоянии по возрасту', 'Привычка', 'Записать Дане короткое голосовое'), (5, 4, 'Даня', 'Вместе открывать новые места', 'Привычка', 'Выбрать новое место для прогулки'), (5, 5, 'Даня', 'Пробовать новое: «Будь готов обжечься»', 'Качество', 'Придумать безопасный опыт для Дани'), (5, 6, 'Даня', 'Больше разговоров и игр', 'Качество', 'Задать Дане открытый вопрос и выслушать'), (5, 7, 'Даня', 'Время себе без вины, пока Даня занят', 'Качество', 'Выделить паузу для себя, пока Даня занят'), (6, 0, 'Общение', 'Знакомства на Бали и в Дананге', 'Проект', 'Найти одну открытую встречу поблизости'), (6, 1, 'Общение', 'Новый круг в Петербурге', 'Проект', 'Написать знакомому в Петербурге'), (6, 2, 'Общение', 'Клубы и мастермайнды', 'Привычка', 'Выбрать дискуссионную встречу'), (6, 3, 'Общение', 'Знакомства через спорт и поездки', 'Привычка', 'Найти группу для совместной игры'), (6, 4, 'Общение', 'Живые встречи 4 дня в неделю', 'Привычка', 'Предложить кому-то встретиться'), (6, 5, 'Общение', 'Глубокие разговоры', 'Качество', 'Задать собеседнику один вопрос по сути'), (6, 6, 'Общение', 'Собрать свою встречу', 'Проект', 'Выбрать тему первого завтрака'), (6, 7, 'Общение', 'Открытость отношениям без поиска', 'Качество', 'Замечать взаимную инициативу в общении'), (7, 0, 'Дом и свобода', 'Выбрать, где жить после зимовки', 'Проект', 'Записать критерии выбора жилья'), (7, 1, 'Дом и свобода', 'Сравнить расходы по трём сценариям', 'Проект', 'Сравнить расходы на аренду и дом'), (7, 2, 'Дом и свобода', 'Самостоятельно передвигаться', 'Проект', 'Продумать транспорт на март'), (7, 3, 'Дом и свобода', 'Проверить дом и срочные работы', 'Проект', 'Осмотреть дом и записать срочное'), (7, 4, 'Дом и свобода', 'Если останусь — обустроить второй этаж', 'Проект', 'Составить список материалов для второго этажа'), (7, 5, 'Дом и свобода', 'Починить посудомойку', 'Проект', 'Уточнить модель посудомойки'), (7, 6, 'Дом и свобода', 'В марте заметить бытовые неудобства', 'Проект', 'Записать одно бытовое неудобство'), (7, 7, 'Дом и свобода', 'Упростить или делегировать быт', 'Проект', 'Выбрать рутинное дело для делегирования')]
places=['Не указано','Чиангмай','Бали','Дананг','Петербург','Дом за городом','Москва','Другая поездка']
def valid(req):
 if req.headers.get('x-focus')!='1':raise HTTPException(403)
def out(x):return JSONResponse(x,headers={'Cache-Control':'private, no-store'})
async def options(db,today,place):
 hist=(await db.execute(text('select day,code from focus27 order by day desc'))).all()
 tasks=(await db.execute(select(Task.id,Task.title,Task.status,Task.planned_for).where(Task.is_archived.is_not(True),Task.status.notin_(['выполнена','отложена'])))).all()
 opened={t.title:t for t in tasks};counts=[0]*8;last={};chosen=[]
 for d,k in hist:
  if d==str(today):chosen.append(k)
  if d>=str(today-timedelta(days=29)):counts[k//8 if k<64 else k-64]+=1
  last.setdefault(k,(today-date.fromisoformat(d)).days)
 groups=[[] for _ in range(8)]
 for k,(n,j,g,title,typ,step) in enumerate(items):
  if k in (59,60,61,62) and place!=5:continue
  if k==48 and place not in [2,3]:continue
  if k in (40,44,47) and place not in (4,5,6):continue
  if k==41:continue
  if k==28 and place==0:step="Выбрать упражнение на гибкость"
  if 32<=k<=35 and today<date(2027,9,1):continue
  if k==39 and today<date(2027,11,1):continue
  if k==23 and today<date(2027,5,1):continue
  if k==25 and today<date(2027,1,1):continue
  if k==26:step='Сделать 5 минут зарядки'
  if k==48:step='Найти открытую встречу: '+places[place]
  if typ=='Проект' and k in last and step not in opened:continue
  if last.get(k,999)<(7 if k in (8,9,15,27,30,40) else 2 if typ=='Качество' else 1) and step not in opened:continue
  groups[n].append(dict(k=k,g=g,typ=typ,title=title,step=step,why='Уже есть в задачах' if step in opened else 'В плане за 30 дней: '+str(counts[n]),score=(0 if step in opened else 1,k in last,(j-today.toordinal())%8 if typ!='Проект' else j)))
 for n,gr in enumerate(groups):
  gr.sort(key=lambda i:i['score'])
  fallback='Выбрать следующий шаг: '+items[n*8][2]
  gr.append(dict(k=64+n,g=items[n*8][2],typ='Проект',title='Пересмотр направления',step=fallback,why='Уточнить план'))
 return groups,chosen,counts,opened
@router.get('/focus')
async def get_focus(request:Request,place:int=0):
 if place not in range(len(places)):raise HTTPException(422)
 today=date.today()
 async with async_session() as db:
  groups,_,counts,_=await options(db,today,place)
  chosen=(await db.execute(text('select label from focus27 where day=:day'),{'day':str(today)})).scalars().all()
 return out(dict(day=str(today),groups=groups,chosen=chosen,counts=counts,places=places))
@router.post('/choose')
async def choose(request:Request):
 valid(request);p=await request.json();today=date.today();place=p.get('place');ks=p.get('keys')
 if p.get('day')!=str(today) or not isinstance(place,int) or place not in range(len(places)) or not isinstance(ks,list) or len(ks)!=3 or not all(type(k)==int for k in ks):raise HTTPException(422)
 async with async_session() as db:
  await db.execute(text('BEGIN IMMEDIATE'))
  groups,chosen,_,opened=await options(db,today,place)
  selected=[(n,i) for n,gr in enumerate(groups) for i in gr if i['k'] in ks]
  if chosen or len(set(n for n,i in selected))!=3:raise HTTPException(409)
  for n,i in selected:
   title=i['step'];existing=opened.get(title)
   if existing:task=await db.get(Task,existing.id);task.planned_for=today
   else:task=Task(title=title,status='новая',source='strategy',planned_for=today,priority='средний');db.add(task)
   await db.flush();await db.execute(text('insert into focus27(day,code,label,task) values(:d,:k,:l,:t)'),dict(d=str(today),k=i['k'],l=title,t=task.id))
  await db.commit()
 return out({'ok':True})
@router.post('/suggest')
async def suggest(request:Request):
 valid(request);from app.services.ai_service import _categorize_key,_categorize_url,settings
 p=await request.json();ks=p.get('keys',[])
 if len(ks)!=8 or not all(type(k)==int and (i*8<=k<i*8+8 or k==64+i) for i,k in enumerate(ks)):raise HTTPException(422)
 async with async_session() as db:
  _,_,counts,_=await options(db,date.today(),0)
 data=[[n+1,counts[n],items[k][4] if k<64 else 'Проект'] for n,k in enumerate(ks)]
 try:
  async with httpx.AsyncClient(timeout=18) as c:
   r=await c.post(_categorize_url(),headers={'Authorization':'Bearer '+_categorize_key()},json={'model':settings.ai_categorize_model,'messages':[{'role':'user','content':'Выбери три разных номера для плана, балансируя типы и отдавая приоритет редко выбранным. Строки: номер, сколько раз выбран за 30 дней, тип. Верни только JSON массив из 3 чисел. '+json.dumps(data,ensure_ascii=False)}],'max_tokens':512})
   ranks=json.loads(re.search(r'\[[0-9,\s]+\]',r.json()['choices'][0]['message']['content'])[0]);assert len(ranks)==len(set(ranks))==3 and all(i in range(1,9) for i in ranks)
  return out({'ranks':ranks})
 except Exception:return out({'ranks':[]})
