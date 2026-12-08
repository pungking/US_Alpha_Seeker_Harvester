import datetime as dt
import pathlib
import sys
import unittest
from zoneinfo import ZoneInfo

import pandas as pd

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from scripts.regular_close_snapshot import aggregate_snapshot, build_snapshot, collect_with_backfill, select_session, unpack_download

UTC = dt.timezone.utc
NY = ZoneInfo("America/New_York")
def z(s):
    return dt.datetime.fromisoformat(s).astimezone(UTC)

class SnapshotTest(unittest.TestCase):
    def test_market_calendar_and_release_wait(self):
        for at, expected in (
            ("2026-12-02T20:59:00+00:00", "2026-12-01"),
            ("2026-12-02T21:05:00+00:00", None),
            ("2026-12-02T21:19:00+00:00", None),
            ("2026-12-02T21:20:59+00:00", None),
            ("2026-12-02T21:21:00+00:00", "2026-12-02"),
            ("2026-07-02T20:21:00+00:00", "2026-07-02"),
            ("2026-11-27T18:21:00+00:00", "2026-11-27"),
            ("2026-11-28T20:00:00+00:00", "2026-11-27"),
            ("2026-11-26T22:00:00+00:00", "2026-11-25"),
        ):
            with self.subTest(at=at):
                actual = select_session(z(at))
                self.assertEqual(actual.date if actual else None, expected)

    def test_no_stale_or_next_day_fallback(self):
        at = z("2026-12-02T22:00:00+00:00")
        session = select_session(at)
        rows = [
            ("STAGED", {"2026-12-01": (8,100), "2026-12-02": (9,120), "2026-12-03": (20,150)}),
            ("LATE", {"2026-12-01": (8,100), "2026-12-03": (9,120)}),
            ("UNPRICED", {"2026-12-02": (0,0)}),
        ]
        with self.assertRaisesRegex(ValueError, "EXPECTED_SYMBOL"):
            build_snapshot(["MISSING"], {"STAGED": rows[0][1]}, session, at)
        snap = build_snapshot([s for s,_ in rows], dict(rows), session, at)
        self.assertEqual(snap["quotes"]["STAGED"]["close"], 9)
        self.assertEqual(snap["quotes"]["STAGED"]["previousClose"], 8)
        self.assertEqual(snap["exceptions"], {"LATE": "NO_EXPECTED_SESSION_BAR", "UNPRICED": "INVALID_CLOSE_OR_VOLUME"})
        self.assertEqual(snap["universeCount"], 3)
        public = aggregate_snapshot(snap)
        self.assertEqual(public["pricedCount"], 1)
        self.assertEqual(public["exceptionCounts"], {"NO_EXPECTED_SESSION_BAR":1,"INVALID_CLOSE_OR_VOLUME":1})
        self.assertNotIn("quotes",public)
        self.assertNotIn("exceptions",public)
        self.assertNotIn("STAGED",str(public))

    def test_missing_symbols_get_targeted_retry_without_redownloading_successes(self):
        session=select_session(z("2026-12-02T22:00:00+00:00"))
        calls=[]
        def fetch(symbols, target):
            calls.append(tuple(symbols))
            self.assertEqual(target, session)
            if len(calls)==1:
                return {"A":{target.date:(10,100)}, "B":{target.previous:(3,90)}, "C":{}}
            if len(calls)==2:
                return {"B":{target.date:(4,90)}, "C":{}}
            return {"C":{target.date:(5,10)}}
        result,errors=collect_with_backfill(["A","B","C"],session,fetch,pause=lambda _:None)
        self.assertEqual(calls,[("A","B","C"),("B","C"),("C",)])
        self.assertEqual(result["A"][session.date],(10,100))
        self.assertEqual(result["B"][session.date],(4,90))
        self.assertEqual(result["C"][session.date],(5,10))
        self.assertEqual(errors,set())

    def test_unrecovered_batch_error_is_not_a_missing_quote(self):
        observed=z("2026-12-02T22:00:00+00:00")
        session=select_session(observed)
        def fetch(symbols, target):
            raise TimeoutError("provider timeout")
        rows,errors=collect_with_backfill(["A"],session,fetch,pause=lambda _:None)
        snap=build_snapshot(["A"],rows,session,observed,provider_errors=errors)
        self.assertEqual(snap["exceptions"],{"A":"PROVIDER_FETCH_ERROR"})

    def test_download_shape_matches_yahoo_group_by_ticker(self):
        idx=pd.DatetimeIndex(["2026-12-01","2026-12-02"], tz=NY)
        frame=pd.DataFrame({("A","Close"):[1.0,2.0],("A","Volume"):[3,4],
                            ("Q","Close"):[float("nan"),float("nan")],
                            ("Q","Volume"):[float("nan"),float("nan")]}, index=idx)
        out=unpack_download(frame,{"A":"A","Q":"Q"})
        self.assertEqual(out, {"A":{"2026-12-01":(1,3),"2026-12-02":(2,4)},"Q":{}})
        with self.assertRaisesRegex(ValueError,"RESPONSE_SHAPE"):
            unpack_download(pd.DataFrame(),{"A":"A"})

if __name__=="__main__": unittest.main()
