"""A miniature GTFS feed, in the exact on-disk shape the downloader produces.

Shared by the dependency-free index tests and the Home Assistant ones, so both
build a real index rather than asserting against mocks.
"""

from __future__ import annotations

import csv
import zlib
from io import StringIO
from pathlib import Path

# --- a miniature feed -------------------------------------------------------
# Two Dankal light rail routes (type 0, no real-time), one bus route (type 3,
# real-time), and a shared stop so the bus/light-rail split can be observed.

AGENCY = """agency_id,agency_name,agency_url,agency_timezone
25,תבל,http://example.com,Asia/Jerusalem
15,מטרופולין,http://example.com,Asia/Jerusalem
"""

ROUTES = """route_id,agency_id,route_short_name,route_long_name,route_desc,route_type,route_color
34447,25,1,תחנה מרכזית-פתח תקווה<->הקוממיות-בת ים-1#,79001-1-#,0,
34448,25,1,הקוממיות-בת ים<->תחנה מרכזית-פתח תקווה-2#,79001-2-#,0,
960,15,36,מסוף רדינג-תל אביב יפו<->מסוף אור יהודה-אור יהודה-1#,20036-1-0,3,
"""

TRIPS = """route_id,service_id,trip_id,trip_headsign,direction_id,shape_id,wheelchair_accessible
34447,1,tram-a,בת ים_הקוממיות,0,1,1
34447,1,tram-b,בת ים_הקוממיות,0,1,1
34448,1,tram-c,פתח תקווה_קרית אריה,1,3,1
960,1,bus-a,אור יהודה_מסוף,0,2,1
960,1,bus-b,אור יהודה_מסוף,0,2,1
"""

STOPS = """stop_id,stop_code,stop_name,stop_desc,stop_lat,stop_lon,location_type,parent_station,zone_id
1,35962,הקוממיות,רחוב: אנה פרנק עיר: בת ים רציף:  קומה: ,32.010000,34.750000,0,,35962
2,36307,קרית אריה,רחוב: ז'בוטינסקי עיר: פתח תקווה רציף:  קומה: ,32.100000,34.870000,0,,36307
3,21023,ת. רכבת השלום,רחוב: גבעת התחמושת עיר: תל אביב יפו רציף:  קומה: ,32.072666,34.793390,0,,21023
4,99999,ללא עיר,no city field at all,31.000000,35.000000,0,,99999
"""

CALENDAR = """service_id,sunday,monday,tuesday,wednesday,thursday,friday,saturday,start_date,end_date
1,1,1,1,1,1,0,0,20260101,20261231
2,0,0,0,0,0,0,1,20260101,20261231
"""

# trip_id,arrival_time,departure_time,stop_id,stop_sequence,pickup_type,drop_off_type
STOP_TIMES = """trip_id,arrival_time,departure_time,stop_id,stop_sequence,pickup_type,drop_off_type
tram-a,12:00:00,12:00:00,1,1,0,1
tram-a,12:08:00,12:08:00,2,2,0,0
tram-a,12:22:00,12:22:00,3,3,1,0
tram-b,12:30:00,12:30:00,1,1,0,1
tram-b,12:38:00,12:38:00,2,2,0,0
tram-c,25:10:00,25:10:00,2,1,0,1
tram-c,25:20:00,25:20:00,1,2,0,0
bus-a,12:05:00,12:05:00,3,1,0,1
bus-a,12:15:00,12:15:00,1,2,0,0
bus-b,12:45:00,12:45:00,3,1,0,1
"""

# Shape 3 is shape 1 run backwards. Shape 2 is out of sequence order, as the
# feed allows, and carries a (0, 0) point the build has to drop.
SHAPES = """shape_id,shape_pt_lat,shape_pt_lon,shape_pt_sequence
1,32.010000,34.750000,1
1,32.100000,34.870000,2
1,32.072666,34.793390,3
3,32.072666,34.793390,1
3,32.100000,34.870000,2
3,32.010000,34.750000,3
2,32.010000,34.750000,30
2,0,0,20
2,32.072666,34.793390,10
"""

# הפורמט החדש של משרד התחבורה (מסמך המפתחים v4): תוויות באנגלית ב-stop_desc,
# ו-calendar_dates במקום calendar, עם service_id שהוא התאריך.
V4_STOPS = """stop_id,stop_code,stop_name,stop_desc,stop_lat,stop_lon,zone_id,location_type,parent_station,stop_timezone,wheelchair_boarding,level_id,platform_code
1,35962,הקוממיות,Street: אנה פרנק City: בת ים Platform:  Floor:,32.010000,34.750000,35962,0,,Asia/Jerusalem,,,
2,36307,קרית אריה,Street: ז'בוטינסקי City: פתח תקווה Platform:  Floor:,32.100000,34.870000,36307,0,,Asia/Jerusalem,,,
3,21023,ת. רכבת השלום,Street: גבעת התחמושת City: תל אביב יפו Platform:  Floor:,32.072666,34.793390,21023,0,,Asia/Jerusalem,,,
4,99999,ללא עיר,,31.000000,35.000000,99999,0,,Asia/Jerusalem,,,
"""

V4_CALENDAR_DATES = """service_id,date,exception_type
20260830,20260830,1
20260831,20260831,1
"""

MEMBERS = {
    "agency.txt": AGENCY,
    "routes.txt": ROUTES,
    "trips.txt": TRIPS,
    "stops.txt": STOPS,
    "calendar.txt": CALENDAR,
    "stop_times.txt": STOP_TIMES,
    "shapes.txt": SHAPES,
}


def naive_departures(
    stop_times: str, trips: str = TRIPS, stops: str = STOPS
) -> list[tuple[int, int, int, int]]:
    """קורא נאיבי של הפיד: (קוד תחנה, קו, הגעה בשניות, רצף) לכל שורה תקינה."""
    codes = {
        row["stop_id"]: row["stop_code"] for row in csv.DictReader(StringIO(stops))
    }
    routes = {
        row["trip_id"]: int(row["route_id"]) for row in csv.DictReader(StringIO(trips))
    }
    found = []
    for row in csv.DictReader(StringIO(stop_times)):
        hours, minutes, seconds = row["arrival_time"].split(":")
        found.append(
            (
                int(codes[row["stop_id"]]),
                routes[row["trip_id"]],
                int(hours) * 3600 + int(minutes) * 60 + int(seconds),
                int(row["stop_sequence"]),
            )
        )
    return sorted(found)


def zip_members(files: dict[str, Path]) -> dict[str, tuple[int, int, int]]:
    """שם -> (גודל דחוס, גודל פרוס, CRC), כמו שמדריך ה-ZIP רושם."""
    sizes = {}
    for name, path in files.items():
        blob = path.read_bytes()
        raw = zlib.decompress(blob, -zlib.MAX_WBITS)
        sizes[name] = (len(blob), len(raw), zlib.crc32(raw))
    return sizes


def write_feed(
    directory: Path, members: dict[str, str | None] | None = None
) -> dict[str, Path]:
    """Write each member exactly as the downloader leaves it: raw deflate.

    ``members`` replaces some of them; None leaves one out of the feed.
    """
    files = {}
    for name, text in {**MEMBERS, **(members or {})}.items():
        if text is None:
            continue
        compressor = zlib.compressobj(wbits=-zlib.MAX_WBITS)
        payload = "﻿" + text.replace("\n", "\r\n")
        blob = compressor.compress(payload.encode("utf-8")) + compressor.flush()
        path = directory / f"{name}.deflate"
        path.write_bytes(blob)
        files[name] = path
    return files
