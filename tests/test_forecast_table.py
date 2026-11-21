"""The structural forecast reader (modules/forecast_table.py).

The monthly forecast workbook is assembled by hand, so its layout drifts. In
November 2026 a workbook whose material column was titled 'Material name'
instead of 'Product Number Name' loaded as an empty forecast without a word.

These tests pin three promises:

* a workbook in the layout the previous reader loaded gives the same result;
* a layout that moved (sheet, header row, column title) is still read;
* what cannot be read with certainty is refused with a diagnosis, and nothing
  suspicious is taken in without a warning.
"""

import datetime

import openpyxl
import pandas as pd
import pytest

from modules.data_loader import DataLoader
from modules.forecast_table import (
    CellError,
    ForecastLayoutError,
    Sheet,
    load_sheets,
    period_key,
    read_forecast_table,
    read_forecast_workbook,
    summary_text,
)
from modules.models import Material, ProductType

pytestmark = pytest.mark.no_fixture

MONTHS = ['  2025/M10', '2025/M11', '2025/M12', '2026/M1']
KEYS = ['2025-10', '2025-11', '2025-12', '2026-01']


def sheet(rows, name='Blad1', **kwargs):
    return Sheet(name=name, rows=[list(row) for row in rows], **kwargs)


def export_layout(material_header='Product Number Name', body=None, months=MONTHS):
    """The layout of the real export: a title cell, the header, then the rows."""
    body = body if body is not None else [
        ['Plant X', '600000001 - Alpha', 10, 11, 12, 13],
        [None, '600000002 - Beta', 20, 21, 22, 23],
        [None, 'SKR#SKR_T06300-0025PS_0202 - Gamma', 0, 0, 5, 6],
        ['Eindtotaal', None, 30, 32, 39, 42],
    ]
    return [
        [],
        [None, None, 'Year Month'],
        ['Plant Name', material_header] + list(months),
    ] + body


def read(rows, **kwargs):
    return read_forecast_table([sheet(rows)], **kwargs)


def codes(table):
    return [row.code for row in table.rows]


def values(table, code):
    return next(row.values for row in table.rows if row.code == code)


# ---------------------------------------------------------------------------
# The incident, and the layout drifting in other ways
# ---------------------------------------------------------------------------

def test_the_material_column_may_carry_another_title():
    """The incident: 'Material name ' (with a trailing space) read as nothing."""
    table = read(export_layout(material_header='Material name '))

    assert codes(table) == ['600000001', '600000002', 'SKR#SKR_T06300-0025PS_0202']
    assert values(table, '600000001') == dict(zip(KEYS, [10.0, 11.0, 12.0, 13.0]))
    assert table.material_header == 'Material name'
    assert table.warnings == [] and table.blocking == []


def test_an_untitled_material_column_is_found_by_what_it_holds():
    table = read(export_layout(material_header='Omschrijving'))

    assert codes(table) == ['600000001', '600000002', 'SKR#SKR_T06300-0025PS_0202']
    assert table.material_header == 'Omschrijving'


def test_a_column_of_bare_numbers_is_read_under_a_material_title():
    table = read([
        ['Material', '2025/M10', '2025/M11', '2025/M12'],
        [600000001.0, 1, 2, 3],
        [600000002, 4, 5, 6],
        ['600000003.0', 7, 8, 9],      # a number that reached the sheet as text
    ])

    assert codes(table) == ['600000001', '600000002', '600000003']


def test_the_expected_title_wins_over_every_other_label_column():
    table = read([
        ['Customer', 'Material name', 'Product Number Name', '2025/M10', '2025/M11', '2025/M12'],
        ['900001 - Buyer', '111 - Old', '600000001 - Alpha', 1, 2, 3],
    ])

    assert codes(table) == ['600000001']


def test_a_titled_material_column_is_not_outvoted_by_a_reference_column():
    """A column of well-known reference materials next to the forecast column
    that holds a new product: the title decides. The reader does not know the
    master, so the better-known column cannot win on matches."""
    table = read([
        ['Material name', 'Reference material', '2025/M10', '2025/M11', '2025/M12'],
        ['NEW001 - New product', '600000001 - Predecessor', 120, 0, 0],
        ['600000002 - Beta', '600000003 - Reference', 80, 0, 0],
    ])

    assert codes(table) == ['NEW001', '600000002']


def test_an_empty_titled_material_column_is_not_replaced_by_another_column():
    """The material column is there but its cells were cleared. The column
    next to it reads '<code> - <name>' too, yet it holds something else."""
    with pytest.raises(ForecastLayoutError) as refusal:
        read([
            ['Product Number Name', 'Reference', '2025/M10', '2025/M11', '2025/M12'],
            [None, '600000001 - Reference item', 10, 20, 30],
        ])

    assert "de kolom 'Product Number Name' bevat geen materiaalnummers" in str(refusal.value)


def test_an_alias_column_stands_in_for_an_empty_expected_column():
    table = read([
        ['Product Number Name', 'Material name', '2025/M10', '2025/M11', '2025/M12'],
        [None, '600000001 - Alpha', 10, 20, 30],
    ])

    assert codes(table) == ['600000001'] and table.material_header == 'Material name'


def test_two_material_columns_that_disagree_are_not_ranked():
    with pytest.raises(ForecastLayoutError) as refusal:
        read([
            ['Material', 'Product', '2025/M10', '2025/M11', '2025/M12'],
            ['600000001', '700000001', 1, 2, 3],
        ])

    assert "'Material'" in str(refusal.value) and "'Product'" in str(refusal.value)
    assert "Product Number Name" in str(refusal.value)


def test_two_material_columns_agree_only_when_they_name_the_same_material_per_row():
    """Both columns list A and B, one row apart. Read by the first column the
    volumes are A=1, B=2; by the second A=2, B=3."""
    with pytest.raises(ForecastLayoutError, match='meer dan één kolom'):
        read([
            ['Material name', 'Material number', '2025/M10', '2025/M11', '2025/M12'],
            ['A - Alpha', None, 1, 1, 1],
            ['B - Beta', 'A - Alpha', 2, 2, 2],
            [None, 'B - Beta', 3, 3, 3],
        ])


def test_two_material_columns_that_agree_row_by_row_are_one_reading():
    table = read([
        ['Material', 'Material name', '2025/M10', '2025/M11', '2025/M12'],
        [600000001, '600000001 - Alpha', 1, 2, 3],
        [600000002, '600000002 - Beta', 4, 5, 6],
        ['Totaal', None, 5, 7, 9],
    ])

    assert codes(table) == ['600000001', '600000002']
    assert table.totals_skipped == 1 and table.warnings == []


