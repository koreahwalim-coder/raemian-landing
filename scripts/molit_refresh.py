#!/usr/bin/env python3
"""MOLIT transaction refresh. Dry-run by default; never writes on incomplete data."""
import argparse
import datetime as dt
import http.client
import os
import re
import sys
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = "https://apis.data.go.kr/1613000/"
ENDPOINTS = {
    "sale": "RTMSDataSvcAptTradeDev/getRTMSDataSvcAptTradeDev",
    "rent": "RTMSDataSvcAptRent/getRTMSDataSvcAptRent",
}
# The complex straddles Dongnae and Geumjeong districts.
REGIONS = {"26260": ("온천동", {"1861", "1862", "1863"}),
           "26410": ("장전동", {"752"})}
NAMES = {"래미안포레스티지", "래미안포레스티지1단지",
         "래미안포레스티지2단지", "래미안포레스티지3단지",
         "래미안포레스티지1단지장전동"}
HEADINGS = {"sale": "최근 매매 실거래가", "rent": "최근 전월세 실거래가"}
TODAY = dt.datetime.now(ZoneInfo("Asia/Seoul")).date()
PAGE_SIZE = 500

class VerificationError(Exception):
    pass

@dataclass(frozen=True)
class Trade:
    date: dt.date
    area: Decimal
    pyeong: int
    floor: int
    amount: int
    monthly: int
    kind: str
    location: str
    status: str = "confirmed"

    def display(self):
        # Round to two decimals first to match the legacy 84/85 labels.
        size = int(self.area.quantize(Decimal(".01"), rounding=ROUND_HALF_UP))
        if self.pyeong == 46:
            size = int(self.area.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        detail = f"{size}㎡ [{self.pyeong}], {self.floor}층"
        if self.kind != "매매":
            detail += f", {self.kind}"
        price = money(self.amount)
        if self.kind == "월세":
            price += f"/{self.monthly:,}만"
        return self.date.strftime("%y.%m.%d"), detail, price

    def identity(self):
        return (self.location, self.date, self.area, self.floor,
                self.amount, self.monthly, self.kind)

def money(n):
    eok, rest = divmod(n, 10000)
    return (f"{eok}억" if eok else "") + (f"{rest:,}만" if rest else ("" if eok else "0만"))

def pyeong(area):
    # Explicit project mapping; unknown and special types are not included.
    for low, high, label in [(Decimal("49"),Decimal("50"),22),
                             (Decimal("59"),Decimal("60"),26),
                             (Decimal("72"),Decimal("73"),30),
                             (Decimal("84"),Decimal("85.01"),35),
                             (Decimal("97"),Decimal("98"),38),
                             (Decimal("115"),Decimal("116.01"),46)]:
        if low <= area < high:
            return label
    return None

def clean(s):
    return re.sub(r"[\s()·]", "", s or "")

def value(item, field, required=False):
    el = item.find(field)
    if el is None and required:
        raise VerificationError(f"Required field missing: {field}")
    return (el.text or "").strip() if el is not None else ""

def number(item, field):
    raw = value(item, field, True).replace(",", "")
    if not re.fullmatch(r"-?\d+", raw):
        raise VerificationError(f"Invalid integer field: {field}")
    return int(raw)

def normalize(item, region, kind, as_of):
    name = clean(value(item, "aptNm", True))
    if name not in NAMES:
        return None
    dong = clean(value(item, "umdNm", True))
    jibun = value(item, "jibun", True).lstrip("0")
    expected_dong, expected_lots = REGIONS[region]
    if dong != expected_dong or jibun not in expected_lots:
        raise VerificationError(f"Matching complex has unexpected location: {region}/{dong}/{jibun}")
    if kind == "sale":
        # Never merge a cancelled entry with a separately valid transaction.
        cancellation = value(item, "cdealType", True)
        cancel_day = value(item, "cdealDay", True)
        if cancellation not in ("", "-", "N", "0") or cancel_day not in ("", "-"):
            return None
    area = Decimal(value(item, "excluUseAr", True))
    label = pyeong(area)
    if label is None:
        return None
    day = dt.date(number(item,"dealYear"),number(item,"dealMonth"),number(item,"dealDay"))
    if day > as_of:
        raise VerificationError("Future contract date")
    floor = number(item, "floor")
    if kind == "sale":
        amount, monthly, label_kind, status = number(item,"dealAmount"), 0, "매매", "confirmed"
    else:
        ct = value(item,"contractType",True)
        rr = value(item,"useRRRight",True)
        if "갱신" in ct or rr in ("사용", "Y", "예"):
            return None
        amount, monthly = number(item,"deposit"), number(item,"monthlyRent")
        label_kind = "월세" if monthly else "전세"
        status = "confirmed" if ct == "신규" else "unknown"
    if floor < -5 or floor > 35 or amount < 0 or monthly < 0 or (amount == monthly == 0):
        raise VerificationError("Unexpected floor or price")
    return Trade(day,area,label,floor,amount,monthly,label_kind,f"{region}/{jibun}",status)

def decode_page(xml):
    root = ET.fromstring(xml)
    code = (root.findtext("./header/resultCode") or "").strip()
    if code not in ("000", "00", "0"):
        raise VerificationError(f"MOLIT returned API error code {code or 'unknown'}")
    total = root.findtext("./body/totalCount")
    if total is None or not total.strip().isdigit():
        raise VerificationError("Missing valid totalCount")
    return int(total), root.findall("./body/items/item")

# Retry the failed page, not the already verified pages or the whole job.
# A wider delay allows transient transport outages to recover within the daily run.
RETRY_DELAYS = (2, 15, 60, 120)
RETRYABLE_HTTP = {408, 500, 502, 503, 504}

def retryable_connection_error(error):
    if isinstance(error, urllib.error.HTTPError):
        return error.code in RETRYABLE_HTTP
    if isinstance(error, urllib.error.URLError):
        return not isinstance(error.reason, ssl.SSLCertVerificationError)
    return isinstance(error, (TimeoutError, ConnectionError, http.client.RemoteDisconnected,
                              http.client.IncompleteRead)) and not isinstance(error, ssl.SSLCertVerificationError)

def fetch_page(key, region, month, kind, page):
    query = urllib.parse.urlencode({"serviceKey":urllib.parse.unquote(key),
        "LAWD_CD":region,"DEAL_YMD":month,"pageNo":page,"numOfRows":PAGE_SIZE})
    url = BASE + ENDPOINTS[kind] + "?" + query
    # Never log exception messages or URLs: they can contain the secret key.
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            with urllib.request.urlopen(url, timeout=35) as response:
                return decode_page(response.read())
        except VerificationError:
            raise
        except Exception as error:
            label = type(error).__name__
            if isinstance(error, urllib.error.HTTPError):
                label += f" (HTTP {error.code})"
            if attempt == len(RETRY_DELAYS) or not retryable_connection_error(error):
                raise VerificationError(f"{kind}/{region}/{month}: {label}") from None
            delay = RETRY_DELAYS[attempt]
            print(f"{kind}/{region}/{month} page {page}: {label}; retry in {delay}s", file=sys.stderr)
            time.sleep(delay)

def fetch_month(key, region, month, kind):
    seen = 0
    expected = None
    result = []
    page = 1
    while True:
        total, entries = fetch_page(key, region, month, kind, page)
        if expected is None:
            expected = total
        if total != expected or (not entries and seen < total):
            raise VerificationError("Changing or incomplete paginated results")
        seen += len(entries)
        result.extend(entries)
        if seen == total:
            return result
        if seen > total or page >= 100:
            raise VerificationError("Invalid pagination totals")
        page += 1

def previous_months(as_of, count=24):
    y,m = as_of.year,as_of.month
    for _ in range(count):
        yield f"{y:04d}{m:02d}"
        m -= 1
        if m == 0:
            y,m = y-1,12

def pattern(kind):
    return re.compile(r'(<h3>'+re.escape(HEADINGS[kind])+r'\()\d{2}\.\d{2}\.\d{2}( 업데이트\)</h3>\s*<table>\s*<tr>.*?</tr>)(.*?)(</table>)', re.S)

def existing_rows(html, kind):
    matches = list(pattern(kind).finditer(html))
    if len(matches) != 1:
        raise VerificationError(f"Expected exactly one {kind} section")
    rows = re.findall(r'<tr><td>([^<]*)</td><td>([^<]*)</td><td class="price">([^<]*)</td></tr>',matches[0].group(3))
    if len(rows) != 20 or len(set(rows)) != 20:
        raise VerificationError(f"Existing {kind} table is not 20 unique rows")
    return rows

def choose(trades, existing):
    # An unclassified rental cannot be newly published. Preserve an exact previously
    # published match provisionally; unknown newer rows require human review.
    confirmed = {}
    unknown = {}
    existing_set = set(existing)
    carried = []
    for t in trades:
        dest = confirmed if t.status == "confirmed" else unknown
        dest[t.identity()] = t
    for k,t in unknown.items():
        if k in confirmed:
            continue
        if t.display() in existing_set:
            confirmed[k] = t
            carried.append(t.display())
    ordered = sorted(confirmed.values(),key=lambda t:(t.date,t.floor,t.area,t.amount), reverse=True)
    rows=[]
    for t in ordered:
        display=t.display()
        if display not in rows:
            rows.append(display)
    if len(rows)<20:
        raise VerificationError("Fewer than 20 verified eligible transaction rows")
    selected=rows[:20]
    cutoff=dt.datetime.strptime(selected[-1][0],"%y.%m.%d").date()
    review=[t.display() for k,t in unknown.items() if k not in confirmed and t.date >= cutoff]
    if review:
        raise VerificationError(f"{len(review)} unclassified rental transaction(s) within cutoff; no publication")
    # Preserve stable order among same-day existing rows while keeping new rows deterministic.
    rank={row:i for i,row in enumerate(existing)}
    selected.sort(key=lambda row:(row[0],-rank.get(row,1000)),reverse=True)
    return selected, [row for row in carried if row in selected]

def update_section(html,kind,rows,as_of):
    old = existing_rows(html,kind)
    if len(rows)!=20 or len(set(rows))!=20:
        raise VerificationError("Refusing invalid replacement table")
    def replacement(match):
        # Retain all original table material when only the date changes.
        content=match.group(3)
        if rows != old:
            content = "\n" + "".join(f'            <tr><td>{d}</td><td>{detail}</td><td class="price">{price}</td></tr>\n'
                                    for d,detail,price in rows) + "\n        "
        return match.group(1)+as_of.strftime("%y.%m.%d")+match.group(2)+content+match.group(4)
    return pattern(kind).sub(replacement,html,count=1)

def fetch_all(key,kind,old,as_of):
    collected=[]
    for index,month in enumerate(previous_months(as_of)):
        for region in REGIONS:
            for item in fetch_month(key,region,month,kind):
                t=normalize(item,region,kind,as_of)
                if t is not None:
                    collected.append(t)
        # Always cover at least six months including the current month so old
        # agreements can be corrected; if fewer than 20 then continue backwards.
        if index>=5:
            try:
                return choose(collected,old)
            except VerificationError as e:
                if "Fewer than" not in str(e):
                    raise
    return choose(collected,old)

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--file",default="index.html")
    parser.add_argument("--apply",action="store_true")
    args=parser.parse_args()
    key=os.environ.get("MOLIT_API_KEY","").strip()
    if not key:
        print("MOLIT_API_KEY is not configured. No files changed.",file=sys.stderr)
        return 2
    path=Path(args.file)
    original=path.read_text(encoding="utf-8")
    newer=original
    successes=[]
    results=[]
    for kind in ("sale","rent"):
        try:
            old=existing_rows(original,kind)
            rows,carried=fetch_all(key,kind,old,TODAY)
            # An exact existing row may be retained as previously published, never
            # newly introduced. Report the distinction rather than falsely classifying it.
            if carried:
                print(f"{len(carried)} existing rental row(s) retained with official amounts but unclassified contract type; review recommended.")
                for row in carried: print("RETAIN_UNCLASSIFIED", *row)
            newer=update_section(newer,kind,rows,TODAY)
            added=[r for r in rows if r not in old]
            removed=[r for r in old if r not in rows]
            print(f"{kind}: verified 20 rows, {len(added)} added, {len(removed)} removed")
            for row in added: print("ADD",*row)
            for row in removed: print("REMOVE",*row)
            successes.append(kind)
        except (VerificationError, ValueError, ArithmeticError, ET.ParseError) as e:
            print(f"{kind}: verification stopped: {e}",file=sys.stderr)
            results.append(kind)
    # Existing agreement: synchronize three displayed dates only after both tables pass.
    # No recommended listing rows are altered or claimed verified.
    if len(successes)==2:
        newer,n=re.subn(r'(<h3>거래 가능 추천 매물\()\d{2}\.\d{2}\.\d{2}( 업데이트\)</h3>)',
                       lambda m:m.group(1)+TODAY.strftime("%y.%m.%d")+m.group(2),newer)
        if n!=1:
            print("Unexpected recommendation heading; no write.",file=sys.stderr)
            return 3
    print("Recommended listings: unchanged; not verified by this API.")
    if args.apply and successes and newer!=original:
        if path.read_text(encoding="utf-8")!=original:
            print("Concurrent change detected. No write.",file=sys.stderr)
            return 3
        path.write_text(newer,encoding="utf-8")
        print("HTML updated:",",".join(successes))
    else:
        print("Dry run or no changes; HTML not modified.")
    return 1 if results else 0

if __name__=="__main__":
    raise SystemExit(main())
