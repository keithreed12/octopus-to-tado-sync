from datetime import date, datetime, timedelta, timezone

from sync_octopus_tado import (
    UK,
    daily_consumption,
    find_anchor,
    half_hours_in_day,
    plan_sync,
    uk_midnight,
)


def full_day(d, per_half_hour=0.5):
    """Octopus-style half-hourly intervals covering one UK day."""
    out = []
    t = uk_midnight(d).astimezone(timezone.utc)
    for _ in range(half_hours_in_day(d)):
        out.append({
            "interval_start": t.isoformat(),
            "interval_end": (t + timedelta(minutes=30)).isoformat(),
            "consumption": per_half_hour,
        })
        t += timedelta(minutes=30)
    return out


def days(start, n, per_half_hour=0.5):
    out = []
    for i in range(n):
        out += full_day(start + timedelta(days=i), per_half_hour)
    return daily_consumption(out)


def r(d, v, i=None):
    return {"id": i or f"id-{d}", "date": d.isoformat(), "reading": v}


D = date(2026, 11, 1)


def test_clock_change_days():
    assert half_hours_in_day(date(2026, 3, 29)) == 46
    assert half_hours_in_day(date(2026, 10, 25)) == 50
    assert half_hours_in_day(date(2026, 11, 1)) == 48


def test_bst_intervals_bucket_to_uk_date():
    # 23:30 UTC on 1 July is 00:30 BST on 2 July
    iv = [{"interval_start": "2026-07-01T23:30:00Z", "consumption": 1.0}]
    assert list(daily_consumption(iv)) == [date(2026, 7, 2)]


def test_fills_gap_between_existing_readings():
    # 24 kWh/day. Tado has day 0 and day 5 (correct), days 1-4 missing.
    tado = [r(D, 1000), r(D + timedelta(5), 1120)]
    plan = plan_sync(tado, days(D, 10), find_anchor(tado, D), D + timedelta(5))
    assert plan.add == [(D + timedelta(i), 1000 + 24 * i) for i in range(1, 5)]
    assert not plan.mismatches and not plan.replace


def test_waits_for_recent_incomplete_day():
    tado = [r(D, 1000)]
    daily = days(D, 3)
    daily[D + timedelta(2)] = (5.0, 20)  # day 2 only partly reported
    plan = plan_sync(tado, daily, find_anchor(tado, D), D + timedelta(3), settle_days=3)
    assert [d for d, _ in plan.add] == [D + timedelta(1), D + timedelta(2)]
    assert plan.waiting_from == D + timedelta(2)


def test_old_incomplete_day_used_and_reported():
    tado = [r(D, 1000)]
    daily = days(D, 10)
    del daily[D + timedelta(1)]  # never arrived
    plan = plan_sync(tado, daily, find_anchor(tado, D), D + timedelta(10))
    assert plan.partial_days[0][0] == D + timedelta(1)
    assert len(plan.add) == 10


def test_late_data_corrects_existing_readings_upwards():
    # Day-5 reading was written before all of Octopus' data arrived (only +6)
    tado = [r(D, 1000), r(D + timedelta(5), 1006, "x5"), r(D + timedelta(6), 1030, "x6")]
    plan = plan_sync(tado, days(D, 10), find_anchor(tado, D), D + timedelta(7))
    assert plan.replace == [
        (D + timedelta(5), 1120, 1006, "x5"),
        (D + timedelta(6), 1144, 1030, "x6"),
    ]
    assert (D + timedelta(7), 1168) in plan.add
    assert not plan.mismatches


def test_lower_octopus_figures_are_not_applied():
    # A bad API response implies less consumption than Tado already has
    tado = [r(D, 1000), r(D + timedelta(3), 1072), r(D + timedelta(4), 1096)]
    plan = plan_sync(tado, days(D, 6, per_half_hour=0.25), find_anchor(tado, D), D + timedelta(5))
    assert not plan.replace
    assert plan.mismatches and plan.mismatches[0][0] == D + timedelta(3)
    assert all(v >= 1000 for _, v in plan.add)  # gap fills never go backwards
    assert plan.add[-1] == (D + timedelta(5), 1108)


