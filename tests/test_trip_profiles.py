"""פרופיל הזמנים של נסיעה, כפי שנבנה מ-stop_times."""

from __future__ import annotations

import importlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import gtfs_fixture
from conftest import PACKAGE
from gtfs_fixture import write_feed
from legacy_fixture import write_legacy

gtfs = importlib.import_module(f"{PACKAGE}.gtfs")
estimate = importlib.import_module(f"{PACKAGE}.estimate")

IL = timezone(timedelta(hours=3))

# נסיעת אוטובוס עם trip_id בפורמט הישן, דרך שלוש תחנות, עם מרחקים.
JOURNEY = "25317845_041226"
TRIPS = gtfs_fixture.TRIPS + f"960,1,{JOURNEY},אור יהודה_מסוף,0,2,1\n"
HEADER = (
    "trip_id,arrival_time,departure_time,stop_id,stop_sequence,"
    "pickup_type,drop_off_type,shape_dist_traveled\n"
)


def _stop_times(rows: str, with_dist: bool = True) -> str:
    """ה-stop_times של ה-fixture, ועוד הנסיעה; עמודת המרחק ריקה בשורות הישנות."""
    base = gtfs_fixture.STOP_TIMES.split("\n", 1)[1]
    if not with_dist:
        return gtfs_fixture.STOP_TIMES + "".join(
            line.rsplit(",", 1)[0] + "\n" for line in rows.strip().split("\n")
        )
    old = "".join(f"{line},\n" for line in base.strip().split("\n"))
    return HEADER + old + rows


TRIP_ROWS = (
    f"{JOURNEY},12:00:00,12:00:00,3,1,0,1,0\n"
    f"{JOURNEY},12:06:00,12:08:00,2,2,0,0,1500.4\n"
    f"{JOURNEY},12:15:00,12:15:00,1,3,0,0,3000\n"
)


def _build(tmp_path: Path, stop_times: str):
    files = write_feed(tmp_path, {"trips.txt": TRIPS, "stop_times.txt": stop_times})
    db = tmp_path / "gtfs.sqlite"
    stats = gtfs.build_index(files, db, "v1")
    return gtfs.connect(db), stats


def _journey_idx(connection) -> int:
    return connection.execute(
        "SELECT trip_idx FROM trips WHERE journey_ref = 25317845"
    ).fetchone()["trip_idx"]


def test_a_trip_has_its_whole_profile(tmp_path: Path):
    connection, stats = _build(tmp_path, _stop_times(TRIP_ROWS))
    idx = _journey_idx(connection)
    profile = gtfs.trip_profiles(connection, [idx])[idx]

    assert list(profile.seqs) == [1, 2, 3]
    assert list(profile.dists) == [0, 1500, 3000]
    # ביחס לתחילת הנסיעה, כדי שכל הנסיעות על הפרופיל יחלקו אותו.
    assert list(profile.arrs) == [0, 360, 900]
    # עצירה 2 יוצאת שתי דקות אחרי שהגיעה.
    assert list(profile.deps) == [0, 480, 900]
    assert profile.dists_valid
    assert stats["profiles"] == 6


def test_two_trips_on_one_profile_share_the_object(tmp_path: Path):
    later = TRIP_ROWS.replace("12:", "13:").replace(JOURNEY, "tram-b")
    base = _stop_times(TRIP_ROWS + later)
    base = "\n".join(
        line
        for line in base.split("\n")
        if not line.startswith("tram-b") or ",13:" in line
    )
    connection, _ = _build(tmp_path, base)
    idxs = [r["trip_idx"] for r in connection.execute("SELECT trip_idx FROM trips")]
    found = gtfs.trip_profiles(connection, idxs)
    assert len(found) == 6
    assert len({id(profile) for profile in found.values()}) == 5


