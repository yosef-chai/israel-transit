"""Build a real index from a miniature GTFS feed, then query it.

``build_index`` is the most intricate code in the project: one streaming pass
over stop_times has to fold every trip in the country into shared profiles
without losing a single call. These tests build a tiny feed in the same on-disk
shape the downloader produces -- raw deflate streams of BOM-prefixed CRLF CSV --
and check what comes out the other end.
"""

from __future__ import annotations

import importlib
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import gtfs_fixture
import pytest
from conftest import PACKAGE
from gtfs_fixture import (
    STOP_TIMES,
    TRIPS,
    V4_CALENDAR_DATES,
    V4_STOPS,
    naive_departures,
    write_feed,
    zip_members,
)

gtfs = importlib.import_module(f"{PACKAGE}.gtfs")

IL = timezone(timedelta(hours=3))


@pytest.fixture
def built(tmp_path: Path):
    """An index built from the miniature feed."""
    return _build(tmp_path)


def _build(tmp_path: Path, **members: str | None):
    """(נתיב, סטטיסטיקה) של אינדקס מהפיד הקטן, עם קבצים שהוחלפו."""
    files = write_feed(
        tmp_path, {f"{name}.txt": text for name, text in members.items()}
    )
    db = tmp_path / "gtfs.sqlite"
    return db, gtfs.build_index(files, db, "v1")


def _departures(db) -> list[tuple[int, int, int, int]]:
    """כל (תחנה, קו, הגעה, רצף) שהאינדקס יודע, כמו שהקורא הנאיבי מחזיר."""
    connection = gtfs.connect(db)
    try:
        return sorted(
            tuple(row)
            for row in connection.execute(
                "SELECT s.stop_code, t.route_id, t.start_sec + s.arr, s.seq"
                " FROM trips t JOIN profile_stops s USING (profile_id)"
            )
        )
    finally:
        connection.close()


# --- what the build produces ------------------------------------------------


def test_the_build_reports_what_it_indexed(built):
    _, stats = built
    assert stats["routes"] == 3
    assert stats["stops"] == 4
    assert stats["stop_times_scanned"] == 10
    assert stats["trips"] == 5
    assert stats["profiles"] == 5
    assert stats["profile_stops"] == 10
    assert stats["split_trips"] == stats["invalid_trips"] == 0
    assert stats["dropped_rows"] == 0
    assert stats["calendar"] == 2
    assert stats["db_bytes"] > 0


def test_the_build_leaves_nothing_but_the_index(built):
    db, _ = built
    assert [p.name for p in db.parent.iterdir() if not p.name.endswith(".deflate")] == [
        "gtfs.sqlite"
    ]
    # בלי עמודים ריקים אין צורך ב-VACUUM.
    connection = gtfs.connect(db)
    assert connection.execute("PRAGMA freelist_count").fetchone()[0] == 0
    connection.close()


def test_stops_keep_their_name_and_city(built):
    db, _ = built
    connection = gtfs.connect(db)
    stop = gtfs.get_stop(connection, 35962)
    assert stop is not None
    assert stop.name == "הקוממיות"
    assert stop.city == "בת ים"
    assert stop.lat == pytest.approx(32.01)


def test_a_stop_without_a_city_still_indexes(built):
    db, _ = built
    stop = gtfs.get_stop(gtfs.connect(db), 99999)
    assert stop is not None and stop.city is None


def test_an_unknown_stop_code_is_none(built):
    assert gtfs.get_stop(gtfs.connect(built[0]), 12345) is None


def test_the_feed_version_is_recorded_so_it_is_not_rebuilt(built):
    assert gtfs.stored_version(gtfs.connect(built[0])) == "v1"


# --- patterns ---------------------------------------------------------------


def test_a_route_pattern_is_the_ordered_stop_list(built):
    db, _ = built
    stops = gtfs.route_stops(gtfs.connect(db), 34447)

    assert [s.stop.code for s in stops] == [35962, 36307, 21023]
    assert [s.sequence for s in stops] == [1, 2, 3]


def test_pattern_offsets_are_measured_from_the_start_of_the_run(built):
    """This is what lets the card show times for the vehicle being tracked."""
    stops = gtfs.route_stops(gtfs.connect(built[0]), 34447)
    assert [s.offset_seconds for s in stops] == [0, 8 * 60, 22 * 60]


