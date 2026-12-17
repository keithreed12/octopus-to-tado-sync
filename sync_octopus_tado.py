"""
Sync daily gas meter readings from Octopus Energy into Tado Energy IQ.

Every run reconciles a window of days (default: the last 14) instead of only
appending after the newest Tado reading. That means:

  * days Octopus reports late (smart meter data often arrives days later) are
    filled in automatically on a later run, and
  * a gap left by an outage can be backfilled with --since YYYY-MM-DD.

Tado convention used here: a reading dated D is the cumulative meter total at
00:00 (UK time) on D, i.e. it includes consumption up to the end of D-1.
"""

import argparse
import asyncio
import json
import os
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import requests
from playwright.async_api import async_playwright
from PyTado.interface import Tado
from requests.auth import HTTPBasicAuth

TOKEN_FILE_PATH = "/tmp/tado_refresh_token"
TADO_CLIENT_ID = "1bb50063-6b0c-4d11-bd99-387f4a91cc46"
DEFAULT_TADO_HOME_ID = "1898784"

# Octopus is moving its API to a new address (announced Sept 2026); upstream
# switched to this host on 2026-12-14. Override with OCTOPUS_API_BASE_URL.
OCTOPUS_API_BASE_URL = os.getenv(
    "OCTOPUS_API_BASE_URL", "https://api.oegb-kraken.energy/v1"
)

UK = ZoneInfo("Europe/London")
HTTP_TIMEOUT = 30


# ---------------------------------------------------------------------------
# Date helpers
# ---------------------------------------------------------------------------


def uk_midnight(d):
    return datetime.combine(d, time(0), tzinfo=UK)


def half_hours_in_day(d):
    """48 normally, 46 / 50 on the clock-change days."""
    start = uk_midnight(d).astimezone(timezone.utc)
    end = uk_midnight(d + timedelta(days=1)).astimezone(timezone.utc)
    return int((end - start) / timedelta(minutes=30))


# ---------------------------------------------------------------------------
# Octopus
# ---------------------------------------------------------------------------


def get_octopus_half_hourly(api_key, mprn, serial, from_date, to_date):
    """Half-hourly gas consumption from 00:00 UK on from_date to 00:00 UK on to_date."""
    url = f"{OCTOPUS_API_BASE_URL}/gas-meter-points/{mprn}/meters/{serial}/consumption/"
    params = {
        "period_from": uk_midnight(from_date).isoformat(),
        "period_to": uk_midnight(to_date).isoformat(),
        "page_size": 25000,
        "order_by": "period",
    }
    results = []
    while url:
        resp = requests.get(
            url, params=params, auth=HTTPBasicAuth(api_key, ""), timeout=HTTP_TIMEOUT
        )
        if resp.status_code != 200:
            raise RuntimeError(
                f"Octopus consumption request failed ({resp.status_code}): {resp.text}"
            )
        payload = resp.json()
        results.extend(payload.get("results", []))
        url, params = payload.get("next"), None  # "next" already has the query
    return results


def describe_intervals(intervals, label):
    """Log counts and monthly totals so odd API responses are visible."""
    starts = [it["interval_start"] for it in intervals]
    unique = set(starts)
    dupes = len(starts) - len(unique)
    by_start = {}
    conflicting = 0
    for it in intervals:
        prev = by_start.setdefault(it["interval_start"], it["consumption"])
        if prev != it["consumption"]:
            conflicting += 1
    print(f"{label}: {len(starts)} half-hours, {len(unique)} unique, "
          f"{dupes} duplicates ({conflicting} with different values)")
    months = {}
    for start, value in by_start.items():
        m = datetime.fromisoformat(start).astimezone(UK).strftime("%Y-%m")
        months[m] = months.get(m, 0.0) + value
    print("  monthly totals: " + ", ".join(f"{m} {v:.1f}" for m, v in sorted(months.items())))