@pytest.mark.parametrize('fuller_first', [True, False])
def test_of_two_agreeing_material_columns_the_one_that_names_every_row_is_read(fuller_first):
    """One column names both materials, the other only the first. Which one
    stands left must not decide whether the second material is planned."""
    fuller = ['Material number', '600000001 - Alpha', '600000002 - Beta']
    sparse = ['Material', '600000001 - Alpha', None]
    left, right = (fuller, sparse) if fuller_first else (sparse, fuller)

    table = read([
        [left[0], right[0], '2025/M10', '2025/M11', '2025/M12'],
        [left[1], right[1], 1, 2, 3],
        [left[2], right[2], 4, 5, 6],
    ])

    assert codes(table) == ['600000001', '600000002']
    assert table.material_header == 'Material number' and table.warnings == []


def test_material_columns_are_compared_on_every_row_also_one_with_months_in_it():
    """The last row holds month texts where its volumes should be, and its two
    material cells disagree. That row is read like any other, so it counts
    when the columns are compared."""
    with pytest.raises(ForecastLayoutError, match='meer dan één kolom'):
        read([
            ['Material', 'Material number', '2025/M10', '2025/M11', '2025/M12'],
            ['600000001 - Alpha', '600000001 - Alpha', 1, 2, 3],
            ['600000002 - Beta', '600000003 - Gamma', '2025/M10', '2025/M11', '2025/M12'],
        ])


def test_a_repeated_header_does_not_set_two_agreeing_material_columns_apart():
    header = ['Material', 'Material name', '2025/M10', '2025/M11', '2025/M12']
    table = read([
        header,
        [600000001, '600000001 - Alpha', 1, 2, 3],
        header,
        [600000002, '600000002 - Beta', 4, 5, 6],
    ])

    assert codes(table) == ['600000001', '600000002']
    assert table.warnings == [] and table.blocking == []


def test_two_untitled_code_columns_are_not_ranked_either():
    with pytest.raises(ForecastLayoutError, match='meer dan één kolom'):
        read([
            ['Klant', 'Artikeltekst', '2025/M10', '2025/M11', '2025/M12'],
            ['900001 - Buyer', '600000001 - Alpha', 1, 2, 3],
        ])


def test_without_a_material_column_the_headers_found_are_named():
    with pytest.raises(ForecastLayoutError) as refusal:
        read([
            ['Plant Name', 'Opmerking', '2025/M10', '2025/M11', '2025/M12'],
            ['Plant X', 'geen', 1, 2, 3],
        ])

    message = str(refusal.value)
    assert 'geen kolom met materiaalnummers' in message
    assert "'Plant Name'" in message and "'Opmerking'" in message
    assert 'rij 1' in message and '2025-10 t/m 2025-12' in message


@pytest.mark.parametrize('rows_above', [0, 1, 4, 9])
def test_the_header_may_sit_on_any_row(rows_above):
    rows = [[] for _ in range(rows_above)] + export_layout(material_header='Material name')[2:]

    table = read(rows)

    assert table.header_row == rows_above + 1
    assert len(table.rows) == 3


# ---------------------------------------------------------------------------
# Finding the header row
# ---------------------------------------------------------------------------

def test_an_anchor_marks_the_header_and_cuts_off_the_columns_left_of_it():
    table = read([
        [],
        ['left of the anchor', '@', 'YearMonth'],
        ['Product Number Name', 'Product Number Name', '2025/M10', '2025/M11'],
        ['999 - Not this one', '600000001 - Alpha', 1, 2],
    ])

    # Read from the anchor column on: the column left of it carries the same
    # title and other materials, and is not even a candidate.
    assert table.header_row == 3
    assert codes(table) == ['600000001']
    assert values(table, '600000001') == {'2025-10': 1.0, '2025-11': 2.0}


def test_an_anchor_that_is_not_above_the_months_is_reported_and_bypassed():
    table = read([
        ['@'],
        ['just a title'],
        ['Material name', '2025/M10', '2025/M11', '2025/M12'],
        ['600000001 - Alpha', 1, 2, 3],
    ])

    assert codes(table) == ['600000001']
    assert any("'@'-anker in cel A1" in warning for warning in table.warnings)


def test_a_wider_row_of_months_above_does_not_replace_the_marked_header():
    """An overview with more months above the real table must not lend its
    months to the volumes below."""
    overview = [None, None] + [f'2021/M{m}' for m in range(1, 13)]
    table = read([
        overview,
        [],
        ['Plant Name', 'Product Number Name', '2025/M10', '2025/M11', '2025/M12'],
        [None, '600000001 - Alpha', 1, 2, 3],
    ])

    assert table.header_row == 3
    assert values(table, '600000001') == {'2025-10': 1.0, '2025-11': 2.0, '2025-12': 3.0}


def test_without_a_marker_the_header_is_the_one_with_rows_under_it():
    overview = [None, None] + [f'2021/M{m}' for m in range(1, 13)]
    table = read([
        overview,
        [],
        ['Site', 'Material name', '2025/M10', '2025/M11', '2025/M12'],
        [None, '600000001 - Alpha', 1, 2, 3],
    ])

    assert table.header_row == 3
    assert values(table, '600000001') == {'2025-10': 1.0, '2025-11': 2.0, '2025-12': 3.0}


def test_two_tables_with_different_months_on_one_sheet_are_refused():
    with pytest.raises(ForecastLayoutError, match='meer dan één tabel') as refusal:
        read([
            ['Material name', '2025/M10', '2025/M11', '2025/M12'],
            ['600000001 - Alpha', 1, 2, 3],
            [],
            ['Material name', '2026/M10', '2026/M11', '2026/M12'],
            ['600000002 - Beta', 4, 5, 6],
        ])

    assert 'rij 1, 4' in str(refusal.value)


def test_a_second_table_with_its_material_column_elsewhere_is_not_lost_as_a_total():
    """Same months in the same columns, the material column one to the right.
    Read under the first header the second table has no material: its volumes
    would have passed for a totals row."""
    with pytest.raises(ForecastLayoutError, match='meer dan één tabel') as refusal:
        read([
            ['Material name', None, '2025/M10', '2025/M11', '2025/M12'],
            ['600000001 - Alpha', None, 1, 2, 3],
            [None, 'Material name', '2025/M10', '2025/M11', '2025/M12'],
            [None, '600000002 - Beta', 4, 5, 6],
        ])

    assert 'rij 1, 3' in str(refusal.value)


def test_the_same_under_a_marked_header_is_reported_and_blocks_an_upload():
    table = read([
        ['Product Number Name', None, '2025/M10', '2025/M11', '2025/M12'],
        ['600000001 - Alpha', None, 1, 2, 3],
        [None, 'Product Number Name', '2025/M10', '2025/M11', '2025/M12'],
        [None, '600000002 - Beta', 4, 5, 6],
    ])

    assert codes(table) == ['600000001']
    assert table.totals_skipped == 0
    assert len(table.blocking) == 1 and 'rij 3' in table.blocking[0].problem
    assert any("geen materiaalnummer in kolom 'Product Number Name'" in w and 'rij 4' in w
               for w in table.warnings)


