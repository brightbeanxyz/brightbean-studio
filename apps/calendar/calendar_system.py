"""Display calendars for the publication planner. All interval keys are Gregorian dates."""

from datetime import date, timedelta

import jdatetime
from django.utils import dateformat
from django.utils.translation import get_language

CALENDAR_COOKIE = "publish_calendar"
CALENDAR_TYPES = ("gregorian", "jalali")
PERSIAN_DIGITS = str.maketrans("0123456789", "\u06f0\u06f1\u06f2\u06f3\u06f4\u06f5\u06f6\u06f7\u06f8\u06f9")


def _is_persian():
    return (get_language() or "").split("-")[0] == "fa"


def _local_digits(value):
    text = str(value)
    return text.translate(PERSIAN_DIGITS) if _is_persian() else text


class CalendarSystem:
    def __init__(self, kind):
        self.kind = kind
        self.jalali = kind == "jalali"

    @classmethod
    def for_request(cls, request):
        explicit = request.GET.get("calendar")
        saved = request.COOKIES.get(CALENDAR_COOKIE)
        if explicit in CALENDAR_TYPES:
            return cls(explicit)
        if saved in CALENDAR_TYPES:
            return cls(saved)
        return cls("jalali" if _is_persian() else "gregorian")

    def week_start(self, day):
        first_weekday = 5 if self.jalali else 0
        return day - timedelta(days=(day.weekday() - first_weekday) % 7)

    def month_bounds(self, day):
        # Return the first day of this month and the first day of the next one.
        if self.jalali:
            local = jdatetime.date.fromgregorian(date=day)
            year, month = local.year, local.month
            start = jdatetime.date(year, month, 1).togregorian()
            next_year, next_month = (year + 1, 1) if month == 12 else (year, month + 1)
            return start, jdatetime.date(next_year, next_month, 1).togregorian()
        year, month = day.year, day.month
        next_year, next_month = (year + 1, 1) if month == 12 else (year, month + 1)
        return date(year, month, 1), date(next_year, next_month, 1)

    def day_number(self, day):
        local = jdatetime.date.fromgregorian(date=day) if self.jalali else day
        return _local_digits(local.day)

    def format_date(self, day, gregorian_format, jalali_format):
        if self.jalali:
            local = jdatetime.date.fromgregorian(date=day, locale=jdatetime.FA_LOCALE if _is_persian() else None)
            return _local_digits(local.strftime(jalali_format))
        return _local_digits(dateformat.format(day, gregorian_format))
