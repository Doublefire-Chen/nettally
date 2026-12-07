#!/usr/bin/env python3
"""Tests for the parts that are easy to get quietly wrong: counter resets,
bucketing, range maths and reconciliation. Stdlib unittest, no fixtures."""

import os
import sys
import tempfile
import unittest
from datetime import datetime
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(HERE), "nettally")

loader = SourceFileLoader("nettally", SCRIPT)
spec = spec_from_loader("nettally", loader)
nt = module_from_spec(spec)
loader.exec_module(nt)


class TestFormatting(unittest.TestCase):
    def test_human_decimal(self):
        self.assertEqual(nt.human(0), "0 B")
        self.assertEqual(nt.human(999), "999 B")
        self.assertEqual(nt.human(1000), "1.0 kB")
        self.assertEqual(nt.human(1_500_000_000), "1.5 GB")
        self.assertEqual(nt.human(2_000_000_000_000), "2.0 TB")

    def test_human_iec(self):
        self.assertEqual(nt.human(1024, iec=True), "1.0 KiB")
        self.assertEqual(nt.human(1024 ** 3, iec=True), "1.0 GiB")

    def test_parse_size(self):
        self.assertEqual(nt.parse_size("2TB"), 2_000_000_000_000)
        self.assertEqual(nt.parse_size("500 GB"), 500_000_000_000)
        self.assertEqual(nt.parse_size("1GiB"), 1024 ** 3)
        self.assertEqual(nt.parse_size("1500"), 1500)
        self.assertEqual(nt.parse_size("1.5 TB"), 1_500_000_000_000)
        self.assertIsNone(nt.parse_size(""))
        self.assertIsNone(nt.parse_size(None))
        with self.assertRaises(ValueError):
            nt.parse_size("banana")

    def test_parse_counter(self):
        self.assertEqual(nt.parse_counter("12345"), 12345)
        self.assertEqual(nt.parse_counter(" 42 "), 42)
        self.assertEqual(nt.parse_counter("0"), 0)
        self.assertIsNone(nt.parse_counter(str(nt.UINT64_MAX)))
        self.assertIsNone(nt.parse_counter(None))
        self.assertIsNone(nt.parse_counter(""))
        self.assertIsNone(nt.parse_counter("oops"))

    def test_parse_counter_sentinels(self):
        """Which sentinel appears depends on the systemd version. 257 emits
        '[no data]' for a unit whose cgroup is gone; missing it silently drops
        the unit from the report."""
        for s in ("[not set]", "[no data]", "[not applicable]"):
            self.assertIsNone(nt.parse_counter(s), s)

    def test_bar_clamps(self):
        self.assertEqual(nt.bar(0), "░" * 12)
        self.assertEqual(nt.bar(1), "█" * 12)
        self.assertEqual(nt.bar(5), "█" * 12)
        self.assertEqual(nt.bar(-3), "░" * 12)


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = nt.Store(os.path.join(self.tmp, "t.db"))
        self.t0 = 1_750_000_000  # a fixed hour boundary-ish timestamp
        self.t0 -= self.t0 % nt.HOUR

    def totals(self, name, source="unit"):
        row = self.store.db.execute(
            "SELECT SUM(b.rx), SUM(b.tx) FROM bucket b JOIN series s ON s.id=b.series_id "
            "WHERE s.source=? AND s.name=?", (source, name)).fetchone()
        return (row[0] or 0, row[1] or 0)


