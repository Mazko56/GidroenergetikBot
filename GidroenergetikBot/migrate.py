"""Explicit, atomic SQLite import. Never run against an active populated database."""
import argparse, asyncio, sqlite3, hashlib, json, datetime as dt
from pathlib import Path
from collections import defaultdict
from dotenv import load_dotenv
from billing import *

def inspect_source(path):
    conn=sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True)
    conn.row_factory=sqlite3.Row
    try:
        if conn.execute('PRAGMA integrity_check').fetchone()[0]!='ok' or conn.execute('PRAGMA foreign_key_check').fetchone():
            raise ValueError('SQLite integrity/foreign keys check failed')
        tables={t:[dict(r) for r in conn.execute('SELECT * FROM '+t)] for t in ('users','points','settings','user_points','readings','payments','notifications')}
    finally: conn.close()
    flags=defaultdict(list); previous={}; readings=[]
    def flag(p,reason): flags[p].append(reason)
    for r in sorted(tables['readings'],key=lambda r:(dt.datetime.fromisoformat(r['taken_at']),r['id'])):
        p=r['point_id']; v=dec(r['value_kwh']); old=previous.get(p); delta=ZERO
        if not ZERO<=v<=MAX_READING: flag(p,f"reading {r['id']}: out of range")
        if old is not None:
            if v<old: flag(p,f"reading {r['id']}: decreases")
            elif v-old>MAX_DELTA: flag(p,f"reading {r['id']}: excessive delta")
            else: delta=v-old
        previous[p]=v
        readings.append((r,delta,old is None))
    for r in tables['payments']:
        if not ZERO<=dec(r['amount'])<=MAX_LEGACY_AMOUNT: flag(r['point_id'],f"payment {r['id']}: out of range")
    for r in tables['points']:
        if r['limit_kwh'] and not r['over_tariff']: flag(r['id'],'missing over-limit tariff')
    return tables,readings,dict(flags)

async def run(path,apply):
    tables,readings,flags=inspect_source(path)
    print(json.dumps({'counts':{k:len(v) for k,v in tables.items()},'review_required':flags},ensure_ascii=False,indent=2))
    if not apply: return
    import db
    await db.open_db()
    try:
        fingerprint=hashlib.sha256(Path(path).read_bytes()).hexdigest()
        async with db.tx() as c:
            await c.execute('SELECT pg_advisory_xact_lock(600193)')
            guard=await db.one(c,'SELECT pg_try_advisory_xact_lock(600194) AS ok')
            if not guard['ok']: raise RuntimeError('Stop bot before importing')
            if await db.one(c,'SELECT 1 FROM migration_imports WHERE source_hash=%s',(fingerprint,)):
                print('Already imported; no changes.'); return
            for t in ('users','points','settings','readings','payments','notifications','user_points','migration_imports'):
                if await db.one(c,'SELECT 1 FROM '+t+' LIMIT 1'): raise RuntimeError('Target is not empty: '+t)
            for r in tables['users']:
                await c.execute('INSERT INTO users(user_id,full_name,phone,is_owner,approved,requested_at) VALUES(%s,%s,%s,%s,%s,%s)',(r['user_id'],r['full_name'],r['phone'],bool(r['is_owner']),bool(r['approved']),r['requested_at']))
            for r in tables['points']:
                await c.execute('INSERT INTO points(id,tariff,limit_kwh,over_tariff,phone,review_required) VALUES(%s,%s,%s,%s,%s,%s)',(r['id'],dec(r['tariff']),dec(r['limit_kwh']),dec(r['over_tariff']),r['phone'],r['id'] in flags))
            for r in tables['settings']: await c.execute('INSERT INTO settings VALUES(%s,%s)',(r['key'],r['value']))
            for r in tables['user_points']: await c.execute('INSERT INTO user_points VALUES(%s,%s)',(r['user_id'],r['point_id']))
            for r,delta,baseline in readings:
                await c.execute('INSERT INTO readings(id,point_id,value_kwh,taken_at,period,consumed,legacy,baseline) VALUES(%s,%s,%s,%s,%s,%s,true,%s)',(r['id'],r['point_id'],dec(r['value_kwh']),r['taken_at'],db.period(dt.datetime.fromisoformat(r['taken_at'])),delta,baseline))
            for r in tables['payments']:
                amount=money(r['amount']); await c.execute('INSERT INTO payments(id,point_id,period,amount,paid_amount,confirm_at,legacy) VALUES(%s,%s,%s,%s,%s,%s,true)',(r['id'],r['point_id'],r['period'],amount,amount if r['paid'] else ZERO,r['confirm_at']))
            for r in tables['notifications']:
                await c.execute('INSERT INTO notifications(id,point_id,day,message,is_active,time) VALUES(%s,%s,%s,%s,%s,%s)',(r['id'],r['point_id'],r['day'],r['message'],bool(r['is_active']),r.get('time') or '10:00'))
            for t in ('readings','payments','notifications'):
                await c.execute(f"SELECT setval(pg_get_serial_sequence('{t}','id'),COALESCE(MAX(id),1),COUNT(*)>0) FROM {t}")
            await c.execute('INSERT INTO migration_imports(source_hash) VALUES(%s)',(fingerprint,))
            await db.audit(c,None,'migration.import',None,counts={k:len(v) for k,v in tables.items()},flags=flags)
        print('Import committed.')
    finally: await db.close_db()

if __name__=='__main__':
    load_dotenv(); p=argparse.ArgumentParser(); p.add_argument('source',nargs='?',default='legacy/power.db'); p.add_argument('--apply',action='store_true'); a=p.parse_args(); asyncio.run(run(a.source,a.apply))
