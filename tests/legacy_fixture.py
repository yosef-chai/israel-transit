"""אינדקס מסכמה 5, כפי שגרסה 1.7 בנתה אותו: לוח זמנים רק לחלק מהתחנות."""

from __future__ import annotations

import sqlite3
from array import array
from pathlib import Path

SCHEMA = """
CREATE TABLE stops (
    code INTEGER PRIMARY KEY, name TEXT NOT NULL, city TEXT,
    lat REAL, lon REAL, street TEXT
);
CREATE TABLE routes (
    route_id INTEGER PRIMARY KEY, short_name TEXT, long_name TEXT,
    agency TEXT, route_type TEXT, headsign TEXT, shape_id TEXT, agency_id TEXT
);
CREATE TABLE patterns (
    route_id INTEGER NOT NULL, seq INTEGER NOT NULL,
    stop_code INTEGER NOT NULL, offset_sec INTEGER NOT NULL
);
CREATE TABLE departures (
    stop_code INTEGER NOT NULL, route_id INTEGER NOT NULL,
    service_id INTEGER NOT NULL, arrival_sec INTEGER NOT NULL,
    trip_idx INTEGER NOT NULL, seq INTEGER
);
CREATE TABLE trips (
    trip_idx INTEGER PRIMARY KEY, origin_sec INTEGER, dest_code INTEGER,
    journey_ref INTEGER
);
CREATE TABLE trip_profiles (
    trip_idx INTEGER PRIMARY KEY, seqs BLOB NOT NULL, dists BLOB NOT NULL,
    arrs BLOB NOT NULL, deps BLOB
);
CREATE TABLE calendar (
    service_id INTEGER PRIMARY KEY, days INTEGER NOT NULL,
    start_date INTEGER NOT NULL, end_date INTEGER NOT NULL
);
CREATE TABLE calendar_dates (
    service_id INTEGER NOT NULL, date INTEGER NOT NULL,
    exception_type INTEGER NOT NULL
);
CREATE TABLE stop_routes (
    stop_code INTEGER NOT NULL, route_id INTEGER NOT NULL,
    PRIMARY KEY (stop_code, route_id)
) WITHOUT ROWID;
CREATE TABLE shapes (shape_id TEXT PRIMARY KEY, points BLOB);
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
"""


def _ints(*values: int) -> bytes:
    return array("i", values).tobytes()


def write_legacy(path: Path, version: str = "v1", schema: int = 5) -> None:
    """קו 960 מ-21023 ל-35962, ולוח זמנים ל-21023 בלבד."""
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.executescript(SCHEMA)
    connection.executemany(
        "INSERT INTO stops VALUES (?,?,?,?,?,?)",
        [
            (21023, "ת. רכבת השלום", "תל אביב יפו", 32.072666, 34.79339, None),
            (35962, "הקוממיות", "בת ים", 32.01, 34.75, "אנה פרנק"),
        ],
    )
    connection.execute(
        "INSERT INTO routes VALUES (960,'36','א<->ב-1#','מטרופולין','3','','2','15')"
    )
    connection.executemany(
        "INSERT INTO patterns VALUES (960,?,?,?)", [(1, 21023, 0), (2, 35962, 600)]
    )
    connection.execute("INSERT INTO departures VALUES (21023,960,1,43200,7,1)")
    connection.execute("INSERT INTO trips VALUES (7,43200,35962,123)")
    connection.execute(
        "INSERT INTO trip_profiles VALUES (7,?,?,?,NULL)",
        (_ints(1, 2), _ints(0, 900), _ints(43200, 43800)),
    )
    connection.execute("INSERT INTO calendar VALUES (1,31,20260101,20301231)")
    connection.executemany(
        "INSERT INTO stop_routes VALUES (?,960)", [(21023,), (35962,)]
    )
    connection.execute(
        "INSERT INTO shapes VALUES ('2',?)",
        (_ints(32_072_666, 34_793_390, 32_010_000, 34_750_000),),
    )
    connection.executemany(
        "INSERT INTO meta VALUES (?,?)",
        [
            ("version", version),
            ("schema", str(schema)),
            ("built", "2026-11-27T02:19:43"),
            ("stops", "21023"),
            ("coverage_end", "20301231"),
            ("max_sec", "43200"),
        ],
    )
    connection.commit()
    connection.close()