def test_rows_whose_volumes_stand_under_a_second_header_to_the_right_block_an_upload():
    """The second table has its months four columns further on. Read with the
    first header its material has no volume at all: a known material with an
    empty forecast, which is zero demand."""
    months = ['2025/M10', '2025/M11', '2025/M12']
    table = read([
        ['Product Number Name'] + months,
        ['600000001 - Alpha', 1, 2, 3],
        ['Product Number Name', None, None, None] + months,
        ['600000002 - Beta', None, None, None, 4, 5, 6],
    ])

    assert values(table, '600000002') == {}
    assert len(table.blocking) == 1 and 'rij 3' in table.blocking[0].problem


def test_without_a_marker_a_material_row_with_month_texts_is_not_taken_for_the_header():
    """Row 2 names a material and holds month texts in its volume cells. As
    the header it would have made the material above the 'table' disappear."""
    table = read([
        ['Material', '2025/M10', '2025/M11', '2025/M12'],
        ['600000001 - Alpha', '2025/M10', '2025/M11', '2025/M12'],
        ['600000002 - Beta', 1, 2, 3],
    ])

    assert table.header_row == 1
    assert codes(table) == ['600000001', '600000002']
    assert values(table, '600000001') == {}
    assert any('3 volumecel(len) bevatten geen getal' in w for w in table.warnings)
    assert len(table.blocking) == 1 and 'rij 2' in table.blocking[0].problem


def test_one_date_in_a_title_row_is_not_a_header():
    table = read([
        ['Opgemaakt op', datetime.datetime(2026, 9, 1)],
        ['Material name', '2025/M10', '2025/M11', '2025/M12'],
        ['600000001 - Alpha', 1, 2, 3],
    ])

    assert table.header_row == 2


def test_one_date_above_months_that_cannot_be_read_does_not_become_the_header():
    """The months are in a notation the reader does not know. The date in the
    title row must not be taken for the one month of the table: every volume
    in that column would be planned under it."""
    with pytest.raises(ForecastLayoutError, match="Blad 'Blad1' bevat geen kopregel met maanden"):
        read([
            ['Material name', datetime.datetime(2026, 9, 1)],
            ['Material name', 'okt-25', 'nov-25', 'dec-25'],
            ['600000001 - Alpha', 1, 2, 3],
        ])


def test_a_row_whose_volumes_are_shown_as_dates_stays_a_material_row():
    """Excel hands a number in a date format over as a date. Such a row is
    not a second header: it has a material and plain numbers next to it."""
    as_date = datetime.datetime(2025, 4, 29)
    table = read([
        ['Material name', '2025/M10', '2025/M11', '2025/M12', '2026/M1'],
        ['600000001 - Alpha', as_date, as_date, as_date, 7],
        ['600000002 - Beta', 1, 2, 3, 4],
    ])

    assert codes(table) == ['600000001', '600000002']
    assert values(table, '600000001') == {'2026-01': 7.0}
    assert table.blocking == []
    assert any('3 volumecel(len) bevatten geen getal' in warning for warning in table.warnings)


# ---------------------------------------------------------------------------
# Months
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('header, key', [
    ('2025/M10', '2025-10'),
    ('  2025/M2', '2025-02'),
    ('2025 / M 03', '2025-03'),
    ('2025/m4', '2025-04'),
    ('2025/M05', '2025-05'),
    ('2025/06', '2025-06'),
    ('2025-07', '2025-07'),
    (datetime.datetime(2025, 8, 1), '2025-08'),
    (datetime.date(2025, 9, 30), '2025-09'),
])
def test_month_headers_that_are_read(header, key):
    assert period_key(header) == key


@pytest.mark.parametrize('header', [
    'Material/Name',                 # the previous test took this for a month
    '2025/M13', '2025/M0', '2025/M2/notes', '10/2025', 'okt-25', 'M10', '2025',
    202510, 2025.10, None, True, CellError('#REF!'),
    datetime.datetime(1900, 4, 29),  # a small volume shown as a date
])
def test_headers_that_are_not_months(header):
    assert period_key(header) is None


def test_a_month_that_has_two_columns_takes_the_last_number_and_is_reported():
    table = read([
        ['Material name', '2025/M10', '2025/M11', '2025/M10', '2025/M12'],
        ['600000001 - Alpha', 1, 2, 9, 3],     # the later column replaces the earlier
        ['600000002 - Beta', 4, 5, None, 6],   # a later blank does not erase a number
        ['600000003 - Gamma', 7, 8, 'n.v.t.', 9],   # nor does a later cell that is no number
    ])

    assert values(table, '600000001')['2025-10'] == 9.0
    assert values(table, '600000002')['2025-10'] == 4.0
    assert values(table, '600000003')['2025-10'] == 7.0
    assert table.periods == ['2025-10', '2025-11', '2025-12']
    assert any('2025-10 staan meer dan eens' in warning for warning in table.warnings)


def test_months_out_of_order_keep_the_first_column_as_start_and_are_reported():
    table = read([
        ['Material name', '2025/M12', '2025/M10', '2025/M11'],
        ['600000001 - Alpha', 3, 1, 2],
    ])

    assert table.period_columns[0][1] == '2025-12'
    assert values(table, '600000001') == {'2025-12': 3.0, '2025-10': 1.0, '2025-11': 2.0}
    assert any('niet in oplopende volgorde' in warning for warning in table.warnings)


def test_a_gap_in_the_months_is_reported_with_the_missing_months():
    table = read([
        ['Material name', '2025/M10', '2025/M11', '2026/M2', '2026/M3'],
        ['600000001 - Alpha', 1, 2, 3, 4],
    ])

    assert any('ontbreken maandkolommen' in warning and '2025-12, 2026-01' in warning
               for warning in table.warnings)


def test_a_numeric_column_that_is_no_month_is_reported_and_a_text_column_is_not():
    rows = [
        ['Material name', '2025/M10', '2025/M11', '2025/M12', 'okt-26', 'Opmerking', 'Totaal'],
        ['600000001 - Alpha', 1, 2, 3, 4, 'nieuw', 10],
    ]

    table = read(rows)

    unread = [warning for warning in table.warnings if 'niet als maand herkend' in warning]
    assert len(unread) == 1 and "'okt-26'" in unread[0]
    assert 'Opmerking' not in unread[0] and 'Totaal' not in unread[0]


# ---------------------------------------------------------------------------
# Rows and values
# ---------------------------------------------------------------------------

def test_a_code_keeps_its_inner_hyphen_and_ends_at_the_spaced_dash():
    table = read([
        ['Material name', '2025/M10', '2025/M11', '2025/M12'],
        ['SKR#SKR_TSG06300-0025PS_0202 - ATH SG63 PO 25 - bag', 1, 2, 3],
        ['X3619392030SG3_0183 - Portaflame 20 KG', 4, 5, 6],
        ['600000003' + chr(0xA0) + '- Pasted from a web page', 7, 8, 9],
        ['600000004 ' + chr(0x2013) + ' Typed with an en dash', 1, 1, 1],
    ])

    assert codes(table) == ['SKR#SKR_TSG06300-0025PS_0202', 'X3619392030SG3_0183',
                            '600000003', '600000004']


