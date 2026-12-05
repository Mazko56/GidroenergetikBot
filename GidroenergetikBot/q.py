#!/usr/bin/env python3
"""GidroenergetikBot: Telegram UI. Database and billing live in separate modules."""
import asyncio, os, logging, re, calendar, datetime as dt, secrets, traceback
from html import escape
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, Router, F
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove, BufferedInputFile, BotCommand)
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.fsm.storage.memory import SimpleEventIsolation
from storage import PostgresStorage
import db, reports
from backup import backup_loop
from billing import *

load_dotenv()
logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(name)s: %(message)s')
log=logging.getLogger('gidroenergetikbot')
ADMIN_IDS={int(v.strip()) for v in os.getenv('ADMIN_IDS','').split(',') if v.strip()}
admin=Router(name='admin'); user=Router(name='user'); fallback=Router(name='fallback')
admin.message.filter(F.from_user.id.in_(ADMIN_IDS)); admin.callback_query.filter(F.from_user.id.in_(ADMIN_IDS))

class Reg(StatesGroup):
    phone=State(); point=State(); owner=State(); reason=State()
class Reading(StatesGroup):
    value=State(); confirm=State()
class AdminForm(StatesGroup):
    point=State(); phone=State(); tariff=State(); limit=State(); over=State(); field=State(); correction=State(); rename=State(); find=State(); details=State(); notif_day=State(); notif_time=State(); notif_text=State(); notif_edit=State(); archive=State()

def h(x): return escape(str(x if x is not None else '—'),quote=True)
def n(x): return f'{dec(x):f}'.rstrip('0').rstrip('.') if '.' in f'{dec(x):f}' else f'{dec(x):f}'
def m(x): return f'{money(x):,.2f}'.replace(',', ' ').replace('.', ',')+' грн'
def kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=label,callback_data=data) for label,data in row] for row in rows])
def back(admin_mode=False): return kb([('‹ Назад','admin_home' if admin_mode else 'home')])
def menu(): return kb([('⚡ Передати показники','reading')],[('📊 Мої показники та борг','my_readings')],[('💳 Реквізити та оплата','payment_details')])
def admin_menu(): return kb([('＋ Додати бокс','adm_add'),('⚙️ Точки обліку','adm_edit')],[('💳 Заявки на оплату','adm_payments'),('👤 Реєстрації','adm_reg')],[('🏦 Реквізити','adm_edit_details'),('🔔 Сповіщення','adm_notifications')],[('📄 Звіт Excel','adm_export')])
async def edit(cb,text,markup=None):
    try: await cb.message.edit_text(text,reply_markup=markup)
    except TelegramBadRequest as e:
        if 'message is not modified' not in str(e).lower(): await cb.message.answer(text,reply_markup=markup)
    await cb.answer()
async def safe_send(bot,uid,text,markup=None):
    try: await bot.send_message(uid,text,reply_markup=markup)
    except Exception as e: log.warning('Notification to user %s failed: %s',uid,type(e).__name__)
async def points_for(uid):
    return await db.query('SELECT p.id FROM points p JOIN user_points up ON up.point_id=p.id JOIN users u ON u.user_id=up.user_id WHERE u.user_id=%s AND u.approved AND NOT p.archived ORDER BY p.id',(uid,))
async def user_home_text(uid):
    rows=await points_for(uid)
    return '⚡ <b>GidroenergetikBot · Особовий кабінет</b>\n━━━━━━━━━━━━━━\n'+ ('Ваші бокси: '+', '.join(h(r['id']) for r in rows) if rows else 'Для користування потрібна реєстрація.')+'\n\nОберіть потрібну дію.'
async def approved(uid): return bool(await points_for(uid))
async def get_details():
    rows=await db.query("SELECT value FROM settings WHERE key='payment_details'")
    return rows[0]['value'] if rows else 'Реквізити ще не налаштовані. Зверніться до адміністратора.'

@admin.message(Command('admin'))
async def admin_start(msg:Message,state:FSMContext):
    await state.clear(); await msg.answer('⚙️ <b>GidroenergetikBot · Керування</b>\n━━━━━━━━━━━━━━\nОберіть розділ.',reply_markup=admin_menu())
@admin.callback_query(F.data.in_({'admin_home','cancel','back:admin'}))
async def admin_home(cb:CallbackQuery,state:FSMContext):
    await state.clear(); await edit(cb,'⚙️ <b>GidroenergetikBot · Керування</b>\n━━━━━━━━━━━━━━\nОберіть розділ.',admin_menu())

@user.message(Command('start','cancel'))
async def start(msg:Message,state:FSMContext):
    await state.clear()
    if await approved(msg.from_user.id):
        await msg.answer(await user_home_text(msg.from_user.id),reply_markup=menu()); return
    rows=await db.query('SELECT pending_point,request_token FROM users WHERE user_id=%s',(msg.from_user.id,))
    if rows and rows[0]['request_token']:
        await msg.answer('⏳ Вашу заявку отримано. Очікуйте рішення адміністратора.'); return
    await state.set_state(Reg.phone)
    await msg.answer('⚡ <b>Вітаємо в @GidroenergetikBot!</b>\nДля прив’язки гаражного боксу надішліть власний номер телефону.',reply_markup=ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text='📱 Поділитися номером',request_contact=True)]],resize_keyboard=True,one_time_keyboard=True))
@user.callback_query(F.data.in_({'home','back:menu'}))
async def home(cb:CallbackQuery,state:FSMContext):
    await state.clear()
    if not await approved(cb.from_user.id): return await cb.answer('Спочатку зареєструйтеся через /start.',show_alert=True)
    await edit(cb,await user_home_text(cb.from_user.id),menu())

