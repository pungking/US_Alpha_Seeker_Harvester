"""Independent EOD quotes. No legacy Harvester import and no fallback to old bars."""
from __future__ import annotations

import argparse
import datetime as dt
import io
import logging
import json
import math
import os
import re
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    from .official_close import (collect_official, collect_bars, listing_inputs, live_sources,
                                 OFFICIAL_CLOSE_LOOKBACK, SIP_HISTORICAL_LAG)
except ImportError:
    from official_close import (collect_official, collect_bars, listing_inputs, live_sources,
                                 OFFICIAL_CLOSE_LOOKBACK, SIP_HISTORICAL_LAG)

UTC = dt.timezone.utc
BUFFER = OFFICIAL_CLOSE_LOOKBACK + SIP_HISTORICAL_LAG + dt.timedelta(minutes=1)
DAILY_FILE = re.compile(r"[A-Z]_stocks_daily\.json")
SAFE_ID = re.compile(r"[A-Za-z0-9_-]{10,150}")
SNAPSHOT_NAME = "HARVESTER_REGULAR_CLOSE_LATEST.json"

@dataclass(frozen=True)
class Session:
    date: str
    previous: str
    close: dt.datetime
    valid_until: dt.datetime


def stamp(value):
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def select_session(now):
    """Fail closed while the new session's final bars can still be settling."""
    if now.utcoffset() is None:
        raise ValueError("CLOCK_TIMEZONE_REQUIRED")
    import exchange_calendars as xcals
    now = now.astimezone(UTC)
    cal = xcals.get_calendar("XNYS")
    pivot = now.date().isoformat()
    day = cal.date_to_session(pivot, direction="previous")
    if cal.session_close(day) > now:
        day = cal.previous_session(day)
    close = cal.session_close(day).to_pydatetime()
    if now < close + BUFFER:
        return None
    return Session(day.date().isoformat(), cal.previous_session(day).date().isoformat(), close,
                   cal.session_close(cal.next_session(day)).to_pydatetime())


def price_and_volume(values):
    if not values:
        return None
    price, volume = values
    if not math.isfinite(price) or not math.isfinite(volume) or price <= 0 or volume <= 0 or int(volume) != volume:
        return None
    return float(price), int(volume)


def build_snapshot(symbols, rows, session, now, *, provider_errors=()):
    if now < session.close + BUFFER or now >= session.valid_until:
        raise ValueError("SESSION_WINDOW_EXPIRED")
    if not symbols or len(set(symbols)) != len(symbols) or set(rows) - set(symbols):
        raise ValueError("EXPECTED_SYMBOL_SCOPE_INVALID")
    quotes, exceptions = {}, {}
    for symbol in sorted(symbols):
        history = rows.get(symbol, {})
        if symbol in provider_errors:
            exceptions[symbol] = "PROVIDER_FETCH_ERROR"
            continue
        if session.date not in history:
            exceptions[symbol] = "NO_EXPECTED_SESSION_BAR"
            continue
        result = price_and_volume(history[session.date])
        if result is None:
            exceptions[symbol] = "INVALID_CLOSE_OR_VOLUME"
            continue
        price, volume = result
        previous = price_and_volume(history.get(session.previous))
        quotes[symbol] = {"session":session.date, "close":price, "volume":volume,
                          "previousClose":previous[0] if previous else None}
    return {"schemaVersion":"harvester-regular-close-v1", "provider":"YFINANCE_UNADJUSTED_REGULAR_DAILY",
            "session":session.date, "previousSession":session.previous, "closedAt":stamp(session.close),
            "validUntil":stamp(session.valid_until), "observedAt":stamp(now),
            "universeCount":len(symbols), "quotes":quotes, "exceptions":exceptions}



PUBLISH_MIN_OFFICIAL_COVERAGE = 0.98

