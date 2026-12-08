import datetime as dt
import json
import unittest
from scripts.official_close import build_venues, target_map, event_close, collect_official, sip_pages, bar_pages, collect_bars, CloseSourceError
from scripts.regular_close_snapshot import Session, build_official_snapshot, enforce_official_publish, aggregate_snapshot

def utc(s):
    return dt.datetime.fromisoformat(s)
DAY="2026-12-04"
CLOSE=utc(DAY+"T21:00:00+00:00")
NEXT=utc("2026-12-07T21:00:00+00:00")
SESSION=Session(DAY,"2026-12-03",CLOSE,NEXT)
AT=CLOSE+dt.timedelta(minutes=21)
STAMP=DAY+"T21:00:00.138671234Z"
H={"nasdaq":"a"*64,"other":"b"*64}

def mark(price,x="Q",t=STAMP,condition="M"):
    return {"x":x,"p":price,"t":t,"c":[condition]}

class OfficialCloseTest(unittest.TestCase):
    def test_listing_snapshot_is_same_session_and_unambiguous(self):
        nasdaq=b"Symbol|Test Issue\r\nA|N\r\nC|Y\r\nFile Creation Time: 1204202617:00||"
        other=b"ACT Symbol|CQS Symbol|NASDAQ Symbol|Exchange|Test Issue\nA|A|A|N|N\nB.A|B.A|B-A|N|N\nFile Creation Time: 1204202617:00||||"
        d=build_venues(nasdaq,other,DAY)
        self.assertNotIn("A",d); self.assertNotIn("C",d)
        self.assertEqual(target_map(["B-A"],d),({"B-A":"B.A"},{"B-A":"N"}))
        with self.assertRaisesRegex(CloseSourceError,"NOT_SESSION"):
            build_venues(nasdaq,other,"2026-12-03")
        with self.assertRaisesRegex(CloseSourceError,"COLLISION"):
            target_map(["B-A","B.A"],d)

    def test_trade_selection(self):
        window=(DAY,CLOSE,CLOSE+dt.timedelta(seconds=20))
        data=[mark(7,"P"),mark(3,t="2026-12-03T21:00:00Z"),mark(8,condition="6"),mark(9)]
        q,error=event_close(data,"Q",*window)
        self.assertIsNone(error); self.assertEqual(q["close"],9)
        self.assertEqual(q["eventAt"],STAMP)
        self.assertEqual(len(q["eventSha256"]),64)
        self.assertEqual(event_close(data+[mark(10)],"Q",*window),(None,"PRIMARY_CLOSE_CONFLICT"))

    def test_retry_missing_and_keep_no_volume_official(self):
        calls=[]
        def fetch(alias,lo,hi,day):
            calls.append((tuple(alias),hi))
            if hi==CLOSE+dt.timedelta(seconds=15):
                return {"AAA":[mark(9)],"BBB":[mark(5),mark(6)]}
            assert hi==CLOSE+dt.timedelta(minutes=5)
            return {"CCC":[mark(8,t=DAY+"T21:04:04.047723704Z")],
                    "DDD":[mark(8,t=DAY+"T21:03:00Z",condition="T"),
                           mark(8,t=DAY+"T21:05:01Z")]}
        symbols=["AAA","BBB","CCC","DDD","EEE"]; d={s:"Q" for s in symbols if s!="EEE"}
        q,e=collect_official(symbols,SESSION,d,fetch)
        self.assertEqual([x[0] for x in calls],[("AAA","BBB","CCC","DDD"),("CCC","DDD")])
        self.assertEqual(e,{"BBB":"PRIMARY_CLOSE_CONFLICT","DDD":"PRIMARY_CLOSE_NOT_OBSERVED","EEE":"PRIMARY_LISTING_UNKNOWN"})
        snap=build_official_snapshot(symbols,q,e,{"AAA":(10,0),"CCC":(7,1),"DDD":(8,1)},SESSION,AT,H)
        self.assertEqual(snap["quotes"]["AAA"]["volume"],0)
        self.assertEqual(snap["referenceQuotes"]["DDD"]["close"],8)
        self.assertNotIn("DDD",snap["quotes"])
        with self.assertRaisesRegex(ValueError,"SOURCE_ERRORS"):
            enforce_official_publish(snap)
        public=aggregate_snapshot(snap)
        self.assertEqual(public["referenceOnlyCount"],1); self.assertNotIn("AAA",str(public))
        e["BBB"]="PRIMARY_CLOSE_NOT_OBSERVED"
        with self.assertRaisesRegex(ValueError,"COVERAGE"):
            enforce_official_publish(build_official_snapshot(symbols,q,e,{},SESSION,AT,H))

    def test_pagination_enforced(self):
        calls=[]
        def get(url):
            calls.append(url)
            return json.dumps({"trades":{"X":[mark(len(calls))]},"next_page_token":"page" if len(calls)==1 else None})
        r=sip_pages(["X"],CLOSE,AT,DAY,get)
        self.assertEqual(len(r["X"]),2)
        self.assertIn("page_token=page",calls[-1])
        with self.assertRaisesRegex(CloseSourceError,"PAGINATION"):
            sip_pages(["X"],CLOSE,AT,DAY,lambda _:json.dumps({"trades":{},"next_page_token":"same"}))

    def test_sip_reference_bar_keeps_zero_volume(self):
        def get(url):
            from urllib.parse import parse_qs, urlparse
            q=parse_qs(urlparse(url).query)
            self.assertEqual(q['end'],[DAY+'T21:00:00Z'])
            self.assertEqual(q['start'],[DAY+'T05:00:00Z'])
            return json.dumps({"bars":{"X":[{"t":DAY+"T05:00:00Z","c":4,"v":0}]}})
        r=bar_pages(["X"],DAY,get,close=CLOSE)
        self.assertEqual(r,{"X":(4,0)})
        self.assertEqual(collect_bars(["X"],SESSION,lambda *_: r),(r,set()))
        with self.assertRaisesRegex(CloseSourceError,"BAR_RESPONSE_VALUE"):
            bar_pages(["X"],DAY,lambda _:json.dumps({"bars":{"X":[{"t":"2026-12-03T05:00:00Z","c":4,"v":0}]}}),close=CLOSE)
        with self.assertRaisesRegex(CloseSourceError,"BAR_CLOSE_OUTSIDE_SESSION"):
            bar_pages(["X"],DAY,get,close=NEXT)
        early=utc("2026-11-27T18:00:00+00:00")
        self.assertEqual(bar_pages(["X"],"2026-11-27",lambda url: (self.assertIn('end=2026-11-27T18%3A00%3A00Z',url) or '{"bars":{}}'),close=early),{})

    def test_holiday_early_close_marker_uses_session_close(self):
        c=utc("2026-11-27T18:00:00+00:00")
        q,_=event_close([mark(9,t="2026-11-27T18:00:05Z")],"Q","2026-11-27",c,c+dt.timedelta(seconds=15))
        self.assertEqual(q["close"],9)