@user.message(Reg.phone,F.contact)
async def register_phone(msg:Message,state:FSMContext):
    if msg.contact.user_id!=msg.from_user.id: return await msg.answer('Надішліть саме власний контакт кнопкою нижче.')
    ph=phone_number(msg.contact.phone_number)
    found=[]
    async with db.tx() as c:
        rows=await db.allrows(c,'SELECT id,phone FROM points WHERE NOT archived AND phone IS NOT NULL')
        for p in rows:
            try:
                if phone_number(p['phone'])==ph: found.append(p['id'])
            except RuleError: pass
        if len(found)==1:
            p=await db.lock_point(c,found[0],allow_review=True)
            if not p['phone'] or phone_number(p['phone'])!=ph: raise RuleError('Дані боксу змінилися. Почніть реєстрацію з /start.')
            # A number already linked to another account is reviewed manually.
            other=await db.one(c,'SELECT 1 FROM user_points WHERE point_id=%s AND user_id<>%s',(p['id'],msg.from_user.id))
            if not other:
                await c.execute('''INSERT INTO users(user_id,full_name,phone,is_owner,approved) VALUES(%s,%s,%s,true,true) ON CONFLICT(user_id) DO UPDATE SET full_name=EXCLUDED.full_name,phone=EXCLUDED.phone,is_owner=true,approved=true,pending_point=NULL,request_token=NULL,pending_reason=NULL''',(msg.from_user.id,msg.from_user.full_name,ph))
                await c.execute('INSERT INTO user_points VALUES(%s,%s) ON CONFLICT DO NOTHING',(msg.from_user.id,p['id']))
                await db.audit(c,msg.from_user.id,'registration.auto',p['id'])
            else: found=[]
        else: found=[]
    if found:
        await state.clear(); await msg.answer('✓ Номер підтверджено.',reply_markup=ReplyKeyboardRemove()); await msg.answer(await user_home_text(msg.from_user.id),reply_markup=menu()); return
    await state.update_data(phone=ph); await state.set_state(Reg.point)
    await msg.answer('Введіть номер гаражного боксу (наприклад, А12).',reply_markup=ReplyKeyboardRemove())
@user.message(Reg.point,F.text)
async def register_point(msg:Message,state:FSMContext):
    p=point_id(msg.text); await state.update_data(point=p); await state.set_state(Reg.owner)
    await msg.answer(f'Ви власник боксу <b>{h(p)}</b>?',reply_markup=kb([('Так','own_yes'),('Ні','own_no')]))
@user.callback_query(Reg.owner,F.data.in_({'own_yes','own_no'}))
async def register_owner(cb:CallbackQuery,state:FSMContext,bot:Bot):
    await state.update_data(owner=cb.data=='own_yes')
    if cb.data=='own_yes': await finish_reg(cb,state,bot,'')
    else:
        await state.set_state(Reg.reason); await edit(cb,'Опишіть, який стосунок маєте до боксу.')
@user.message(Reg.reason,F.text)
async def register_reason(msg:Message,state:FSMContext,bot:Bot):
    reason=msg.text.strip()
    if not reason or len(reason)>500: raise RuleError('Введіть пояснення до 500 символів.')
    await finish_reg(msg,state,bot,reason)

def reg_card(r):
    p=r['pending_point']; token=r['request_token']; uid=r['user_id']
    return (f'👤 <b>Заявка на реєстрацію</b>\nІм’я: {h(r["full_name"])}\nТелефон: {h(r["phone"])}\nБокс: {h(p)}\nВласник: '+('так' if r['is_owner'] else 'ні')+f'\nПояснення: {h(r["pending_reason"])}\n\nПідтвердження надає доступ до боксу. Якщо він відсутній, його буде створено зі стандартним тарифом.',kb([('✓ Підтвердити',f'regok:{uid}:{token}'),('✕ Відхилити',f'regno:{uid}:{token}')]))
async def finish_reg(src,state,bot,reason):
    d=await state.get_data(); uid=src.from_user.id; token=secrets.token_hex(5)
    async with db.tx() as c:
        r=await db.one(c,'''INSERT INTO users(user_id,full_name,phone,is_owner,approved,requested_at,pending_point,pending_reason,request_token) VALUES(%s,%s,%s,%s,false,now(),%s,%s,%s) ON CONFLICT(user_id) DO UPDATE SET full_name=EXCLUDED.full_name,phone=EXCLUDED.phone,is_owner=EXCLUDED.is_owner,requested_at=now(),pending_point=EXCLUDED.pending_point,pending_reason=EXCLUDED.pending_reason,request_token=EXCLUDED.request_token WHERE NOT users.approved AND users.request_token IS NULL RETURNING *''',(uid,src.from_user.full_name,d['phone'],d['owner'],d['point'],reason,token))
        if r: await db.audit(c,uid,'registration.request',d['point'])
    await state.clear()
    if isinstance(src,CallbackQuery): await edit(src,'⏳ Заявку передано адміністратору.')
    else: await src.answer('⏳ Заявку передано адміністратору.')
    if r:
        text,markup=reg_card(r)
        for aid in ADMIN_IDS: await safe_send(bot,aid,text,markup)

@admin.callback_query(F.data=='adm_reg')
async def registrations(cb:CallbackQuery):
    rows=await db.query('SELECT * FROM users WHERE NOT approved AND request_token IS NOT NULL ORDER BY requested_at LIMIT 30')
    await edit(cb,f'👤 <b>Заявки на реєстрацію</b>\nПоказано: {len(rows)} (до 30)',back(True))
    for r in rows:
        text,markup=reg_card(r); await cb.message.answer(text,reply_markup=markup)
