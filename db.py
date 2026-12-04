import os, datetime as dt
from contextlib import asynccontextmanager
from pathlib import Path
from zoneinfo import ZoneInfo
from psycopg_pool import AsyncConnectionPool
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from billing import *

TZ=ZoneInfo('Europe/Kyiv')
ROOT=Path(__file__).resolve().parent
pool=None

def now(): return dt.datetime.now(TZ)
def period(date=None): return (date or now()).astimezone(TZ).strftime('%m.%Y')

async def open_db():
    global pool
    url=os.environ.get('DATABASE_URL')
    if not url: raise RuntimeError('DATABASE_URL is required')
    pool=AsyncConnectionPool(url, min_size=1,max_size=5,open=False,kwargs={'row_factory':dict_row,'connect_timeout':10,'options':'-c statement_timeout=15000 -c lock_timeout=10000'})
    await pool.open(wait=True)
    async with pool.connection() as c:
        await c.execute('SELECT pg_advisory_xact_lock(600192)')
        await c.execute((ROOT/'schema.sql').read_text(encoding='utf-8'))

async def close_db():
    if pool: await pool.close()

@asynccontextmanager
async def tx():
    async with pool.connection() as c:
        yield c

async def one(c,sql,args=()): return await (await c.execute(sql,args)).fetchone()
async def allrows(c,sql,args=()): return await (await c.execute(sql,args)).fetchall()
async def query(sql,args=()):
    async with tx() as c: return await allrows(c,sql,args)
async def audit(c,actor,action,point=None,**details):
    await c.execute('INSERT INTO audit_logs(actor_id,action,point_id,details) VALUES(%s,%s,%s,%s)',(actor,action,point,Jsonb(details,dumps=lambda x: __import__('json').dumps(x,default=str,ensure_ascii=False))))

async def access(c,uid,point):
    return await one(c,'''SELECT 1 FROM user_points up JOIN users u USING(user_id) JOIN points p ON p.id=up.point_id WHERE up.user_id=%s AND up.point_id=%s AND u.approved AND NOT p.archived''',(uid,point))

async def lock_point(c,point,uid=None,allow_review=False):
    p=await one(c,'SELECT * FROM points WHERE id=%s FOR UPDATE',(point,))
    if not p or p['archived']: raise RuleError('Точка обліку недоступна.')
    if uid is not None and not await access(c,uid,point): raise RuleError('Немає доступу до цієї точки.')
    if p['review_required'] and not allow_review: raise RuleError('Історичні дані потребують звірки адміністратором. Операцію призупинено.')
    return p

async def last_reading(c,point):
    return await one(c,'SELECT * FROM readings WHERE point_id=%s ORDER BY taken_at DESC,id DESC LIMIT 1',(point,))

async def debt(c,point):
    return (await one(c,'SELECT COALESCE(SUM(amount-paid_amount),0) AS debt FROM payments WHERE point_id=%s',(point,)))['debt']

async def add_reading(point,value,actor,source_key,admin=False,quote=None,require_first=False):
    async with tx() as c:
        p=await lock_point(c,point,None if admin else actor)
        existing=await one(c,'SELECT * FROM readings WHERE source_key=%s',(source_key,))
        if existing:
            if existing['point_id']!=point or existing['actor_id']!=actor: raise RuleError('Цей запис уже оброблено.')
            return {**existing,'duplicate':True,'debt':await debt(c,point)}
        prev=await last_reading(c,point)
        if require_first and prev: raise RuleError('Початковий показник уже існує.')
        t=now(); per=period(t); value=dec(value)
        if not ZERO<=value<=MAX_READING: raise RuleError('Некоректний показник.')
        delta=usage_delta(prev['value_kwh'],value) if prev else ZERO
        # Equal readings do not create new charges; still record the message for deduplication.
        before=(await one(c,'SELECT COALESCE(SUM(consumed),0) AS n FROM readings WHERE point_id=%s AND period=%s',(point,per)))['n']
        amt=charge(before,delta,p['tariff'],p['limit_kwh'],p['over_tariff']) if delta else ZERO
        if quote is not None and (quote['previous_id']!=(prev['id'] if prev else None) or quote['previous_value']!=(str(prev['value_kwh']) if prev else None) or quote['quote_period']!=per or dec(quote['quote_amount'])!=amt):
            raise RuleError('Показник або розрахунок змінився. Скасуйте та введіть його повторно.')
        row=await one(c,'''INSERT INTO readings(point_id,value_kwh,taken_at,period,consumed,charge,tariff,limit_kwh,over_tariff,actor_id,source_key,baseline)
          VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *''',(point,value,t,per,delta,amt,p['tariff'],p['limit_kwh'],p['over_tariff'],actor,source_key,not prev))
        await c.execute('''INSERT INTO payments(point_id,period,amount) VALUES(%s,%s,%s) ON CONFLICT(point_id,period) DO UPDATE SET amount=payments.amount+EXCLUDED.amount''',(point,per,amt))
        await audit(c,actor,'reading.add',point,reading_id=row['id'],value=value,charge=amt)
        return {**row,'duplicate':False,'debt':await debt(c,point)}

