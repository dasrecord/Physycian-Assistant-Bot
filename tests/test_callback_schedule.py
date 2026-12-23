import unittest
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from emr.callback_schedule import CONFIG_PATH, ConfigError, load_config, parse_config, patient_wall_clock, propose_slots

VAN = ZoneInfo("America/Vancouver")
REGINA = ZoneInfo("America/Regina")


def cfg(**kw):
    raw = {
        "timezone": "America/Vancouver", "days_ahead": 2, "search_days": 14, "slot_minutes": 5,
        "max_per_day": 0, "booking_mode": "review", "appointment_text": "Results call. Not needed? Cancel.",
        "windows": [{"days": ["Tue", "Thu"], "start": "12:00", "end": "12:15"}],
    }
    raw.update(kw)
    return parse_config(raw)


# Monday 2026-12-21, 09:00 Vancouver
MON = datetime(2026, 12, 21, 9, 0, tzinfo=VAN)


class ProposeSlotsTests(unittest.TestCase):
    def test_books_days_ahead_inside_windows_back_to_back(self):
        slots = propose_slots(4, cfg(), MON)
        # +2 days = Wednesday (not allowed) -> Thursday 12:00, 12:05, 12:10, then next Tue
        self.assertEqual([s.strftime("%a %m-%d %H:%M") for s in slots],
                         ["Thu 12-24 12:00", "Thu 12-24 12:05", "Thu 12-24 12:10", "Tue 12-29 12:00"])

    def test_slot_must_finish_inside_window(self):
        slots = propose_slots(3, cfg(windows=[{"days": ["Thu"], "start": "12:00", "end": "12:12"}]), MON)
        self.assertEqual([s.strftime("%d %H:%M") for s in slots], ["24 12:00", "24 12:05", "31 12:00"])

    def test_skips_busy_times_skip_dates_and_full_days(self):
        busy = [(datetime(2026, 12, 24, 12, 3, tzinfo=VAN), datetime(2026, 12, 24, 12, 8, tzinfo=VAN))]
        slots = propose_slots(2, cfg(), MON, busy)
        self.assertEqual([s.strftime("%d %H:%M") for s in slots], ["24 12:10", "29 12:00"])
        slots = propose_slots(1, cfg(skip_dates=["2026-12-24"]), MON)
        self.assertEqual(slots[0].date(), date(2026, 12, 29))
        slots = propose_slots(3, cfg(max_per_day=1), MON)
        self.assertEqual([s.date().day for s in slots], [24, 29, 31])

    def test_windows_are_in_the_configured_zone_whatever_now_is(self):
        # Now given in Saskatchewan time; windows still mean Vancouver wall-clock.
        slot = propose_slots(1, cfg(), MON.astimezone(REGINA))[0]
        self.assertEqual((slot.tzinfo, slot.hour), (VAN, 12))
        # Same instant; the Regina wall clock differs by whatever the tz database says (no hard-coded offset).
        gap = (slot.astimezone(REGINA).utcoffset() - slot.utcoffset()).total_seconds() / 3600
        self.assertEqual(slot.astimezone(REGINA).hour, 12 + int(gap))

    def test_never_in_the_past_same_day(self):
        tue = datetime(2026, 12, 22, 12, 7, tzinfo=VAN)
        slot = propose_slots(1, cfg(days_ahead=0), tue)[0]
        self.assertEqual(slot.strftime("%d %H:%M"), "22 12:10")

    def test_runs_out_quietly(self):
        self.assertEqual(len(propose_slots(50, cfg(search_days=0), MON)), 0)  # +2 = Wed, no window


class PatientTimezoneTests(unittest.TestCase):
    def test_your_hours_in_regina_patients_see_vancouver(self):
        c = cfg(timezone="America/Regina", patient_timezone="America/Vancouver",
                windows=[{"days": ["Tue"], "start": "19:00", "end": "21:00"}], days_ahead=0)
        slot = propose_slots(1, c, datetime(2026, 12, 22, 9, 0, tzinfo=REGINA))[0]
        self.assertEqual((slot.hour, slot.tzinfo), (19, REGINA))
        shown = patient_wall_clock(slot, c)
        self.assertEqual(shown, slot)  # same moment
        gap = (slot.utcoffset() - shown.utcoffset()).total_seconds() / 3600
        self.assertEqual(shown.hour, 19 - int(gap))

    def test_patient_timezone_defaults_to_timezone(self):
        self.assertEqual(cfg().patient_timezone, VAN)
        with self.assertRaises(ConfigError):
            cfg(patient_timezone="Pacific")


class ConfigValidationTests(unittest.TestCase):
    def test_shipped_file_is_valid(self):
        self.assertTrue(load_config(CONFIG_PATH).windows)

    def test_clear_errors(self):
        for kw, msg in (
            ({"timezone": "Vancouver"}, "timezone"),
            ({"windows": [{"days": ["Tues"], "start": "12:00", "end": "13:00"}]}, "days"),
            ({"windows": [{"days": ["Tue"], "start": "13:00", "end": "12:00"}]}, "end must be after"),
            ({"windows": [{"days": ["Tue"], "start": "1pm", "end": "13:00"}]}, "24-hour"),
            ({"booking_mode": "sometimes"}, "booking_mode"),
            ({"skip_dates": ["25/12/2026"]}, "skip_dates"),
            ({"windows": []}, "windows"),
        ):
            with self.assertRaises(ConfigError) as ctx:
                cfg(**kw)
            self.assertIn(msg, str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