@admin.callback_query(F.data.regexp(r'^reg(?:ok|no):\d+:[a-f0-9]{10}$'))
async def resolve_registration(cb:CallbackQuery,bot:Bot):
    action,uid,token=cb.data.split(':'); uid=int(uid); yes=action=='regok'
    async with db.tx() as c:
        r=await db.one(c,'SELECT * FROM users WHERE user_id=%s FOR UPDATE',(uid,))
        if not r or r['approved'] or r['request_token']!=token: raise RuleError('Цю заявку вже оброблено або вона застаріла.')
        p=r['pending_point']
        if yes:
            await c.execute('INSERT INTO points(id) VALUES(%s) ON CONFLICT DO NOTHING',(p,))
            await db.lock_point(c,p,allow_review=True)
            await c.execute('INSERT INTO user_points VALUES(%s,%s) ON CONFLICT DO NOTHING',(uid,p))
        await c.execute('UPDATE users SET approved=%s,pending_point=NULL,pending_reason=NULL,request_token=NULL WHERE user_id=%s',(yes,uid))
        await db.audit(c,cb.from_user.id,'registration.approve' if yes else 'registration.reject',p,user_id=uid)
    await edit(cb,'✓ Заявку підтверджено.' if yes else '✕ Заявку відхилено.',back(True))
    await safe_send(bot,uid,'✓ Реєстрацію підтверджено. Оберіть дію.' if yes else 'Заявку відхилено. Для повторної реєстрації натисніть /start.',menu() if yes else None)

# User point selection, including existing accounts with multiple links.
@user.callback_query(F.data.in_({'reading','my_readings','payment_details'}))
async def select_point(cb:CallbackQuery,state:FSMContext):
    await state.clear(); rows=await points_for(cb.from_user.id)
    if not rows: raise RuleError('Спочатку зареєструйтеся через /start.')
    action={'reading':'r','my_readings':'v','payment_details':'p'}[cb.data]
    if len(rows)==1: return await user_point(cb,state,action,rows[0]['id'])
    await edit(cb,'Оберіть бокс:',kb(*[[(r['id'],f'u:{action}:{r["id"]}')] for r in rows], [('‹ Назад','home')]))
@user.callback_query(F.data.regexp(r'^u:[rvp]:[^:]+$'))
async def choose_user_point(cb:CallbackQuery,state:FSMContext):
    _,action,p=cb.data.split(':'); await user_point(cb,state,action,p)
async def user_point(cb,state,action,p):
    async with db.tx() as c:
        point=await db.lock_point(c,p,cb.from_user.id,allow_review=action=='v')
        last=await db.last_reading(c,p); balance=await db.debt(c,p)
        curr=await db.one(c,'SELECT amount,paid_amount FROM payments WHERE point_id=%s AND period=%s',(p,db.period()))
        pending=await db.one(c,"SELECT amount FROM payment_requests WHERE point_id=%s AND status='pending'",(p,))
    if action=='r':
        await state.update_data(point=p); await state.set_state(Reading.value)
        return await edit(cb,f'⚡ <b>Передати показники</b>\nБокс: {h(p)}\nОстанній показник: {h(n(last["value_kwh"])) if last else "ще немає"} кВт·год\n\nВведіть поточне значення (ціле або дробове).'+(' Перший показник є початковим, без нарахування.' if not last else ''),back())
    await state.clear()
    if action=='p':
        text=f'💳 <b>Оплата · {h(p)}</b>\n━━━━━━━━━━━━━━\nДо сплати за всі періоди: <b>{m(balance)}</b>\n\n{h(await get_details())}'
        if pending: text+=f'\n\n⏳ Очікує перевірки: {m(pending["amount"])}'
        markup=kb([('✓ Я сплатив усю суму',f'payok:{p}:{money(balance)}')],[('‹ Назад','home')]) if balance>0 and not pending else back()
        return await edit(cb,text,markup)
    text=f'📊 <b>Мої показники · {h(p)}</b>\n━━━━━━━━━━━━━━\nОстанній: {h(n(last["value_kwh"])) if last else "—"} кВт·год\nДата: {last["taken_at"].astimezone(db.TZ):%d.%m.%Y}' if last else f'📊 <b>Мої показники · {h(p)}</b>\nПоказників ще немає.'
    if point['review_required']:
        return await edit(cb,text+'\n\n⚠️ Історичні дані потребують звірки. Зверніться до адміністратора.',back())
    text+=f'\nНараховано за {db.period()}: {m(curr["amount"] if curr else ZERO)}\nСплачено за місяць: {m(curr["paid_amount"] if curr else ZERO)}\n\n<b>Загальний борг: {m(balance)}</b>'
    if pending: text+=f'\n⏳ На перевірці: {m(pending["amount"])}'
    await edit(cb,text,kb([('💳 Реквізити та оплата',f'u:p:{p}')],[('‹ Назад','home')]))

@user.message(Reading.value,F.text)
async def reading_value(msg:Message,state:FSMContext):
    value=parse_number(msg.text); d=await state.get_data(); p=d['point']
    async with db.tx() as c:
        point=await db.lock_point(c,p,msg.from_user.id); prev=await db.last_reading(c,p)
        delta=usage_delta(prev['value_kwh'],value) if prev else ZERO
        before=(await db.one(c,'SELECT COALESCE(SUM(consumed),0) AS n FROM readings WHERE point_id=%s AND period=%s',(p,db.period())))['n']
        estimate=charge(before,delta,point['tariff'],point['limit_kwh'],point['over_tariff']) if delta else ZERO
    token=secrets.token_hex(5); await state.update_data(value=str(value),source=f'tg:{msg.chat.id}:{msg.message_id}',token=token,previous_id=prev['id'] if prev else None,previous_value=str(prev['value_kwh']) if prev else None,quote_period=db.period(),quote_amount=str(estimate)); await state.set_state(Reading.confirm)
    await msg.answer(f'Перевірте показник для <b>{h(p)}</b>: {n(value)} кВт·год\nСпоживання: {n(delta)} кВт·год\nНове нарахування: {m(estimate)}',reply_markup=kb([('✓ Зберегти',f'rs:{token}'),('✎ Виправити','reading_again')],[('‹ Скасувати','home')]))
@user.callback_query(Reading.confirm,F.data=='reading_again')
async def reading_again(cb:CallbackQuery,state:FSMContext):
    await state.set_state(Reading.value); await edit(cb,'Введіть правильний показник.',back())
