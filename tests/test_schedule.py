import datetime
import unittest
from unittest.mock import patch

import config
from app.sensors.schedule import schedule as sched


class BuildCronLinesTestCase(unittest.TestCase):
    def test_lights_per_day_emits_on_and_off_with_dow(self):
        s = {
            "lights": {
                "enabled": True,
                "days": {"mon": [{"onTime": "08:30", "offTime": "22:15", "brightness": 60}]},
            },
            "pump": {"enabled": False},
        }
        lines = [line for line in sched.build_cron_lines(s) if "schedule-refresh.sh" not in line]
        self.assertEqual(len(lines), 2)
        # Monday -> cron day-of-week 1; light.sh takes positional args.
        self.assertIn("30 8 * * 1 /usr/local/bin/light 60", lines[0])
        self.assertIn("15 22 * * 1 /usr/local/bin/light off", lines[1])
        self.assertTrue(all(sched.CRON_MARKER in ln for ln in lines))

    def test_light_ramp_emits_ramp_commands(self):
        s = {
            "lights": {
                "enabled": True,
                "days": {
                    "mon": [
                        {
                            "onTime": "06:00",
                            "offTime": "22:00",
                            "brightness": 70,
                            "rampMinutes": 30,
                        }
                    ]
                },
            }
        }
        lines = [line for line in sched.build_cron_lines(s) if "schedule-refresh.sh" not in line]
        self.assertEqual(len(lines), 2)
        self.assertIn("0 6 * * 1 /usr/local/bin/light ramp 70 30", lines[0])
        self.assertIn("0 22 * * 1 /usr/local/bin/light ramp 0 30", lines[1])

    def test_multiple_entries_per_day(self):
        s = {
            "lights": {
                "enabled": True,
                "days": {
                    "fri": [
                        {"onTime": "06:00", "offTime": "09:00", "brightness": 35},
                        {"onTime": "18:00", "offTime": "22:00", "brightness": 70},
                    ]
                },
            }
        }
        lines = [line for line in sched.build_cron_lines(s) if "schedule-refresh.sh" not in line]
        self.assertEqual(len(lines), 4)  # two windows -> two on + two off
        self.assertTrue(all(" * * 5 " in ln for ln in lines))  # all on Friday

    def test_legacy_single_window_migrates_to_every_day(self):
        s = {
            "lights": {"enabled": True, "onTime": "08:00", "offTime": "22:00", "brightness": 70},
            "pump": {"enabled": False, "runs": []},
        }
        lines = [line for line in sched.build_cron_lines(s) if "schedule-refresh.sh" not in line]
        self.assertEqual(len(lines), 14)  # 7 days x (on + off)
        dows = {ln.split()[4] for ln in lines}
        self.assertEqual(dows, {"0", "1", "2", "3", "4", "5", "6"})

    def test_pump_runs_convert_minutes_to_seconds_with_dow(self):
        s = {"pump": {"enabled": True, "days": {"tue": [{"time": "06:30", "duration": 3}]}}}
        lines = [line for line in sched.build_cron_lines(s) if "schedule-refresh.sh" not in line]
        self.assertEqual(len(lines), 1)
        self.assertIn("30 6 * * 2 /usr/local/bin/water 180", lines[0])

    def test_pump_duration_clamped_to_safety_cap(self):
        # 10 minutes requested, but the hard cap is 5 minutes (300s).
        s = {"pump": {"enabled": True, "days": {"wed": [{"time": "12:00", "duration": 10}]}}}
        lines = [line for line in sched.build_cron_lines(s) if "schedule-refresh.sh" not in line]
        self.assertEqual(len(lines), 1)
        self.assertIn(f"/usr/local/bin/water {sched.config.MAX_PUMP_RUN_SECONDS} ", lines[0])
        self.assertNotIn("water 600", lines[0])

    def test_disabled_emits_nothing(self):
        self.assertEqual(len(sched.build_cron_lines(sched.DEFAULT_SCHEDULE)), 1)
        self.assertIn("schedule-refresh.sh", sched.build_cron_lines(sched.DEFAULT_SCHEDULE)[0])

    def test_invalid_time_raises(self):
        s = {
            "lights": {"enabled": True, "days": {"mon": [{"onTime": "99:99", "offTime": "22:00"}]}}
        }
        with self.assertRaises(ValueError):
            sched.build_cron_lines(s)