def test_totals_are_left_out_without_a_warning():
    table = read(export_layout(body=[
        ['Plant X', '600000001 - Alpha', 10, 11, 12, 13],
        [None, 'Totaal', 10, 11, 12, 13],             # labelled in the material column
        ['Eindtotaal', None, 10, 11, 12, 13],          # labelled in another column
        [],
        [None, None, 10, 11, 12, 99],                  # unlabelled, under the table
    ]))

    assert codes(table) == ['600000001']
    assert table.totals_skipped == 3
    # The unlabelled row is a total by where it stands only, and its last
    # month (99) is not the sum above it (13): said, for the planner to judge
    # (a merged material cell leaves such a row; docs/wizard-aanpassingen.md).
    [warning] = table.warnings
    assert warning.startswith('Rij 8 is als totaalregel overgeslagen') and 'in 1 maand(en)' in warning


def test_a_row_named_with_a_totals_word_is_skipped_and_named_for_the_loader():
    table = read([
        ['Material', '2025/M10', '2025/M11', '2025/M12'],
        ['TOTAL', 1, 2, 3],
        ['TOTAL - A product that is really called so', 1, 1, 1],
        ['600000001', 4, 5, 6],
    ])

    assert codes(table) == ['TOTAL', '600000001']      # only the '<code> - <name>' row
    assert table.totals_labels == ['TOTAL']


def test_a_trailing_row_with_volumes_and_another_text_is_not_taken_for_a_total():
    table = read(export_layout(body=[
        ['Plant X', '600000001 - Alpha', 10, 11, 12, 13],
        ['Plant Y', None, 1, 2, 3, 4],
    ]))

    assert table.totals_skipped == 0
    assert any('geen materiaalnummer' in w and 'rij 5' in w for w in table.warnings)


def test_a_row_with_volumes_but_no_material_between_the_rows_is_reported():
    table = read([
        ['Material name', '2025/M10', '2025/M11', '2025/M12'],
        ['600000001 - Alpha', 1, 2, 3],
        [None, 4, 5, 6],
        ['600000002 - Beta', 7, 8, 9],
    ])

    assert codes(table) == ['600000001', '600000002']
    assert any('geen materiaalnummer' in warning and 'rij 3' in warning
               for warning in table.warnings)


def test_what_a_volume_cell_may_hold():
    table = read([
        ['Material name'] + [f'2025/M{m}' for m in range(1, 13)],
        ['600000001 - Alpha', 5, 0, None, '  ', '12.5', 'NA', 'n/a', '1.234,5', 'inf', True,
         CellError('#REF!'), -4],
    ])

    assert values(table, '600000001') == {
        '2025-01': 5.0,
        '2025-02': 0.0,      # an explicit zero is a value, not a blank
        '2025-05': 12.5,     # a number typed as text
        '2025-12': -4.0,
    }
    # 'NA' and 'n/a' were blank to the previous reader and stay silent blanks;
    # the four cells that hold something else are reported.
    unreadable = [w for w in table.warnings if 'bevatten geen getal' in w]
    assert len(unreadable) == 1 and unreadable[0].startswith('4 volumecel(len)')
    assert "'1.234,5'" in unreadable[0] and 'rij 2' in unreadable[0]
    assert table.unreadable_cells == 4
    assert any('1 volumecel(len) zijn negatief' in warning for warning in table.warnings)


def test_the_same_material_twice_with_the_same_volumes_is_only_reported():
    table = read([
        ['Material name', '2025/M10', '2025/M11', '2025/M12'],
        ['600000001 - Alpha', 1, 2, 3],
        ['600000001 - Alpha', 1, 2, 3],
    ])

    assert table.blocking == []
    assert any('meer dan eens' in warning and 'dezelfde volumes' in warning
               for warning in table.warnings)


def test_the_same_material_twice_with_other_volumes_blocks_a_new_upload():
    """BUGS.md M7. Which row holds is not for the reader to decide: both rows
    are handed on in file order (the loader keeps the last, as it always did)
    and the conflict blocks a new upload."""
    table = read([
        ['Material name', '2025/M10', '2025/M11', '2025/M12'],
        ['600000001 - Alpha', 1, 2, 3],
        ['600000002 - Beta', 7, 8, 9],
        ['600000001 - Alpha', 1, 2, 30],
    ])

    assert codes(table) == ['600000001', '600000002', '600000001']
    assert len(table.blocking) == 1
    blocking = table.blocking[0]
    assert 'Materiaal 600000001' in blocking.problem and 'rijen 2, 4' in blocking.problem
    assert 'rij 4' in blocking.loaded_as
    assert 'laatste regel' not in blocking.as_refusal()   # nothing was loaded on a refusal
    assert 'laatste regel' in blocking.as_warning()


def test_a_missing_month_and_an_explicit_zero_are_not_the_same_volumes():
    table = read([
        ['Material name', '2025/M10', '2025/M11', '2025/M12'],
        ['600000001 - Alpha', 1, 2, 0],
        ['600000001 - Alpha', 1, 2, None],
    ])

    assert len(table.blocking) == 1


def test_a_repeated_header_inside_the_table_is_skipped():
    header = ['Material name', '2025/M10', '2025/M11', '2025/M12']
    table = read([
        header,
        ['600000001 - Alpha', 1, 2, 3],
        header,
        ['600000002 - Beta', 4, 5, 6],
    ])

    assert codes(table) == ['600000001', '600000002']
    assert table.warnings == [] and table.blocking == []


def test_a_second_table_under_a_marked_header_is_read_as_before_and_blocks_an_upload():
    """The previous reader read the rows of a second table with the months of
    the first header. That reading is kept for a session that already exists;
    a new upload is refused on it."""
    table = read([
        ['Plant Name', 'Product Number Name', '2025/M10', '2025/M11', '2025/M12'],
        [None, '600000001 - Alpha', 1, 2, 3],
        ['Plant Name', 'Product Number Name', '2026/M10', '2026/M11', '2026/M12'],
        [None, '600000002 - Beta', 4, 5, 6],
    ])

    assert values(table, '600000002') == {'2025-10': 4.0, '2025-11': 5.0, '2025-12': 6.0}
    assert len(table.blocking) == 1
    assert 'rij 3' in table.blocking[0].problem and 'tweede tabel' in table.blocking[0].problem


def test_a_second_header_with_only_two_months_blocks_an_upload():
    """A row that carries the title of the material column names no material,
    whatever the number of months next to it. Read as a material row, the
    rows under it got the months of the first header (50 and 60 in October
    and November instead of December and January)."""
    table = read([
        ['Product Number Name', '2026/M10', '2026/M11'],
        ['600004440 - Ca-Carb I150 PO', 2906, 2302],
        ['Product Number Name', '2026/M12', '2027/M01'],
        ['600004441 - Other material', 50, 60],
    ])

    assert codes(table) == ['600004440', '600004441']       # read as before
    assert table.row_roles[3] == 'other_header'
    assert len(table.blocking) == 1 and 'rij 3' in table.blocking[0].problem