@user.callback_query(Reading.confirm,F.data.regexp(r'^rs:[a-f0-9]{10}$'))
async def reading_save(cb:CallbackQuery,state:FSMContext):
    d=await state.get_data()
    if cb.data!='rs:'+d['token']: raise RuleError('Це старе підтвердження. Відкрийте актуальне повідомлення.')
    p=d['point']; row=await db.add_reading(p,dec(d['value']),cb.from_user.id,d['source'],quote=d)
    await state.clear()
    await edit(cb,f'✓ <b>Показник збережено</b>\nБокс: {h(p)}\nПоказник: {n(row["value_kwh"])} кВт·год\nСпоживання: {n(row["consumed"])} кВт·год\nНараховано: {m(row["charge"])}\n\n<b>Загальний борг: {m(row["debt"])}</b>',kb([('💳 До оплати',f'u:p:{p}')],[('‹ Головне меню','home')]))

@user.callback_query(F.data.regexp(r'^payok:[^:]+:\d+(?:\.\d+)?$'))
async def pay_request(cb:CallbackQuery,bot:Bot):
    _,p,amount=cb.data.split(':'); row,created=await db.request_payment(p,cb.from_user.id,dec(amount))
    await edit(cb,f'⏳ <b>Заявка №{row["id"]} очікує перевірки</b>\nБокс: {h(p)}\nСума: {m(row["amount"])}\nБорг зменшиться тільки після підтвердження адміністратором.',back())
    if created:
        text,markup=payment_card(row)
        for aid in ADMIN_IDS: await safe_send(bot,aid,text,markup)
# Old payment buttons no longer mutate balances.
@user.callback_query(F.data.startswith('show_payment:')|F.data.startswith('pay:'))
async def legacy_payment(cb:CallbackQuery,state:FSMContext):
    parts=cb.data.split(':')
    if len(parts)!=3: raise RuleError('Застаріла кнопка. Відкрийте меню.')
    await user_point(cb,state,'p',parts[1])

def payment_card(r):
    return (f'💳 <b>Перевірка оплати №{r["id"]}</b>\nБокс: {h(r["point_id"])}\nСума: {m(r["amount"])}\nID користувача: {r["user_id"]}\n\nПідтверджуйте лише після звірки фактичного надходження коштів.',kb([('✓ Кошти отримано',f'pay_yes:{r["id"]}'),('✕ Відхилити',f'pay_no:{r["id"]}')]))
@admin.callback_query(F.data=='adm_payments')
async def admin_payments(cb:CallbackQuery):
    rows=await db.query("SELECT * FROM payment_requests WHERE status='pending' ORDER BY id LIMIT 30")
    await edit(cb,f'💳 <b>Заявки на оплату</b>\nПоказано: {len(rows)} (до 30)',back(True))
    for r in rows:
        text,markup=payment_card(r); await cb.message.answer(text,reply_markup=markup)
@admin.callback_query(F.data.regexp(r'^pay_(?:yes|no):\d+$'))
async def admin_payment_resolve(cb:CallbackQuery,bot:Bot):
    a,i=cb.data.split(':'); row,changed=await db.resolve_payment(int(i),cb.from_user.id,a=='pay_yes')
    status={'confirmed':'✓ Оплату підтверджено','rejected':'✕ Заявку відхилено'}[row['status']]
    await edit(cb,status+f' · №{i}',back(True))
    if changed: await safe_send(bot,row['user_id'],status+f'\nБокс: {h(row["point_id"])}\nСума: {m(row["amount"])}',menu())

# Existing admin features: create, find, update, rename, archive, correct and export.
@admin.callback_query(F.data=='adm_add')
async def add_start(cb:CallbackQuery,state:FSMContext):
    await state.clear(); await state.set_state(AdminForm.point); await edit(cb,'＋ <b>Додати точку обліку</b>\nВведіть номер боксу.',back(True))
@admin.message(AdminForm.point,F.text)
async def add_point_id(msg:Message,state:FSMContext):
    p=point_id(msg.text)
    if await db.query('SELECT 1 FROM points WHERE id=%s',(p,)): raise RuleError('Такий номер уже існує (зокрема в архіві).')
    await state.update_data(point=p); await state.set_state(AdminForm.phone); await msg.answer('Введіть телефон власника або «-», якщо він невідомий.',reply_markup=back(True))
@admin.message(AdminForm.phone,F.text)
async def add_phone(msg:Message,state:FSMContext):
    phone=None if msg.text.strip()=='-' else phone_number(msg.text)
    await state.update_data(phone=phone); await state.set_state(AdminForm.tariff); await msg.answer('Тариф за кВт·год, грн:',reply_markup=kb([('Стандарт · 4,50','use_default_tariff')],[('‹ Скасувати','admin_home')]))
async def tariff_next(src,state,value):
    await state.update_data(tariff=str(value)); await state.set_state(AdminForm.limit)
    if isinstance(src,CallbackQuery): await edit(src,'Місячний ліміт кВт·год (0 — без ліміту).',back(True))
    else: await src.answer('Місячний ліміт кВт·год (0 — без ліміту).',reply_markup=back(True))
@admin.message(AdminForm.tariff,F.text)
async def add_tariff(msg:Message,state:FSMContext): await tariff_next(msg,state,parse_number(msg.text,MAX_TARIFF))
@admin.callback_query(AdminForm.tariff,F.data=='use_default_tariff')
async def default_tariff(cb:CallbackQuery,state:FSMContext): await tariff_next(cb,state,Decimal('4.5'))
@admin.message(AdminForm.limit,F.text)
async def add_limit(msg:Message,state:FSMContext):
    limit=parse_number(msg.text); await state.update_data(limit=str(limit))
    if limit:
        await state.set_state(AdminForm.over); await msg.answer('Введіть тариф понад ліміт (грн/кВт·год).',reply_markup=back(True))
    else: await create_point(msg,state,ZERO)
@admin.message(AdminForm.over,F.text)
async def add_over(msg:Message,state:FSMContext):
    over=parse_number(msg.text,MAX_TARIFF)
    if not over: raise RuleError('Для ліміту тариф понад ліміт має бути більшим за 0.')
    await create_point(msg,state,over)
