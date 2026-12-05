"""Pure, deterministic billing rules. No Telegram or database dependencies."""
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation
import re
ZERO = Decimal('0')
CENT = Decimal('0.01')
MAX_READING = Decimal('999999999')
MAX_DELTA = Decimal('100000')
MAX_TARIFF = Decimal('10000')
MAX_LEGACY_AMOUNT = Decimal('1000000')

class RuleError(ValueError):
    pass

def dec(value):
    return Decimal(str(value))

def money(value):
    return dec(value).quantize(CENT, rounding=ROUND_HALF_UP)

def parse_number(text, maximum=MAX_READING, places=3):
    text = (text or '').strip().replace(',', '.')
    if not re.fullmatch(r'\d{1,12}(?:\.\d{1,' + str(places) + r'})?', text, re.ASCII):
        raise RuleError('Введіть невід’ємне число (до трьох знаків після коми).')
    try:
        n = dec(text)
    except InvalidOperation as e:
        raise RuleError('Некоректне число.') from e
    if not n.is_finite() or n > maximum:
        raise RuleError('Значення перевищує допустиму межу.')
    return n

def point_id(text):
    v = (text or '').strip().upper()
    if not re.fullmatch(r'[A-ZА-ЯҐЄІЇ0-9]{1,12}', v):
        raise RuleError('Номер боксу: 1–12 літер або цифр, без пробілів.')
    return v

def phone_number(text):
    v = re.sub(r'[^0-9]', '', text or '')
    if len(v)==10 and v.startswith('0'): v='38'+v
    if not 7 <= len(v) <= 15: raise RuleError('Некоректний номер телефону.')
    return v

def usage_delta(previous, new, maximum=MAX_DELTA):
    delta=dec(new)-dec(previous)
    if delta < 0: raise RuleError('Новий показник менший за попередній. Зверніться до адміністратора.')
    if delta > maximum: raise RuleError('Незвично велике споживання. Перевірте показник або зверніться до адміністратора.')
    return delta

def charge(before, delta, tariff, limit, over):
    before,delta,tariff,limit,over=map(dec,(before,delta,tariff,limit,over))
    if min(before,delta,tariff,limit,over)<0: raise RuleError('Некоректні параметри тарифу.')
    if not limit: return money(delta*tariff)
    if over == 0: raise RuleError('Для місячного ліміту потрібно налаштувати тариф понад ліміт.')
    normal=min(delta,max(ZERO,limit-before))
    return money(normal*tariff+(delta-normal)*over)