def test_after_an_upward_fix_small_differences_are_rewritten_too():
    # Raising day 2 by 2 means day 3, only 1 lower than expected, must follow
    tado = [r(D, 1000), r(D + timedelta(2), 1046, "x2"), r(D + timedelta(3), 1071, "x3")]
    plan = plan_sync(tado, days(D, 4), find_anchor(tado, D), D + timedelta(3))
    assert [x[0] for x in plan.replace] == [D + timedelta(2), D + timedelta(3)]


def test_fix_existing_rewrites_from_anchor():
    tado = [r(D, 1000), r(D + timedelta(5), 1006, "x5")]
    plan = plan_sync(tado, days(D, 10), find_anchor(tado, D), D + timedelta(6), fix_existing=True)
    assert plan.replace == [(D + timedelta(5), 1120, 1006, "x5")]
    assert (D + timedelta(6), 1144) in plan.add


def test_nothing_to_do_when_in_sync():
    tado = [r(D + timedelta(i), 1000 + 24 * i) for i in range(6)]
    plan = plan_sync(tado, days(D, 6), find_anchor(tado, D), D + timedelta(5))
    assert not (plan.add or plan.replace or plan.mismatches)


def test_rebuild_from_real_meter_reading():
    from sync_octopus_tado import project_back

    # 24/day; meter says 2000 at 00:00 on day 5. Tado has a wrong day-2 value.
    daily = days(D, 10)
    tado = [r(D + timedelta(2), 1500, "x2")]
    start = project_back(D + timedelta(5), 2000, daily, D)
    assert start == 2000 - 5 * 24
    plan = plan_sync(tado, daily, (D, start), D + timedelta(6),
                     fix_existing=True, include_anchor_date=True)
    assert (D, 1880) in plan.add
    assert plan.replace == [(D + timedelta(2), 1928, 1500, "x2")]
    assert (D + timedelta(5), 2000) in plan.add


def test_fix_existing_never_keeps_a_reading_above_a_rewritten_neighbour():
    # Day 1 is 1 above the rebuild (within the default tolerance), day 2 is 3 above.
    # Keeping day 1 = 1025 while writing day 2 = 1048 is fine, but the real
    # failure was the reverse; with fix_existing every difference is rewritten.
    tado = [r(D, 1000), r(D + timedelta(1), 1025, "a"), r(D + timedelta(2), 1051, "b")]
    plan = plan_sync(tado, days(D, 3), (D, 1000), D + timedelta(2), fix_existing=True)
    assert [x[0] for x in plan.replace] == [D + timedelta(1), D + timedelta(2)]


def test_duplicate_intervals_counted_once():
    iv = full_day(D)
    assert daily_consumption(iv + iv[:5])[D] == (24.0, 48)


def test_read_octopus_csv_converts_kwh(tmp_path):
    from sync_octopus_tado import read_octopus_csv

    f = tmp_path / "d.csv"
    f.write_text(
        "Consumption (kwh), Estimated Cost Inc. Tax (p) if applicable, "
        "Standing Charge Inc. Tax (p) if applicable, Start, End\n"
        "11.125, 0, 0.6, 2026-12-01T00:00:00+00:00, 2026-12-01T00:30:00+00:00\n"
    )
    iv = read_octopus_csv(str(f), 11.125)
    assert iv == [{"interval_start": "2026-12-01T00:00:00+00:00", "consumption": 1.0}]


# --- tariffs ---------------------------------------------------------------

def test_product_code_from_tariff():
    from sync_octopus_tado import product_code_from_tariff
    assert product_code_from_tariff("G-1R-VAR-22-11-01-C") == "VAR-22-11-01"


