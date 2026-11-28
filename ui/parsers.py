"""Small parsing and formatting helpers for UI request/config values."""

from modules.models import ValuationParameters


def parse_purchased_and_produced(value) -> dict:
    pap = {}
    for entry in str(value or '').split(','):
        parts = entry.strip().split(':')
        if len(parts) != 2:
            continue
        mat = parts[0].strip()
        if not mat:
            continue
        try:
            pap[mat] = float(parts[1].strip())
        except ValueError:
            pass
    return pap


def format_purchased_and_produced(value: dict) -> str:
    return ', '.join(f'{mat}:{frac}' for mat, frac in sorted((value or {}).items()))


def valuation_params_from_config(value) -> ValuationParameters:
    vp = value or {}
    return ValuationParameters(
        direct_fte_cost_per_month=float(vp.get('1', 0) or 0),
        indirect_fte_cost_per_month=float(vp.get('2', 0) or 0),
        overhead_cost_per_month=float(vp.get('3', 0) or 0),
        sga_cost_per_month=float(vp.get('4', 0) or 0),
        depreciation_per_year=float(vp.get('5', 0) or 0),
        net_book_value=float(vp.get('6', 0) or 0),
        days_sales_outstanding=int(float(vp.get('7', 0) or 0)),
        days_payable_outstanding=int(float(vp.get('8', 0) or 0)),
    )


# ---------------------------------------------------------------------------
# Getallen zoals het masterdatavenster ze aanvaardt
# ---------------------------------------------------------------------------
import math as _math
import re as _re

_GROUPED_BY = {sep: _re.compile(r'^\d{1,3}(' + _re.escape(sep) + r'\d{3})+$', _re.ASCII)
               for sep in (',', '.')}
_DIGITS = _re.compile(r'^\d+$', _re.ASCII)
_PLAIN = _re.compile(r'^(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?$', _re.ASCII)
# Wat String.prototype.trim() in JavaScript weghaalt (witruimte en regeleinden,
# ook U+FEFF), en niet meer: str.strip() zonder argument haalt ook U+0085 en
# U+001C..U+001F weg, en U+FEFF niet.
_JS_TRIM = ('\t\n\v\f\r \xa0         '
            '       　﻿')


def blank_text(value) -> bool:
    """Tekst die leeg is na trim() zoals in JavaScript (dezelfde tekens als
    parse_locale_number weghaalt)."""
    return isinstance(value, str) and not value.strip(_JS_TRIM)


def parse_locale_number(value):
    """Een getal volgens dezelfde regels als parseLocaleNumber in
    ui/static/sop_planning.js, of None als het geen getal is.

    Nederlands ("1.234,5") en Engels ("1,234.5"): staan beide tekens erin, dan
    is het laatste het decimaalteken en het andere het duizendtal. Eén komma is
    een decimaalteken ("2,5" is 2,5), één punt ook ("2.5"). Herhaald hetzelfde
    teken is een duizendtal, alleen in echte groepen van drie ("3000,5,6" is
    geen getal). De hele tekst moet een getal zijn ("12abc" is geen getal)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except OverflowError:                      # een geheel getal als 10**400
            return None
        return number if _math.isfinite(number) else None
    text = str('' if value is None else value).strip(_JS_TRIM)
    if not text:
        return None
    sign = text[0] if text[0] in '+-' else ''
    body = text[1:] if sign else text
    commas, dots = body.count(','), body.count('.')
    if commas and dots:
        decimal = ',' if body.rfind(',') > body.rfind('.') else '.'
        grouping = '.' if decimal == ',' else ','
        pieces = body.split(decimal)
        if len(pieces) != 2 or not _DIGITS.match(pieces[1]) \
                or not _GROUPED_BY[grouping].match(pieces[0]):
            return None
        body = pieces[0].replace(grouping, '') + '.' + pieces[1]
    elif commas > 1:
        if not _GROUPED_BY[','].match(body):
            return None
        body = body.replace(',', '')
    elif dots > 1:
        if not _GROUPED_BY['.'].match(body):
            return None
        body = body.replace('.', '')
    elif commas == 1:
        body = body.replace(',', '.')
    if not _PLAIN.match(body):
        return None
    number = float(sign + body)
    return number if _math.isfinite(number) else None