def read_octopus_csv(path, kwh_per_m3):
    """Half-hourly data from the Octopus website download, converted to m3."""
    import csv
    intervals = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        header = [h.strip().lower() for h in next(reader)]
        use_col = next(i for i, h in enumerate(header) if h.startswith("consumption"))
        start_col = header.index("start")
        in_kwh = "kwh" in header[use_col]
        for row in reader:
            if not row:
                continue
            value = float(row[use_col])
            intervals.append({
                "interval_start": row[start_col].strip(),
                "consumption": value / kwh_per_m3 if in_kwh else value,
            })
    return intervals


def daily_consumption(intervals):
    """{uk_date: (total_consumption, number_of_half_hours)}"""
    days = {}
    seen = set()
    for it in intervals:
        if it["interval_start"] in seen:  # guard against pagination overlap
            continue
        seen.add(it["interval_start"])
        d = datetime.fromisoformat(it["interval_start"]).astimezone(UK).date()
        total, n = days.get(d, (0.0, 0))
        days[d] = (total + it["consumption"], n + 1)
    return days


# ---------------------------------------------------------------------------
# Reconciliation (pure logic, no I/O; covered by tests)
# ---------------------------------------------------------------------------


@dataclass
class SyncPlan:
    anchor: tuple  # (date, reading)
    add: list = field(default_factory=list)  # [(date, reading)]
    replace: list = field(default_factory=list)  # [(date, new, old, id)]
    mismatches: list = field(default_factory=list)  # [(date, expected, existing)]
    clamped: list = field(default_factory=list)  # [(date, wanted, clamped_to)]
    delete: list = field(default_factory=list)  # [(date, old, id)] stale readings past the plan
    partial_days: list = field(default_factory=list)  # [(date, got, expected)]
    waiting_from: date = None  # first day still waiting on Octopus data


def find_anchor(tado_readings, window_start):
    """Newest Tado reading on or before window_start (else the oldest one)."""
    if not tado_readings:
        raise RuntimeError(
            "Tado has no meter readings to start from. Add one in the Tado app first."
        )
    dated = sorted(
        (date.fromisoformat(r["date"]), r["reading"]) for r in tado_readings
    )
    before = [x for x in dated if x[0] <= window_start]
    return before[-1] if before else dated[0]


def plan_sync(
    tado_readings,
    daily,
    anchor,
    today,
    settle_days=3,
    fix_existing=False,
    tolerance=1,
    include_anchor_date=False,
):
    """
    Work out which Tado readings to add (and, with fix_existing, replace).

    Default mode fills gaps and corrects existing readings upwards only: late
    Octopus data can only add consumption, whereas a lower figure is more
    likely a bad API response, so that is reported and the reading kept.
    fix_existing rewrites in both directions.
    include_anchor_date also writes the anchor's own date (used when the
    anchor is projected from a real meter reading rather than taken from Tado).

    Days with incomplete Octopus data are waited on while they are recent
    (settle_days); older incomplete days are used as-is and reported.
    """
    by_date = {date.fromisoformat(r["date"]): r for r in tado_readings}
    plan = SyncPlan(anchor=anchor)
    if fix_existing:
        # Rewrite anything that differs at all: keeping a reading that is 1-2
        # above its rewritten neighbour makes Tado reject the neighbour (422).
        tolerance = 0
    running = float(anchor[1])
    last_existing_value = anchor[1]
    gap_adds_start = 0  # index into plan.add of adds since the last kept reading
    rewriting = False  # once a reading is replaced, every later difference is too

    d = anchor[0] if include_anchor_date else anchor[0] + timedelta(days=1)
    while d <= today:
        day = d - timedelta(days=1)
        consumption, got = daily.get(day, (0.0, 0))
        needed = half_hours_in_day(day)
        if d == anchor[0]:
            consumption, got = 0.0, needed  # the anchor value itself
        if got < needed:
            if day > today - timedelta(days=settle_days):
                plan.waiting_from = day
                break
            plan.partial_days.append((day, got, needed))

        running += consumption
        expected = round(running)
        existing = by_date.get(d)

        if existing is None:
            plan.add.append((d, expected))
        elif abs(existing["reading"] - expected) <= (0 if rewriting else tolerance):
            last_existing_value = existing["reading"]
            gap_adds_start = len(plan.add)
        elif fix_existing or expected > existing["reading"]:
            plan.replace.append((d, expected, existing["reading"], existing["id"]))
            rewriting = True
        else:
            plan.mismatches.append((d, expected, existing["reading"]))
            # Keep the reading in Tado; don't let gap fills before it overshoot it.
            ceiling = existing["reading"]
            for i in range(gap_adds_start, len(plan.add)):
                ad, av = plan.add[i]
                if av > ceiling:
                    plan.clamped.append((ad, av, ceiling))
                    plan.add[i] = (ad, ceiling)
                elif av < last_existing_value:
                    plan.add[i] = (ad, last_existing_value)
            running = float(existing["reading"])
            last_existing_value = existing["reading"]
            gap_adds_start = len(plan.add)
            rewriting = False
        d += timedelta(days=1)

    # In fix mode, a reading beyond the last day we could compute that is lower
    # than what we're writing would make Tado reject the writes (it needs
    # readings to rise over time). Remove it; a later run re-adds that day.
    if fix_existing and (plan.add or plan.replace):
        top = max([v for _, v in plan.add] + [n for _, n, _, _ in plan.replace])
        for rd, r in sorted(by_date.items()):
            if rd >= d and r["reading"] < top:
                plan.delete.append((rd, r["reading"], r["id"]))

    return plan


