"""Operator-only historical reconciliation. No guessed balances or destructive deletes.
Run with bot stopped, after checking statements and meter data. See README.
"""
import argparse, asyncio, json, re, hashlib
from pathlib import Path
from dotenv import load_dotenv
from billing import *

def validate(plan):
    if not isinstance(plan,dict): raise ValueError('Expected JSON object')
    p=point_id(plan['point']); reason=plan['reason'].strip(); actor=int(plan['admin_id'])
    if not reason or len(reason)>1000 or actor<=0: raise ValueError('A reason and administrator Telegram ID are required')
    baseline=parse_number(str(plan['last_reading']))
    usage=parse_number(str(plan['current_month_consumption']))
    per=plan['current_period']
    if not re.fullmatch(r'(0[1-9]|1[0-2])\.\d{4}',per): raise ValueError('current_period format MM.YYYY')
    items={}
    for key,v in plan['periods'].items():
        if not re.fullmatch(r'(0[1-9]|1[0-2])\.\d{4}',key): raise ValueError('Invalid period: '+key)
        amount=parse_number(str(v['amount']),MAX_LEGACY_AMOUNT,2); paid=parse_number(str(v['paid']),MAX_LEGACY_AMOUNT,2)
        if paid>amount: raise ValueError('Paid cannot exceed amount: '+key)
        items[key]=(money(amount),money(paid))
    return p,reason,actor,baseline,usage,per,items

async def run(path,apply):
    import db
    raw=Path(path).read_bytes(); plan=json.loads(raw); p,reason,actor,baseline,usage,per,items=validate(plan)
    fingerprint=hashlib.sha256(raw).hexdigest(); source='reconcile:'+fingerprint
    if per!=db.period(): raise ValueError('Plan current_period must match current month in Europe/Kyiv')
    await db.open_db()
    try:
        async with db.tx() as c:
            guard=await db.one(c,'SELECT pg_try_advisory_xact_lock(600194) AS ok')
            if not guard['ok']: raise RuntimeError('Stop bot before reconciliation')
            point=await db.lock_point(c,p,allow_review=True)
            if await db.one(c,'SELECT 1 FROM readings WHERE source_key=%s',(source,)): print('Plan already applied'); return
            if await db.one(c,"SELECT 1 FROM payment_requests WHERE point_id=%s AND status='pending'",(p,)): raise RuntimeError('Resolve pending payments first')
            old=await db.allrows(c,'SELECT * FROM payments WHERE point_id=%s ORDER BY id FOR UPDATE',(p,)); old_by={r['period']:r for r in old}
            if set(old_by)-set(items): raise ValueError('Plan must list every existing period: '+', '.join(sorted(set(old_by)-set(items))))
            for key,(amount,paid) in items.items():
                if key in old_by and paid<old_by[key]['paid_amount'] and not old_by[key]['legacy']: raise ValueError('Cannot reverse confirmed new payment with this tool')
                confirmed=(await db.one(c,'''SELECT COALESCE(SUM(i.amount),0) AS n FROM payment_request_items i JOIN payment_requests r ON r.id=i.request_id JOIN payments pay ON pay.id=i.payment_id WHERE r.status='confirmed' AND pay.point_id=%s AND pay.period=%s''',(p,key)))['n']
                if paid<confirmed: raise ValueError('Cannot reverse verified payments: '+key)
            print('Point:',p,'Periods:',len(items),'Verified balance:',sum(a-b for a,b in items.values()),'New baseline:',baseline,'Current month usage:',usage)
            if not apply: print('Dry run only; no changes'); return
            for key,(amount,paid) in items.items():
                await c.execute('''INSERT INTO payments(point_id,period,amount,paid_amount,legacy) VALUES(%s,%s,%s,%s,true) ON CONFLICT(point_id,period) DO UPDATE SET amount=EXCLUDED.amount,paid_amount=EXCLUDED.paid_amount''',(p,key,amount,paid))
            # Keep all original meter values. A new baseline is an explicit reconciliation event.
            # Preserve consumption on new readings; adjust only the legacy consumption contributions.
            current=(await db.one(c,'SELECT COALESCE(SUM(consumed),0) AS n FROM readings WHERE point_id=%s AND period=%s AND NOT legacy',(p,per)))['n']
            if usage<current: raise ValueError('Current month usage is less than consumption already recorded in the new system')
            legacy_usage=usage-current
            await c.execute('UPDATE readings SET consumed=0 WHERE point_id=%s AND period=%s AND legacy',(p,per))
            if legacy_usage:
                last_legacy=await db.one(c,'SELECT id FROM readings WHERE point_id=%s AND period=%s AND legacy ORDER BY taken_at DESC,id DESC LIMIT 1',(p,per))
                if last_legacy: await c.execute('UPDATE readings SET consumed=%s WHERE id=%s',(legacy_usage,last_legacy['id']))
                else: raise ValueError('No legacy reading this month; current usage must equal new consumption')
            await c.execute('INSERT INTO readings(point_id,value_kwh,taken_at,period,actor_id,source_key,baseline) VALUES(%s,%s,%s,%s,%s,%s,true)',(p,baseline,db.now(),per,actor,source))
            await c.execute('INSERT INTO payments(point_id,period,amount) VALUES(%s,%s,0) ON CONFLICT DO NOTHING',(p,per))
            if point['limit_kwh'] and not point['over_tariff']: raise ValueError('Fix over-limit tariff before reconciliation')
            await c.execute('UPDATE points SET review_required=false WHERE id=%s',(p,))
            await db.audit(c,actor,'historical.reconcile',p,reason=reason,old_periods=[{'period':r['period'],'amount':r['amount'],'paid':r['paid_amount']} for r in old],new_periods=items,baseline=baseline,current_usage=usage,fingerprint=fingerprint)
        print('Reconciliation committed')
    finally: await db.close_db()
if __name__=='__main__':
    load_dotenv(); parser=argparse.ArgumentParser(); parser.add_argument('plan'); parser.add_argument('--apply',action='store_true'); args=parser.parse_args(); asyncio.run(run(args.plan,args.apply))