class VacationModeTestCase(unittest.TestCase):
    def test_is_vacation_active_respects_until(self):
        base = {"vacation": {"enabled": True, "until": "2026-06-30"}}
        self.assertTrue(sched.is_vacation_active(base, today=datetime.date(2026, 6, 28)))
        self.assertFalse(sched.is_vacation_active(base, today=datetime.date(2026, 7, 1)))
        self.assertFalse(sched.is_vacation_active({"vacation": {"enabled": False}}))
        # Enabled with no end date stays active.
        self.assertTrue(sched.is_vacation_active({"vacation": {"enabled": True}}))

    def test_active_overrides_with_reduced_profile_and_refresh(self):
        s = {
            "lights": {
                "enabled": True,
                "days": {"mon": [{"onTime": "08:00", "offTime": "22:00", "brightness": 70}]},
            },
            "pump": {"enabled": False},
            "vacation": {"enabled": True, "until": "2999-12-31"},
        }
        lines = sched.build_cron_lines(s)
        joined = "\n".join(lines)
        self.assertIn("/usr/local/bin/light 50", joined)  # reduced brightness
        self.assertNotIn("/usr/local/bin/light 70", joined)  # normal overridden
        self.assertTrue(any("schedule-refresh.sh" in ln for ln in lines))  # nightly expiry

    def test_expired_falls_back_to_normal(self):
        s = {
            "lights": {
                "enabled": True,
                "days": {"mon": [{"onTime": "08:00", "offTime": "22:00", "brightness": 70}]},
            },
            "vacation": {"enabled": True, "until": "2000-01-01"},
        }
        lines = sched.build_cron_lines(s)
        joined = "\n".join(lines)
        self.assertIn("/usr/local/bin/light 70", joined)
        self.assertTrue(any("schedule-refresh.sh" in ln for ln in lines))


class NormalizeScheduleTestCase(unittest.TestCase):
    def test_brightness_out_of_range_is_rejected_when_applying(self):
        """light.sh turns 150 into 70 % and -5 into "never on"; say no at the API."""
        for bad in (150, -5, "lots"):
            s = {"lights": {"enabled": True, "days": {"mon": [{"brightness": bad}]}}}
            with self.assertRaises(ValueError):
                sched.normalize_schedule(s, strict=True)

    def test_brightness_out_of_range_is_clamped_on_load(self):
        """A schedule already saved with a bad value must still load."""
        s = {
            "lights": {"enabled": True, "days": {"mon": [{"brightness": 150}, {"brightness": -5}]}}
        }
        days = sched.normalize_schedule(s)["lights"]["days"]["mon"]
        self.assertEqual([w["brightness"] for w in days], [100, 0])

    def test_legacy_pump_runs_apply_to_all_days(self):
        s = {"pump": {"enabled": True, "runs": [{"time": "12:00", "duration": 5}]}}
        norm = sched.normalize_schedule(s)
        self.assertEqual(set(norm["pump"]["days"]), set(sched.DAYS))
        for day in sched.DAYS:
            self.assertEqual(norm["pump"]["days"][day], [{"time": "12:00", "duration": 5}])

    def test_fills_missing_days(self):
        norm = sched.normalize_schedule({"lights": {"enabled": True, "days": {"mon": []}}})
        self.assertEqual(set(norm["lights"]["days"]), set(sched.DAYS))
        self.assertEqual(norm["lights"]["days"]["sun"], [])


if __name__ == "__main__":
    unittest.main()