def build_official_snapshot(symbols, marks, missing, bars, session, now, directory_hashes, *, volume_errors=()):
    if now < session.close + BUFFER or now >= session.valid_until:
        raise ValueError("SESSION_WINDOW_EXPIRED")
    expected=set(symbols)
    if (not expected or len(symbols)!=len(expected) or set(marks)&set(missing) or
        (set(marks)|set(missing))!=expected or set(bars)-expected or set(volume_errors)-expected):
        raise ValueError("EXPECTED_SYMBOL_SCOPE_INVALID")
    if set(directory_hashes)!={"nasdaq","other"} or any(not re.fullmatch(r"[a-f0-9]{64}",x) for x in directory_hashes.values()):
        raise ValueError("LISTING_EVIDENCE_INVALID")
    quotes={}; references={}
    for s,m in sorted(marks.items()):
        volume=bars[s][1] if s in bars else None
        quotes[s]={**m,"session":session.date,"volume":volume,
                   "volumeSource":"SIP_DAILY_REPORTED_VOLUME" if volume is not None else None,
                   "previousClose":None}
    for s in sorted(missing):
        if s in bars and bars[s][1]>0:
            references[s]={"session":session.date,"close":bars[s][0],"volume":bars[s][1],
                           "source":"ALPACA_SIP_UNADJUSTED_DAILY_REFERENCE"}
    return {"schemaVersion":"harvester-regular-close-v2","provider":"ALPACA_SIP_PRIMARY_OFFICIAL_M",
            "session":session.date,"previousSession":session.previous,"closedAt":stamp(session.close),
            "validUntil":stamp(session.valid_until),"observedAt":stamp(now),"universeCount":len(symbols),
            "quotes":quotes,"exceptions":dict(sorted(missing.items())),"referenceQuotes":references,
            "listingSha256":directory_hashes,"volumeFetchErrorCount":len(volume_errors)}

def enforce_official_publish(snapshot):
    if (snapshot["volumeFetchErrorCount"] or
        set(snapshot["exceptions"].values()) & {"PRIMARY_PROVIDER_ERROR","PRIMARY_CLOSE_CONFLICT"}):
        raise ValueError("OFFICIAL_SOURCE_ERRORS_OR_CONFLICTS")
    if len(snapshot["quotes"])/snapshot["universeCount"]<PUBLISH_MIN_OFFICIAL_COVERAGE:
        raise ValueError("OFFICIAL_COVERAGE_BELOW_98_PERCENT")

def aggregate_snapshot(snapshot):
    """Safe for public CI artifacts: never include tickers, price rows, or Drive references."""
    return {"schemaVersion":"harvester-regular-close-summary-v1",
            "session":snapshot["session"], "closedAt":snapshot["closedAt"],
            "observedAt":snapshot["observedAt"], "universeCount":snapshot["universeCount"],
            "pricedCount":len(snapshot["quotes"]),
            "referenceOnlyCount":len(snapshot.get("referenceQuotes",{})),
            "priceProvider":snapshot["provider"],
            "exceptionCounts":dict(Counter(snapshot["exceptions"].values()))}


def unpack_download(frame, vendor_map):
    # yfinance group_by=ticker with multi_level_index=True, trading-date index in New York.
    if frame.empty or getattr(frame.columns, "nlevels", 1) != 2:
        raise ValueError("PROVIDER_RESPONSE_SHAPE_INVALID")
    out = {}
    for symbol, vendor in vendor_map.items():
        rows = {}
        if vendor in frame.columns.get_level_values(0):
            part = frame[vendor]
            if not {"Close","Volume"}.issubset(part.columns):
                raise ValueError("PROVIDER_RESPONSE_SHAPE_INVALID")
            for key, row in part[["Close","Volume"]].iterrows():
                # A batch frame aligns calendars and may materialize NaNs for a missing bar.
                if row.isna().all():
                    continue
                if key.tzinfo is not None:
                    key = key.tz_convert("America/New_York")
                day = key.date().isoformat()
                if day in rows:
                    raise ValueError("PROVIDER_DUPLICATE_SESSION")
                rows[day] = float(row["Close"]), float(row["Volume"])
        out[symbol] = rows
    if not any(out.values()):
        raise ValueError("PROVIDER_BATCH_NO_DATA")
    return out


