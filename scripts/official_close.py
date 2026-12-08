"""SIP primary listing market closes (M), never inferred from consolidated daily bars."""
from __future__ import annotations
import csv
import datetime as dt
import hashlib
import io
import json
import os
import re
import urllib.parse
import urllib.request
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
UTC = dt.timezone.utc
VENUES = frozenset("QNAFPMVZL")
DIRECTORY = "https://www.nasdaqtrader.com/dynamic/SymDir/"
TRADES = "https://data.alpaca.markets/v2/stocks/trades"
MAX_PAGES = 50
LIMIT = 10000
OFFICIAL_CLOSE_LOOKBACK = dt.timedelta(minutes=5)
SIP_HISTORICAL_LAG = dt.timedelta(minutes=15)
TRADE_TIME = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?Z$")

class CloseSourceError(ValueError):
    pass

def download(url, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent":"US-Alpha-Seeker-Close/2.0", **(headers or {})})
    with urllib.request.urlopen(req, timeout=18) as h:
        data = h.read(16 * 1024 * 1024 + 1)
    if len(data) > 16 * 1024 * 1024:
        raise CloseSourceError("RESPONSE_SIZE_LIMIT")
    return data

def directory_rows(data, session):
    lines = data.decode("utf-8-sig").splitlines()
    nonempty = [line for line in lines if line.strip()]
    match = re.fullmatch(r"File Creation Time: (\d{8})(\d\d:\d\d)\|*", nonempty[-1] if nonempty else "")
    if not match or dt.datetime.strptime(match.group(1),"%m%d%Y").date().isoformat() != session:
        raise CloseSourceError("LISTING_DIRECTORY_NOT_SESSION_DATED")
    return csv.DictReader(io.StringIO("\n".join(nonempty[:-1])), delimiter="|")

def build_venues(nasdaq, other, session):
    candidates = defaultdict(set)
    for r in directory_rows(nasdaq,session):
        if r.get("Test Issue") == "N" and r.get("Symbol"):
            candidates[r["Symbol"]].add("Q")
    for r in directory_rows(other,session):
        venue = r.get("Exchange")
        if r.get("Test Issue") != "N" or venue not in VENUES:
            continue
        for key in ("ACT Symbol","CQS Symbol","NASDAQ Symbol"):
            if r.get(key):
                candidates[r[key]].add(venue)
    return {s:next(iter(x)) for s,x in candidates.items() if len(x)==1}

def listing_inputs(session, get=download):
    a,b = [get(DIRECTORY+name) for name in ("nasdaqlisted.txt","otherlisted.txt")]
    return build_venues(a,b,session), {name:hashlib.sha256(x).hexdigest() for name,x in (("nasdaq",a),("other",b))}

def target_map(symbols, directory):
    alias = {s:s.replace("-",".") for s in symbols}
    if len(set(alias.values()))!=len(symbols):
        raise CloseSourceError("SIP_ALIAS_COLLISION")
    # Ambiguous alias mapping is not promoted.
    venues={}
    for s,v in alias.items():
        values = {directory[k] for k in (s,v) if k in directory}
        if len(values)==1:
            venues[s]=next(iter(values))
    return alias, venues

def event_close(events, venue, session, start, end):
    accepted=defaultdict(list)
    for e in events:
        if not isinstance(e,dict) or e.get("x")!=venue or "M" not in (e.get("c") or []):
            continue
        t=e.get("t")
        if not isinstance(t,str) or not TRADE_TIME.fullmatch(t):
            continue
        when=dt.datetime.fromisoformat(t)
        if not start<=when<=end or when.astimezone(NY).date().isoformat()!=session:
            continue
        try:
            price=Decimal(str(e.get("p")))
        except InvalidOperation:
            continue
        if price.is_finite() and price>0:
            accepted[price].append(e)
    if len(accepted)>1:
        return None, "PRIMARY_CLOSE_CONFLICT"
    if not accepted:
        return None, "PRIMARY_CLOSE_NOT_OBSERVED"
    price, rows = next(iter(accepted.items()))
    selected=sorted(rows,key=lambda x:(x["t"],json.dumps(x,sort_keys=True)))[-1]
    # Hash provider evidence, preserving the full provider precision in the timestamp.
    encoded=json.dumps(selected,sort_keys=True,allow_nan=False,separators=(",",":")).encode()
    return {"close":float(price),"venue":venue,"eventAt":selected["t"],
            "eventSha256":hashlib.sha256(encoded).hexdigest()},None

def wire_utc(t):
    return t.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00","Z")

def sip_pages(aliases,start,end,session,get):
    out=defaultdict(list); token=None; seen=set()
    for _ in range(MAX_PAGES):
        q={"symbols":",".join(aliases),"start":wire_utc(start),"end":wire_utc(end),
           "feed":"sip","asof":session,"sort":"asc","limit":LIMIT}
        if token:
            q["page_token"]=token
        j=json.loads(get(TRADES+"?"+urllib.parse.urlencode(q)))
        rows=j.get("trades")
        if not isinstance(rows,dict) or set(rows)-set(aliases):
            raise CloseSourceError("SIP_RESPONSE_SCOPE_INVALID")
        for symbol,items in rows.items():
            if not isinstance(items,list):
                raise CloseSourceError("SIP_RESPONSE_SHAPE_INVALID")
            # Retain official markers only; do not persist full transaction streams.
            out[symbol].extend(e for e in items if isinstance(e,dict) and "M" in (e.get("c") or []))
        token=j.get("next_page_token")
        if token is None:
            return out
        if not isinstance(token,str) or not token or token in seen:
            raise CloseSourceError("INVALID_SIP_PAGINATION")
        seen.add(token)
    raise CloseSourceError("INCOMPLETE_SIP_PAGINATION")

def collect_official(symbols, session, directory, fetch):
    aliases, venues=target_map(symbols,directory)
    missing={s:"PRIMARY_LISTING_UNKNOWN" for s in symbols if s not in venues}
    featured={}
    pending=sorted(venues)
    # Everyone gets a primary lookup, including symbols with zero daily volume.
    # Additional provider pages and wider time window apply only to unresolved symbols.
    def acquire(group,lo,hi):
        try:
            keys=[aliases[s] for s in group]
            out=fetch(keys,lo,hi,session.date)
            if set(out)-set(keys):
                raise CloseSourceError("SIP_RESPONSE_SCOPE_INVALID")
            return [(s,*event_close(out.get(aliases[s],[]),venues[s],session.date,lo,hi)) for s in group]
        except (OSError,ValueError,TimeoutError,KeyError,TypeError):
            return [(s,None,"PRIMARY_PROVIDER_ERROR") for s in group]
    # Primary markets may report an official closing auction minutes after the bell.
    # Search the first five minutes for unresolved symbols; only primary venue M counts.
    # The caller allows the full event window and the historical SIP delay to elapse.
    for size, lo, hi in (
        (24, session.close, session.close+dt.timedelta(seconds=15)),
        (6, session.close, session.close+OFFICIAL_CLOSE_LOOKBACK),
    ):
        groups=[pending[offset:offset+size] for offset in range(0,len(pending),size)]
        with ThreadPoolExecutor(max_workers=6) as pool:
            for result in pool.map(lambda group:acquire(group,lo,hi),groups):
                for s,mark,error in result:
                    if mark:
                        featured[s]=mark
                        missing.pop(s,None)
                    else:
                        missing[s]=error
        pending=[s for s in pending if s not in featured and missing.get(s)!="PRIMARY_CLOSE_CONFLICT"]
    return featured,missing

BARS = "https://data.alpaca.markets/v2/stocks/bars"

def bar_pages(aliases,session,get,*,close):
    expected=set(aliases); out={}; token=None; seen=set()
    day=dt.date.fromisoformat(session)
    start=dt.datetime.combine(day,dt.time(),tzinfo=NY)
    # Alpaca filters on the daily bar's session-start timestamp; avoid querying ahead
    # into the free SIP plan's embargoed period, or all reference bars can be rejected.
    if close.utcoffset() is None or close.astimezone(NY).date()!=day or close<=start:
        raise CloseSourceError("BAR_CLOSE_OUTSIDE_SESSION")
    stop=close
    for _ in range(MAX_PAGES):
        q={"symbols":",".join(aliases),"start":wire_utc(start),"end":wire_utc(stop),
           "feed":"sip","adjustment":"raw","asof":session,"timeframe":"1Day","limit":LIMIT}
        if token: q["page_token"]=token
        data=json.loads(get(BARS+"?"+urllib.parse.urlencode(q)))
        rows=data.get("bars")
        if not isinstance(rows,dict) or set(rows)-expected:
            raise CloseSourceError("BAR_RESPONSE_SCOPE_INVALID")
        for symbol,items in rows.items():
            if symbol in out or not isinstance(items,list) or len(items)!=1:
                raise CloseSourceError("BAR_RESPONSE_DUPLICATE_OR_INVALID")
            bar=items[0]
            when=dt.datetime.fromisoformat(bar["t"])
            volume=bar["v"]; price=float(bar["c"])
            if (when!=start or type(volume) is not int or volume<0 or
                not Decimal(str(price)).is_finite() or price<=0):
                raise CloseSourceError("BAR_RESPONSE_VALUE_INVALID")
            out[symbol]=(price,volume)
        token=data.get("next_page_token")
        if not token: return out
        if not isinstance(token,str) or token in seen: raise CloseSourceError("BAR_PAGE_TOKEN_INVALID")
        seen.add(token)
    raise CloseSourceError("BAR_PAGINATION_INCOMPLETE")

def collect_bars(symbols,session,fetch):
    aliases,_=target_map(symbols,{})
    reverse={alias:s for s,alias in aliases.items()}
    bars={}
    bad=set()
    for i in range(0,len(symbols),80):
        group=symbols[i:i+80]
        try:
            got=fetch([aliases[s] for s in group],session.date,session.close)
            if set(got)-{aliases[s] for s in group}: raise CloseSourceError("BAR_RESPONSE_SCOPE_INVALID")
        except (OSError,ValueError,KeyError,TypeError):
            bad.update(group)
            continue
        bars.update({reverse[a]:v for a,v in got.items()})
    return bars,bad

def live_sources():
    key,secret=os.environ.get("HARVESTER_SIP_API_KEY"),os.environ.get("HARVESTER_SIP_API_SECRET")
    if not key or not secret: raise CloseSourceError("SIP_READ_ONLY_CREDENTIALS_NOT_CONFIGURED")
    headers={"APCA-API-KEY-ID":key,"APCA-API-SECRET-KEY":secret}
    get=lambda url:download(url,headers)
    return (lambda aliases,lo,hi,day:sip_pages(aliases,lo,hi,day,get),
            lambda aliases,day,close:bar_pages(aliases,day,get,close=close))