async def correct_last(point,expected_id,new,actor):
    """Correct only the latest new reading. Legacy corrections require explicit reconciliation."""
    async with tx() as c:
        await lock_point(c,point)
        old=await last_reading(c,point)
        if not old or old['id']!=expected_id: raise RuleError('Показник змінився. Відкрийте меню повторно.')
        if old['legacy']: raise RuleError('Старий імпортований показник виправляється через звірку бази (див. README).')
        pending=await one(c,"SELECT id FROM payment_requests WHERE point_id=%s AND status='pending'",(point,))
        if pending: raise RuleError('Спочатку обробіть заявку на оплату.')
        prev=await one(c,'SELECT value_kwh FROM readings WHERE point_id=%s AND id<>%s ORDER BY taken_at DESC,id DESC LIMIT 1',(point,old['id']))
        delta=usage_delta(prev['value_kwh'],new) if prev and not old['baseline'] else ZERO
        before=(await one(c,'SELECT COALESCE(SUM(consumed),0) AS n FROM readings WHERE point_id=%s AND period=%s AND id<>%s',(point,old['period'],old['id'])))['n']
        amt=charge(before,delta,old['tariff'],old['limit_kwh'],old['over_tariff']) if delta else ZERO
        pay=await one(c,'SELECT * FROM payments WHERE point_id=%s AND period=%s FOR UPDATE',(point,old['period']))
        total=pay['amount']-old['charge']+amt
        if total<pay['paid_amount']: raise RuleError('Корекція створить переплату. Потрібна окрема звірка.')
        await c.execute('UPDATE readings SET value_kwh=%s,consumed=%s,charge=%s WHERE id=%s',(new,delta,amt,old['id']))
        await c.execute('UPDATE payments SET amount=%s WHERE id=%s',(total,pay['id']))
        await audit(c,actor,'reading.correct',point,reading_id=old['id'],old=old['value_kwh'],new=new,old_charge=old['charge'],new_charge=amt)
        return total

async def request_payment(point,uid,expected_amount=None):
    async with tx() as c:
        await lock_point(c,point,uid)
        existing=await one(c,"SELECT * FROM payment_requests WHERE point_id=%s AND status='pending'",(point,))
        if existing: return existing,False
        items=await allrows(c,'SELECT id,amount-paid_amount AS due FROM payments WHERE point_id=%s AND amount>paid_amount ORDER BY id FOR UPDATE',(point,))
        amount=sum((r['due'] for r in items),ZERO)
        if not amount: raise RuleError('Заборгованість відсутня.')
        if expected_amount is not None and amount!=expected_amount: raise RuleError('Сума змінилась. Відкрийте реквізити повторно.')
        row=await one(c,'INSERT INTO payment_requests(point_id,user_id,amount) VALUES(%s,%s,%s) RETURNING *',(point,uid,amount))
        for item in items:
            await c.execute('INSERT INTO payment_request_items VALUES(%s,%s,%s)',(row['id'],item['id'],item['due']))
        await audit(c,uid,'payment.request',point,request_id=row['id'],amount=amount)
        return row,True

async def resolve_payment(request_id,actor,confirm):
    async with tx() as c:
        r=await one(c,'SELECT * FROM payment_requests WHERE id=%s',(request_id,))
        if not r: raise RuleError('Заявку не знайдено.')
        await lock_point(c,r['point_id'],allow_review=not confirm)
        r=await one(c,'SELECT * FROM payment_requests WHERE id=%s FOR UPDATE',(request_id,))
        if r['status']!='pending': return r,False
        if confirm:
            items=await allrows(c,'SELECT payment_id,amount FROM payment_request_items WHERE request_id=%s',(request_id,))
            for item in items:
                updated=await c.execute('UPDATE payments SET paid_amount=paid_amount+%s,confirm_at=now() WHERE id=%s AND amount-paid_amount>=%s',(item['amount'],item['payment_id'],item['amount']))
                if updated.rowcount!=1: raise RuleError('Сума змінилась. Потрібна звірка.')
        status='confirmed' if confirm else 'rejected'
        await c.execute('UPDATE payment_requests SET status=%s,resolved_at=now(),resolved_by=%s WHERE id=%s',(status,actor,request_id))
        await audit(c,actor,'payment.'+status,r['point_id'],request_id=request_id,amount=r['amount'])
        return {**r,'status':status},True