async def create_point(msg,state,over):
    d=await state.get_data()
    async with db.tx() as c:
        created=await db.one(c,'INSERT INTO points(id,phone,tariff,limit_kwh,over_tariff) VALUES(%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id',(d['point'],d['phone'],dec(d['tariff']),dec(d['limit']),over))
        if not created: raise RuleError('Такий бокс уже існує.')
        await db.audit(c,msg.from_user.id,'point.create',d['point'])
    await state.clear(); await msg.answer(f'✓ Бокс <b>{h(d["point"])}</b> додано.',reply_markup=admin_menu())

@admin.callback_query(F.data=='adm_edit')
@admin.callback_query(F.data.regexp(r'^pp:\d+$'))
async def admin_points(cb:CallbackQuery,state:FSMContext):
    await state.clear(); page=int(cb.data.split(':')[1]) if cb.data.startswith('pp:') else 0
    if page>10000: raise RuleError('Некоректна сторінка.')
    rows=await db.query('SELECT id,archived,review_required FROM points ORDER BY archived,id LIMIT 13 OFFSET %s',(page*12,))
    buttons=[(r['id']+(' · архів' if r['archived'] else ' ⚠' if r['review_required'] else ''),f'e:{r["id"]}') for r in rows[:12]]
    lines=[buttons[i:i+3] for i in range(0,len(buttons),3)]; nav=[]
    if page: nav.append(('‹',f'pp:{page-1}'))
    if len(rows)>12: nav.append(('›',f'pp:{page+1}'))
    if nav: lines.append(nav)
    lines.append([('⌕ Знайти','points_find'),('‹ Назад','admin_home')])
    await edit(cb,'⚙️ <b>Точки обліку</b>\nОберіть бокс. ⚠ — потрібна звірка.',kb(*lines))
@admin.callback_query(F.data=='points_find')
async def find_point(cb:CallbackQuery,state:FSMContext):
    await state.set_state(AdminForm.find); await edit(cb,'Введіть номер боксу.',back(True))
@admin.message(AdminForm.find,F.text)
async def find_point_text(msg:Message,state:FSMContext):
    text,markup=await point_card(point_id(msg.text)); await state.clear(); await msg.answer(text,reply_markup=markup)
@admin.callback_query(F.data.regexp(r'^e:[^:]+$'))
async def open_point(cb:CallbackQuery,state:FSMContext):
    p=cb.data[2:]; text,markup=await point_card(p); await state.clear(); await edit(cb,text,markup)
async def point_card(p):
    async with db.tx() as c:
        r=await db.one(c,'SELECT * FROM points WHERE id=%s',(p,))
        if not r: raise RuleError('Бокс не знайдено.')
        last=await db.last_reading(c,p); bal=await db.debt(c,p)
    text=f'⚙️ <b>Бокс {h(p)}</b>\n━━━━━━━━━━━━━━\nТариф: {n(r["tariff"])} грн\nЛіміт: {n(r["limit_kwh"])} кВт·год\nПонад ліміт: {n(r["over_tariff"])} грн\nТелефон: {h(r["phone"])}\nПоказник: {n(last["value_kwh"]) if last else "—"}\nЗалишок за даними БД: {m(bal)}'
    if r['review_required']: text+='\n⚠️ Історичні дані потребують звірки. Див. README.'
    if r['archived']: return text+'\n📁 Архівний бокс.',kb([('📄 Історія PDF',f'pdf_history:{p}')],[('‹ Назад','adm_edit')])
    return text,kb([('Тариф',f'field:tariff:{p}'),('Ліміт',f'field:limit_kwh:{p}')],[('Понад ліміт',f'field:over_tariff:{p}'),('Телефон',f'field:phone:{p}')],[('✎ Показник',f'correct:{p}'),('✎ Номер боксу',f'rename:{p}')],[('📄 Історія PDF',f'pdf_history:{p}'),('📁 Архівувати',f'archive:{p}')],[('‹ Назад','adm_edit')])
FIELDS={'tariff':'тариф','limit_kwh':'місячний ліміт','over_tariff':'тариф понад ліміт','phone':'телефон'}
@admin.callback_query(F.data.regexp(r'^field:(tariff|limit_kwh|over_tariff|phone):[^:]+$'))
async def field_start(cb:CallbackQuery,state:FSMContext):
    _,field,p=cb.data.split(':'); await state.clear(); await state.update_data(point=p,field=field); await state.set_state(AdminForm.field)
    text='Введіть новий '+FIELDS[field]+'.'
    if field=='phone': text+=' «-» — прибрати номер.'
    else: text+=' Нові умови діятимуть на наступні нарахування; минулі платежі не зміняться.'
    await edit(cb,text,kb([('‹ Назад',f'e:{p}')]))
@admin.message(AdminForm.field,F.text)
async def field_save(msg:Message,state:FSMContext):
    d=await state.get_data(); f,p=d['field'],d['point']
    if f not in FIELDS: raise RuleError('Некоректне поле.')
    v=(None if msg.text.strip()=='-' else phone_number(msg.text)) if f=='phone' else parse_number(msg.text,MAX_READING if f=='limit_kwh' else MAX_TARIFF)
    async with db.tx() as c:
        r=await db.lock_point(c,p,allow_review=True)
        if f=='limit_kwh' and v and not r['over_tariff']: raise RuleError('Спочатку встановіть тариф понад ліміт.')
        if f=='over_tariff' and not v and r['limit_kwh']: raise RuleError('Спочатку вимкніть ліміт.')
        await c.execute(f'UPDATE points SET {f}=%s WHERE id=%s',(v,p))
        await db.audit(c,msg.from_user.id,'point.update',p,field=f,old=r[f] if f!='phone' else '[redacted]',new=v if f!='phone' else '[redacted]')
    await state.clear(); text,markup=await point_card(p); await msg.answer('✓ Зміни збережено.\n\n'+text,reply_markup=markup)
