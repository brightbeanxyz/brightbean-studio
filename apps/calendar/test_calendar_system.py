from datetime import date

from django.test import SimpleTestCase
from django.utils.translation import override

from apps.calendar.calendar_system import CalendarSystem


class CalendarSystemTests(SimpleTestCase):
    def test_jalali_month_grid_uses_real_boundaries_and_saturday(self):
        calendar = CalendarSystem("jalali")
        start, end = calendar.month_bounds(date(2026, 12, 2))
        self.assertEqual((start, end), (date(2026, 11, 22), date(2026, 12, 22)))
        self.assertEqual(calendar.week_start(start), date(2026, 11, 21))
        with override("en"):
            self.assertEqual(calendar.day_number(date(2026, 12, 2)), "11")

    def test_esfand_leap_month(self):
        calendar = CalendarSystem("jalali")
        self.assertEqual(calendar.month_bounds(date(2025, 3, 20)), (date(2025, 2, 19), date(2025, 3, 21)))

    def test_gregorian_stays_monday_first_and_persian_labels_use_persian_digits(self):
        calendar = CalendarSystem("gregorian")
        self.assertEqual(calendar.week_start(date(2026, 12, 2)), date(2026, 11, 30))
        self.assertEqual(calendar.month_bounds(date(2026, 12, 2)), (date(2026, 12, 1), date(2027, 1, 1)))
        with override("fa"):
            self.assertEqual(calendar.day_number(date(2026, 12, 2)), "\u06f2")