def test_every_route_gets_a_pattern_including_the_realtime_ones(built):
    db, _ = built
    connection = gtfs.connect(db)
    assert len(gtfs.route_stops(connection, 960)) == 2
    assert len(gtfs.route_stops(connection, 34448)) == 2


def test_the_lines_at_a_stop_come_from_the_patterns(built):
    db, _ = built
    routes = gtfs.routes_at_stop(gtfs.connect(db), 35962)

    assert {r.route_id for r in routes} == {34447, 34448, 960}
    tram = next(r for r in routes if r.route_id == 34447)
    assert tram.agency == "תבל"
    assert tram.route_type == "0"
    assert tram.destination == "בת ים הקוממיות"  # from trip_headsign
    assert tram.as_dict()["has_realtime"] is False


# --- timetables -------------------------------------------------------------


def test_every_stop_has_every_mode_in_its_timetable(built):
    """שורש הבעיה: פעם נשמרו אוטובוסים רק לתחנות שהבנייה ידעה עליהן."""
    db, _ = built
    assert _departures(db) == naive_departures(STOP_TIMES)
    noon = datetime(2026, 8, 30, 11, 30, tzinfo=IL)
    for code in (21023, 35962):
        assert "3" in {a.route_type for a in _arrivals(db, code, noon, 2)}


SAME_AS_BUS_A = "bus-b,13:05:00,13:05:00,3,1,0,1\nbus-b,13:15:00,13:15:00,1,2,0,0\n"
BUS_B = "bus-b,12:45:00,12:45:00,3,1,0,1\n"


def test_trips_with_the_same_stops_and_gaps_share_a_profile(tmp_path: Path):
    stop_times = STOP_TIMES.replace(BUS_B, SAME_AS_BUS_A)
    db, stats = _build(tmp_path, stop_times=stop_times)
    assert (stats["trips"], stats["profiles"]) == (5, 4)
    assert _departures(db) == naive_departures(stop_times)


@pytest.mark.parametrize(
    ("was", "now"),
    [
        ("13:15:00,13:15:00,1,2,0,0", "13:15:01,13:15:01,1,2,0,0"),  # שנייה
        ("13:15:00,13:15:00,1,2,0,0", "13:15:00,13:16:00,1,2,0,0"),  # המתנה
        ("13:15:00,13:15:00,1,2,0,0", "13:15:00,13:15:00,2,2,0,0"),  # תחנה
        ("13:15:00,13:15:00,1,2,0,0", "13:15:00,13:15:00,1,3,0,0"),  # רצף
        ("13:15:00,13:15:00,1,2,0,0", "13:15:00,13:15:00,1,2,1,0"),  # העלאה
        ("13:15:00,13:15:00,1,2,0,0", "13:15:00,13:15:00,1,2,0,1"),  # הורדה
        ("13:15:00,13:15:00,1,2,0,0", "13:04:00,13:04:00,1,2,0,0"),  # הפרש שלילי
        ("13:15:00,13:15:00,1,2,0,0", "13:04:59,13:04:59,1,2,0,0"),  # ‎-1 ולא NULL
    ],
)
def test_any_difference_makes_another_profile(tmp_path: Path, was: str, now: str):
    stop_times = STOP_TIMES.replace(BUS_B, SAME_AS_BUS_A.replace(was, now))
    assert now in stop_times
    db, stats = _build(tmp_path, stop_times=stop_times)
    assert stats["profiles"] == 5
    assert _departures(db) == naive_departures(stop_times)


@pytest.mark.parametrize(
    ("first", "second", "profiles"),
    [("0", "", 5), ("", "-3", 4), ("700", "701", 5), ("700", "700.2", 4)],
)
def test_a_missing_distance_is_not_a_distance_of_zero(
    tmp_path: Path, first: str, second: str, profiles: int
):
    rows = STOP_TIMES.replace(BUS_B, SAME_AS_BUS_A).strip().split("\n")
    out = [rows[0] + ",shape_dist_traveled"]
    for row in rows[1:]:
        dist = first if row.startswith("bus-a") else second
        out.append(f"{row},{dist if row.startswith('bus') else ''}")
    _, stats = _build(tmp_path, stop_times="\n".join(out) + "\n")
    assert stats["profiles"] == profiles