def test_a_table_above_a_marked_header_is_not_lost_without_a_word():
    """The previous reader's marker ('Product Number Name') points at the
    second table. The first table, with its title 'Material name', was not
    read and nothing said so."""
    table = read([
        ['Material name ', '2026/M10', '2026/M11', '2026/M12'],
        ['600004440 - Ca-Carb I150 PO', 2906, 2302, 100],
        [],
        ['Product Number Name', '2027/M01', '2027/M02', '2027/M03'],
        ['600004441 - Other material', 50, 60, 70],
    ])

    assert codes(table) == ['600004441']                     # read as before
    assert len(table.blocking) == 1
    assert 'boven de kopregel in rij 4' in table.blocking[0].problem
    assert 'rij 1' in table.blocking[0].problem


def test_a_row_of_months_above_a_marked_header_with_nothing_under_it_is_no_table():
    """A title block with months above the marked header holds no material
    rows: it is not a second table."""
    table = read([
        ['Demand forecast', '2026/M10', '2026/M11', '2026/M12'],
        [],
        ['Product Number Name', '2026/M10', '2026/M11', '2026/M12'],
        ['600004440 - Ca-Carb I150 PO', 2906, 2302, 100],
    ])

    assert codes(table) == ['600004440'] and table.blocking == []


@pytest.mark.parametrize('body', [[], [['Totaal', 1, 2, 3]]])
def test_a_table_without_material_rows_is_refused(body):
    with pytest.raises(ForecastLayoutError, match="kolom 'Material name' bevat geen materiaalnummers"):
        read([['Material name', '2025/M10', '2025/M11', '2025/M12']] + body)


def test_a_table_without_a_single_volume_is_refused_with_the_reason():
    with pytest.raises(ForecastLayoutError) as refusal:
        read([
            ['Material name', '2025/M10', '2025/M11', '2025/M12'],
            ['600000001 - Alpha', '1.234,5', None, None],
        ])

    assert 'geen enkel volume' in str(refusal.value)
    assert "'1.234,5'" in str(refusal.value)


def test_material_rows_in_hidden_rows_are_read_and_reported():
    rows = [
        ['hidden title'],
        ['Material name', '2025/M10', '2025/M11', '2025/M12'],
        ['600000001 - Alpha', 1, 2, 3],
        ['600000002 - Beta', 4, 5, 6],
    ]

    above_only = read_forecast_table([sheet(rows, hidden_rows={0})])
    filtered = read_forecast_table([sheet(rows, hidden_rows={0, 3})])

    assert above_only.warnings == []
    assert codes(filtered) == ['600000001', '600000002']
    assert any('verborgen of weggefilterde rijen' in warning and 'rij 4' in warning
               for warning in filtered.warnings)


def test_a_hidden_month_column_is_read_and_reported():
    table = read_forecast_table([sheet([
        ['Material name', '2025/M10', '2025/M11', '2025/M12'],
        ['600000001 - Alpha', 1, 2, 3],
    ], hidden_cols={2})])

    assert values(table, '600000001')['2025-11'] == 2.0
    assert any('maandkolom(men)' in warning and '2025-11' in warning for warning in table.warnings)


def test_rows_of_more_than_one_plant_are_reported():
    one = read(export_layout())
    two = read(export_layout(body=[
        ['Plant X', '600000001 - Alpha', 10, 11, 12, 13],
        ['Plant Y', '600000002 - Beta', 20, 21, 22, 23],
        ['Eindtotaal', None, 30, 32, 34, 36],
    ]))

    assert one.warnings == []
    assert any("meer dan één plant ('Plant X', 'Plant Y')" in warning for warning in two.warnings)


# ---------------------------------------------------------------------------
# Choosing the sheet
# ---------------------------------------------------------------------------

TABLE = [
    ['Material name', '2025/M10', '2025/M11', '2025/M12'],
    ['600000001 - Alpha', 1, 2, 3],
]
OTHER_TABLE = [
    [], [],
    [None, None, 'Product Number Name', '2026/M8', '2026/M9', '2026/M10'],
    [None, None, '600000009 - Other', 7, 8, 9],
    [None, None, 'Totaal', 7, 8, 9],
]


def test_blad1_is_the_forecast_even_when_another_sheet_holds_a_table_too():
    """The incident workbook: a second, smaller table on 'Blad2'."""
    table = read_forecast_table([sheet(OTHER_TABLE, name='Blad2'), sheet(TABLE, name='Blad1')])

    assert table.sheet == 'Blad1' and codes(table) == ['600000001']
    assert table.warnings == []


@pytest.mark.parametrize('name', ['blad1', ' BLAD1 '])
def test_the_sheet_name_is_matched_loosely(name):
    table = read_forecast_table([sheet(OTHER_TABLE, name='Blad2'), sheet(TABLE, name=name)])

    assert codes(table) == ['600000001']


def test_a_renamed_sheet_is_read_when_it_is_the_only_table():
    table = read_forecast_table([sheet([['notes']], name='Toelichting'),
                                 sheet(TABLE, name='Forecast okt')])

    assert table.sheet == 'Forecast okt'
    assert table.warnings == []


@pytest.mark.parametrize('name', ['Forecast', 'Blad1'])
def test_reading_from_a_hidden_sheet_is_reported(name):
    table = read_forecast_table([sheet(TABLE, name=name, hidden=True)])

    assert any(f"verborgen blad '{name}'" in warning for warning in table.warnings)


def test_two_candidate_sheets_are_not_ranked():
    with pytest.raises(ForecastLayoutError) as refusal:
        read_forecast_table([sheet(TABLE, name='Forecast'),
                             sheet(OTHER_TABLE, name='Oud', hidden=True)])

    message = str(refusal.value)
    assert "'Forecast'" in message and "'Oud'" in message and "'Blad1'" in message


def test_a_blad1_without_months_is_not_silently_replaced_by_another_sheet():
    with pytest.raises(ForecastLayoutError) as refusal:
        read_forecast_table([
            sheet([['Material name', 'okt-25', 'nov-25'], ['600000001 - Alpha', 1, 2]],
                  name='Blad1'),
            sheet(OTHER_TABLE, name='Blad2'),
        ])

    message = str(refusal.value)
    assert "Blad 'Blad1' bevat geen kopregel met maanden" in message
    assert "'Blad2' bevat wel een forecasttabel" in message


def test_a_blad1_with_a_broken_table_is_refused_with_its_own_diagnosis():
    with pytest.raises(ForecastLayoutError, match="Op blad 'Blad1'.*geen kolom met materiaal"):
        read_forecast_table([
            sheet([['Opmerking', '2025/M10', '2025/M11', '2025/M12'], ['x', 1, 2, 3]],
                  name='Blad1'),
            sheet(OTHER_TABLE, name='Blad2'),
        ])


def test_an_empty_blad1_gives_way_to_the_only_other_table():
    table = read_forecast_table([sheet([], name='Blad1'), sheet(OTHER_TABLE, name='Blad2')])

    assert table.sheet == 'Blad2' and codes(table) == ['600000009']
    assert table.totals_skipped == 1