class TestAccumulate(StoreCase):
    def test_first_sighting_is_baseline_only(self):
        """On the very first sample, running units carry counters that predate
        us; crediting them would import traffic we never measured."""
        self.store.accumulate([("unit", "a.service", 5000, 9000)], self.t0)
        self.assertEqual(self.totals("a.service"), (0, 0))

    def test_unit_appearing_later_is_credited_in_full(self):
        """A unit we have never seen before started after we began watching, so
        its counter began at zero. Without this, a container that does all its
        traffic before the next sample is recorded as zero."""
        self.store.accumulate([("iface", "eth0", 0, 0)], self.t0)
        self.store.accumulate([("iface", "eth0", 100, 100),
                               ("unit", "burst.service", 37_980_869, 80_960)],
                              self.t0 + 60)
        self.assertEqual(self.totals("burst.service"), (37_980_869, 80_960))

    def test_late_interface_is_still_baseline_only(self):
        """NIC counters date from boot, not from when we noticed the link."""
        self.store.accumulate([("iface", "eth0", 0, 0)], self.t0)
        self.store.accumulate([("iface", "eth0", 100, 100),
                               ("iface", "eth1", 999_999, 999_999)], self.t0 + 60)
        self.assertEqual(self.totals("eth1", "iface"), (0, 0))

    def test_late_unit_with_zero_counter_makes_no_bucket(self):
        self.store.accumulate([("iface", "eth0", 0, 0)], self.t0)
        self.store.accumulate([("iface", "eth0", 100, 100),
                               ("unit", "idle.service", 0, 0)], self.t0 + 60)
        self.assertEqual(
            self.store.db.execute(
                "SELECT COUNT(*) FROM bucket b JOIN series s ON s.id=b.series_id "
                "WHERE s.name='idle.service'").fetchone()[0], 0)

    def test_normal_delta(self):
        self.store.accumulate([("unit", "a.service", 1000, 2000)], self.t0)
        self.store.accumulate([("unit", "a.service", 1500, 2600)], self.t0 + 60)
        self.assertEqual(self.totals("a.service"), (500, 600))

    def test_restart_counts_full_new_value(self):
        """systemd zeroes IPIngressBytes on restart; the new value is the delta."""
        self.store.accumulate([("unit", "a.service", 10_000, 20_000)], self.t0)
        self.store.accumulate([("unit", "a.service", 12_000, 23_000)], self.t0 + 60)
        self.store.accumulate([("unit", "a.service", 300, 400)], self.t0 + 120)
        self.assertEqual(self.totals("a.service"), (2_000 + 300, 3_000 + 400))

    def test_reset_on_one_direction_only(self):
        """A drop in either direction means the counter restarted."""
        self.store.accumulate([("unit", "a.service", 10_000, 20_000)], self.t0)
        self.store.accumulate([("unit", "a.service", 50, 25_000)], self.t0 + 60)
        self.assertEqual(self.totals("a.service"), (50, 25_000))

    def test_reboot_resets_interface_counter(self):
        self.store.accumulate([("iface", "eth0", 900, 800)], self.t0)
        self.store.accumulate([("iface", "eth0", 1_900, 1_800)], self.t0 + 60)
        self.store.accumulate([("iface", "eth0", 10, 20)], self.t0 + 120)
        self.assertEqual(self.totals("eth0", "iface"), (1_010, 1_020))

    def test_buckets_split_on_hour_boundary(self):
        self.store.accumulate([("unit", "a.service", 0, 0)], self.t0)
        self.store.accumulate([("unit", "a.service", 100, 100)], self.t0 + 60)
        self.store.accumulate([("unit", "a.service", 250, 250)], self.t0 + nt.HOUR + 60)
        rows = self.store.db.execute(
            "SELECT hour, rx, tx FROM bucket ORDER BY hour").fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][1:], (100, 100))
        self.assertEqual(rows[1][1:], (150, 150))

    def test_zero_delta_creates_no_row(self):
        self.store.accumulate([("unit", "idle.service", 7, 7)], self.t0)
        self.store.accumulate([("unit", "idle.service", 7, 7)], self.t0 + 60)
        self.assertEqual(
            self.store.db.execute("SELECT COUNT(*) FROM bucket").fetchone()[0], 0)

    def test_disappearing_unit_returns_as_reset(self):
        """Unit stops, later starts fresh; its new counter must not be lost."""
        self.store.accumulate([("unit", "a.service", 5_000, 5_000)], self.t0)
        self.store.accumulate([("unit", "a.service", 6_000, 6_000)], self.t0 + 60)
        # gap: unit not present in these samples at all
        self.store.accumulate([("iface", "eth0", 1, 1)], self.t0 + 120)
        self.store.accumulate([("unit", "a.service", 400, 400)], self.t0 + 180)
        self.assertEqual(self.totals("a.service"), (1_400, 1_400))

    def test_prune_drops_old_buckets(self):
        import time as _t
        now = int(_t.time())
        old = now - 500 * 86400          # retention of 13 months == 403 days
        self.store.accumulate([("unit", "a.service", 0, 0)], old)
        self.store.accumulate([("unit", "a.service", 10, 10)], old + 60)
        self.store.accumulate([("unit", "a.service", 20, 20)], now)
        self.assertEqual(self.store.prune(13), 1)


