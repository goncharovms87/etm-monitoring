#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Производственный календарь для расписания парсинга.

Парсинг разрешён только в рабочие дни (пн–пт), кроме праздников.
В новогодний период с 30 декабря по 10 января включительно парсинг не выполняется.
"""
import sys
from datetime import date, datetime, timedelta, timezone

MSK = timezone(timedelta(hours=3))

# Нерабочие праздничные дни по ТК РФ (ст. 112)
FIXED_HOLIDAYS = (
    (1, 1), (1, 2), (1, 3), (1, 4), (1, 5), (1, 6), (1, 7), (1, 8),
    (2, 23), (3, 8), (5, 1), (5, 9), (6, 12), (11, 4),
)


def _holidays_for_year(year):
    holidays = set()
    for month, day in FIXED_HOLIDAYS:
        dt = date(year, month, day)
        holidays.add(dt)
        # Если праздник выпал на субботу/воскресенье, следующий понедельник — нерабочий
        if dt.weekday() == 5:
            holidays.add(dt + timedelta(days=2))
        elif dt.weekday() == 6:
            holidays.add(dt + timedelta(days=1))
    return holidays


HOLIDAYS = set()
for _year in range(2024, 2036):
    HOLIDAYS |= _holidays_for_year(_year)


def moscow_today():
    return datetime.now(MSK).date()


def in_new_year_break(d):
    """30 декабря — 10 января включительно."""
    return (d.month == 12 and d.day >= 30) or (d.month == 1 and d.day <= 10)


def skip_reason(d=None):
    d = d or moscow_today()
    if in_new_year_break(d):
        return "Новогодние каникулы (30.12–10.01)"
    if d.weekday() >= 5:
        return "Выходной день (сб/вс)"
    if d in HOLIDAYS:
        return "Нерабочий праздничный день"
    return ""


def is_parsing_day(d=None):
    return not skip_reason(d)


if __name__ == "__main__":
    today = moscow_today()
    reason = skip_reason(today)
    if reason:
        print(f"{today.isoformat()}: парсинг запрещён — {reason}")
        sys.exit(1)
    print(f"{today.isoformat()}: рабочий день — парсинг разрешён")
    sys.exit(0)