@admin.callback_query(F.data.regexp(r'^correct:[^:]+$'))
async def correct_start(cb:CallbackQuery,state:FSMContext):
    p=cb.data.split(':',1)[1]
    async with db.tx() as c:
        await db.lock_point(c,p); last=await db.last_reading(c,p)
    if last and last['legacy']: raise RuleError('Імпортований показник потребує звірки за інструкцією README.')
    await state.clear(); await state.update_data(point=p,expected_id=last['id'] if last else None,source=f'adm:{cb.from_user.id}:{cb.id}'); await state.set_state(AdminForm.correction)
    await edit(cb,('✎ Виправлення останнього показника: '+n(last['value_kwh']) if last else '✎ Встановлення початкового показника')+'\nВведіть правильне значення. Пов’язані нарахування буде скориговано без скидання оплат.',kb([('‹ Назад',f'e:{p}')]))
@admin.message(AdminForm.correction,F.text)
async def correct_save(msg:Message,state:FSMContext):
    d=await state.get_data(); p=d['point']; value=parse_number(msg.text)
    if d['expected_id'] is None:
        await db.add_reading(p,value,msg.from_user.id,d['source'],admin=True,require_first=True)
    else: await db.correct_last(p,d['expected_id'],value,msg.from_user.id)
    await state.clear(); text,markup=await point_card(p); await msg.answer('✓ Показник виправлено.\n\n'+text,reply_markup=markup)
@admin.callback_query(F.data.regexp(r'^rename:[^:]+$'))
async def rename_start(cb:CallbackQuery,state:FSMContext):
    p=cb.data.split(':',1)[1]; await state.clear(); await state.update_data(point=p); await state.set_state(AdminForm.rename); await edit(cb,f'Введіть новий номер для {h(p)}. Історія збережеться.',kb([('‹ Назад',f'e:{p}')]))
@admin.message(AdminForm.rename,F.text)
async def rename_save(msg:Message,state:FSMContext):
    d=await state.get_data(); old=d['point']; new=point_id(msg.text)
    async with db.tx() as c:
        await db.lock_point(c,old,allow_review=True)
        if await db.one(c,'SELECT 1 FROM points WHERE id=%s',(new,)): raise RuleError('Такий номер уже існує.')
        await c.execute('UPDATE points SET id=%s WHERE id=%s',(new,old)); await c.execute('UPDATE users SET pending_point=%s WHERE pending_point=%s',(new,old)); await db.audit(c,msg.from_user.id,'point.rename',old,new_id=new)
    await state.clear(); text,markup=await point_card(new); await msg.answer('✓ Номер змінено.\n\n'+text,reply_markup=markup)
@admin.callback_query(F.data.regexp(r'^archive:[^:]+$'))
async def archive_start(cb:CallbackQuery,state:FSMContext):
    p=cb.data.split(':',1)[1]; await state.clear(); await state.update_data(point=p); await state.set_state(AdminForm.archive); await edit(cb,f'📁 <b>Архівування {h(p)}</b>\nКористувачів буде відв’язано від цього боксу. Історія показників, нарахувань та оплат збережеться. Спочатку обробіть усі заявки на оплату.',kb([('✓ Архівувати',f'archive_yes:{p}')],[('‹ Скасувати',f'e:{p}')]))
@admin.callback_query(AdminForm.archive,F.data.regexp(r'^archive_yes:[^:]+$'))
async def archive_save(cb:CallbackQuery,state:FSMContext,bot:Bot):
    p=cb.data.split(':',1)[1]; d=await state.get_data()
    if p!=d.get('point'): raise RuleError('Застаріла кнопка.')
    async with db.tx() as c:
        await db.lock_point(c,p,allow_review=True)
        if await db.one(c,"SELECT 1 FROM payment_requests WHERE point_id=%s AND status='pending'",(p,)): raise RuleError('Спочатку обробіть заявки на оплату.')
        if await db.debt(c,p)>0: raise RuleError('Є непогашений борг. Спочатку звірте та погасіть його.')
        rows=await db.allrows(c,'DELETE FROM user_points WHERE point_id=%s RETURNING user_id',(p,))
        await c.execute('UPDATE points SET archived=true WHERE id=%s',(p,))
        for r in rows:
            await c.execute('UPDATE users SET approved=false WHERE user_id=%s AND NOT EXISTS(SELECT 1 FROM user_points WHERE user_id=%s)',(r['user_id'],r['user_id']))
        await c.execute('UPDATE notifications SET is_active=false WHERE point_id=%s',(p,)); await db.audit(c,cb.from_user.id,'point.archive',p)
    await state.clear(); await edit(cb,'✓ Бокс архівовано. Історія збережена.',admin_menu())
    for r in rows: await safe_send(bot,r['user_id'],f'Бокс {h(p)} архівовано адміністратором. Для перевірки доступу натисніть /start.')

@admin.callback_query(F.data=='adm_edit_details')
async def details_start(cb:CallbackQuery,state:FSMContext):
    await state.clear(); await state.set_state(AdminForm.details); await edit(cb,'🏦 <b>Поточні реквізити</b>\n'+h(await get_details())+'\n\nНадішліть нові реквізити.',back(True))
@admin.message(AdminForm.details,F.text)
async def details_save(msg:Message,state:FSMContext):
    text=msg.text.strip()
    if not 1<=len(text)<=1800: raise RuleError('Реквізити: до 1800 символів.')
    async with db.tx() as c:
        await c.execute("INSERT INTO settings(key,value) VALUES('payment_details',%s) ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value",(text,)); await db.audit(c,msg.from_user.id,'settings.payment_details')
    await state.clear(); await msg.answer('✓ Реквізити оновлено.',reply_markup=admin_menu())
@admin.callback_query(F.data.regexp(r'^pdf_history:[^:]+$'))
async def export_pdf(cb:CallbackQuery):
    await cb.answer(); p=cb.data.split(':',1)[1]; result=await reports.pdf(p); await cb.message.answer_document(BufferedInputFile(result,filename=f'GidroenergetikBot_{p}.pdf'),caption=f'📄 Історія боксу {h(p)}')