def test_a_workbook_without_months_names_the_sheets_that_were_viewed():
    with pytest.raises(ForecastLayoutError) as refusal:
        read_forecast_table([sheet([['a', 'b']], name='Data'), sheet([], name='Leeg')])

    message = str(refusal.value)
    assert 'Geen kopregel met maanden' in message and "'Data', 'Leeg'" in message


# ---------------------------------------------------------------------------
# Reading the file
# ---------------------------------------------------------------------------

def write_workbook(path, sheets, hidden_rows=(), hidden_cols=(), hidden_sheets=()):
    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)
    for name, rows in sheets.items():
        ws = workbook.create_sheet(name)
        for row in rows:
            ws.append(row)
        if name in hidden_sheets:
            ws.sheet_state = 'hidden'
        if name == next(iter(sheets)):
            for index in hidden_rows:
                ws.row_dimensions[index].hidden = True
            for letter in hidden_cols:
                ws.column_dimensions[letter].hidden = True
    workbook.save(str(path))
    return str(path)


def test_the_incident_workbook_shape_is_read_from_disk(tmp_path):
    path = write_workbook(tmp_path / 'forecast.xlsx', {
        'Blad1': export_layout(material_header='Material name '),
        'Blad2': OTHER_TABLE,
    })

    table = read_forecast_workbook(path)

    assert table.sheet == 'Blad1' and table.header_row == 3
    assert codes(table) == ['600000001', '600000002', 'SKR#SKR_T06300-0025PS_0202']
    assert table.periods == KEYS
    assert table.totals_skipped == 1
    assert table.warnings == []


def test_an_excel_error_in_a_volume_cell_is_reported_not_read_as_blank(tmp_path):
    """Through pandas '#REF!' was simply an empty cell."""
    path = write_workbook(tmp_path / 'forecast.xlsx', {'Blad1': [
        ['Material name', '2025/M10', '2025/M11', '2025/M12'],
        ['600000001 - Alpha', 1, '#REF!', 3],
    ]})

    table = read_forecast_workbook(path)

    assert values(table, '600000001') == {'2025-10': 1.0, '2025-12': 3.0}
    assert any("'#REF!'" in warning and '2025-11' in warning for warning in table.warnings)


def test_an_na_error_is_reported_although_the_text_na_is_a_blank(tmp_path):
    """A lookup that found nothing leaves the error #N/A. Typed as text, 'n/a'
    means 'no forecast' and stays a silent blank; the error does not."""
    path = write_workbook(tmp_path / 'forecast.xlsx', {'Blad1': [
        ['Material name', '2025/M10', '2025/M11', '2025/M12'],
        ['600000001 - Alpha', 1, '#N/A', 'n/a'],
        ['#REF!', 4, 5, 6],                      # the material itself is an error
        ['600000002 - Beta', 7, 8, 9],
    ]})

    table = read_forecast_workbook(path)

    assert values(table, '600000001') == {'2025-10': 1.0}
    unreadable = [w for w in table.warnings if 'bevatten geen getal' in w]
    assert len(unreadable) == 1 and unreadable[0].startswith('1 volumecel(len)')
    assert "'#N/A'" in unreadable[0] and '2025-11' in unreadable[0]
    assert codes(table) == ['600000001', '600000002']
    assert any('geen materiaalnummer' in w and 'rij 3' in w for w in table.warnings)


def test_a_formula_without_a_stored_result_is_reported(tmp_path):
    """A workbook written by a script and never opened in Excel carries its
    formulas without results: every such cell reads as blank."""
    path = write_workbook(tmp_path / 'forecast.xlsx', {'Blad1': [
        ['Material name', '2025/M10', '2025/M11', '2025/M12'],
        ['600000001 - Alpha', 1, '=B2*2', 3],
    ]})

    table = read_forecast_workbook(path)

    assert values(table, '600000001') == {'2025-10': 1.0, '2025-12': 3.0}
    assert any('formule zonder opgeslagen uitkomst' in warning and 'cel C2' in warning
               for warning in table.warnings)


def test_a_workbook_of_formulas_only_is_refused_with_that_reason(tmp_path):
    path = write_workbook(tmp_path / 'forecast.xlsx', {'Blad1': [
        ['Material name', '2025/M10', '2025/M11', '2025/M12'],
        ['600000001 - Alpha', '=1+1', '=2+2', '=3+3'],
    ]})

    with pytest.raises(ForecastLayoutError, match='formules zonder opgeslagen uitkomst'):
        read_forecast_workbook(path)


def test_hidden_rows_columns_and_sheets_are_seen_in_the_file(tmp_path):
    path = write_workbook(
        tmp_path / 'forecast.xlsx',
        {'Forecast': TABLE + [['600000002 - Beta', 4, 5, 6]], 'Notes': [['x']]},
        hidden_rows=(3,), hidden_cols=('C',), hidden_sheets=('Forecast',))

    loaded = {s.name: s for s in load_sheets(path)}

    assert loaded['Forecast'].hidden and not loaded['Notes'].hidden
    assert loaded['Forecast'].hidden_rows == {2}
    assert loaded['Forecast'].hidden_cols == {2}


def test_a_stray_cell_far_outside_the_table_does_not_blow_up_the_read(tmp_path):
    workbook = openpyxl.Workbook()
    ws = workbook.active
    ws.title = 'Blad1'
    for row in TABLE:
        ws.append(row)
    ws.cell(row=900_000, column=3, value='stray')
    ws.cell(row=2, column=9_000, value='stray')
    path = tmp_path / 'forecast.xlsx'
    workbook.save(str(path))

    table = read_forecast_workbook(str(path))

    assert codes(table) == ['600000001']
    assert any('niet bekeken' in warning for warning in table.warnings)


def test_stray_cells_inside_the_bounds_do_not_slow_the_read_down():
    """The cost of a read follows what the sheet holds, not how far its
    outermost cells lie apart: visiting every column on every row took over a
    minute on this sheet."""
    import time

    rows = [list(row) for row in TABLE] + [[] for _ in range(90_000)]
    rows[1] = rows[1] + [None] * 1_900 + ['stray']
    rows.append([None, None, 'stray'])
    started = time.perf_counter()

    table = read_forecast_table([sheet(rows)])

    assert codes(table) == ['600000001']
    assert time.perf_counter() - started < 5


def test_a_file_that_is_no_workbook_raises_what_the_upload_route_already_explains(tmp_path):
    import zipfile

    path = tmp_path / 'forecast.xlsx'
    path.write_text('not a workbook')

    with pytest.raises(zipfile.BadZipFile):
        read_forecast_workbook(str(path))


# ---------------------------------------------------------------------------
# The loader: same result for the layouts that loaded before
# ---------------------------------------------------------------------------

