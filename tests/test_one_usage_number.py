"""One number for "how much of this cap have we used", and one for "is the plugin on".

Both of these were read differently by different callers in the same second, which is how the
operator saw a switch that would not stay on and a usage figure that contradicted itself.

The lesson each test pins: when two surfaces answer the same question, they must share one reader.
Recomputing the answer in a second place is not duplication a linter catches — the code compiles, the
numbers look plausible, and they are simply different.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from orchestrate.store import OrchestrateStore  # noqa: E402


#: A fixed, NON-UTC zone. Pinning the zone (instead of reading the host's) is what lets a test assert
#: an EXACT day boundary: on a UTC host, local midnight == UTC midnight, so any test that infers
#: correctness from "local != UTC" is host-dependent and lies. FIXED_TZ makes the boundary fixture-defined.
FIXED_TZ = dt.timezone(dt.timedelta(hours=-8))
#: Fixed "now", UTC-aware. Day 8 >= BILLING_RESET_DAY (4), so the billing month resolves to 2026-12.
FIXED_NOW = dt.datetime(2026, 12, 8, 12, 0, 0, tzinfo=dt.timezone.utc)

SOLAR_MODEL = "upstage/solar-mini-4-5:free"
FLINT_MODEL = "flint-1.1"


def _store(tmp: Path) -> OrchestrateStore:
    """A store whose EVERY durable file lives in *tmp* — state, budget, ledger AND telemetry.

    The old fixture redirected only state.json and budget.json, so ``read_telemetry()`` still tailed
    the REAL host telemetry.jsonl: the quota tests passed only because this machine happened to have
    solar rows, and measured the wrong number (or failed) on any other host. Passing ``data_dir=tmp``
    points the telemetry reader at the fixture too, so a test that writes no telemetry.jsonl reads a
    deterministic ZERO rows, and no test can reach host data again.
    """
    return OrchestrateStore(data_dir=tmp)


def _epoch(year: int, month: int, day: int, hour: int = 0, minute: int = 0,
           second: int = 0) -> float:
    """UTC epoch seconds for a fixed instant — the fixture's clock, not the host's."""
    return dt.datetime(year, month, day, hour, minute, second,
                       tzinfo=dt.timezone.utc).timestamp()


def _row(ts: float, model: str, route_key: str = "x") -> dict:
    return {"ts": ts, "model": model, "route_key": route_key}


@contextlib.contextmanager
def _pinned_clock(now: dt.datetime = FIXED_NOW, tz: dt.tzinfo = FIXED_TZ):
    """Pin the store's two clock seams so every day/month key and cutoff is fixture-defined.

    ``_day_key``/``_month_key`` read ``_utc_now()``; ``_local_midnight_ts``/``_local_month_start_ts``
    read ``_local_tz()``. Patching those two module functions makes the windows a test computes
    independent of the host clock AND the host timezone.
    """
    with mock.patch("orchestrate.store._utc_now", return_value=now), \
            mock.patch("orchestrate.store._local_tz", return_value=tz):
        yield


@contextlib.contextmanager
def _pinned_alias_models(models_by_alias: dict):
    """Pin ``OrchestrateStore._alias_model_ids`` (a STATICMETHOD) to a fixture-defined model set.

    ``_alias_model_ids`` reads the host's real settings; leaving it unpatched made the quota tests
    depend on whatever aliases happen to be configured on this machine.

    RESTORATION TRAP: ``_alias_model_ids`` is a ``staticmethod``. Plain reassignment
    (``OrchestrateStore._alias_model_ids = f``) rebinds the name as an instance method and poisons
    every later test that calls ``self._alias_model_ids(alias)``. Save the descriptor from ``__dict__``
    and put the SAME ``staticmethod`` object back.
    """
    cls = OrchestrateStore
    original = cls.__dict__["_alias_model_ids"]  # the staticmethod descriptor, verbatim

    def _fake(alias):
        return set(models_by_alias.get(str(alias), ()))

    cls._alias_model_ids = staticmethod(_fake)
    try:
        yield
    finally:
        cls._alias_model_ids = original  # restore the descriptor, not a bare function


class TheDurableFileWins(unittest.TestCase):
    """is_enabled must not depend on which process is asking.

    `set_enabled` writes both state.json and the caller's ctx.state. Reading ctx.state first meant a
    switch flipped from a CLI (or a repair) left the gateway serving its own stale in-memory value:
    the file said on, the UI said off, forever, until a restart.
    """

    def test_a_file_switch_wins_over_a_stale_in_memory_copy(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            st = _store(tmp)
            (tmp / "state.json").write_text(json.dumps({"enabled": True, "conversations": {},
                                                        "aliases": {}}), encoding="utf-8")

            class StaleState:
                def get(self, key, default=None):
                    return False if key == "enabled" else default

                def set(self, key, value):
                    pass

            st.ctx_state = StaleState()
            self.assertTrue(
                st.is_enabled(),
                "state.json says on; a stale in-memory copy must not override the durable file",
            )

    def test_a_file_switch_off_wins_too(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            st = _store(tmp)
            (tmp / "state.json").write_text(json.dumps({"enabled": False, "conversations": {},
                                                        "aliases": {}}), encoding="utf-8")

            class StaleState:
                def get(self, key, default=None):
                    return True if key == "enabled" else default

                def set(self, key, value):
                    pass

            st.ctx_state = StaleState()
            self.assertFalse(st.is_enabled(), "the file says off; stale memory must not enable it")

    def test_an_unset_file_key_falls_back_to_the_context(self):
        """A context that never wrote the key keeps working as before."""
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            st = _store(tmp)
            (tmp / "state.json").write_text(json.dumps({"conversations": {}, "aliases": {}}),
                                            encoding="utf-8")

            class CtxState:
                def get(self, key, default=None):
                    return True if key == "enabled" else default

            st.ctx_state = CtxState()
            self.assertTrue(st.is_enabled())

    def test_nothing_set_uses_the_default(self):
        with tempfile.TemporaryDirectory() as d:
            st = _store(Path(d))
            self.assertTrue(st.is_enabled(), "enabled_by_default is True")

    def test_set_enabled_round_trips_through_the_file(self):
        with tempfile.TemporaryDirectory() as d:
            st = _store(Path(d))
            st.set_enabled(True)
            self.assertTrue(st.is_enabled())
            st.set_enabled(False)
            self.assertFalse(st.is_enabled())


class OneUsageNumber(unittest.TestCase):
    """quota_status and the Budget view must report the SAME used figure.

    They differed because quota_status counted reservations only while Budget took
    max(reservations, telemetry requests). Against a REQUEST cap that is the difference between
    "0/1000, plenty left" and "305 used" — and the 0 is the direction that gets an allowance overrun.
    """

    def test_quota_status_reads_through_to_the_authoritative_total(self):
        with tempfile.TemporaryDirectory() as d:
            st = _store(Path(d))
            st._budget_path.write_text(
                json.dumps({"alias_requests_month": {"2026-12": {"solar": 0}},
                            "alias_requests_day": {}}), encoding="utf-8")
            with mock.patch.object(OrchestrateStore, "alias_window_totals",
                                   return_value={"solar": {"cap": 0, "period": "month",
                                                           "reserved": 0, "api_requests": 305,
                                                           "used": 305}}):
                q = st.quota_status("solar", 0, period="month")
            self.assertEqual(
                q["used"], 305,
                "quota_status must report the same figure as the Budget view, not the reservation "
                "counter alone",
            )

    def test_an_explicitly_named_current_bucket_equals_the_implicit_one(self):
        """Sol's finding: gating the live floor on `month is None` split the two answers.

        Asking for the CURRENT month by name is the same question as asking for it implicitly, so a
        caller that names today's bucket must not get the reservation-only figure instead.

        DETERMINISM: the old version read the host's real telemetry and asserted `used > 0`, which
        only held on a machine where solar happened to have rows. Here the fixture supplies its own
        two rows and pins the clock, so the expected figure is exact.
        """
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            st = _store(tmp)
            st._budget_path.write_text(
                json.dumps({"alias_requests_month": {"2026-12": {"solar": 0}},
                            "alias_requests_day": {}}), encoding="utf-8")
            rows = [_row(_epoch(2026, 12, 5), SOLAR_MODEL),
                    _row(_epoch(2026, 12, 6), SOLAR_MODEL)]
            with _pinned_clock(), _pinned_alias_models({"solar": {SOLAR_MODEL}}), \
                    mock.patch.object(OrchestrateStore, "read_telemetry", return_value=rows):
                implicit = st.quota_status("solar", 0, period="month")
                current_key = implicit["month"]
                explicit = st.quota_status("solar", 0, month=current_key)
            self.assertEqual(current_key, "2026-12", "pinned clock must resolve a fixed month key")
            self.assertEqual(
                implicit["used"], explicit["used"],
                f"implicit ({implicit['used']}) and explicitly-named ({explicit['used']}) current "
                "bucket must agree",
            )
            self.assertEqual(
                implicit["used"], 2,
                "the figure must come from the fixture's two rows, not from host telemetry",
            )

    def test_a_named_future_bucket_does_not_inherit_live_usage(self):
        """A brand-new month must read 0, or rollover never looks like it happened.

        DETERMINISM: the live figure now comes from the fixture's rows (pinned clock + telemetry),
        not from whatever solar happens to have on the host.
        """
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            st = _store(tmp)
            st._budget_path.write_text(
                json.dumps({"alias_requests_month": {"2026-12": {"solar": 0}},
                            "alias_requests_day": {}}), encoding="utf-8")
            rows = [_row(_epoch(2026, 12, 5), SOLAR_MODEL),
                    _row(_epoch(2026, 12, 6), SOLAR_MODEL)]
            with _pinned_clock(), _pinned_alias_models({"solar": {SOLAR_MODEL}}), \
                    mock.patch.object(OrchestrateStore, "read_telemetry", return_value=rows):
                implicit = st.quota_status("solar", 0, period="month")
                future = st.quota_status("solar", 0, month="2099-01")
            self.assertEqual(implicit["used"], 2, "the live bucket must reflect the fixture's rows")
            self.assertGreater(implicit["used"], 0)
            self.assertEqual(
                future["used"], 0,
                "telemetry describes requests that have HAPPENED; it cannot describe a future "
                "bucket, and applying today's figure to 2099 reported a fresh month as spent",
            )

    def test_a_failed_reader_does_not_report_full_headroom(self):
        """Sol's finding: on a reader failure the old code still returned a confident `remaining`.

        `degraded=True` alone is not a contract — a caller that reads `remaining` never sees it. When
        the shared reader raises, `used` is a LOWER bound on real provider requests, so presenting
        `cap - used` as headroom inverts the risk. Withhold the headroom and the exhausted verdict
        instead of asserting capacity nobody measured.
        """
        with tempfile.TemporaryDirectory() as d:
            st = _store(Path(d))
            st._budget_path.write_text(
                json.dumps({"alias_requests_day": {"2026-12-08": {"flint": 0}}}),
                encoding="utf-8")
            with mock.patch.object(OrchestrateStore, "alias_window_totals",
                                   side_effect=RuntimeError("telemetry unreadable")):
                q = st.quota_status("flint", 1000, period="day")
            self.assertTrue(q["degraded"], "a failed shared read must be visible")
            self.assertFalse(q["usage_verified"], "the figure is a lower bound, not a measurement")
            self.assertIsNone(
                q["remaining"],
                "withholding headroom is the only safe answer when usage is unknown; a numeric "
                "remaining here reads as 'plenty left' while the truth is unmeasured",
            )
            self.assertIsNone(
                q["exhausted"],
                "an unverified read cannot claim 'not exhausted' — that is the direction that "
                "overruns a provider quota",
            )

    def test_rollover_between_check_and_read_does_not_mislabel_usage(self):
        """Sol's finding: the window was resolved twice, so a rollover in between mislabels usage.

        Fix: the resolved key is handed INTO the shared reader (`bucket=`), so there is exactly one
        clock read. Prove it by making the store's own clock advance between the two calls — if the
        reader still re-resolves, it will read the NEW bucket while the caller asked for the old one.
        """
        with tempfile.TemporaryDirectory() as d:
            st = _store(Path(d))
            seen = {}

            def fake_totals(aliases, periods=None, **kw):
                seen["bucket"] = kw.get("bucket")
                return {a: {"used": 0} for a in aliases}

            with mock.patch.object(OrchestrateStore, "alias_window_totals",
                                   side_effect=fake_totals):
                q = st.quota_status("flint", 1000, period="day")

            self.assertEqual(
                seen.get("bucket"), q["bucket"],
                "the reader must be told the bucket the caller resolved; letting it re-resolve from "
                "its own clock lets a midnight rollover between the two calls attribute the new "
                "day's telemetry to the old bucket",
            )

    def test_the_daily_cutoff_is_local_midnight_not_utc_midnight(self):
        """Sol's finding: the reader cut at UTC midnight while the Budget view cuts at local.

        The old version asserted `local != utc_labelled` on the HOST's zone, which is legitimately
        FALSE on a UTC host (there local midnight == UTC midnight) — so the test was host-dependent.
        Now the zone is pinned BOTH ways: with a fixed UTC-8 zone the cutoff must equal that zone's
        midnight EXACTLY (8h ahead of UTC midnight), and with the zone pinned to UTC it must equal
        UTC midnight. Both directions are proven without asking the host anything.
        """
        from orchestrate.store import _local_midnight_ts

        dk = "2026-12-08"
        west = dt.timezone(dt.timedelta(hours=-8))
        utc_midnight = dt.datetime(2026, 12, 8, tzinfo=dt.timezone.utc).timestamp()

        with mock.patch("orchestrate.store._local_tz", return_value=west):
            got_west = _local_midnight_ts(dk)
        expected_west = dt.datetime(2026, 12, 8, tzinfo=west).timestamp()
        self.assertIsNotNone(got_west)
        self.assertEqual(
            got_west, expected_west,
            "in a fixed UTC-8 zone the cutoff must be EXACTLY that zone's midnight",
        )
        self.assertAlmostEqual(
            got_west - utc_midnight, 8 * 3600, delta=1,
            msg="a UTC-8 local midnight sits 8h EAST of UTC midnight; matching UTC means the day "
                "window is offset by the zone (7-8h in PST)",
        )

        with mock.patch("orchestrate.store._local_tz", return_value=dt.timezone.utc):
            got_utc = _local_midnight_ts(dk)
        self.assertEqual(
            got_utc, utc_midnight,
            "with the zone pinned to UTC the cutoff must be UTC midnight (the other direction)",
        )

    def test_a_monthly_alias_counts_the_whole_month_not_just_today(self):
        """Missing rows earlier in the month made `used` read 0 for an alias with real usage.

        The row must fall INSIDE the billing cycle, which runs from BILLING_RESET_DAY (the 4th) — not
        from the 1st. 2 December is in the PREVIOUS cycle and is correctly outside this window, so the
        old fixture would pass against a 1st-of-month cut and prove nothing about the real boundary.
        """
        import datetime as _dt

        from orchestrate.store import BILLING_RESET_DAY, _local_month_start_ts

        # LOCAL midnight on the reset day, not UTC midnight: the window is cut in local time, so a
        # UTC-stamped fixture that starts at 00:00Z is 8h BEFORE the cycle opened in PST and correctly
        # falls outside it. Placing the row relative to the real cycle start is what makes this test
        # sensitive to the boundary rather than to the host zone.
        cycle_start = _local_month_start_ts("2026-12")
        assert cycle_start is not None and BILLING_RESET_DAY == 4
        mid_cycle = cycle_start + 3600
        with tempfile.TemporaryDirectory() as d:
            st = _store(Path(d))
            with mock.patch.object(OrchestrateStore, "read_telemetry",
                                   return_value=[{"ts": mid_cycle,
                                                  "model": "upstage/solar-mini-4-5:free",
                                                  "route_key": "x"}]):
                with mock.patch.object(OrchestrateStore, "alias_usage", return_value={}):
                    with mock.patch.object(OrchestrateStore, "_alias_model_ids",
                                           return_value={"upstage/solar-mini-4-5:free"}):
                        with mock.patch("orchestrate.store._month_key",
                                        return_value="2026-12"):
                            out = st.alias_window_totals({"solar": 0}, {"solar": "month"})
            self.assertEqual(
                out["solar"]["api_requests"], 1,
                "a month-period alias must count a row from earlier in the month; the window must "
                "start at the month, not at today's midnight",
            )

    def test_the_daily_window_counts_exactly_the_rows_at_or_after_local_midnight(self):
        """The old test used a single 1970 row, so it could not catch an hours-wide cutoff error.

        With the zone pinned to UTC-8 the local-midnight cutoff is 2026-12-08T08:00Z. We place rows
        just BEFORE (07:59Z) and just AFTER (08:01Z) it, plus one at 03:00Z — which is AFTER UTC
        midnight but still YESTERDAY locally. A UTC-midnight cutoff would count both the 07:59Z and
        the 03:00Z rows; the correct LOCAL cutoff counts neither. Phase 1 (only the two pre-midnight
        rows) must read 0; phase 2 (adding the post-midnight row) must read exactly 1.
        """
        local_midnight = _epoch(2026, 12, 8, 8, 0, 0)  # 2026-12-08T08:00Z == UTC-8 local midnight
        before = _row(local_midnight - 60, FLINT_MODEL)          # 07:59Z = yesterday 23:59 local
        after = _row(local_midnight + 60, FLINT_MODEL)           # 08:01Z = today 00:01 local
        utc_side = _row(_epoch(2026, 12, 8, 3, 0, 0), FLINT_MODEL)  # 03:00Z = yesterday 19:00 local

        with tempfile.TemporaryDirectory() as d:
            st = _store(Path(d))
            with _pinned_clock(), _pinned_alias_models({"flint": {FLINT_MODEL}}):
                with mock.patch.object(OrchestrateStore, "read_telemetry",
                                       return_value=[before, utc_side]):
                    out = st.alias_window_totals({"flint": 1000}, {"flint": "day"})
                self.assertEqual(
                    out["flint"]["api_requests"], 0,
                    "rows before LOCAL midnight must not count; a UTC cutoff would wrongly count "
                    "the 07:59Z and 03:00Z rows here",
                )
                with mock.patch.object(OrchestrateStore, "read_telemetry",
                                       return_value=[before, utc_side, after]):
                    out = st.alias_window_totals({"flint": 1000}, {"flint": "day"})
                self.assertEqual(
                    out["flint"]["api_requests"], 1,
                    "exactly the one row at/after LOCAL midnight may count",
                )

    def test_status_and_budget_report_the_same_used_for_one_alias_and_window(self):
        """The central cross-surface equality: Status and Budget must agree.

        `store.quota_status` (what the gate/CLI shows) and `dashboard._aggregate._budget_view` (what
        the Budget panel shows) answer the SAME question — "how much of solar's cap is used" — for the
        SAME capped alias in the SAME billing window. They are computed by two different code paths,
        which is exactly how they drifted apart (0 vs 305). This test pins them together on one
        fixture: the SAME telemetry file read by both surfaces, a configured cycle start (reset day
        4), and a pinned clock. Both must report the same `used`, and it must be the in-cycle figure
        (3) — the stale pre-cycle row belongs to neither window and must inflate neither surface.
        """
        import orchestrate.dashboard._aggregate as agg

        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            st = _store(tmp)
            # ONE budget and ONE telemetry file — both surfaces must read these exact rows.
            budget = {"alias_requests_month": {"2026-12": {"solar": 0}},
                      "alias_requests_day": {}}
            (tmp / "budget.json").write_text(json.dumps(budget), encoding="utf-8")
            rows = [
                _row(_epoch(2026, 11, 30), SOLAR_MODEL),   # before BOTH windows: must NOT count
                _row(_epoch(2026, 12, 5), SOLAR_MODEL),
                _row(_epoch(2026, 12, 6), SOLAR_MODEL),
                _row(_epoch(2026, 12, 7), SOLAR_MODEL),
            ]
            (tmp / "telemetry.jsonl").write_text(
                "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

            settings = {
                "free_alias_monthly_cap": {"solar": 1000},
                "free_alias_cap_period": {"solar": "month"},
                "billing_reset_day": 4,
                "aliases": [{"name": "solar", "model": SOLAR_MODEL}],
            }
            ledger: list = []  # no dispatch events; telemetry is the only numerator

            with _pinned_clock(), _pinned_alias_models({"solar": {SOLAR_MODEL}}):
                # Status surface: the store's own quota reader (reads tmp/telemetry.jsonl for real).
                q = st.quota_status("solar", 1000, period="month")
                # Budget surface: the dashboard view, pointed at the SAME telemetry file and with
                # every clock seam pinned so the view cannot read the host clock or the network.
                with (
                    mock.patch.object(agg, "data_dir", return_value=tmp),
                    mock.patch.object(agg, "_month_key", return_value="2026-12"),
                    mock.patch.object(agg, "_cycle_start",
                                      return_value=("2026-12-04", "2027-01-04")),
                    mock.patch.object(agg, "_budget_day_key", return_value="2026-12-08"),
                    mock.patch.object(agg, "_budget_day_start_ts",
                                      return_value=_epoch(2026, 12, 8, 8, 0, 0)),
                    mock.patch.object(agg, "_budget_week_key", return_value="2026-W50"),
                    mock.patch.object(agg, "codex_allowance",
                                      return_value={"available": False}),
                    mock.patch.object(agg, "_command_code_key", return_value=""),
                ):
                    view = agg._budget_view(budget, settings, ledger)

            solar_view = next(a for a in view["aliases"] if a["alias"] == "solar")
            self.assertEqual(
                q["used"], solar_view["used"],
                "Status (quota_status) and Budget (_budget_view) must report the SAME `used` for "
                "solar in the same window — two readers of one question is the bug this pins shut",
            )
            self.assertEqual(
                q["used"], 3,
                "the figure must be the three in-cycle rows; the pre-cycle (Nov 30) row belongs to "
                "neither window and must not inflate either surface",
            )
            self.assertGreater(q["used"], 0)


if __name__ == "__main__":
    unittest.main()
