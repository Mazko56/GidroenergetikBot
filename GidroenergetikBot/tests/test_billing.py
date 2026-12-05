import unittest, datetime as dt
from pathlib import Path
from decimal import Decimal as D
from billing import *
from migrate import inspect_source

class BillingTests(unittest.TestCase):
    def test_decimal_input(self):
        self.assertEqual(parse_number(' 100,125 '),D('100.125'))
        for value in ('-1','1e4','nan','inf','10000000000000','1.2345','',None,'2 3'):
            with self.subTest(value=value),self.assertRaises(RuleError): parse_number(value)
    def test_monthly_limit(self):
        self.assertEqual(charge(0,70,4.5,100,7),D('315.00'))
        self.assertEqual(charge(70,70,4.5,100,7),D('415.00'))
        self.assertEqual(charge(140,20,4.5,100,7),D('140.00'))
    def test_repeated_readings(self):
        a=charge(0,usage_delta(1000,1100),4.5,0,0)
        b=charge(100,usage_delta(1100,1150),4.5,0,0)
        c=charge(150,usage_delta(1150,1150),4.5,0,0)
        self.assertEqual(a+b+c,D('675.00'))
    def test_validation(self):
        for old,new in [(100,99),(0,100001)]:
            with self.assertRaises(RuleError): usage_delta(old,new)
        with self.assertRaises(RuleError): charge(0,10,4.5,1,0)
        self.assertEqual(money('1.005'),D('1.01'))
        self.assertEqual(point_id(' а12 '),'А12')
        self.assertEqual(phone_number('+38 (067) 123-45-67'),'380671234567')
        self.assertEqual(phone_number('0671234567'),'380671234567')
    def test_import_snapshot(self):
        path=Path(__file__).resolve().parents[1]/'legacy'/'power.db'
        if not path.exists(): self.skipTest('Private SQLite snapshot excluded from repo')
        tables,readings,flags=inspect_source(path)
        self.assertEqual(len(tables['users']),48); self.assertEqual(len(tables['points']),48)
        self.assertEqual(len(readings),253); self.assertEqual(len(tables['payments']),196)
        self.assertEqual(len(flags),6)
        self.assertIn('65576567',flags); self.assertIn('293',flags)
        self.assertTrue(all(delta>=0 for _,delta,_ in readings))

if __name__=='__main__': unittest.main()