class TestRanges(unittest.TestCase):
    def test_month_bounds(self):
        s, e = nt.month_bounds(2026, 7)
        self.assertEqual(datetime.fromtimestamp(s).strftime("%Y-%m-%d"), "2026-07-01")
        self.assertEqual(datetime.fromtimestamp(e).strftime("%Y-%m-%d"), "2026-08-01")

    def test_month_bounds_december_rolls_year(self):
        s, e = nt.month_bounds(2026, 12)
        self.assertEqual(datetime.fromtimestamp(e).strftime("%Y-%m-%d"), "2027-01-01")

    def test_cycle_after_cycle_day(self):
        s, e = nt.cycle_bounds(12, datetime(2026, 7, 20, 10, 0))
        self.assertEqual(datetime.fromtimestamp(s).strftime("%Y-%m-%d"), "2026-07-12")
        self.assertEqual(datetime.fromtimestamp(e).strftime("%Y-%m-%d"), "2026-08-12")

    def test_cycle_before_cycle_day_looks_back(self):
        s, e = nt.cycle_bounds(12, datetime(2026, 7, 3, 10, 0))
        self.assertEqual(datetime.fromtimestamp(s).strftime("%Y-%m-%d"), "2026-06-12")
        self.assertEqual(datetime.fromtimestamp(e).strftime("%Y-%m-%d"), "2026-07-12")

    def test_cycle_across_year_end(self):
        s, e = nt.cycle_bounds(5, datetime(2026, 12, 20, 10, 0))
        self.assertEqual(datetime.fromtimestamp(s).strftime("%Y-%m-%d"), "2026-12-05")
        self.assertEqual(datetime.fromtimestamp(e).strftime("%Y-%m-%d"), "2027-01-05")

    def test_cycle_from_short_month(self):
        s, e = nt.cycle_bounds(28, datetime(2026, 3, 2, 10, 0))
        self.assertEqual(datetime.fromtimestamp(s).strftime("%Y-%m-%d"), "2026-02-28")
        self.assertEqual(datetime.fromtimestamp(e).strftime("%Y-%m-%d"), "2026-03-28")