def test_a_bus_past_the_stop_is_estimated_the_same_on_the_whole_profile(
    tmp_path: Path,
):
    """הפרופיל פעם נגמר בתחנה המבוקשת. רכב שעבר אותה עדיין מזוהה ככזה."""
    connection, _ = _build(tmp_path, _stop_times(TRIP_ROWS))
    idx = _journey_idx(connection)
    profile = gtfs.trip_profiles(connection, [idx])[idx]
    start = 1_800_000_000
    target = estimate.Target(1, start, start)
    passed = estimate.Vehicle(start, start + 300, 2, 1200, None, None, "v", None)
    assert estimate.estimate(profile, target, passed, start + 300).status == "passed"
    last = estimate.Target(3, start + 900, start)
    on_way = estimate.estimate(profile, last, passed, start + 300)
    assert on_way.status == "ok" and on_way.by_dist


def test_without_shape_distances_the_profile_has_none(tmp_path: Path):
    connection, _ = _build(tmp_path, _stop_times(TRIP_ROWS, with_dist=False))
    idx = _journey_idx(connection)
    profile = gtfs.trip_profiles(connection, [idx])[idx]
    assert list(profile.dists) == [-1, -1, -1]
    assert not profile.dists_valid


def test_a_broken_sequence_gets_no_profile(tmp_path: Path):
    broken = TRIP_ROWS.replace(",2,0,0,1500.4", ",3,0,0,1500.4")
    connection, stats = _build(tmp_path, _stop_times(broken))
    idx = _journey_idx(connection)
    assert gtfs.trip_profiles(connection, [idx]) == {}
    assert stats["invalid_trips"] == 1


def test_the_timetable_row_carries_its_trip_and_place_in_it(tmp_path: Path):
    connection, _ = _build(tmp_path, _stop_times(TRIP_ROWS))
    start = datetime(2026, 9, 1, 12, 10, tzinfo=IL)  # יום שלישי
    rows = gtfs.departures_at(connection, 35962, start, start + timedelta(minutes=10))
    [row] = [r for r in rows if r.journey_ref == 25317845]
    assert (row.seq, row.trip_idx) == (3, _journey_idx(connection))
    arrival = gtfs.scheduled_arrivals(
        connection, 35962, start, start + timedelta(minutes=10)
    )
    [bus] = [a for a in arrival if a.journey_ref == 25317845]
    assert (bus.stop_seq, bus.trip_idx) == (3, row.trip_idx)


def test_a_schema_5_index_still_answers_every_query(tmp_path: Path):
    """בין השדרוג לבנייה הראשונה, ואולי ימים אם ההורדה נכשלת."""
    db = tmp_path / "gtfs.sqlite"
    write_legacy(db)
    connection = gtfs.connect(db)
    assert connection.schema == 5
    noon = datetime(2026, 9, 1, 11, 50, tzinfo=IL)
    [bus] = gtfs.scheduled_arrivals(connection, 21023, noon, noon + timedelta(hours=1))
    assert (bus.eta.strftime("%H:%M"), bus.journey_ref, bus.stop_seq) == (
        "12:00",
        123,
        1,
    )
    assert list(gtfs.trip_profiles(connection, [7])[7].seqs) == [1, 2]
    assert [s.stop.code for s in gtfs.route_stops(connection, 960)] == [21023, 35962]
    assert [r.route_id for r in gtfs.routes_at_stop(connection, 35962)] == [960]
    assert gtfs.route_shape(connection, 960) == [[32.072666, 34.79339], [32.01, 34.75]]
    assert gtfs.legacy_stop_codes(connection) == frozenset({21023})


def test_an_index_without_the_table_has_no_profiles(tmp_path: Path):
    db = tmp_path / "gtfs.sqlite"
    write_legacy(db)
    raw = gtfs.sqlite3.connect(db)
    raw.execute("DROP TABLE trip_profiles")
    raw.commit()
    raw.close()
    assert gtfs.trip_profiles(gtfs.connect(db), [1, 2]) == {}
    assert gtfs.trip_profiles(gtfs.connect(db), []) == {}