def test_a_loop_calls_twice_at_the_same_stop(tmp_path: Path):
    stop_times = STOP_TIMES.replace(
        BUS_B,
        "bus-b,12:45:00,12:45:00,3,1,0,1\nbus-b,12:50:00,12:50:00,1,2,0,0\n"
        "bus-b,12:55:00,12:55:00,3,3,0,0\n",
    )
    db, _ = _build(tmp_path, stop_times=stop_times)
    noon = datetime(2026, 8, 30, 12, 40, tzinfo=IL)
    rows = [a for a in _arrivals(db, 21023, noon, 1) if a.line_name == "36"]
    assert [(a.eta.strftime("%H:%M"), a.stop_seq) for a in rows] == [
        ("12:45", 1),
        ("12:55", 3),
    ]
    assert rows[0].trip_idx == rows[1].trip_idx


def test_a_trip_split_across_the_file_is_one_trip(tmp_path: Path):
    """התקן לא מחייב שהשורות של נסיעה יהיו רצופות."""
    body = STOP_TIMES.replace("tram-a,12:22:00,12:22:00,3,3,1,0\n", "")
    stop_times = body + "tram-a,12:22:00,12:22:00,3,3,1,0\n"
    db, stats = _build(tmp_path, stop_times=stop_times)

    assert (stats["split_trips"], stats["trips"]) == (1, 5)
    assert stats["invalid_trips"] == 0
    assert _departures(db) == naive_departures(STOP_TIMES)
    noon = datetime(2026, 8, 30, 12, 0, tzinfo=IL)
    [tram] = [a for a in _arrivals(db, 21023, noon, 1) if a.line_name == "1"]
    assert (tram.origin.strftime("%H:%M"), tram.dest_code) == ("12:00", 21023)
    connection = gtfs.connect(db)
    profile = gtfs.trip_profiles(connection, [tram.trip_idx])[tram.trip_idx]
    assert list(profile.seqs) == [1, 2, 3]
    # חצאי הפרופילים לא נשארים מאחור.
    assert connection.execute("SELECT COUNT(*) FROM profiles").fetchone()[0] == 5
    connection.close()


def test_a_split_trip_counts_its_bad_rows_once(tmp_path: Path):
    stop_times = STOP_TIMES + (
        "tram-a,12:25:00,12:25:00,777,4,1,0\ntram-a,12:26:00,12:26:00,1,5,1,0\n"
    )
    _, stats = _build(tmp_path, stop_times=stop_times)
    assert (stats["split_trips"], stats["dropped_rows"]) == (1, 1)


def test_too_many_split_trips_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """פיד שממוין לפי תחנה: נעצרים לפני שממלאים את הדיסק, והאינדקס הקודם נשאר."""
    db, _ = _build(tmp_path)
    monkeypatch.setattr(gtfs, "_MAX_SPLIT_TRIPS", 1)
    head, *rows = STOP_TIMES.strip().split("\n")
    rows.sort(key=lambda row: row.split(",")[3])
    with pytest.raises(gtfs.GtfsError, match="grouped"):
        _build(tmp_path, stop_times="\n".join([head, *rows]) + "\n")
    assert _departures(db) == naive_departures(STOP_TIMES)
    assert not gtfs.staged_path(db).exists()
    assert not gtfs.staging_path(db).exists()


def test_far_more_runs_than_trips_stop_the_scan_early(tmp_path: Path):
    rows = "".join(f"x{i},12:00:00,12:00:00,1,1,0,0\n" for i in range(1100))
    with pytest.raises(gtfs.GtfsError, match="grouped"):
        _build(tmp_path, stop_times=STOP_TIMES + rows)