class TestReport(StoreCase):
    def seed(self):
        base = [("iface", "eth0", 0, 0), ("unit", "big.service", 0, 0),
                ("unit", "small.service", 0, 0), ("bridge", "docker0", 0, 0)]
        self.store.accumulate(base, self.t0)
        self.store.accumulate([("iface", "eth0", 1000, 4000),
                               ("unit", "big.service", 700, 3000),
                               ("unit", "small.service", 100, 200),
                               ("bridge", "docker0", 150, 700)], self.t0 + 60)

    def cfg(self, budget=None):
        c = dict(nt.DEFAULT_CONFIG)
        c["budget_bytes"] = budget
        c["cycle_day"] = 1
        return c

    def test_reconciliation(self):
        self.seed()
        rep = nt.build_report(self.store, self.cfg(), self.t0, self.t0 + nt.HOUR)
        self.assertEqual(rep["interface_total"], {"rx": 1000, "tx": 4000})
        self.assertEqual(rep["attributed"], {"rx": 950, "tx": 3900})
        self.assertEqual(rep["unattributed"], {"rx": 50, "tx": 100})

    def test_unattributed_never_negative(self):
        """Unit traffic over loopback is counted by systemd but never crosses eth0."""
        self.store.accumulate([("iface", "eth0", 0, 0), ("unit", "lo.service", 0, 0)],
                              self.t0)
        self.store.accumulate([("iface", "eth0", 10, 10),
                               ("unit", "lo.service", 9999, 9999)], self.t0 + 60)
        rep = nt.build_report(self.store, self.cfg(), self.t0, self.t0 + nt.HOUR)
        self.assertEqual(rep["unattributed"], {"rx": 0, "tx": 0})

    def test_units_sorted_by_total(self):
        self.seed()
        rep = nt.build_report(self.store, self.cfg(), self.t0, self.t0 + nt.HOUR)
        self.assertEqual([u["name"] for u in rep["units"]],
                         ["big.service", "small.service"])

    def test_budget_projection_extrapolates(self):
        self.seed()
        import time as _t
        now = int(_t.time())
        start = (now - 86400) // nt.HOUR * nt.HOUR   # one day into...
        end = start + 10 * 86400                      # ...a ten day window
        self.store.accumulate([("iface", "eth1", 0, 0)], start + 60)
        self.store.accumulate([("iface", "eth1", 500, 500)], start + 120)
        rep = nt.build_report(self.store, self.cfg(budget=100_000), start, end)
        self.assertIn("budget", rep)
        self.assertGreater(rep["budget"]["projected"], rep["budget"]["used"])

    def test_range_start_excludes_earlier_partial_hour(self):
        """Buckets are hour-truncated, so a range starting mid-hour excludes that
        hour rather than dragging in traffic from before the window."""
        self.seed()
        mid = self.t0 + 1800
        rep = nt.build_report(self.store, self.cfg(), mid, mid + nt.HOUR)
        self.assertEqual(rep["interface_total"], {"rx": 0, "tx": 0})
        rep = nt.build_report(self.store, self.cfg(), self.t0, self.t0 + nt.HOUR)
        self.assertEqual(rep["interface_total"], {"rx": 1000, "tx": 4000})

    def test_projection_uses_observed_span_not_period_start(self):
        """Installed midway through a billing period, the untouched first half
        must not be treated as having carried zero traffic."""
        import time as _t
        now = int(_t.time())
        start = (now - 20 * 86400) // nt.HOUR * nt.HOUR   # period began 20 days ago
        end = start + 30 * 86400
        obs = (now - 2 * 86400) // nt.HOUR * nt.HOUR      # but data starts 2 days ago
        self.store.accumulate([("iface", "eth0", 0, 0)], obs)
        self.store.accumulate([("iface", "eth0", 1_000_000, 0)], obs + 3600)
        rep = nt.build_report(self.store, self.cfg(budget=10_000_000), start, end)
        b = rep["budget"]
        self.assertTrue(b["partial"])
        # 1 MB over ~2 days, extrapolated across 30 days, is roughly 15 MB.
        # Basing it on the full 20 elapsed days would give roughly 1.5 MB.
        self.assertGreater(b["projected"], 8_000_000)
        self.assertLess(b["observed_seconds"], 3 * 86400)

    def test_projection_not_flagged_partial_when_data_covers_period(self):
        import time as _t
        now = int(_t.time())
        start = (now - 2 * 86400) // nt.HOUR * nt.HOUR
        end = start + 10 * 86400
        self.store.accumulate([("iface", "eth0", 0, 0)], start)
        self.store.accumulate([("iface", "eth0", 500, 500)], start + 3600)
        rep = nt.build_report(self.store, self.cfg(budget=100_000), start, end)
        self.assertFalse(rep["budget"]["partial"])

    def test_no_budget_key_without_budget(self):
        self.seed()
        rep = nt.build_report(self.store, self.cfg(), self.t0, self.t0 + nt.HOUR)
        self.assertNotIn("budget", rep)

    def test_report_prints(self):
        self.seed()
        rep = nt.build_report(self.store, self.cfg(), self.t0, self.t0 + nt.HOUR)
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            nt.print_report(rep)
        out = buf.getvalue()
        self.assertIn("big.service", out)
        self.assertIn("unattributed", out)
        self.assertIn("RECONCILIATION", out)