def fetch_yahoo(symbols, session):
    import yfinance as yf
    logging.getLogger("yfinance").disabled = True
    vendor_map = {s:s.replace(".", "-") for s in symbols}
    if len(set(vendor_map.values())) != len(vendor_map):
        raise RuntimeError("PROVIDER_SYMBOL_COLLISION")
    # Both sessions are requested; end is exclusive, and there is no intraday/pre-market fallback.
    end = (dt.date.fromisoformat(session.date) + dt.timedelta(days=1)).isoformat()
    frame = yf.download(list(vendor_map.values()), start=session.previous, end=end, interval="1d",
                        auto_adjust=False, prepost=False, actions=False, progress=False,
                        threads=6, timeout=15, group_by="ticker", multi_level_index=True, ignore_tz=True)
    return unpack_download(frame, vendor_map)


def collect_with_backfill(symbols, session, fetch, *, pause=time.sleep):
    expected=sorted(symbols)
    if not expected or len(set(expected))!=len(expected) or len({s.replace(".","-") for s in expected})!=len(expected):
        raise ValueError("PROVIDER_SYMBOL_SCOPE_INVALID")
    rows={s:{} for s in expected}
    errors=set()
    pending=expected
    # Initial bulk pass, then two progressively smaller passes for unresolved symbols only.
    for chunk_size, delay in ((75,0),(30,20),(12,40)):
        if not pending:
            break
        pause(delay)
        for offset in range(0,len(pending),chunk_size):
            batch=pending[offset:offset+chunk_size]
            try:
                result=fetch(batch,session)
                if set(result)!=set(batch):
                    raise ValueError("PROVIDER_RESPONSE_SCOPE_INVALID")
            except (ValueError,OSError,TimeoutError):
                errors.update(batch)
                continue
            errors.difference_update(batch)
            for symbol, history in result.items():
                rows[symbol].update(history)
        pending=[s for s in pending if price_and_volume(rows[s].get(session.date)) is None]
    return rows, errors


def drive_service(publish):
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    settings = {key:os.environ["GDRIVE_"+key.upper()] for key in ("client_id","client_secret","refresh_token")}
    scope = "https://www.googleapis.com/auth/drive" + ("" if publish else ".readonly")
    return build("drive", "v3", credentials=Credentials.from_authorized_user_info(settings,[scope]), cache_discovery=False)


def list_named(service, folder_id):
    if not SAFE_ID.fullmatch(folder_id):
        raise ValueError("DRIVE_FOLDER_ID_INVALID")
    page, files = None, []
    while True:
        body = service.files().list(q=f"'{folder_id}' in parents and trashed = false", pageSize=100,
            fields="nextPageToken,incompleteSearch,files(id,name,mimeType)", pageToken=page,
            supportsAllDrives=True, includeItemsFromAllDrives=True).execute()
        if body.get("incompleteSearch"):
            raise ValueError("DRIVE_LIST_INCOMPLETE")
        files.extend(body.get("files", []))
        page=body.get("nextPageToken")
        if not page:
            return files


