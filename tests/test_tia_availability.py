import unittest
from datetime import date, time

from emr.callback_schedule import ConfigError
from emr.tia_availability import (CONFIG_PATH, check_public_slots, load_public_hours, parse_public_hours,
                                  parse_tia_time, plan, tia_time)


def cfg(**kw):
    raw = {"timezone": "America/Regina", "weeks_open": 2, "increment_minutes": 5, "clear_weekly_default": True,
           "closed_dates": [], "open": [{"days": ["Thu"], "start": "19:00", "end": "23:00"},
                                        {"days": ["Sun"], "start": "19:00", "end": "21:00"}]}
    raw.update(kw)
    return parse_public_hours(raw)


TUE = date(2026, 12, 22)


class PlanTests(unittest.TestCase):
    def test_rolling_window(self):
        p = plan(cfg(), TUE)
        open_days = [d for d, s in p.items() if s]
        self.assertEqual(open_days, [date(2026, 12, 24), date(2026, 12, 27), date(2026, 12, 31), date(2027, 1, 3)])
        self.assertEqual(p[date(2026, 12, 24)], ((time(19), time(23)),))
        self.assertEqual(p[date(2027, 1, 7)], ())          # Thursday past the 2-week window: closed
        self.assertEqual(len(p), 30)

    def test_closed_dates(self):
        p = plan(cfg(closed_dates=["2026-12-31"]), TUE)
        self.assertEqual(p[date(2026, 12, 31)], ())

    def test_time_text(self):
        for t, s in ((time(19), "7:00 PM"), (time(0, 15), "12:15 AM"), (time(12), "12:00 PM")):
            self.assertEqual(tia_time(t), s)
            self.assertEqual(parse_tia_time(s), t)

    def test_public_slot_check(self):
        c = cfg()
        ok = {"startDateTime": "2026-12-25T01:00:00", "endDateTime": "2026-12-25T01:05:00"}      # Thu 7:00 PM SK
        late = {"startDateTime": "2027-01-08T01:00:00", "endDateTime": "2027-01-08T01:05:00"}    # Thu Jan 7, past window
        odd = {"startDateTime": "2026-12-24T15:00:00", "endDateTime": "2026-12-24T15:05:00"}     # Thu 9 AM SK
        self.assertEqual(check_public_slots(c, TUE, [ok]), [])
        self.assertEqual(len(check_public_slots(c, TUE, [ok, late, odd])), 2)


class ConfigTests(unittest.TestCase):
    def test_shipped_file(self):
        self.assertTrue(load_public_hours(CONFIG_PATH).windows)

    def test_errors(self):
        for kw in ({"weeks_open": 6}, {"increment_minutes": 12},
                   {"open": [{"days": ["Thu"], "start": "19:10", "end": "21:00"}]},
                   {"open": [{"days": ["Thu"], "start": "19:00", "end": "21:00"}, {"days": ["Thu"], "start": "20:00", "end": "22:00"}]},
                   {"closed_dates": ["Dec 31"]}):
            with self.assertRaises(ConfigError):
                cfg(**kw)


if __name__ == "__main__":
    unittest.main()