def _previous_reader(self):
    """The reader as it was before modules/forecast_table.py, kept verbatim as
    the reference the new one is held against."""
    df_raw = pd.read_excel(self.extract_files['forecast'], sheet_name='Blad1', header=None)
    anchor = self._find_anchor(df_raw)
    if anchor:
        r, c = anchor
        headers = [str(h).strip() for h in df_raw.iloc[r + 1, c:].tolist()]
        df = df_raw.iloc[r + 2:, c:].copy()
        df.columns = headers
        df = df.reset_index(drop=True)
    else:
        header_row = self._find_header_row(df_raw, 'Plant Name')
        if header_row is None:
            header_row = self._find_header_row(df_raw, 'Product Number Name')
        if header_row is not None:
            headers = [str(h).strip() for h in df_raw.iloc[header_row].tolist()]
            df = df_raw.iloc[header_row + 1:].copy()
            df.columns = headers
            df = df.reset_index(drop=True)
        else:
            df = pd.read_excel(self.extract_files['forecast'], sheet_name='Blad1', header=4)
    df.columns = [str(c).strip() for c in df.columns]
    period_columns = []
    for col in df.columns:
        cs = str(col).strip()
        if '/' in cs and 'M' in cs:
            try:
                parts = cs.replace(' ', '').split('/')
                ps = f"{parts[0]}-{parts[1].replace('M', '').zfill(2)}"
                period_columns.append((col, ps))
            except Exception:
                pass
    if period_columns:
        self.forecast_first_period = period_columns[0][1]
    if not hasattr(self, 'forecast_actuals_months'):
        self.forecast_actuals_months = len(period_columns)
    for _, row in df.iterrows():
        raw_name = str(row.get('Product Number Name', '')).strip()
        if not raw_name or raw_name == 'nan':
            continue
        mn = raw_name.split(' - ')[0].strip()
        if not mn:
            continue
        fd = {}
        for col, ps in period_columns:
            val = row.get(col)
            if pd.notna(val):
                try:
                    fd[ps] = float(val)
                except (ValueError, TypeError):
                    pass
        mat = self.materials.get(mn)
        if mat and not mat.is_active:
            continue
        if mat and fd is not None:
            self.forecasts[mn] = fd if fd else {}
        elif fd:
            self.forecasts[mn] = fd


def material(code, active=True):
    return Material(material_number=code, name=code, product_type=ProductType.BULK_PRODUCT,
                    product_family='FAM', is_active=active)


def loader_for(path, materials=(), inactive=()):
    loader = DataLoader.__new__(DataLoader)
    loader.extract_files = {'forecast': str(path)}
    loader.materials = {code: material(code) for code in materials}
    loader.materials.update({code: material(code, active=False) for code in inactive})
    loader.forecasts = {}
    loader.forecast_first_period = None
    loader.load_warnings = []
    return loader


def loaded(loader):
    return (loader.forecasts, loader.forecast_first_period, loader.forecast_actuals_months)


LEGACY_LAYOUTS = {
    'header on the first row': [
        ['Product Number Name', '2025/M11', '2025/M12', '2026/M01', '2026/M02'],
        ['M1 - Parent', 90.0, 95.0, 100.0, 110.0],
    ],
    'the export, with a totals row': export_layout(),
    'anchor, hidden title rows, months with leading spaces': [
        [], [], [], [],
        [None, None, 'Year Month'],
        [], [], [],
        [None, '@', 'YearMonth'],
        ['Plant Name', 'Product Number Name', '  2025/M3', '2025/M4', '2025/M5'],
        ['Plant X', '600000001 - Alpha', 1, 2, 3],
        [None, '600000002 - Beta', 4.5, 0, None],
        ['Eindtotaal', None, 5.5, 2, 3],
    ],
    'unknown, inactive and empty materials': export_layout(body=[
        ['Plant X', '600000001 - Alpha', 10, 11, 12, 13],
        [None, '600000002 - Inactive', 20, 21, 22, 23],
        [None, '600000003 - Known, no volume', None, None, None, None],
        [None, '699999999 - Unknown', 1, 2, 3, 4],
        [None, '699999998 - Unknown, no volume', None, None, None, None],
    ]),
    'numbers as text, zeros and blanks': export_layout(body=[
        ['Plant X', '600000001 - Alpha', '10', 0, None, '13.5'],
        [None, '600000003 - Gamma', 0, 0, 0, 0],
    ]),
    'months out of order': export_layout(
        months=['2025/M12', '2025/M10', '2025/M11', '2026/M1']),
    'the same material twice': export_layout(body=[
        ['Plant X', '600000001 - Alpha', 1, 2, 3, 4],
        [None, '699999999 - Unknown', 1, 2, 3, 4],
        [None, '600000003 - Gamma', 5, 6, 7, 8],
        [None, '600000001 - Alpha', 9, 9, 9, 9],          # the last row holds
        [None, '600000003 - Gamma', None, None, None, None],   # ... also when it is empty
        [None, '699999999 - Unknown', None, None, None, None],  # but not for an unknown material
    ]),
}


@pytest.mark.parametrize('layout', list(LEGACY_LAYOUTS))
def test_a_layout_that_loaded_before_gives_the_same_forecast(tmp_path, layout):
    path = write_workbook(tmp_path / 'forecast.xlsx', {'Blad1': LEGACY_LAYOUTS[layout]})
    known = ['M1', '600000001', '600000003']
    before = loader_for(path, known, inactive=['600000002'])
    after = loader_for(path, known, inactive=['600000002'])

    _previous_reader(before)
    after._load_forecast_from_extract()

    assert loaded(after) == loaded(before)
    assert after.forecasts, 'the reference itself read nothing: the layout is not a legacy layout'


def test_the_incident_workbook_loads_as_it_would_have_with_the_expected_title(tmp_path):
    incident = write_workbook(tmp_path / 'incident.xlsx', {
        'Blad1': export_layout(material_header='Material name '), 'Blad2': OTHER_TABLE})
    renamed = write_workbook(tmp_path / 'renamed.xlsx', {
        'Blad1': export_layout(material_header='Product Number Name'), 'Blad2': OTHER_TABLE})
    known = ['600000001', '600000002']
    before, reference, after = (loader_for(incident, known), loader_for(renamed, known),
                                loader_for(incident, known))

    _previous_reader(before)
    _previous_reader(reference)
    after._load_forecast_from_extract()

    assert before.forecasts == {}                      # what happened in November 2026
    assert loaded(after) == loaded(reference)
    assert set(after.forecasts) == {'600000001', '600000002', 'SKR#SKR_T06300-0025PS_0202'}
    assert after.load_warnings == [] and after.forecast_blocking == []


def test_a_row_with_months_in_its_volume_cells_keeps_its_readable_value(tmp_path):
    """Month texts in three volume cells make the row look like a header. It
    names a material, so it is read like before (the one real number), and the
    oddity blocks a new upload instead of dropping the row."""
    path = write_workbook(tmp_path / 'forecast.xlsx', {'Blad1': [
        ['Product Number Name', '2025/M10', '2025/M11', '2025/M12', '2026/M1'],
        ['600000001 - Alpha', '2025/M10', '2025/M11', '2025/M12', '7'],
        ['600000003 - Gamma', 1, 2, 3, 4],
    ]})
    before, after = loader_for(path, ['600000001', '600000003']), loader_for(
        path, ['600000001', '600000003'])

    _previous_reader(before)
    after._load_forecast_from_extract()

    assert loaded(after) == loaded(before)
    assert after.forecasts['600000001'] == {'2026-01': 7.0}
    assert len(after.forecast_blocking) == 1 and 'rij 2' in after.forecast_blocking[0]