class ExpectedStateTestCase(unittest.TestCase):
    """What the schedule says should be running right now.

    Used on startup to recover from a power cut mid-photoperiod: cron drives the
    actuators through the CLIs, which never update the persisted actuator state,
    so without this the tower stays dark until the next scheduled on-time.
    """

    # 2026-08-31 is a Monday.
    def _at(self, hour, minute=0, day=31):
        return datetime.datetime(2026, 8, day, hour, minute)

    def _daily(self, windows=None, runs=None, lights=True, pump=True):
        return {
            "lights": {"enabled": lights, "days": {d: list(windows or []) for d in sched.DAYS}},
            "pump": {"enabled": pump, "days": {d: list(runs or []) for d in sched.DAYS}},
        }

    def test_inside_window_is_on_at_that_brightness(self):
        s = self._daily([{"onTime": "05:00", "offTime": "21:00", "brightness": 65}])
        self.assertEqual(sched.expected_light_state(s, now=self._at(9)), (True, 65))

    def test_after_off_time_is_off(self):
        s = self._daily([{"onTime": "05:00", "offTime": "21:00", "brightness": 65}])
        self.assertEqual(sched.expected_light_state(s, now=self._at(22)), (False, 0))

    def test_before_first_on_time_uses_yesterdays_off(self):
        s = self._daily([{"onTime": "05:00", "offTime": "21:00", "brightness": 65}])
        self.assertEqual(sched.expected_light_state(s, now=self._at(3)), (False, 0))

    def test_window_spanning_midnight_follows_cron_semantics(self):
        # Compiled as "on 23:00" and "off 07:00" on the same weekday, so at 02:00
        # the most recent event is the previous day's 23:00 on.
        s = self._daily([{"onTime": "23:00", "offTime": "07:00", "brightness": 80}])
        self.assertEqual(sched.expected_light_state(s, now=self._at(2)), (True, 80))
        self.assertEqual(sched.expected_light_state(s, now=self._at(8)), (False, 0))

    def test_latest_of_several_windows_wins(self):
        s = self._daily(
            [
                {"onTime": "05:00", "offTime": "09:00", "brightness": 40},
                {"onTime": "17:00", "offTime": "21:00", "brightness": 90},
            ]
        )
        self.assertEqual(sched.expected_light_state(s, now=self._at(18)), (True, 90))
        self.assertEqual(sched.expected_light_state(s, now=self._at(12)), (False, 0))

    def test_disabled_or_empty_expresses_no_opinion(self):
        self.assertIsNone(sched.expected_light_state(self._daily(lights=False), now=self._at(9)))
        self.assertIsNone(sched.expected_light_state(self._daily([]), now=self._at(9)))

    def test_vacation_profile_overrides(self):
        s = self._daily([{"onTime": "05:00", "offTime": "21:00", "brightness": 65}])
        s["vacation"] = {"enabled": True, "until": None}
        # Vacation keeps lights 10:00-16:00 at 50%.
        self.assertEqual(sched.expected_light_state(s, now=self._at(12)), (True, 50))
        self.assertEqual(sched.expected_light_state(s, now=self._at(9)), (False, 0))

    def test_pump_run_in_progress_reports_remaining_seconds(self):
        s = self._daily(runs=[{"time": "09:00", "duration": 3}])
        self.assertEqual(sched.expected_pump_run(s, now=self._at(9, 1)), 120)

    def test_pump_run_outside_window_is_none(self):
        s = self._daily(runs=[{"time": "09:00", "duration": 3}])
        self.assertIsNone(sched.expected_pump_run(s, now=self._at(9, 5)))
        self.assertIsNone(sched.expected_pump_run(s, now=self._at(8, 59)))

    def test_pump_disabled_is_none(self):
        s = self._daily(runs=[{"time": "09:00", "duration": 3}], pump=False)
        self.assertIsNone(sched.expected_pump_run(s, now=self._at(9, 1)))

    def test_next_pump_run_skips_runs_already_past(self):
        runs = [{"time": h, "duration": 3} for h in ("01:00", "06:00", "09:00", "12:00")]
        s = self._daily(runs=runs)
        self.assertEqual(sched.next_pump_run(s, now=self._at(9, 17)), self._at(12))
        self.assertEqual(sched.next_pump_run(s, now=self._at(0, 30)), self._at(1))

    def test_next_pump_run_rolls_into_tomorrow(self):
        s = self._daily(runs=[{"time": "01:00", "duration": 3}])
        expected = datetime.datetime(2026, 9, 1, 1, 0)  # the Tuesday after our Monday
        self.assertEqual(sched.next_pump_run(s, now=self._at(9)), expected)

    def test_next_pump_run_none_when_disabled_or_empty(self):
        self.assertIsNone(sched.next_pump_run(self._daily(runs=[], pump=False), now=self._at(9)))
        self.assertIsNone(sched.next_pump_run(self._daily(runs=[]), now=self._at(9)))

    def test_next_pump_run_uses_vacation_profile(self):
        s = self._daily(runs=[{"time": "01:00", "duration": 3}])
        s["vacation"] = {"enabled": True, "until": None}
        self.assertEqual(sched.next_pump_run(s, now=self._at(9)), self._at(12))

    def test_next_light_change_finds_the_upcoming_off(self):
        s = self._daily([{"onTime": "05:00", "offTime": "21:00", "brightness": 65}])
        self.assertEqual(sched.next_light_change(s, now=self._at(9)), (self._at(21), False, 0))

    def test_next_light_change_finds_the_upcoming_on(self):
        s = self._daily([{"onTime": "05:00", "offTime": "21:00", "brightness": 65}])
        self.assertEqual(
            sched.next_light_change(s, now=self._at(22)),
            (self._at(5, day=1).replace(month=9), True, 65),
        )

    def test_next_light_change_none_when_disabled(self):
        self.assertIsNone(sched.next_light_change(self._daily(lights=False), now=self._at(9)))