def project_back(meter_date, meter_reading, daily, start):
    """Meter total at 00:00 on start, working back from a known meter reading."""
    used = sum(
        daily.get(start + timedelta(days=i), (0.0, 0))[0]
        for i in range((meter_date - start).days)
    )
    return meter_reading - used


def print_plan(plan):
    print(f"Anchor: {plan.anchor[0]} = {round(plan.anchor[1])}")
    for d, v in plan.add:
        print(f"  ADD      {d}  {v}")
    for d, new, old, _ in plan.replace:
        print(f"  REPLACE  {d}  {old} -> {new}  ({new - old:+d})")
    for d, exp, ex in plan.mismatches:
        print(f"  MISMATCH {d}  Tado has {ex}, Octopus implies lower {exp} ({exp - ex:+d}); kept")
    for d, old, _ in plan.delete:
        print(f"  DELETE   {d}  {old}  (later than the data available; re-added on a later run)")
    for d, want, got in plan.clamped:
        print(f"  CLAMPED  {d}  wanted {want}, capped at {got} to stay below next reading")
    for d, got, need in plan.partial_days:
        print(f"  PARTIAL  {d}  Octopus has {got}/{need} half-hours; used what exists")
    if plan.waiting_from:
        print(f"  Waiting for Octopus data from {plan.waiting_from} onwards")
    if plan.mismatches:
        print(
            "Octopus now implies lower readings than Tado has. That is usually a "
            "bad API response; if it persists, re-run with --fix-existing."
        )
    print(
        f"Summary: {len(plan.add)} to add, {len(plan.replace)} to replace, "
        f"{len(plan.delete)} to delete, {len(plan.mismatches)} mismatches kept"
    )


# ---------------------------------------------------------------------------
# Tariffs
# ---------------------------------------------------------------------------


def _api_date(value):
    """'2026-10-01T00:00:00+01:00' -> UK date, None stays None."""
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UK).date()


def octopus_get_all(url, api_key, params=None):
    results = []
    while url:
        resp = requests.get(url, params=params, auth=HTTPBasicAuth(api_key, ""), timeout=HTTP_TIMEOUT)
        if resp.status_code != 200:
            raise RuntimeError(f"Octopus request failed ({resp.status_code}): {resp.text}")
        payload = resp.json()
        results.extend(payload.get("results", []))
        url, params = payload.get("next"), None
    return results


