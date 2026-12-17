"""CSV cells a spreadsheet won't run as formulas.

A cell starting with = + - @ (or a tab or carriage return) is a formula to
Excel and friends, so text like ``=HYPERLINK(...)`` from a ticket title would
run when the export is opened. Text cells get a leading apostrophe; real
numbers are left alone so negative values stay numeric.
"""

from decimal import Decimal

FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")


def safe_cell(value):
    if value is None:
        return ""
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        return value
    text = str(value)
    if text.startswith(FORMULA_STARTS):
        return "'" + text
    return text


def safe_row(row):
    return [safe_cell(value) for value in row]