class ScheduleEndpointTestCase(unittest.TestCase):
    """The derived-state and dry-run routes (issue #32)."""

    @classmethod
    def setUpClass(cls):
        from app import create_app

        cls.client = create_app("default").test_client()

    def test_state_reports_light_and_pump(self):
        body = self.client.get("/schedule/state").get_json()
        self.assertIn("now", body)
        self.assertIn("vacation", body)
        self.assertIn("pump", body)
        self.assertIn("running", body["pump"])

    def test_next_reports_both_actuators(self):
        body = self.client.get("/schedule/next").get_json()
        self.assertIn("light", body)
        self.assertIn("pump", body)

    def test_validate_compiles_without_applying(self):
        payload = {
            "lights": {
                "enabled": True,
                "days": {
                    d: [{"onTime": "05:00", "offTime": "21:00", "brightness": 65}]
                    for d in sched.DAYS
                },
            },
            "pump": {
                "enabled": True,
                "days": {d: [{"time": "09:00", "duration": 3}] for d in sched.DAYS},
            },
        }
        body = self.client.post("/schedule/validate", json=payload).get_json()
        self.assertTrue(body["valid"])
        # 7 days x (light on + light off + one pump run)
        self.assertEqual(body["count"], 22)  # 21 actuator entries plus nightly cleanup
        self.assertTrue(any("/usr/local/bin/light 65" in ln for ln in body["cron_lines"]))

    def test_validate_rejects_a_bad_time(self):
        payload = {
            "lights": {"enabled": True, "days": {"mon": [{"onTime": "99:00"}]}},
            "pump": {"enabled": False},
        }
        resp = self.client.post("/schedule/validate", json=payload)
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(resp.get_json()["valid"])

    def test_validate_rejects_a_non_object(self):
        self.assertEqual(self.client.post("/schedule/validate", json=[]).status_code, 400)

    def test_validate_rejects_an_out_of_range_brightness(self):
        payload = {
            "lights": {
                "enabled": True,
                "days": {"mon": [{"onTime": "05:00", "offTime": "21:00", "brightness": 150}]},
            },
            "pump": {"enabled": False},
        }
        resp = self.client.post("/schedule/validate", json=payload)
        self.assertEqual(resp.status_code, 400)
        self.assertIn("brightness", resp.get_json()["error"])

    def test_installed_cron_is_listable(self):
        body = self.client.get("/schedule/cron").get_json()
        self.assertIn("count", body)
        self.assertIsInstance(body["cron_lines"], list)