def product_code_from_tariff(tariff_code):
    """G-1R-VAR-22-11-01-C -> VAR-22-11-01"""
    parts = tariff_code.split("-")[2:]
    if parts and len(parts[-1]) == 1 and parts[-1].isalpha():
        parts = parts[:-1]
    return "-".join(parts)


def get_octopus_tariff_periods(api_key, account_number, mprn, payment_method="DIRECT_DEBIT"):
    """[(start, end_or_None, pence_per_kwh_inc_vat)] for this gas meter, oldest first."""
    resp = requests.get(
        f"{OCTOPUS_API_BASE_URL}/accounts/{account_number}/",
        auth=HTTPBasicAuth(api_key, ""), timeout=HTTP_TIMEOUT,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Octopus account request failed ({resp.status_code}): {resp.text}")
    agreements = [
        a
        for prop in resp.json().get("properties", [])
        for point in prop.get("gas_meter_points", [])
        if point.get("mprn") == mprn
        for a in point.get("agreements", [])
    ]
    if not agreements:
        raise RuntimeError(f"No gas tariff agreements for MPRN {mprn} on account {account_number}")

    periods = []
    for a in agreements:
        a_start, a_end = _api_date(a.get("valid_from")), _api_date(a.get("valid_to"))
        code = a["tariff_code"]
        rates = octopus_get_all(
            f"{OCTOPUS_API_BASE_URL}/products/{product_code_from_tariff(code)}"
            f"/gas-tariffs/{code}/standard-unit-rates/",
            api_key,
            {"period_from": f"{a['valid_from']}"} if a.get("valid_from") else None,
        )
        for rate in rates:
            # Since 2023 Octopus lists a Direct Debit and a non-Direct Debit price
            if rate.get("payment_method") not in (None, payment_method):
                continue
            r_start, r_end = _api_date(rate.get("valid_from")), _api_date(rate.get("valid_to"))
            start = max(x for x in (r_start, a_start) if x)
            ends = [x for x in (r_end, a_end) if x]
            end = min(ends) - timedelta(days=1) if ends else None  # valid_to is exclusive
            if end is None or end >= start:
                periods.append((start, end, round(rate["value_inc_vat"], 3)))
    periods.sort()
    # Merge back-to-back periods with the same price
    merged = []
    for start, end, price in periods:
        prev = merged[-1] if merged else None
        if prev and prev[2] == price and prev[1] is not None and prev[1] >= start - timedelta(days=1):
            merged[-1] = (prev[0], None if end is None else max(prev[1], end), price)
        else:
            merged.append((start, end, price))
    return merged


def parse_tado_tariffs(payload):
    items = payload.get("tariffs", payload) if isinstance(payload, dict) else payload
    out = []
    for t in items or []:
        start = t.get("startDate") or t.get("start_date")
        if not start:
            continue
        end = t.get("endDate") or t.get("end_date")
        cents = t.get("tariffInCents")
        if cents is None and t.get("tariff") is not None:
            cents = float(t["tariff"]) * 100
        out.append({
            "id": t.get("id"),
            "start": date.fromisoformat(start[:10]),
            "end": date.fromisoformat(end[:10]) if end else None,
            "pence": None if cents is None else round(float(cents), 3),
            "unit": t.get("unit"),
        })
    return sorted(out, key=lambda x: x["start"])


def plan_tariffs(octopus_periods, tado_tariffs, since, unit="kWh", today=None):
    """
    Only prices that have started by `today` are used, and the current one is
    left open-ended: Tado stops showing costs if its open tariff starts in the
    future. When the next price starts, a later run cuts this one short.

    Make Tado's tariffs from `since` onwards match Octopus. Returns
    (delete_ids, posts) where posts are (start, end_or_None, pence, unit).
    Tado tariffs that start before `since` but run past it are cut short.
    """
    if today is not None:
        octopus_periods = [p for p in octopus_periods if p[0] <= today]
        if octopus_periods:
            start, _, pence = octopus_periods[-1]
            octopus_periods = octopus_periods[:-1] + [(start, None, pence)]
    want = []
    for start, end, pence in octopus_periods:
        if end is not None and end < since:
            continue
        want.append((max(start, since), end, pence, unit))

    have = [t for t in tado_tariffs if t["end"] is None or t["end"] >= since]
    have_from_since = [(max(t["start"], since), t["end"], t["pence"], t["unit"]) for t in have]

    def same(a, b):
        return (a[0], a[1], a[3]) == (b[0], b[1], b[3]) and a[2] is not None and abs(a[2] - b[2]) < 0.001

    if len(want) == len(have_from_since) and all(same(h, w) for h, w in zip(have_from_since, want)) \
            and all(t["start"] >= since for t in have):
        return [], []

    deletes, posts = [], []
    for t in have:
        deletes.append(t["id"])
        if t["start"] < since:  # keep the part before `since`
            posts.append((t["start"], since - timedelta(days=1), t["pence"], t["unit"]))
    posts.extend(want)
    return deletes, posts


def tariffs_url(home_id):
    return f"https://energy-insights.tado.com/api/homes/{home_id}/tariffs"


def sync_tariffs(args, token, today):
    if not args.octopus_account:
        raise RuntimeError("--update-tariff needs --octopus-account (or OCTOPUS_ACCOUNT_NUMBER)")
    octo = get_octopus_tariff_periods(
        args.octopus_api_key, args.octopus_account, args.mprn, args.payment_method
    )
    resp = requests.get(tariffs_url(args.tado_home_id), headers=tado_headers(token), timeout=HTTP_TIMEOUT)
    resp.raise_for_status()
    tado = parse_tado_tariffs(resp.json())

    print(f"Octopus gas unit rates (inc VAT, {args.payment_method}):")
    for start, end, pence in octo:
        print(f"  {start} -> {end or 'now'}  {pence}p/kWh")
    print("Tado tariffs:")
    for t in tado:
        print(f"  {t['start']} -> {t['end'] or 'now'}  {t['pence']}p/{t['unit']}")

    # Daily runs only touch the current Octopus rate; --tariff-since rebuilds history.
    current = [p for p in octo if p[0] <= today]
    since = args.tariff_since or (current[-1][0] if current else today)
    deletes, posts = plan_tariffs(
        octo, tado, since, unit="kWh" if args.tado_unit == "kwh" else "m3", today=today
    )
    if not posts:
        print(f"Tariffs from {since} already match Octopus")
        return
    for start, end, pence, unit in posts:
        print(f"  TARIFF   {start} -> {end or 'now'}  {pence}p/{unit}")
    print(f"Tariff summary: {len(deletes)} to remove, {len(posts)} to add")
    if args.dry_run:
        return
    for tid in deletes:
        r = requests.delete(f"{tariffs_url(args.tado_home_id)}/{tid}", headers=tado_headers(token), timeout=HTTP_TIMEOUT)
        if not r.ok:
            raise RuntimeError(f"Tado tariff delete {tid} failed ({r.status_code}): {r.text}")
    for start, end, pence, unit in sorted(posts):
        body = {"tariffInCents": pence, "unit": unit, "startDate": start.isoformat()}
        if end:
            body["endDate"] = end.isoformat()
        r = requests.post(tariffs_url(args.tado_home_id), data=json.dumps(body), headers=tado_headers(token), timeout=HTTP_TIMEOUT)
        if not r.ok:
            raise RuntimeError(f"Tado rejected tariff {body} ({r.status_code}): {r.text}")
    print(f"Wrote {len(posts)} tariff periods to Tado")


# ---------------------------------------------------------------------------
# Tado
# ---------------------------------------------------------------------------


def tado_headers(token):
    return {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}


def readings_url(home_id):
    return f"https://energy-insights.tado.com/api/homes/{home_id}/meterReadings"


def get_tado_readings(token, home_id):
    resp = requests.get(readings_url(home_id), headers=tado_headers(token), timeout=HTTP_TIMEOUT)
    resp.raise_for_status()
    return resp.json().get("readings", [])


def post_tado_reading(token, home_id, d, value):
    body = {"date": d.isoformat(), "reading": int(value)}
    resp = requests.post(
        readings_url(home_id), data=json.dumps(body), headers=tado_headers(token), timeout=HTTP_TIMEOUT
    )
    if not resp.ok:
        raise RuntimeError(f"Tado rejected {body} ({resp.status_code}): {resp.text}")


def delete_tado_reading(token, home_id, reading_id):
    resp = requests.delete(
        f"{readings_url(home_id)}/{reading_id}", headers=tado_headers(token), timeout=HTTP_TIMEOUT
    )
    if not resp.ok:
        raise RuntimeError(f"Tado delete {reading_id} failed ({resp.status_code}): {resp.text}")


def apply_plan(plan, token, home_id):
    # Delete first so re-posted values never sit next to stale neighbours.
    stale = [(d, rid) for d, _, rid in plan.delete]
    stale += [(d, rid) for d, _, _, rid in plan.replace]
    for _, reading_id in sorted(stale, reverse=True):
        delete_tado_reading(token, home_id, reading_id)
    writes = sorted(plan.add + [(d, new) for d, new, _, _ in plan.replace])
    for d, value in writes:
        post_tado_reading(token, home_id, d, value)
    print(f"Wrote {len(writes)} readings to Tado")


async def browser_login(url, username, password):
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await (await browser.new_context()).new_page()
        await page.goto(url)
        await page.wait_for_selector('text="Submit"', timeout=5000)
        await page.click('text="Submit"')
        await page.wait_for_selector('input[name="loginId"]')
        await page.fill('input[id="loginId"]', username)
        await page.fill('input[name="password"]', password)
        await page.click('button.c-btn--primary:has-text("Sign in")')
        await page.wait_for_selector(
            ".text-center.message-screen.b-bubble-screen__spaced", timeout=10000
        )
        await browser.close()


def tado_login(username, password):
    tado = Tado(token_file_path=TOKEN_FILE_PATH)
    status = tado.device_activation_status()
    if status == "PENDING":
        asyncio.run(browser_login(tado.device_verification_url(), username, password))
        tado.device_activation()
        status = tado.device_activation_status()
    if status != "COMPLETED":
        raise RuntimeError(f"Tado login failed, status {status}")
    print("Tado login successful")
    return tado


def get_tado_access_token(username, password):
    """Log in and exchange the refresh token for an access token. Never logs tokens."""
    tado = tado_login(username, password)
    resp = requests.post(
        "https://login.tado.com/oauth2/token",
        params={
            "client_id": TADO_CLIENT_ID,
            "grant_type": "refresh_token",
            "refresh_token": tado.get_refresh_token(),
        },
        data=b"{}",
        headers={"Content-Type": "application/json", "Referer": "https://my.tado.com/"},
        timeout=HTTP_TIMEOUT,
    )
    resp.raise_for_status()
    tokens = resp.json()
    with open(TOKEN_FILE_PATH, "w", encoding="utf-8") as f:
        json.dump({"refresh_token": tokens["refresh_token"]}, f)
    return tokens["access_token"]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Sync Octopus gas readings to Tado Energy IQ")
    p.add_argument("--tado-email", required=True)
    p.add_argument("--tado-password", required=True)
    p.add_argument("--tado-home-id", default=os.getenv("TADO_HOME_ID", DEFAULT_TADO_HOME_ID))
    p.add_argument("--mprn", required=True)
    p.add_argument("--gas-serial-number", required=True)
    p.add_argument("--octopus-api-key", required=False, default=os.getenv("OCTOPUS_API_KEY"))
    p.add_argument("--days", type=int, default=14, help="Days back to reconcile (default 14)")
    p.add_argument("--since", type=date.fromisoformat, help="Reconcile from this date (YYYY-MM-DD); overrides --days")
    p.add_argument("--settle-days", type=int, default=3, help="Wait this long for incomplete Octopus days (default 3)")
    p.add_argument("--fix-existing", action="store_true", help="Rewrite existing Tado readings that disagree with Octopus")
    p.add_argument("--meter-reading", type=float, help="A real meter reading in m3, as shown on the meter, to rebuild history from (implies --fix-existing)")
    p.add_argument("--meter-date", type=date.fromisoformat, help="Date of --meter-reading (meter total at 00:00 that day)")
    p.add_argument("--octopus-csv", help="Use an Octopus website download instead of the API")
    p.add_argument("--kwh-per-m3", type=float, default=11.125, help="kWh per m3 for converting a kWh download (default 11.125)")
    p.add_argument("--tado-unit", choices=["m3", "kwh"], default=os.getenv("TADO_UNIT", "m3"),
                   help="Unit Tado stores readings in (default m3). kwh converts using --kwh-per-m3")
    p.add_argument("--update-tariff", action="store_true", help="Also copy Octopus gas unit rates (inc VAT) into Tado")
    p.add_argument("--octopus-account", default=os.getenv("OCTOPUS_ACCOUNT_NUMBER"), help="Octopus account number (A-XXXXXXXX), for --update-tariff")
    p.add_argument("--payment-method", choices=["DIRECT_DEBIT", "NON_DIRECT_DEBIT"],
                   default=os.getenv("OCTOPUS_PAYMENT_METHOD", "DIRECT_DEBIT"),
                   help="Which Octopus price to use (default DIRECT_DEBIT)")
    p.add_argument("--tariff-since", type=date.fromisoformat, help="Rebuild Tado tariffs from this date (default: just the current rate)")
    p.add_argument("--dry-run", action="store_true", help="Show the plan without writing to Tado")
    args = p.parse_args(argv)
    if (args.meter_reading is None) != (args.meter_date is None):
        p.error("--meter-reading and --meter-date go together")
    return args


def main(argv=None):
    args = parse_args(argv)
    today = datetime.now(UK).date()
    window_start = args.since or (today - timedelta(days=args.days))

    token = get_tado_access_token(args.tado_email, args.tado_password)
    if args.update_tariff:
        sync_tariffs(args, token, today)

    readings = get_tado_readings(token, args.tado_home_id)
    print(f"Tado has {len(readings)} readings")

    from_meter = args.meter_reading is not None
    if from_meter:
        window_start = min(window_start, args.meter_date)
        anchor_date = window_start
    else:
        anchor = find_anchor(readings, window_start)
        anchor_date = anchor[0]

    if args.octopus_csv:
        intervals = read_octopus_csv(args.octopus_csv, args.kwh_per_m3)
        describe_intervals(intervals, f"Octopus download ({args.kwh_per_m3} kWh/m3)")
    else:
        intervals = get_octopus_half_hourly(
            args.octopus_api_key, args.mprn, args.gas_serial_number, anchor_date, today
        )
        describe_intervals(intervals, "Octopus API")
    daily = daily_consumption(intervals)
    # Work in Tado's unit from here on. Octopus and the meter count m3.
    factor = args.kwh_per_m3 if args.tado_unit == "kwh" else 1.0
    daily = {d: (c * factor, n) for d, (c, n) in daily.items()}
    print(f"Octopus returned {len(intervals)} half-hours over {len(daily)} days")

    if from_meter:
        start_value = project_back(args.meter_date, args.meter_reading * factor, daily, window_start)
        anchor = (window_start, start_value)
        print(f"Meter reading {args.meter_reading} on {args.meter_date} -> {round(start_value)} on {window_start}")

    plan = plan_sync(
        readings, daily, anchor, today,
        settle_days=args.settle_days,
        fix_existing=args.fix_existing or from_meter,
        include_anchor_date=from_meter,
        # Ignore differences under ~1 m3 so CSV vs API rounding doesn't churn.
        tolerance=max(1, round(factor)),
    )
    print_plan(plan)

    if args.dry_run:
        print("Dry run: nothing written")
    elif plan.add or plan.replace or plan.delete:
        apply_plan(plan, token, args.tado_home_id)


if __name__ == "__main__":
    main()