def test_rows_that_cannot_be_used_are_dropped_and_counted(tmp_path: Path):
    stop_times = STOP_TIMES + (
        "bus-c,13:00:00,13:00:00,777,1,0,0\n"  # תחנה לא מוכרת
        "bus-c,,,1,2,0,0\n"  # בלי זמן
        "bus-c,13:10:00\n"  # שורה קטועה
        "ghost,13:00:00,13:00:00,1,1,0,0\n"  # נסיעה שלא ב-trips.txt
    )
    trips = TRIPS + "960,1,bus-c,יעד,0,2,1\n"
    db, stats = _build(tmp_path, stop_times=stop_times, trips=trips)
    assert stats["dropped_rows"] == 3
    assert stats["trips"] == 5
    assert _departures(db) == naive_departures(STOP_TIMES)


def test_a_quoted_field_with_a_comma_does_not_shift_the_columns(tmp_path: Path):
    head, *rows = STOP_TIMES.strip().split("\n")
    quoted = [head.replace("stop_sequence,", "stop_sequence,stop_headsign,")]
    for row in rows:
        parts = row.split(",")
        quoted.append(",".join([*parts[:5], '"מרכז, העיר"', *parts[5:]]))
    db, _ = _build(tmp_path, stop_times="\n".join(quoted) + "\n")
    assert _departures(db) == naive_departures(STOP_TIMES)


def test_a_time_without_a_leading_zero_is_read(tmp_path: Path):
    stop_times = STOP_TIMES.replace("12:45:00,12:45:00", "8:45:00,8:45:00")
    db, stats = _build(tmp_path, stop_times=stop_times)
    assert stats["dropped_rows"] == 0
    assert _departures(db) == naive_departures(stop_times)


@pytest.mark.parametrize(
    ("member", "text", "message"),
    [
        ("stops", "stop_id,stop_code\n", "stops"),
        ("routes", "route_id,agency_id\n", "routes"),
        ("trips", "route_id,service_id,trip_id\n", "trips"),
        ("stop_times", STOP_TIMES.split("\n")[0] + "\n", "trips"),
        ("stop_times", "trip_id,arrival_time\n", "lacks a column"),
        ("stop_times", "", "lacks a column"),
    ],
)
def test_an_empty_feed_never_replaces_a_working_index(
    tmp_path: Path, member: str, text: str, message: str
):
    db, _ = _build(tmp_path)
    with pytest.raises(gtfs.GtfsError, match=message):
        _build(tmp_path, **{member: text})
    assert gtfs.stored_version(gtfs.connect(db)) == "v1"
    assert not gtfs.staged_path(db).exists()


def test_a_damaged_member_is_caught_by_its_checksum(tmp_path: Path):
    files = write_feed(tmp_path)
    members = {
        name: gtfs.ZipMember(name, packed, size, 0, crc)
        for name, (packed, size, crc) in zip_members(files).items()
    }
    db = tmp_path / "gtfs.sqlite"
    gtfs.build_index(files, db, "v1", members)
    members["stops.txt"] = replace(members["stops.txt"], crc32=1)
    with pytest.raises(gtfs.GtfsError, match=r"stops\.txt failed its checksum"):
        gtfs.build_index(files, db, "v2", members)
    assert gtfs.stored_version(gtfs.connect(db)) == "v1"


def test_a_cancelled_build_leaves_nothing_behind(tmp_path: Path):
    files = write_feed(tmp_path)
    db = tmp_path / "gtfs.sqlite"
    seen: list[int] = []

    def cancelled() -> bool:
        seen.append(1)
        return len(seen) > 5

    with pytest.raises(gtfs.BuildCancelledError):
        gtfs.stage_index(files, db, "v1", cancelled=cancelled)
    assert [p for p in tmp_path.iterdir() if p.suffix != ".deflate"] == []


def test_a_crash_mid_build_leaves_nothing_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(
        gtfs._Build, "_verify", lambda self: (_ for _ in ()).throw(SystemExit)
    )
    with pytest.raises(SystemExit):
        gtfs.stage_index(write_feed(tmp_path), tmp_path / "gtfs.sqlite", "v1")
    assert [p for p in tmp_path.iterdir() if p.suffix != ".deflate"] == []


# --- opening, and the query plans -------------------------------------------


@pytest.mark.parametrize("immutable", [True, False])
def test_opening_a_missing_index_does_not_create_one(tmp_path: Path, immutable: bool):
    missing = tmp_path / "none.sqlite"
    with pytest.raises(sqlite3.Error):
        gtfs.connect(missing, immutable)
    assert not missing.exists()