class OneTimePumpRunTestCase(unittest.TestCase):
    """One-shot runs must be additive: adding or applying a recurring schedule
    can never disturb them, and vice versa (issue #32 / the HA schedule trap)."""

    def setUp(self):
        self.now = datetime.datetime(2026, 8, 31, 9, 0)
        self.crontab = []

        def fake_read():
            return list(self.crontab)

        def fake_write(lines):
            self.crontab = list(lines)

        self.read_patch = patch.object(sched, "_read_crontab", fake_read)
        self.write_patch = patch.object(sched, "_write_crontab", fake_write)
        self.read_patch.start()
        self.write_patch.start()
        self.addCleanup(self.read_patch.stop)
        self.addCleanup(self.write_patch.stop)

    def test_next_occurrence_today_then_tomorrow(self):
        self.assertEqual(
            sched.next_occurrence("15:00", now=self.now), datetime.datetime(2026, 8, 31, 15, 0)
        )
        self.assertEqual(
            sched.next_occurrence("08:00", now=self.now), datetime.datetime(2026, 9, 1, 8, 0)
        )

    def test_add_installs_one_dated_line(self):
        run = sched.add_one_time_pump_run("15:00", 3, now=self.now)
        self.assertEqual(run["at"], datetime.datetime(2026, 8, 31, 15, 0))
        self.assertEqual(run["seconds"], 180)
        self.assertEqual(len(self.crontab), 2)
        self.assertEqual(sum(sched.REFRESH_CMD in line for line in self.crontab), 1)
        line = next(line for line in self.crontab if sched.ONCE_MARKER in line)
        self.assertTrue(line.startswith("0 15 31 8 * /usr/local/bin/water 180 "))
        self.assertIn(sched.ONCE_MARKER, line)

    def test_duration_is_capped_by_the_hard_limit(self):
        run = sched.add_one_time_pump_run("15:00", 99, now=self.now)
        self.assertEqual(run["seconds"], config.MAX_PUMP_RUN_SECONDS)

    def test_pending_runs_are_listed_and_expired_ones_are_not(self):
        sched.add_one_time_pump_run("15:00", 3, now=self.now)
        self.assertEqual(len(sched.one_time_pump_runs(now=self.now)), 1)
        later = datetime.datetime(2026, 8, 31, 16, 0)
        self.assertEqual(sched.one_time_pump_runs(now=later), [])

    def test_prune_removes_only_expired_lines(self):
        sched.add_one_time_pump_run("10:00", 3, now=self.now)  # today 10:00
        sched.add_one_time_pump_run("15:00", 3, now=self.now)  # today 15:00
        self.assertEqual(len(self.crontab), 3)
        sched.prune_one_time_pump_runs(now=datetime.datetime(2026, 8, 31, 11, 0))
        self.assertEqual(len(self.crontab), 2)
        once = [line for line in self.crontab if sched.ONCE_MARKER in line]
        self.assertEqual(len(once), 1)
        self.assertIn("15:00", once[0])

    def test_prune_never_blanks_an_unreadable_crontab(self):
        self.crontab = []
        self.assertEqual(sched.prune_one_time_pump_runs(now=self.now), [])
        self.assertEqual(self.crontab, [])

    def test_a_failed_crontab_read_is_not_an_empty_crontab(self):
        """Only "no crontab for <user>" means empty; any other failure raises.

        Treating a failure as empty let apply_schedule() and the one-off path
        write over every foreign line -- and the whole recurring schedule.
        """
        import subprocess

        failing = subprocess.CompletedProcess(
            ["crontab", "-l"], 1, stdout="", stderr="crontab: /var/spool/cron: EIO"
        )
        none_yet = subprocess.CompletedProcess(
            ["crontab", "-l"], 1, stdout="", stderr="no crontab for pi"
        )
        fine = subprocess.CompletedProcess(["crontab", "-l"], 0, stdout="a\nb\n", stderr="")

        with self.assertRaises(sched.CrontabUnreadable):
            sched._crontab_lines(failing)
        self.assertEqual(sched._crontab_lines(none_yet), [])
        self.assertEqual(sched._crontab_lines(fine), ["a", "b"])

    def test_a_one_off_is_not_added_over_an_unreadable_crontab(self):
        self.crontab = ["0 9 * * * /usr/local/bin/water 180 # garden-of-eden"]

        def unreadable():
            raise sched.CrontabUnreadable("EIO")

        with patch.object(sched, "_read_crontab", unreadable):
            with self.assertRaises(sched.CrontabUnreadable):
                sched.add_one_time_pump_run("15:00", 3, now=self.now)
        self.assertEqual(len(self.crontab), 1, "nothing may be written over an unreadable crontab")

    def test_applying_a_schedule_preserves_a_pending_one_off(self):
        sched.add_one_time_pump_run("15:00", 3, now=self.now)
        schedule = {
            "lights": {"enabled": True, "days": {"mon": [{"onTime": "05:00", "offTime": "21:00"}]}},
            "pump": {"enabled": True, "days": {"mon": [{"time": "09:00", "duration": 3}]}},
        }
        with patch.object(sched, "save_schedule"):
            sched.apply_schedule(schedule)
        once = [ln for ln in self.crontab if sched.ONCE_MARKER in ln]
        self.assertEqual(len(once), 1, "applying a recurring schedule dropped the one-off")

    def test_one_offs_are_excluded_from_installed_recurring_lines(self):
        sched.add_one_time_pump_run("15:00", 3, now=self.now)
        self.assertEqual(len(sched.installed_cron_lines()), 1)
        self.assertIn(sched.REFRESH_CMD, sched.installed_cron_lines()[0])

    def test_clear_removes_pending_runs_only(self):
        self.crontab = ["0 5 * * 1 /usr/local/bin/light 65 " + sched.CRON_MARKER]
        sched.add_one_time_pump_run("15:00", 3, now=self.now)
        self.assertEqual(sched.clear_one_time_pump_runs(), 1)
        self.assertEqual(len(self.crontab), 2)
        self.assertIn(sched.CRON_MARKER, self.crontab[0])
        self.assertNotIn(sched.ONCE_MARKER, self.crontab[0])

    def test_default_duration_takes_the_shortest_scheduled_run(self):
        schedule = {
            "pump": {
                "enabled": True,
                "days": {
                    "mon": [{"time": "09:00", "duration": 3}, {"time": "12:00", "duration": 5}]
                },
            },
            "lights": {"enabled": False},
        }
        self.assertEqual(sched.default_pump_duration(schedule), 3)
        self.assertEqual(sched.default_pump_duration({"pump": {"enabled": False}}), 3)