def get_daily_universe(service, folder_id):
    files = [f for f in list_named(service, folder_id) if DAILY_FILE.fullmatch(f["name"])]
    if sorted(f["name"] for f in files) != [f"{c}_stocks_daily.json" for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"]:
        raise ValueError("DAILY_CYLINDERS_MISSING_OR_DUPLICATE")
    symbols = set()
    for file in files:
        data = json.loads(service.files().get_media(fileId=file["id"],supportsAllDrives=True).execute())
        if not isinstance(data, (dict,list)):
            raise ValueError("DAILY_CYLINDER_SHAPE_INVALID")
        for fallback, row in (data.items() if isinstance(data,dict) else ((None,x) for x in data)):
            if not isinstance(row,dict):
                raise ValueError("DAILY_CYLINDER_ROW_INVALID")
            s = str(row.get("symbol") or fallback or "").strip().upper()
            if not re.fullmatch(r"[A-Z0-9][A-Z0-9.-]{0,17}", s) or s in symbols:
                raise ValueError("DAILY_SYMBOL_INVALID_OR_DUPLICATE")
            symbols.add(s)
    return sorted(symbols)


def publish_snapshot(service, folder, snapshot, raw):
    from googleapiclient.http import MediaIoBaseUpload
    files = [x for x in list_named(service,folder) if x["name"]==SNAPSHOT_NAME]
    if len(files)>1:
        raise ValueError("SNAPSHOT_DUPLICATE")
    media = MediaIoBaseUpload(io.BytesIO(raw), mimetype="application/json", resumable=False)
    if files:
        fid=files[0]["id"]
        prior=json.loads(service.files().get_media(fileId=fid,supportsAllDrives=True).execute())
        if prior.get("schemaVersion") not in {"harvester-regular-close-v1","harvester-regular-close-v2"} or prior.get("session","") >= snapshot["session"]:
            raise ValueError("SNAPSHOT_NOT_NEW_SESSION")
        saved=service.files().update(fileId=fid,media_body=media,supportsAllDrives=True,fields="id").execute()
    else:
        saved=service.files().create(body={"name":SNAPSHOT_NAME,"parents":[folder]},media_body=media,
                                    supportsAllDrives=True,fields="id").execute()
    if service.files().get_media(fileId=saved["id"],supportsAllDrives=True).execute() != raw:
        raise ValueError("SNAPSHOT_READBACK_MISMATCH")


def main():
    p=argparse.ArgumentParser()
    p.add_argument("--daily-folder", required=True)
    p.add_argument("--publish-folder")
    p.add_argument("--output", type=Path, default=Path("regular-close-shadow.json"))
    p.add_argument("--summary", type=Path)
    p.add_argument("--provider",choices=("official","yahoo-shadow"),default="official")
    args=p.parse_args()
    start=dt.datetime.now(UTC)
    session=select_session(start)
    if session is None:
        raise SystemExit("HOLD: XNYS regular-close settling window")
    if os.environ.get("GITHUB_EVENT_NAME")=="schedule" and session.date!=start.astimezone(ZoneInfo("America/New_York")).date().isoformat():
        print("SKIP: no newly completed XNYS session today")
        return
    if args.publish_folder and (os.environ.get("HARVESTER_EOD_PUBLISH") != "true" or
        args.publish_folder != os.environ.get("HARVESTER_EOD_SYSTEM_MAP_FOLDER_ID") or
        args.publish_folder == args.daily_folder):
        raise SystemExit("HOLD: publish not enabled or folder mismatch")
    if args.publish_folder and args.provider!="official":
        raise SystemExit("HOLD: reference provider cannot publish analysis input")
    service=drive_service(bool(args.publish_folder))
    symbols=get_daily_universe(service,args.daily_folder)
    if args.provider=="official":
        fetch,fetch_bar=live_sources()
        directory,hashes=listing_inputs(session.date)
        marks,missing=collect_official(symbols,session,directory,fetch)
        bars,volume_errors=collect_bars(symbols,session,fetch_bar)
    else:
        rows,provider_errors=collect_with_backfill(symbols,session,fetch_yahoo)
    observed=dt.datetime.now(UTC)
    if get_daily_universe(service,args.daily_folder) != symbols:
        raise SystemExit("HOLD: daily universe changed during collection")
    result=(build_official_snapshot(symbols,marks,missing,bars,session,observed,hashes,volume_errors=volume_errors)
            if args.provider=="official" else build_snapshot(symbols,rows,session,observed,provider_errors=provider_errors))
    if dt.datetime.now(UTC) >= session.valid_until:
        raise SystemExit("HOLD: session expired before publication")
    raw=json.dumps(result,ensure_ascii=False,allow_nan=False,separators=(",",":")).encode()
    with args.output.open("xb") as f:
        f.write(raw)
    if args.summary:
        with args.summary.open("x", encoding="utf-8") as f:
            json.dump(aggregate_snapshot(result), f, ensure_ascii=False, sort_keys=True)
    if args.publish_folder:
        enforce_official_publish(result)
        publish_snapshot(service,args.publish_folder,result,raw)
    print(f"session={session.date} expected={len(symbols)} closes={len(result['quotes'])} excluded={len(result['exceptions'])} published={bool(args.publish_folder)}")


if __name__=="__main__":
    try:
        main()
    except Exception as exc:
        # Public CI logs must not contain provider response bodies, securities, or Drive URLs.
        raise SystemExit(f"HOLD: regular-close collection failed ({type(exc).__name__})") from None