def test_tariff_rebuild_replaces_tado_history():
    from sync_octopus_tado import plan_tariffs
    octo = [(date(2025, 1, 1), date(2025, 3, 31), 6.5), (date(2025, 4, 1), None, 7.0)]
    tado = [{"id": "t1", "start": date(2025, 1, 1), "end": date(2026, 12, 15), "pence": 6.42, "unit": "kWh"},
            {"id": "t2", "start": date(2026, 12, 16), "end": None, "pence": 7.76, "unit": "kWh"}]
    deletes, posts = plan_tariffs(octo, tado, date(2025, 1, 1))
    assert deletes == ["t1", "t2"]
    assert posts == [(date(2025, 1, 1), date(2025, 3, 31), 6.5, "kWh"), (date(2025, 4, 1), None, 7.0, "kWh")]


def test_tariff_daily_run_cuts_previous_tado_tariff_short():
    from sync_octopus_tado import plan_tariffs
    octo = [(date(2026, 10, 1), None, 8.146)]
    tado = [{"id": "t1", "start": date(2025, 1, 1), "end": None, "pence": 6.42, "unit": "kWh"}]
    deletes, posts = plan_tariffs(octo, tado, date(2026, 10, 1))
    assert deletes == ["t1"]
    assert posts == [(date(2025, 1, 1), date(2026, 9, 30), 6.42, "kWh"), (date(2026, 10, 1), None, 8.146, "kWh")]


def test_tariff_no_change_when_matching():
    from sync_octopus_tado import plan_tariffs
    octo = [(date(2026, 10, 1), None, 8.146)]
    tado = [{"id": "a", "start": date(2025, 1, 1), "end": date(2026, 9, 30), "pence": 6.42, "unit": "kWh"},
            {"id": "b", "start": date(2026, 10, 1), "end": None, "pence": 8.146, "unit": "kWh"}]
    assert plan_tariffs(octo, tado, date(2026, 10, 1)) == ([], [])
def test_fix_mode_removes_lower_readings_beyond_the_data():
    # Rebuild in a bigger unit; a reading after the last complete day is now too low
    tado = [r(D, 1000, "a"), r(D + timedelta(5), 1100, "late")]
    plan = plan_sync(tado, days(D, 2, per_half_hour=10), (D, 20000), D + timedelta(5),
                     fix_existing=True, include_anchor_date=True)
    assert plan.delete == [(D + timedelta(5), 1100, "late")]


def test_future_tariff_not_written_and_current_left_open():
    from sync_octopus_tado import plan_tariffs
    octo = [(date(2026, 10, 1), date(2026, 12, 31), 8.146), (date(2027, 1, 1), None, 11.137)]
    tado = [{"id": "a", "start": date(2026, 10, 1), "end": date(2026, 12, 31), "pence": 8.146, "unit": "kWh"}]
    deletes, posts = plan_tariffs(octo, tado, date(2026, 10, 1), today=date(2026, 12, 17))
    assert deletes == ["a"]
    assert posts == [(date(2026, 10, 1), None, 8.146, "kWh")]
    # Once it's in place, nothing more to do
    tado = [{"id": "b", "start": date(2026, 10, 1), "end": None, "pence": 8.146, "unit": "kWh"}]
    assert plan_tariffs(octo, tado, date(2026, 10, 1), today=date(2026, 12, 17)) == ([], [])


def test_new_price_takes_over_on_its_start_date():
    from sync_octopus_tado import plan_tariffs
    octo = [(date(2026, 10, 1), date(2026, 12, 31), 8.146), (date(2027, 1, 1), None, 11.137)]
    tado = [{"id": "b", "start": date(2026, 10, 1), "end": None, "pence": 8.146, "unit": "kWh"}]
    deletes, posts = plan_tariffs(octo, tado, date(2027, 1, 1), today=date(2027, 1, 1))
    assert deletes == ["b"]
    assert posts == [(date(2026, 10, 1), date(2026, 12, 31), 8.146, "kWh"), (date(2027, 1, 1), None, 11.137, "kWh")]