@admin.callback_query(F.data=='adm_export')
async def export_excel(cb:CallbackQuery):
    await cb.answer(); result=await reports.excel(); await cb.message.answer_document(BufferedInputFile(result,filename='GidroenergetikBot_report.xlsx'),caption='📊 Звіт за всі періоди. Загальний борг повторюється для кожного періоду боксу; не підсумовуйте його по рядках.')

# Existing notification buttons are now implemented. Notifications are for debtors,
# as in the original, but include arrears from every month.
@admin.callback_query(F.data=='adm_notifications')
async def notification_menu(cb:CallbackQuery,state:FSMContext):
    await state.clear(); await edit(cb,'🔔 <b>Щомісячні сповіщення боржникам</b>',kb([('＋ Додати','notif_add')],[('✎ Редагувати','notif_edit'),('✕ Вимкнути','notif_delete')],[('‹ Назад','admin_home')]))
@admin.callback_query(F.data=='notif_add')
async def notif_start(cb:CallbackQuery,state:FSMContext):
    await state.clear(); await state.set_state(AdminForm.notif_day); await edit(cb,'Введіть день місяця (1–31).',back(True))
@admin.message(AdminForm.notif_day,F.text)
async def notif_day(msg:Message,state:FSMContext):
    day=int(parse_number(msg.text,Decimal(31),places=1)) if msg.text.strip().isdigit() else 0
    if not 1<=day<=31: raise RuleError('Введіть цілий день від 1 до 31.')
    await state.update_data(day=day); await state.set_state(AdminForm.notif_time); await msg.answer('Введіть час за Києвом (HH:MM).',reply_markup=back(True))
def parse_time(text):
    if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',text.strip()): raise RuleError('Час у форматі HH:MM, наприклад 09:30.')
    return text.strip()
@admin.message(AdminForm.notif_time,F.text)
async def notif_time(msg:Message,state:FSMContext):
    await state.update_data(time=parse_time(msg.text)); await state.set_state(AdminForm.notif_text); await msg.answer('Надішліть текст сповіщення (до 1500 символів).',reply_markup=back(True))
@admin.message(AdminForm.notif_text,F.text)
async def notif_text(msg:Message,state:FSMContext):
    text=msg.text.strip(); d=await state.get_data()
    if not 1<=len(text)<=1500: raise RuleError('Текст: до 1500 символів.')
    async with db.tx() as c:
        r=await db.one(c,'INSERT INTO notifications(day,time,message) VALUES(%s,%s,%s) RETURNING id',(d['day'],d['time'],text)); await db.audit(c,msg.from_user.id,'notification.create',notification_id=r['id'])
    await state.clear(); await msg.answer('✓ Сповіщення збережено.',reply_markup=admin_menu())
@admin.callback_query(F.data.in_({'notif_edit','notif_delete'}))
async def notif_list(cb:CallbackQuery):
    action='ne' if cb.data=='notif_edit' else 'nd'; rows=await db.query('SELECT * FROM notifications WHERE is_active ORDER BY id LIMIT 50')
    lines=[[(f'№{r["id"]} · {r["day"]} числа · {r["time"]:%H:%M}',f'{action}:{r["id"]}')] for r in rows]; lines.append([('‹ Назад','adm_notifications')]); await edit(cb,'Оберіть активне сповіщення.',kb(*lines))
@admin.callback_query(F.data.regexp(r'^ne:\d+$'))
async def notif_edit(cb:CallbackQuery,state:FSMContext):
    i=int(cb.data.split(':')[1]); rows=await db.query('SELECT * FROM notifications WHERE id=%s AND is_active',(i,))
    if not rows: raise RuleError('Сповіщення недоступне.')
    r=rows[0]; await state.clear(); await state.update_data(notification=i); await state.set_state(AdminForm.notif_edit)
    await edit(cb,f'Поточне: {r["day"]} · {r["time"]:%H:%M}\n{h(r["message"])}\n\nНадішліть день, час і текст трьома рядками:\n10\n09:30\nВаш текст',back(True))
@admin.message(AdminForm.notif_edit,F.text)
async def notif_edit_save(msg:Message,state:FSMContext):
    parts=msg.text.split('\n',2)
    if len(parts)!=3 or not parts[0].strip().isdigit() or not 1<=int(parts[0])<=31 or not 1<=len(parts[2].strip())<=1500: raise RuleError('Вкажіть день, час HH:MM та текст трьома рядками.')
    time=parse_time(parts[1]); d=await state.get_data(); i=d['notification']
    async with db.tx() as c:
        r=await c.execute('UPDATE notifications SET day=%s,time=%s,message=%s WHERE id=%s AND is_active',(int(parts[0]),time,parts[2].strip(),i))
        if not r.rowcount: raise RuleError('Сповіщення недоступне.')
        await db.audit(c,msg.from_user.id,'notification.edit',notification_id=i)
    await state.clear(); await msg.answer('✓ Сповіщення змінено.',reply_markup=admin_menu())
@admin.callback_query(F.data.regexp(r'^nd:\d+$'))
async def notif_delete_confirm(cb:CallbackQuery):
    i=int(cb.data.split(':')[1]); await edit(cb,f'Вимкнути сповіщення №{i}?',kb([('✓ Вимкнути',f'ndyes:{i}')],[('‹ Назад','adm_notifications')]))
@admin.callback_query(F.data.regexp(r'^ndyes:\d+$'))
async def notif_delete(cb:CallbackQuery):
    i=int(cb.data.split(':')[1]);
    async with db.tx() as c:
        await c.execute('UPDATE notifications SET is_active=false WHERE id=%s',(i,)); await db.audit(c,cb.from_user.id,'notification.disable',notification_id=i)
    await edit(cb,'✓ Сповіщення вимкнено.',admin_menu())