class TestReportScope(StoreCase):
    def cfg(self, budget=None):
        c = dict(nt.DEFAULT_CONFIG)
        c["budget_bytes"] = budget
        c["cycle_day"] = 1
        return c

    def test_budget_left_out_for_a_window_that_is_not_the_period(self):
        """--days 7 used to 'project' its traffic to its own end, i.e. now."""
        import time as _t
        now = int(_t.time())
        start = (now - 86400) // nt.HOUR * nt.HOUR
        self.store.accumulate([("iface", "eth0", 0, 0)], start)
        self.store.accumulate([("iface", "eth0", 500, 500)], start + 60)
        rep = nt.build_report(self.store, self.cfg(budget=100_000), start,
                              now + nt.HOUR, budget=False)
        self.assertNotIn("budget", rep)

    def args(self, **kw):
        import argparse
        base = dict(month=None, days=None, since=None, until=None)
        base.update(kw)
        return argparse.Namespace(**base)

    def test_open_ended_ranges(self):
        cfg = self.cfg()
        self.assertTrue(nt.resolve_range(self.args(days=7), cfg)[2])
        self.assertTrue(nt.resolve_range(self.args(since="2026-12-01"), cfg)[2])
        self.assertFalse(nt.resolve_range(
            self.args(since="2026-12-01", until="2026-12-03"), cfg)[2])
        self.assertFalse(nt.resolve_range(self.args(month="2026-11"), cfg)[2])
        self.assertFalse(nt.resolve_range(self.args(), cfg)[2])

    def test_default_range_is_the_billing_period(self):
        start, end, _ = nt.resolve_range(self.args(), self.cfg())
        self.assertEqual((start, end), nt.cycle_bounds(1))

    def test_bound_shows_time_only_when_not_midnight(self):
        self.assertEqual(nt.fmt_bound(int(datetime(2026, 12, 7).timestamp())),
                         "2026-12-07")
        self.assertEqual(nt.fmt_bound(int(datetime(2026, 12, 7, 22, 7).timestamp())),
                         "2026-12-07 22:07")

    def test_open_ended_label_reads_now(self):
        """--since today used to print 'today → today'."""
        start = int(datetime(2026, 12, 7).timestamp())
        rep = nt.build_report(self.store, self.cfg(), start, start + 86400)
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            nt.print_report(rep, open_ended=True)
        self.assertIn("2026-12-07 → now", buf.getvalue())


class TestDoctorAttribution(unittest.TestCase):
    def rep(self, iface, attributed):
        return {"interface_total": {"rx": iface, "tx": 0},
                "unattributed": {"rx": max(0, iface - attributed), "tx": 0},
                "over_attributed": {"rx": max(0, attributed - iface), "tx": 0}}

    def test_double_counting_is_not_reported_as_a_clean_pass(self):
        """A reverse proxy and its loopback backend: 109% attributed, which
        clamps unattributed to 0% and used to show a green tick."""
        lines, failed = nt.attribution_check(self.rep(10 ** 10, 109 * 10 ** 8))
        out = "\n".join(lines)
        self.assertFalse(failed)
        self.assertNotIn("✓", out)
        self.assertIn("109.0%", out)
        self.assertIn("counted twice", out)

    def test_overcount_below_threshold_is_a_normal_pass(self):
        lines, failed = nt.attribution_check(self.rep(10 ** 10, 10 ** 10 + 10 ** 7))
        self.assertFalse(failed)
        self.assertIn("✓", lines[0])

    def test_large_unattributed_share_fails(self):
        lines, failed = nt.attribution_check(self.rep(10 ** 10, 5 * 10 ** 9))
        self.assertTrue(failed)
        self.assertIn("✗", lines[0])

    def test_too_little_traffic_is_not_judged(self):
        lines, failed = nt.attribution_check(self.rep(1000, 5000))
        self.assertFalse(failed)
        self.assertIn("too little", lines[0])


class TestAttributionFloor(unittest.TestCase):
    def test_floor_is_a_sane_size(self):
        """A fresh install sees a few keepalive bytes; judging the attribution
        ratio from those would report 100% unattributed and fail doctor."""
        self.assertGreaterEqual(nt.ATTRIBUTION_FLOOR, 1_000_000)


