from io import BytesIO
from pathlib import Path
from fpdf import FPDF
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment
from openpyxl.utils import get_column_letter
import os
from zoneinfo import ZoneInfo
TZ=ZoneInfo("Europe/Kyiv")

def safe_cell(value):
    if isinstance(value,str) and value.startswith(('=','+','-','@','\t','\r')): return "'"+value
    return value

def make_excel(rows):
    wb=Workbook(); ws=wb.active; ws.title='Звіт'
    ws.append(['Бокс','Телефон','Тариф','Ліміт кВт·год','Понад ліміт','Дата показника','Показник','Період','Нараховано','Сплачено','Борг за період','Загальний борг','Стан'])
    for r in rows:
        ws.append([safe_cell(v) for v in (r['id'],r['phone'],r['tariff'],r['limit_kwh'],r['over_tariff'],r['taken_at'].astimezone(TZ).strftime('%d.%m.%Y %H:%M') if r['taken_at'] else '',r['value_kwh'],r['period'],r['amount'],r['paid_amount'],r['period_debt'],r['debt'],'Архів' if r['archived'] else 'Потрібна звірка' if r['review_required'] else 'Активний')])
    for cell in ws[1]: cell.font=Font(bold=True,color='FFFFFF'); cell.fill=PatternFill('solid',fgColor='17354B'); cell.alignment=Alignment(wrap_text=True)
    for i,w in enumerate((15,24,14,17,17,23,19,15,19,19,19,20,25),1): ws.column_dimensions[get_column_letter(i)].width=w
    ws.freeze_panes='B2'; ws.auto_filter.ref=ws.dimensions
    # Totals are repeated per point for context, not summed across report rows.
    out=BytesIO(); wb.save(out); return out.getvalue()

async def excel():
    import db
    rows=await db.query('''SELECT p.id,COALESCE(NULLIF(p.phone,''),(SELECT u.phone FROM user_points up JOIN users u USING(user_id) WHERE up.point_id=p.id ORDER BY u.user_id LIMIT 1)) AS phone,p.tariff,p.limit_kwh,p.over_tariff,p.archived,p.review_required,r.taken_at,r.value_kwh, pay.period,pay.amount,pay.paid_amount,pay.amount-pay.paid_amount AS period_debt,COALESCE((SELECT SUM(amount-paid_amount) FROM payments WHERE point_id=p.id),0) AS debt FROM points p LEFT JOIN LATERAL (SELECT taken_at,value_kwh FROM readings WHERE point_id=p.id ORDER BY taken_at DESC,id DESC LIMIT 1) r ON true LEFT JOIN payments pay ON pay.point_id=p.id ORDER BY p.id,RIGHT(pay.period,4),LEFT(pay.period,2)''')
    import asyncio
    return await asyncio.to_thread(make_excel,rows)

def make_pdf(point,readings,payments):
    font=Path(os.getenv('PDF_FONT_PATH','/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'))
    if not font.is_file(): raise RuntimeError('Install DejaVu Sans or set PDF_FONT_PATH')
    pdf=FPDF(); pdf.add_font('DejaVu','',str(font)); pdf.set_auto_page_break(True,15); pdf.add_page(); pdf.set_font('DejaVu',size=15)
    def line(height,text): pdf.multi_cell(0,height,text,new_x='LMARGIN',new_y='NEXT')
    line(10,f"GidroenergetikBot | Бокс {point['id']}"); pdf.set_font('DejaVu',size=10)
    line(7,f"Тариф: {point['tariff']} грн/кВт·год | Ліміт: {point['limit_kwh']} | Понад ліміт: {point['over_tariff']}")
    if point['review_required']: line(7,'УВАГА: історичні дані потребують звірки.')
    line(8,'Показники лічильника');
    for r in readings: line(6,f"{r['taken_at'].astimezone(TZ):%d.%m.%Y %H:%M}  |  {r['value_kwh']} кВт·год"+(' (імпорт)' if r['legacy'] else f" | {r['charge']:.2f} грн"))
    pdf.ln(5); line(8,'Нарахування / сплачено / залишок, грн')
    for r in payments: line(6,f"{r['period']} | {r['amount']:.2f} / {r['paid_amount']:.2f} / {r['amount']-r['paid_amount']:.2f}"+(' (імпорт)' if r['legacy'] else ''))
    line(8,f"Загальний залишок: {sum(r['amount']-r['paid_amount'] for r in payments):.2f} грн")
    return bytes(pdf.output())

async def pdf(point):
    import db
    async with db.tx() as c:
        p=await db.one(c,'SELECT * FROM points WHERE id=%s',(point,)); r=await db.allrows(c,'SELECT * FROM readings WHERE point_id=%s ORDER BY taken_at DESC,id DESC',(point,)); pay=await db.allrows(c,'SELECT * FROM payments WHERE point_id=%s ORDER BY RIGHT(period,4),LEFT(period,2)',(point,))
    if not p: raise ValueError('Point not found')
    import asyncio
    return await asyncio.to_thread(make_pdf,p,r,pay)