async def notify_due(bot):
    t=db.now(); last_day=calendar.monthrange(t.year,t.month)[1]
    rows=await db.query('''SELECT n.id,n.day,n.time,n.message,n.point_id AS target,up.user_id,p.id AS point_id FROM notifications n CROSS JOIN user_points up JOIN users u USING(user_id) JOIN points p ON p.id=up.point_id WHERE n.is_active AND u.approved AND NOT p.archived AND NOT p.review_required AND (n.point_id IS NULL OR n.point_id=p.id) AND EXISTS(SELECT 1 FROM payments pay WHERE pay.point_id=p.id AND pay.amount>pay.paid_amount)''')
    for r in rows:
        day=min(r['day'],last_day); scheduled=t.date().replace(day=day)
        if t.date()<scheduled or (t.date()==scheduled and t.time()<r['time']): continue
        key=(r['id'],r['user_id'],r['point_id'],scheduled)
        async with db.tx() as c:
            found=await db.one(c,'SELECT sent_at FROM notification_deliveries WHERE notification_id=%s AND user_id=%s AND point_id=%s AND scheduled_date=%s',key)
            if found and found['sent_at']: continue
            await c.execute('INSERT INTO notification_deliveries(notification_id,user_id,point_id,scheduled_date) VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING',key)
        try:
            await bot.send_message(r['user_id'],f'🔔 <b>GidroenergetikBot · Бокс {h(r["point_id"])}</b>\n\n{h(r["message"])}',reply_markup=menu())
        except TelegramForbiddenError:
            log.info('Notifications disabled by user %s',r['user_id'])
        except Exception as e:
            log.warning('Notification %s failed: %s',r['id'],type(e).__name__); continue
        async with db.tx() as c: await c.execute('UPDATE notification_deliveries SET sent_at=now() WHERE notification_id=%s AND user_id=%s AND point_id=%s AND scheduled_date=%s',key)
async def notification_loop(bot):
    while True:
        try: await notify_due(bot)
        except asyncio.CancelledError: raise
        except Exception as e: log.error('Notification loop failed: %s',type(e).__name__)
        await asyncio.sleep(60)

# Catch invalid input and old buttons; do not silently swallow updates.
@fallback.message()
async def fallback_message(msg:Message,state:FSMContext):
    s=await state.get_state()
    if s==Reg.phone.state: await msg.answer('Надішліть власний контакт кнопкою реєстрації або почніть з /start.')
    elif s==Reading.confirm.state: await msg.answer('Підтвердіть або виправте показник кнопкою під попереднім повідомленням. /start — скасувати.')
    elif s: await msg.answer('Для цього кроку потрібен текст або відповідна кнопка. /start — скасувати.')
    elif await approved(msg.from_user.id): await msg.answer(await user_home_text(msg.from_user.id),reply_markup=menu())
    else: await msg.answer('Натисніть /start для реєстрації.')
@fallback.callback_query()
async def fallback_callback(cb:CallbackQuery): await cb.answer('Кнопка застаріла або у вас немає доступу. Відкрийте /start.',show_alert=True)

async def on_error(event):
    exc=event.exception; src=event.update.callback_query or event.update.message
    if isinstance(exc,RuleError): text=str(exc)
    else:
        log.error('Update %s failed (%s): %s',event.update.update_id,type(exc).__name__, ' | '.join(f'{os.path.basename(f.filename)}:{f.lineno}:{f.name}' for f in traceback.extract_tb(exc.__traceback__)));  text='Не вдалося виконати дію. Спробуйте повторно; якщо проблема залишиться, зверніться до адміністратора.'
    if src:
        try:
            if isinstance(src,CallbackQuery): await src.answer(text[:200],show_alert=True)
            else: await src.answer(h(text))
        except Exception: log.warning('Could not deliver error response')
    return True

async def main():
    if not ADMIN_IDS: raise RuntimeError('Set ADMIN_IDS')
    token=os.getenv('BOT_TOKEN','')
    if not token: raise RuntimeError('Set BOT_TOKEN (new token from BotFather)')
    await db.open_db()
    worker=None; backup_worker=None; bot=None
    try:
        # Dedicated session-level lock prevents two polling workers for the same DB.
        async with db.pool.connection() as guard:
            lock=await db.one(guard,'SELECT pg_try_advisory_lock(600194) AS ok')
            if not lock['ok']: raise RuntimeError('Another GidroenergetikBot worker is active')
            await guard.commit()
            try:
                # Do not silently start with an empty database during migration.
                if os.getenv('REQUIRE_IMPORT','0')=='1' and not await db.query('SELECT 1 FROM migration_imports LIMIT 1'):
                    raise RuntimeError('Import existing SQLite data first (README); for a new bot set REQUIRE_IMPORT=0')
                bot=Bot(token,default=DefaultBotProperties(parse_mode='HTML'))
                dp=Dispatcher(storage=PostgresStorage(),events_isolation=SimpleEventIsolation())
                dp.message.filter(F.chat.type=='private'); dp.callback_query.filter(F.message.chat.type=='private')
                dp.errors.register(on_error); dp.include_routers(admin,user,fallback)
                await bot.set_my_commands([BotCommand(command='start',description='Особовий кабінет'),BotCommand(command='cancel',description='Скасувати поточну дію')])
                await bot.delete_webhook(drop_pending_updates=False)
                worker=asyncio.create_task(notification_loop(bot))
                backup_worker=asyncio.create_task(backup_loop())
                await dp.start_polling(bot,handle_as_tasks=False,allowed_updates=dp.resolve_used_update_types(),close_bot_session=False)
            finally:
                tasks=[task for task in (worker,backup_worker) if task is not None]
                for task in tasks: task.cancel()
                if tasks: await asyncio.gather(*tasks,return_exceptions=True)
                if bot: await bot.session.close()
                await guard.execute('SELECT pg_advisory_unlock(600194)'); await guard.commit()
    finally: await db.close_db()
if __name__=='__main__': asyncio.run(main())