class TestDeclaredPriorTraffic(StoreCase):
    """Traffic the provider billed before nettally existed. It must reach the
    budget without ever being confused for something nettally measured."""

    def cfg(self, budget=None):
        c = dict(nt.DEFAULT_CONFIG)
        c["budget_bytes"] = budget
        c["cycle_day"] = 1
        return c

    def seed(self, prior=1_000_000_000):
        sid = self.store.series_id("prior", "pre-install")
        self.store.db.execute("UPDATE series SET label='unsplit' WHERE id=?", (sid,))
        self.store.db.execute(
            "INSERT INTO bucket(series_id,hour,rx,tx) VALUES (?,?,?,?)",
            (sid, self.t0, prior, 0))
        self.store.accumulate([("iface", "eth0", 0, 0), ("unit", "a.service", 0, 0)],
                              self.t0)
        self.store.accumulate([("iface", "eth0", 1000, 2000),
                               ("unit", "a.service", 900, 1900)], self.t0 + 60)
        self.store.db.commit()

    def test_prior_is_not_folded_into_measured_interface_total(self):
        self.seed()
        rep = nt.build_report(self.store, self.cfg(), self.t0, self.t0 + nt.HOUR)
        self.assertEqual(rep["interface_total"], {"rx": 1000, "tx": 2000})
        self.assertEqual(rep["prior_total"], {"rx": 1_000_000_000, "tx": 0})
        self.assertEqual(rep["period_total"], {"rx": 1_000_001_000, "tx": 2000})

    def test_prior_does_not_disturb_attribution(self):
        """Declared history has no owner and must not become unattributed noise."""
        self.seed()
        rep = nt.build_report(self.store, self.cfg(), self.t0, self.t0 + nt.HOUR)
        self.assertEqual(rep["attributed"], {"rx": 900, "tx": 1900})
        self.assertEqual(rep["unattributed"], {"rx": 100, "tx": 100})
        self.assertEqual(rep["over_attributed"], {"rx": 0, "tx": 0})

    def test_budget_counts_declared_traffic(self):
        import time as _t
        now = int(_t.time())
        start = (now - 86400) // nt.HOUR * nt.HOUR
        end = start + 10 * 86400
        sid = self.store.series_id("prior", "pre-install")
        self.store.db.execute("UPDATE series SET label='unsplit' WHERE id=?", (sid,))
        self.store.db.execute(
            "INSERT INTO bucket(series_id,hour,rx,tx) VALUES (?,?,?,?)",
            (sid, start, 1_000_000_000, 0))
        self.store.accumulate([("iface", "eth0", 0, 0)], start)
        self.store.accumulate([("iface", "eth0", 5_000_000, 0)], start + 3600)
        self.store.db.commit()
        rep = nt.build_report(self.store, self.cfg(budget=10_000_000_000), start, end)
        self.assertEqual(rep["budget"]["used"], 1_005_000_000)
        # the declared gigabyte already happened: it is added once, never
        # extrapolated across the remaining nine days
        self.assertLess(rep["budget"]["projected"], 1_060_000_000)
        self.assertGreater(rep["budget"]["projected"], 1_000_000_000)

    def test_report_labels_it_as_declared(self):
        self.seed()
        rep = nt.build_report(self.store, self.cfg(), self.t0, self.t0 + nt.HOUR)
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            nt.print_report(rep)
        out = buf.getvalue()
        self.assertIn("BEFORE NETTALLY", out)
        self.assertIn("direction not recorded", out)
        self.assertIn("period total", out)


class TestNftRendering(unittest.TestCase):
    def test_render_has_both_directions(self):
        conf = nt.render_nft(["docker0", "br-1a2b"])
        self.assertIn("table inet nettally", conf)
        self.assertIn("delete table inet nettally", conf)
        self.assertIn('oifname "docker0" counter name "docker0_in"', conf)
        self.assertIn('iifname "docker0" counter name "docker0_out"', conf)
        self.assertIn("policy accept", conf)

    def test_bridge_name_sanitised_for_counter(self):
        conf = nt.render_nft(["br-1a2b"])
        self.assertIn("counter br_1a2b_in", conf)
        self.assertIn('oifname "br-1a2b" counter name "br_1a2b_in"', conf)

    def test_empty_bridges_still_valid(self):
        conf = nt.render_nft([])
        self.assertIn("chain forward", conf)