def test_an_awkward_path_opens(built, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db, _ = built
    odd = tmp_path / "a #1 100%" / "gtfs.sqlite"
    odd.parent.mkdir()
    odd.write_bytes(db.read_bytes())
    assert gtfs.connect(odd, immutable=True).schema == gtfs.SCHEMA_VERSION
    monkeypatch.chdir(odd.parent)
    assert gtfs.connect(Path("gtfs.sqlite")).schema == gtfs.SCHEMA_VERSION


def test_no_query_scans_a_big_table(built):
    """סריקה של trips או profile_stops הייתה עולה מאות אלפי שורות בכל רענון."""
    # הסטטיסטיקה של הפיד האמיתי: על חמש נסיעות סריקה היא באמת הזולה ביותר.
    writable = sqlite3.connect(built[0])
    for table, stat in (
        ("trips", "437713 62 1 1"),
        ("profiles", "7106"),
        ("profile_stops", "236796 8 1 1 1 1 1"),
        ("routes", "7789"),
        ("stops", "35414"),
    ):
        writable.execute("DELETE FROM sqlite_stat1 WHERE tbl = ?", (table,))
        index = {
            "trips": "idx_trips_profile",
            "profile_stops": "idx_profile_stops_stop",
        }.get(table)
        writable.execute(
            "INSERT INTO sqlite_stat1 VALUES (?,?,?)", (table, index, stat)
        )
    writable.commit()
    writable.close()
    connection = gtfs.connect(built[0])
    statements: list[str] = []
    connection.set_trace_callback(statements.append)
    noon = datetime(2026, 8, 30, 12, 0, tzinfo=IL)
    found = gtfs.scheduled_arrivals(connection, 35962, noon, noon + timedelta(hours=1))
    gtfs.next_scheduled(connection, 35962, noon, noon + timedelta(hours=1))
    gtfs.trip_profiles(connection, [a.trip_idx for a in found])
    gtfs.routes_at_stop(connection, 35962)
    gtfs.route_stops(connection, 960)
    gtfs.route_shape(connection, 960)
    connection.set_trace_callback(None)
    assert len(statements) >= 6
    for sql in statements:
        plan = [row[3] for row in connection.execute(f"EXPLAIN QUERY PLAN {sql}")]
        assert not [step for step in plan if step.startswith("SCAN")], (sql, plan)
    board = next(sql for sql in statements if "start_sec BETWEEN" in sql)
    plan = [row[3] for row in connection.execute(f"EXPLAIN QUERY PLAN {board}")]
    assert "COVERING INDEX idx_profile_stops_stop" in plan[0]


def test_every_platform_of_a_terminal_gets_its_timetable(tmp_path: Path):
    """במסוף כל רציף הוא stop_id נפרד עם אותו קוד; פעם נכנס רק אחד מהם."""
    platform = "5,21023,ת. רכבת השלום,רציף: 2,32.07,34.79,0,,21023\n"
    files = write_feed(
        tmp_path,
        {
            "stops.txt": gtfs_fixture.STOPS + platform,
            "stop_times.txt": STOP_TIMES.replace(
                "bus-b,12:45:00,12:45:00,3,", "bus-b,12:45:00,12:45:00,5,"
            ),
        },
    )
    db = tmp_path / "gtfs.sqlite"
    gtfs.build_index(files, db, "v1")
    times = [
        arrival
        for code, route, arrival, _seq in _departures(db)
        if (code, route) == (21023, 960)
    ]

    assert times == [12 * 3600 + 5 * 60, 12 * 3600 + 45 * 60]


def _arrivals(db, code, start, hours):
    return gtfs.scheduled_arrivals(
        gtfs.connect(db), code, start, start + timedelta(hours=hours)
    )


def test_departures_are_returned_as_arrivals_the_card_understands(built):
    db, _ = built
    noon = datetime(2026, 8, 30, 11, 30, tzinfo=IL)  # a Sunday
    arrivals = _arrivals(db, 35962, noon, 2)

    assert [(a.eta.strftime("%H:%M"), a.line_name) for a in arrivals] == [
        ("12:00", "1"),
        ("12:15", "36"),
        ("12:30", "1"),
    ]
    first = arrivals[0]
    assert first.is_realtime is False
    assert first.line_name == "1"
    assert first.route_type == "0"
    assert first.operator == "תבל"
    assert first.destination == "בת ים הקוממיות"
    # The timetable is its own schedule, and knows where the trip set out from.
    assert first.scheduled == first.eta
    assert first.origin.strftime("%H:%M") == "12:00"
    assert first.dest_code == 21023
    assert first.operator_id == "25"


def test_a_trip_past_midnight_belongs_to_the_previous_service_day(built):
    """tram-c leaves at 25:10, which is 01:10 the next morning."""
    db, _ = built
    arrivals = _arrivals(db, 36307, datetime(2026, 8, 31, 1, 0, tzinfo=IL), 1)

    assert len(arrivals) == 1
    assert arrivals[0].eta.strftime("%Y-%m-%d %H:%M") == "2026-08-31 01:10"


def test_nothing_runs_on_a_day_the_calendar_excludes(built):
    """Service 1 is Sunday to Thursday, so Saturday is empty."""
    db, _ = built
    assert _arrivals(db, 35962, datetime(2026, 9, 5, 11, 30, tzinfo=IL), 3) == []


def test_every_line_at_a_stop_is_listed_even_if_its_sample_trip_skips_it(
    tmp_path: Path,
):
    """נסיעת הדוגמה של קו מדלגת על התחנה, אבל נסיעה אחרת שלו עוצרת בה."""
    # tram-a, the sample trip of 34447, now ends before 21023; tram-b runs on
    # to it. Only the timetable knows, so the list has to come from there too.
    stop_times = STOP_TIMES.replace("tram-a,12:22:00,12:22:00,3,3,1,0\n", "").replace(
        "tram-b,12:38:00,12:38:00,2,2,0,0\n",
        "tram-b,12:38:00,12:38:00,2,2,0,0\ntram-b,12:52:00,12:52:00,3,3,1,0\n",
    )
    files = write_feed(tmp_path, {"stop_times.txt": stop_times})
    db = tmp_path / "gtfs.sqlite"
    stats = gtfs.build_index(files, db, "v1")

    assert stats["invalid_trips"] == 0
    assert gtfs.route_stops(gtfs.connect(db), 34447)[-1].stop.code == 36307
    routes = gtfs.routes_at_stop(gtfs.connect(db), 21023)
    assert 34447 in {r.route_id for r in routes}


def test_the_pattern_of_a_route_is_its_most_common_one(tmp_path: Path):
    """נסיעה ראשונה חריגה (רק שתי תחנות) לא קובעת את הקו."""
    stop_times = STOP_TIMES.replace("tram-a,12:22:00,12:22:00,3,3,1,0\n", "")
    trips = TRIPS
    for name in ("tram-d", "tram-e", "tram-f"):
        stop_times += (
            f"{name},13:00:00,13:00:00,1,1,0,1\n{name},13:08:00,13:08:00,2,2,0,0\n"
            f"{name},13:22:00,13:22:00,3,3,1,0\n"
        )
        trips += f"34447,1,{name},בת ים_הקוממיות,0,1,1\n"
    db, _ = _build(tmp_path, stop_times=stop_times, trips=trips)
    stops = gtfs.route_stops(gtfs.connect(db), 34447)
    assert [s.stop.code for s in stops] == [35962, 36307, 21023]


def test_a_broken_pattern_loses_to_a_valid_one(tmp_path: Path):
    broken = "".join(
        f"bus-{n},14:00:00,14:00:00,3,5,0,1\nbus-{n},14:10:00,14:10:00,1,5,0,0\n"
        for n in "xyz"
    )
    trips = TRIPS + "".join(f"960,1,bus-{n},יעד,0,2,1\n" for n in "xyz")
    db, stats = _build(tmp_path, stop_times=STOP_TIMES + broken, trips=trips)
    assert stats["invalid_trips"] == 3
    stops = gtfs.route_stops(gtfs.connect(db), 960)
    assert [s.sequence for s in stops] == [1, 2]


# --- trip origin and destination --------------------------------------------


def _trips(db):
    connection = gtfs.connect(db)
    return [
        (row["origin"], row["dest_code"])
        for row in connection.execute(
            "SELECT t.start_sec + p.origin_off AS origin, p.dest_code"
            " FROM trips t JOIN profiles p USING (profile_id) ORDER BY 1, 2"
        )
    ]


def test_each_trip_records_where_it_set_out_and_ended(built):
    db, stats = built
    assert _trips(db) == [
        (12 * 3600, 21023),
        (12 * 3600 + 300, 35962),
        (12 * 3600 + 1800, 36307),
        (12 * 3600 + 2700, 21023),
        (25 * 3600 + 600, 35962),
    ]
    assert stats["invalid_trips"] == 0


def test_a_trip_stored_out_of_stop_order_is_sorted(tmp_path: Path):
    """91 נסיעות בפיד של 28.11.2026 כתובות כך, ואיבדו פעם מוצא ויעד."""
    shuffled = STOP_TIMES.replace(
        "tram-a,12:00:00,12:00:00,1,1,0,1\ntram-a,12:08:00,12:08:00,2,2,0,0\n",
        "tram-a,12:08:00,12:08:00,2,2,0,0\ntram-a,12:00:00,12:00:00,1,1,0,1\n",
    )
    db, stats = _build(tmp_path, stop_times=shuffled)
    assert stats["invalid_trips"] == 0
    assert (12 * 3600, 21023) in _trips(db)
    assert _departures(db) == naive_departures(STOP_TIMES)


@pytest.mark.parametrize("seq", ["1", "junk"])
def test_a_broken_stop_sequence_gets_no_origin(tmp_path: Path, seq: str):
    """רצף כפול או לא קריא לא יכול להעיד על המוצא, אבל הזמנים עצמם נכונים."""
    broken = STOP_TIMES.replace(
        "tram-a,12:08:00,12:08:00,2,2,0,0", f"tram-a,12:08:00,12:08:00,2,{seq},0,0"
    )
    db, stats = _build(tmp_path, stop_times=broken)

    assert stats["invalid_trips"] == 1
    assert (None, None) in _trips(db)
    noon = datetime(2026, 8, 30, 11, 30, tzinfo=IL)
    row = _arrivals(db, 36307, noon, 2)[0]
    assert (row.eta.strftime("%H:%M"), row.origin) == ("12:08", None)
    assert gtfs.trip_profiles(gtfs.connect(db), [row.trip_idx]) == {}


def test_the_build_records_its_coverage_and_latest_time(built):
    connection = gtfs.connect(built[0])
    assert gtfs.stored_coverage_end(connection).isoformat() == "2026-12-31"
    assert gtfs.stored_max_sec(connection) == 25 * 3600 + 1200


# --- the Ministry's v4 format -----------------------------------------------

V4_TRIPS = TRIPS.replace(",1,tram-", ",20260830,tram-").replace(
    ",1,bus-", ",20260830,bus-"
)
# עמודה נוספת באמצע, כמו בפורמט החדש: המיקומים נקראים מהכותרת.
V4_STOP_TIMES = (
    "\n".join(
        [
            "trip_id,arrival_time,departure_time,stop_id,stop_sequence,stop_headsign,"
            "pickup_type,drop_off_type"
        ]
        + [
            ",".join([*row.split(",")[:5], "", *row.split(",")[5:]])
            for row in STOP_TIMES.strip().splitlines()[1:]
        ]
    )
    + "\n"
)


@pytest.fixture
def built_v4(tmp_path: Path):
    files = write_feed(
        tmp_path,
        {
            "calendar.txt": None,
            "calendar_dates.txt": V4_CALENDAR_DATES,
            "stops.txt": V4_STOPS,
            "trips.txt": V4_TRIPS,
            "stop_times.txt": V4_STOP_TIMES,
        },
    )
    db = tmp_path / "gtfs.sqlite"
    return db, gtfs.build_index(files, db, "v4")


def test_a_v4_feed_builds_from_calendar_dates_alone(built_v4):
    db, stats = built_v4
    assert stats["calendar"] == 0
    assert stats["calendar_dates"] == 2
    noon = datetime(2026, 8, 30, 11, 30, tzinfo=IL)
    assert [a.eta.strftime("%H:%M") for a in _arrivals(db, 35962, noon, 2)] == [
        "12:00",
        "12:15",
        "12:30",
    ]
    # Service 20260830 does not run on the 31st.
    monday = datetime(2026, 8, 31, 11, 30, tzinfo=IL)
    assert _arrivals(db, 35962, monday, 2) == []


def test_a_v4_feed_keeps_city_and_street_from_english_labels(built_v4):
    stop = gtfs.get_stop(gtfs.connect(built_v4[0]), 35962)
    assert (stop.city, stop.street) == ("בת ים", "אנה פרנק")


def test_a_v4_feed_records_coverage_from_its_exceptions(built_v4):
    assert gtfs.stored_coverage_end(gtfs.connect(built_v4[0])).isoformat() == (
        "2026-08-31"
    )


def test_a_feed_without_any_calendar_is_an_error(tmp_path: Path):
    files = write_feed(tmp_path, {"calendar.txt": None})
    with pytest.raises(gtfs.GtfsError):
        gtfs.build_index(files, tmp_path / "gtfs.sqlite", "v1")


# --- search -----------------------------------------------------------------


def test_search_matches_a_stop_code_exactly(built):
    results = gtfs.search_stops(gtfs.connect(built[0]), "35962")
    assert [s.code for s in results] == [35962]


def test_search_matches_a_name_substring(built):
    results = gtfs.search_stops(gtfs.connect(built[0]), "קוממיות")
    assert [s.code for s in results] == [35962]


def test_search_matches_a_city(built):
    results = gtfs.search_stops(gtfs.connect(built[0]), "פתח תקווה")
    assert [s.code for s in results] == [36307]


def test_search_prefers_stops_whose_name_starts_with_the_query(built):
    db, _ = built
    connection = gtfs.connect(db)
    connection.close()
    writable = gtfs.sqlite3.connect(db)
    writable.execute(
        "INSERT INTO stops VALUES (5,'משהו קרית אריה','חיפה',32.8,35.0,'הרצל')"
    )
    writable.commit()
    writable.close()

    results = gtfs.search_stops(gtfs.connect(db), "קרית אריה")
    assert results[0].code == 36307  # the one that starts with it


def test_search_matches_a_street(built):
    """Stops are named for landmarks, so the road is its own way in."""
    results = gtfs.search_stops(gtfs.connect(built[0]), "אנה פרנק")
    assert [s.code for s in results] == [35962]
    assert results[0].street == "אנה פרנק"


def test_a_city_and_a_street_together_narrow_the_search(built):
    """Each word has to match something, so the pair is an AND."""
    connection = gtfs.connect(built[0])
    assert [s.code for s in gtfs.search_stops(connection, "בת ים אנה פרנק")] == [35962]
    # The same street name in the wrong city matches nothing.
    assert gtfs.search_stops(connection, "פתח תקווה אנה פרנק") == []


def test_words_match_in_any_order(built):
    connection = gtfs.connect(built[0])
    assert gtfs.search_stops(connection, "אנה פרנק בת ים") == gtfs.search_stops(
        connection, "בת ים אנה פרנק"
    )


def test_an_empty_search_returns_nothing(built):
    assert gtfs.search_stops(gtfs.connect(built[0]), "   ") == []


def test_search_respects_the_limit(built):
    results = gtfs.search_stops(gtfs.connect(built[0]), "ת", limit=1)
    assert len(results) <= 1


# --- rebuilding -------------------------------------------------------------


def test_rebuilding_replaces_the_previous_index(tmp_path: Path):
    files = write_feed(tmp_path)
    db = tmp_path / "gtfs.sqlite"

    gtfs.build_index(files, db, "v1")
    first = db.stat().st_ino
    gtfs.build_index(files, db, "v2")

    assert gtfs.stored_version(gtfs.connect(db)) == "v2"
    # A different file, not the old one rewritten: the build goes to a temp
    # path and is moved into place, so a reader never sees a half-built index.
    # (Identity rather than mtime -- this feed builds inside one clock tick.)
    assert db.stat().st_ino != first
    assert not (tmp_path / "gtfs.building").exists()
