"""Run against a dedicated disposable PostgreSQL database only."""
import unittest, os
from decimal import Decimal as D
from billing import RuleError

@unittest.skipUnless(os.getenv('TEST_DATABASE_URL'),'TEST_DATABASE_URL not configured (disposable PostgreSQL required)')
class PostgresTests(unittest.IsolatedAsyncioTestCase):
    async def test_transactional_flow(self):
        import db
        old=os.environ.get('DATABASE_URL'); os.environ['DATABASE_URL']=os.environ['TEST_DATABASE_URL']
        await db.open_db()
        try:
            async with db.tx() as c:
                if await db.one(c,'SELECT 1 FROM points LIMIT 1'): self.fail('Use a new, empty disposable DB')
                await c.execute("INSERT INTO users(user_id,approved) VALUES(111,true),(222,true)")
                await c.execute("INSERT INTO points(id,tariff) VALUES('TEST1',4.5)")
                await c.execute("INSERT INTO user_points VALUES(111,'TEST1')")
                await c.execute("INSERT INTO payments(point_id,period,amount) VALUES('TEST1','01.2000',600)")
            r=await db.add_reading('TEST1',D('1000'),111,'test:1'); self.assertEqual(r['charge'],0)
            r=await db.add_reading('TEST1',D('1100'),111,'test:2'); self.assertEqual(r['charge'],D('450')); self.assertEqual(r['debt'],D('1050'))
            r=await db.add_reading('TEST1',D('1100'),111,'test:2'); self.assertTrue(r['duplicate']); self.assertEqual(r['debt'],D('1050'))
            with self.assertRaises(RuleError): await db.add_reading('TEST1',D('1200'),222,'test:bad')
            req,created=await db.request_payment('TEST1',111,D('1050')); self.assertTrue(created)
            r=await db.add_reading('TEST1',D('1150'),111,'test:3'); self.assertEqual(r['debt'],D('1275'))
            _,changed=await db.resolve_payment(req['id'],999,True); self.assertTrue(changed)
            _,changed=await db.resolve_payment(req['id'],999,True); self.assertFalse(changed)
            async with db.tx() as c: self.assertEqual(await db.debt(c,'TEST1'),D('225'))
            await db.correct_last('TEST1',r['id'],D('1140'),999)
            async with db.tx() as c: self.assertEqual(await db.debt(c,'TEST1'),D('180'))
            # A zero delta never deletes existing charges or payment confirmations.
            r=await db.add_reading('TEST1',D('1140'),111,'test:4'); self.assertEqual(r['debt'],D('180'))
        finally:
            await db.close_db()
            if old is None: os.environ.pop('DATABASE_URL',None)
            else: os.environ['DATABASE_URL']=old
