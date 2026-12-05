import unittest, datetime as dt
from io import BytesIO
from decimal import Decimal
from openpyxl import load_workbook
from reports import make_excel, make_pdf, safe_cell, TZ

class ReportsTest(unittest.TestCase):
    def test_formula_protection(self):
        self.assertEqual(safe_cell('=1+1'),"'=1+1")
        self.assertEqual(safe_cell(Decimal('1.5')),Decimal('1.5'))
    def test_excel_and_pdf(self):
        p={'id':'А12','phone':'+380123','tariff':Decimal('4.5'),'limit_kwh':0,'over_tariff':0,'archived':False,'review_required':False}
        t=dt.datetime(2026,12,4,12,tzinfo=TZ)
        r={**p,'taken_at':t,'value_kwh':150,'period':'12.2026','amount':Decimal('225'),'paid_amount':Decimal('100'),'period_debt':Decimal('125'),'debt':Decimal('125')}
        data=make_excel([r]); ws=load_workbook(BytesIO(data)).active
        self.assertEqual(ws['L2'].value,125); self.assertEqual(ws['B2'].data_type,'s')
        data=make_pdf(p,[{'taken_at':t,'value_kwh':150,'legacy':False,'charge':Decimal('225')}],[{'period':'12.2026','amount':Decimal('225'),'paid_amount':Decimal('100'),'legacy':False}])
        self.assertTrue(data.startswith(b'%PDF'))
