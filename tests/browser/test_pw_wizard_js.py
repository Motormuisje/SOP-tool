"""Properties of the page's helpers for adjusting in the check, run in the browser.

The page parses what the planner types and decides which answers replace each
other before anything is sent; the server does the same on its side
(modules/forecast_adjustments.py). If the two disagree, the page shows one
thing and the server stores another. Checked here from fixed seeds: numbers
the page shows read back as the same number; the page's rule for "the same
question" is the server's.
"""

import random

import pytest

from modules.forecast_adjustments import parse

AUDIT = {'by': 'JS', 'at': '2026-11-21T22:00:00'}


@pytest.mark.parametrize('text, expected', [
    ('1.234,5', 1234.5), ('1234,5', 1234.5), ('1234.5', 1234.5), ('1,234.5', 1234.5),
    ('1.234.567', 1234567.0), ('12', 12.0), ('-3', -3.0), ('-1.234,5', -1234.5), ('0,001', 0.001),
    (' 7 ', 7.0), ('1 234', 1234.0),
])
def test_the_page_reads_a_number_as_a_planner_types_it(browser_page, text, expected):
    assert browser_page.evaluate('t => _ucParseNumber(t)', text) == pytest.approx(expected)


@pytest.mark.parametrize('text', ['abc', '1e3', '12 t', '1,2,3', '--5', '1.2.3,4,5', 'NaN', 'Infinity'])
def test_the_page_refuses_what_is_no_number(browser_page, text):
    assert browser_page.evaluate('t => Number.isNaN(_ucParseNumber(t))', text) is True


def test_an_empty_value_is_empty_not_zero(browser_page):
    assert browser_page.evaluate("() => [_ucParseNumber(''), _ucParseNumber('   ')]") == [None, None]


def test_every_number_the_page_shows_reads_back_as_the_same_number(browser_page):
    rnd = random.Random(7)
    values = [round(rnd.uniform(-1e7, 1e7), rnd.randint(0, 6)) for _ in range(400)]
    values += [0.0, 0.001, -0.000001, 999.5, 1000.0, 1234567.891234]

    back = browser_page.evaluate("vs => vs.map(v => _ucParseNumber(_ucCellText(v, 'n')))", values)

    assert back == pytest.approx(values, rel=0, abs=1e-6)


def server_target(item):
    return parse({'version': 1, 'sheet': 'Blad1', 'items': [dict(AUDIT, **item)]}).items[0].target


ITEMS = [
    {'kind': 'header_row', 'row': 2}, {'kind': 'header_row', 'row': 5},
    {'kind': 'material_column', 'col': 0}, {'kind': 'material_column', 'col': 3},
    {'kind': 'last_row', 'row': 9}, {'kind': 'last_row', 'row': 12},
    {'kind': 'column_month', 'col': 3, 'month': '2026-01'}, {'kind': 'column_month', 'col': 3, 'month': None},
    {'kind': 'column_month', 'col': 4, 'month': '2026-01'},
    {'kind': 'ignore_row', 'row': 7}, {'kind': 'read_row', 'row': 7, 'code': 'M1'},
    {'kind': 'read_row', 'row': 8, 'code': 'M1'}, {'kind': 'ignore_row', 'row': 8},
    {'kind': 'combine', 'code': 'M1'}, {'kind': 'combine', 'code': 'M2'},
    {'kind': 'cell', 'row': 7, 'col': 3, 'value': 1.0, 'reason': 'x'},
    {'kind': 'cell', 'row': 7, 'col': 3, 'value': None, 'reason': 'y'},
    {'kind': 'cell', 'row': 7, 'col': 4, 'value': 1.0, 'reason': 'x'},
]


def test_the_page_and_the_server_agree_which_answers_replace_each_other(browser_page):
    page_targets = browser_page.evaluate('items => items.map(_ucTargetOf)', ITEMS)
    server_targets = [server_target(item) for item in ITEMS]

    for i in range(len(ITEMS)):
        for j in range(len(ITEMS)):
            same_on_page = page_targets[i] == page_targets[j]
            same_on_server = server_targets[i] == server_targets[j]
            assert same_on_page == same_on_server, (ITEMS[i], ITEMS[j])


def test_the_line_the_page_writes_for_an_answer_is_the_servers(browser_page):
    page_lines = browser_page.evaluate('items => items.map(_ucItemText)', ITEMS)
    server_lines = [parse({'version': 1, 'sheet': 'Blad1', 'items': [dict(AUDIT, **item)]}).items[0].describe()
                    for item in ITEMS]

    assert page_lines == server_lines
