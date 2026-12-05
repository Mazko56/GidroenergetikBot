from dataclasses import asdict
import json
from aiogram.fsm.storage.base import BaseStorage
from psycopg.types.json import Jsonb
import db

class PostgresStorage(BaseStorage):
    def key(self,key): return json.dumps(asdict(key),sort_keys=True,separators=(',',':'))
    async def set_state(self,key,state=None):
        value=getattr(state,'state',state)
        async with db.tx() as c:
            await c.execute('INSERT INTO fsm_states(key,state) VALUES(%s,%s) ON CONFLICT(key) DO UPDATE SET state=EXCLUDED.state',(self.key(key),value))
    async def get_state(self,key):
        rows=await db.query('SELECT state FROM fsm_states WHERE key=%s',(self.key(key),)); return rows[0]['state'] if rows else None
    async def set_data(self,key,data):
        async with db.tx() as c:
            await c.execute('INSERT INTO fsm_states(key,data) VALUES(%s,%s) ON CONFLICT(key) DO UPDATE SET data=EXCLUDED.data',(self.key(key),Jsonb(data)))
    async def get_data(self,key):
        rows=await db.query('SELECT data FROM fsm_states WHERE key=%s',(self.key(key),)); return dict(rows[0]['data']) if rows else {}
    async def close(self): pass