class TestContainerDedup(StoreCase):
    def cfg(self):
        c = dict(nt.DEFAULT_CONFIG)
        c["budget_bytes"] = None
        return c

    def test_recognises_container_scopes(self):
        for name in ("docker-9f3c8e1d4b7a.scope", "libpod-abcdef012345.scope",
                     "cri-containerd-deadbeef.scope", "machine-qemu\\x2dvm.scope"):
            self.assertTrue(nt.is_container_unit(name), name)

    def test_ignores_ordinary_units(self):
        for name in ("caddy.service", "tailscaled.service", "docker.service",
                     "user@1000.service", "session-3.scope"):
            self.assertFalse(nt.is_container_unit(name), name)

    def test_bridge_credited_only_with_what_scopes_missed(self):
        """A container is seen twice: by its scope, and by the bridge it crosses.
        Only the excess belongs to the bridge."""
        c = "docker-9f3c8e1d4b7a.scope"
        self.store.accumulate([("iface", "eth0", 0, 0), ("unit", c, 0, 0),
                               ("bridge", "docker0", 0, 0)], self.t0)
        self.store.accumulate([("iface", "eth0", 1000, 1000), ("unit", c, 600, 600),
                               ("bridge", "docker0", 900, 900)], self.t0 + 60)
        rep = nt.build_report(self.store, self.cfg(), self.t0, self.t0 + nt.HOUR)
        self.assertEqual(rep["bridge_total"], {"rx": 900, "tx": 900})
        self.assertEqual(rep["bridge_residual"], {"rx": 300, "tx": 300})
        self.assertEqual(rep["attributed"], {"rx": 900, "tx": 900})
        self.assertEqual(rep["unattributed"], {"rx": 100, "tx": 100})
        self.assertEqual(rep["over_attributed"], {"rx": 0, "tx": 0})

    def test_double_counting_is_surfaced_not_clamped(self):
        """Without dedup this would read as 100% attributed and hide the error."""
        self.store.accumulate([("iface", "eth0", 0, 0), ("unit", "a.service", 0, 0)],
                              self.t0)
        self.store.accumulate([("iface", "eth0", 100, 100),
                               ("unit", "a.service", 250, 250)], self.t0 + 60)
        rep = nt.build_report(self.store, self.cfg(), self.t0, self.t0 + nt.HOUR)
        self.assertEqual(rep["unattributed"], {"rx": 0, "tx": 0})
        self.assertEqual(rep["over_attributed"], {"rx": 150, "tx": 150})


class TestTransientUnits(unittest.TestCase):
    """Suggesting `systemctl restart session-N.scope` would disconnect the
    operator running the command, so these must never reach that list."""

    def test_never_offer_to_restart_a_session(self):
        for name in ("session-34.scope", "user@0.service",
                     "user-runtime-dir@1000.service", "init.scope",
                     "getty@tty1.service", "serial-getty@ttyS0.service"):
            self.assertTrue(nt.is_transient_unit(name), name)

    def test_ordinary_services_are_restartable(self):
        for name in ("ssh.service", "docker.service", "cron.service",
                     "qbittorrent-nox.service", "user-session.service",
                     "nginx.service"):
            self.assertFalse(nt.is_transient_unit(name), name)


class TestLabels(StoreCase):
    def test_docker_scope_label_used_in_report(self):
        self.store.accumulate([("unit", "docker-abc.scope", 0, 0)], self.t0)
        self.store.accumulate([("unit", "docker-abc.scope", 10, 20)], self.t0 + 60)
        self.store.set_labels({"docker-abc.scope": "qbittorrent"})
        self.store.db.commit()
        cfg = dict(nt.DEFAULT_CONFIG)
        cfg["budget_bytes"] = None
        rep = nt.build_report(self.store, cfg, self.t0, self.t0 + nt.HOUR)
        self.assertEqual(rep["units"][0]["label"], "qbittorrent")
        self.assertEqual(rep["units"][0]["name"], "docker-abc.scope")


if __name__ == "__main__":
    unittest.main(verbosity=2)