def test_a_totals_word_that_is_a_material_in_the_master_is_reported(tmp_path):
    path = write_workbook(tmp_path / 'forecast.xlsx', {'Blad1': [
        ['Material', '2025/M10', '2025/M11', '2025/M12'],
        ['TOTAL', 1, 2, 3],
        ['600000001', 4, 5, 6],
    ]})
    unknown_to_master = loader_for(path, ['600000001'])
    material_in_master = loader_for(path, ['600000001', 'TOTAL'])

    unknown_to_master._load_forecast_from_extract()
    material_in_master._load_forecast_from_extract()

    assert unknown_to_master.load_warnings == []
    # The same workbook is read the same way whatever the master holds ...
    assert material_in_master.forecasts == unknown_to_master.forecasts
    # ... and the planner is told that the skipped row may be a material.
    assert any("'TOTAL' is als totaalregel overgeslagen" in w['message']
               for w in material_in_master.load_warnings)


def test_the_first_month_column_anchors_the_series_not_the_earliest_month(tmp_path):
    """ForecastEngine counts the actuals window from forecast_first_period.
    It has always been the first column; changing that is a change of numbers."""
    path = write_workbook(tmp_path / 'forecast.xlsx', {'Blad1': export_layout(
        months=['2025/M12', '2025/M10', '2025/M11', '2026/M1'])})
    loader = loader_for(path, ['600000001'])

    loader._load_forecast_from_extract()

    assert loader.forecast_first_period == '2025-12'
    assert loader.forecast_periods == ['2025-12', '2025-10', '2025-11', '2026-01']
    assert any('niet in oplopende volgorde' in w['message'] for w in loader.load_warnings)


def test_an_actuals_count_that_is_already_set_is_left_alone(tmp_path):
    path = write_workbook(tmp_path / 'forecast.xlsx', {'Blad1': export_layout()})
    loader = loader_for(path, ['600000001'])
    loader.forecast_actuals_months = 7

    loader._load_forecast_from_extract()

    assert loader.forecast_actuals_months == 7
    assert loader.forecast_first_period == '2025-10'
    assert loader.forecast_periods == KEYS


def test_the_summary_says_what_was_read_and_what_is_not_planned(tmp_path):
    path = write_workbook(tmp_path / 'forecast.xlsx', {
        'Blad1': LEGACY_LAYOUTS['unknown, inactive and empty materials'] + [
            ['Eindtotaal', None, 31, 34, 37, 40]]})
    loader = loader_for(path, ['600000001', '600000003'], inactive=['600000002'])

    loader._load_forecast_from_extract()

    summary = loader.forecast_summary
    assert summary['sheet'] == 'Blad1' and summary['header_row'] == 3
    assert summary['material_column'] == 'Product Number Name'
    assert (summary['months'], summary['first_period'], summary['last_period']) == (4, '2025-10', '2026-01')
    assert (summary['materials'], summary['planned'], summary['with_volume']) == (5, 2, 1)
    assert (summary['unknown'], summary['inactive']) == (2, 1)
    assert summary['volume_total'] == 46 + 86 + 10
    assert summary['volume_unplanned'] == 86 + 10
    assert summary['totals_skipped'] == 1
    assert summary['text'] == (
        "Forecast: 5 materialen, 4 maanden (2025-10 t/m 2026-01), som van alle volumes 142 "
        "(blad 'Blad1', kolom 'Product Number Name'). Niet gepland: 2 niet in de masterdata "
        "en 1 inactief (samen volume 96). Geplande materialen zonder enig volume: 1. "
        "Totaalregels overgeslagen: 1.")


def test_summary_text_of_an_empty_read():
    assert summary_text({'materials': 0, 'months': 0}) == 'Forecast: niets ingelezen.'


def test_conflicting_rows_load_as_before_and_are_marked_as_blocking(tmp_path):
    path = write_workbook(tmp_path / 'forecast.xlsx', {'Blad1': export_layout(body=[
        ['Plant X', '600000001 - Alpha', 1, 2, 3, 4],
        [None, '600000001 - Alpha', 9, 9, 9, 9],
    ])})
    loader = loader_for(path, ['600000001'])

    loader._load_forecast_from_extract()

    assert loader.forecasts['600000001'] == dict(zip(KEYS, [9.0, 9.0, 9.0, 9.0]))
    assert len(loader.forecast_blocking) == 1
    assert 'Materiaal 600000001' in loader.forecast_blocking[0]
    warnings = [w['message'] for w in loader.load_warnings if w['source'] == 'Forecast']
    assert any('laatste regel (rij 5) is gebruikt' in warning for warning in warnings)


def test_a_forecast_in_which_no_planned_material_has_a_volume_blocks_a_new_upload(tmp_path):
    """Another site's file, or codes that got mangled: every row is unknown,
    inactive or empty. The plan would have no demand at all."""
    path = write_workbook(tmp_path / 'forecast.xlsx', {'Blad1': export_layout(body=[
        ['Plant X', '600000001 - Known but empty', None, None, None, None],
        [None, '600000002 - Inactive', 20, 21, 22, 23],
        [None, '799999999 - Unknown', 1, 2, 3, 4],
    ])})
    loader = loader_for(path, ['600000001'], inactive=['600000002'])

    loader._load_forecast_from_extract()

    assert loader.forecasts == {'600000001': {}, '799999999': dict(zip(KEYS, [1.0, 2.0, 3.0, 4.0]))}
    assert len(loader.forecast_blocking) == 1
    assert 'Geen enkel materiaal' in loader.forecast_blocking[0]
    assert "'600000001'" in loader.forecast_blocking[0]


def test_explicit_zeros_for_a_planned_material_are_a_forecast(tmp_path):
    path = write_workbook(tmp_path / 'forecast.xlsx', {'Blad1': export_layout(body=[
        ['Plant X', '600000001 - Alpha', 0, 0, 0, 0],
    ])})
    loader = loader_for(path, ['600000001'])

    loader._load_forecast_from_extract()

    assert loader.forecast_blocking == []
    assert loader.forecasts == {'600000001': dict(zip(KEYS, [0.0, 0.0, 0.0, 0.0]))}


def test_an_unreadable_workbook_raises_instead_of_loading_nothing(tmp_path):
    path = write_workbook(tmp_path / 'forecast.xlsx', {'Blad1': [
        ['Plant Name', 'Opmerking', '2025/M10', '2025/M11', '2025/M12'],
        ['Plant X', 'geen', 1, 2, 3],
    ]})
    loader = loader_for(path, ['600000001'])

    with pytest.raises(ForecastLayoutError):
        loader._load_forecast_from_extract()

    assert loader.forecasts == {}