class TodayPlanTestCase(unittest.TestCase):
    """The Today strip reads this; it must match what the cron will do."""

    WED = datetime.datetime(2026, 12, 23, 9, 30)  # a Wednesday

    def _schedule(self, **over):
        sch = {
            "lights": {
                "enabled": True,
                "days": {"wed": [{"onTime": "05:00", "offTime": "21:00", "brightness": 65}]},
            },
            "pump": {
                "enabled": True,
                "days": {
                    "wed": [{"time": "12:00", "duration": 4}, {"time": "06:00", "duration": 10}]
                },
            },
            "vacation": {"enabled": False, "until": None},
        }
        sch.update(over)
        return sch

    def test_today_lists_the_weekday_windows_sorted_and_capped(self):
        plan = sched.today_plan(self._schedule(), now=self.WED)
        self.assertEqual(plan["date"], "2026-12-23")
        self.assertEqual(plan["lights"], [{"on": "05:00", "off": "21:00", "brightness": 65}])
        self.assertEqual([r["at"][11:16] for r in plan["pump"]], ["06:00", "12:00"])
        # A 10-minute entry runs for the cap, and the strip must say so.
        self.assertEqual(plan["pump"][0]["seconds"], config.MAX_PUMP_RUN_SECONDS)
        self.assertEqual(plan["pump"][1]["seconds"], 240)
        self.assertTrue(plan["lights_enabled"] and plan["pump_enabled"])

    def test_another_weekday_is_empty_not_borrowed(self):
        plan = sched.today_plan(self._schedule(), now=self.WED + datetime.timedelta(days=1))
        self.assertEqual(plan["lights"], [])
        self.assertEqual(plan["pump"], [])

    def test_vacation_shows_the_vacation_profile(self):
        sch = self._schedule(vacation={"enabled": True, "until": None})
        plan = sched.today_plan(sch, now=self.WED)
        self.assertTrue(plan["vacation"])
        self.assertEqual(plan["lights"][0]["on"], sched.VACATION_PROFILE["lights"][0]["onTime"])
        self.assertEqual(plan["pump"][0]["at"][11:16], sched.VACATION_PROFILE["pump"][0]["time"])

    def test_a_disabled_section_is_flagged_and_empty(self):
        sch = self._schedule()
        sch["pump"]["enabled"] = False
        plan = sched.today_plan(sch, now=self.WED)
        self.assertFalse(plan["pump_enabled"])
        self.assertEqual(plan["pump"], [])
        self.assertTrue(plan["lights_enabled"])
