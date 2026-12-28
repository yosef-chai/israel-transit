"""אינדקס מקומי של לוח הזמנים (GTFS) של משרד התחבורה.

הפיד הוא ZIP של כ-170MB שנפרס לכ-1.2GB. השרת תומך ב-Range, ולכן מורידים רק את
הקבצים שנחוצים. ``stop_times.txt`` (16.5 מיליון שורות, 35 מיליון בפורמט v4) נקרא
בזרימה. כמעט כל הנסיעות חוזרות על אותו רצף תחנות ואותם הפרשי זמן, ולכן הרצף
נשמר פעם אחת כפרופיל (כ-7,000 לכל הארץ), וכל נסיעה היא שעת יציאה והפניה אליו.

כך האינדקס מכסה את כל התחנות בארץ בכמה עשרות MB, ותלוי רק בגרסת הפיד: תחנה
שמוסיפים היא שאילתה, ולא בנייה.

``route_id`` ב-GTFS הוא אותו מספר ש-curlbus מדווח כ-``line_id``, וכך הגעה חיה
מחוברת לקו שלה.
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import logging
import math
import os
import re
import sqlite3
import struct
import sys
import time as time_module
import zlib
from array import array
from collections.abc import AsyncIterator, Callable, Iterable, Iterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from email.utils import parsedate_to_datetime
from itertools import pairwise
from pathlib import Path
from typing import IO, Any, Final

import aiohttp

from .api import (
    ISRAEL_TZ,
    Arrival,
    IsraelTransitError,
    RouteInfo,
    RouteStop,
    Stop,
    line_sort_key,
)
from .const import GTFS_URL, USER_AGENT
from .estimate import Profile

_LOGGER = logging.getLogger(__name__)

# Members we read. The fare tables are never fetched.
MEMBERS: Final = (
    "agency.txt",
    "routes.txt",
    "trips.txt",
    "stops.txt",
    "stop_times.txt",
)

# הפורמט הישן מפרסם calendar.txt, והחדש (מסמך המפתחים v4) רק calendar_dates.txt.
# לפחות אחד מהם חובה.
CALENDAR_MEMBERS: Final = ("calendar.txt", "calendar_dates.txt")

# Read when the feed has them; a feed without them still builds.
OPTIONAL_MEMBERS: Final = (*CALENDAR_MEMBERS, "shapes.txt")

# Douglas-Peucker tolerance, in metres. Below what a card map can show.
_SHAPE_TOLERANCE_M: Final = 3.0
# Metres per microdegree of latitude.
_M_PER_MICRODEG: Final = 0.111_32

# stop_desc בפורמט הישן: "רחוב: בן יהודה 74 עיר: כפר סבא רציף:  קומה: ",
# ובחדש אותן תוויות באנגלית: "Street: … City: … Platform:  Floor:".
_CITY_RE: Final = re.compile(
    r"(?:עיר|City):\s*(.*?)\s*(?:רציף:|קומה:|Platform:|Floor:|$)"
)
_STREET_RE: Final = re.compile(
    r"(?:רחוב|Street):\s*(.*?)\s*(?:עיר:|רציף:|קומה:|City:|Platform:|Floor:|$)"
)

# שורות stop_times שנכתבות ל-SQLite בכל פעם, כדי שהבנייה לא תחזיק את כולן בזיכרון.
_BATCH_ROWS: Final = 50_000
# גג לשניות של יום שירות כשהאינדקס לא רשם אחד (GTFS מתיר זמנים מעבר ל-24:00).
_DEFAULT_MAX_SEC: Final = 48 * 3600
# מעבר לזה הערך בפיד משובש, והוא גם לא ייכנס למערכי int32.
_MAX_SECONDS: Final = 10 * 86_400
_MAX_INT32: Final = 2**31 - 1

_ZIP64_MARK: Final = 0xFFFFFFFF
# שיטת הדחיסה היחידה שהפריסה כאן יודעת לקרוא.
_DEFLATED: Final = 8

# Enough for "city street number"; past that the query is not a stop search.
_MAX_SEARCH_WORDS: Final = 4

# עולה בכל שינוי בטבלאות. אינדקס ישן ממשיך לענות עד שהחדש מוכן, אם השאילתות
# עוד יודעות לקרוא אותו.
SCHEMA_VERSION: Final = 6
MIN_READABLE_SCHEMA: Final = 2
# הסכמה הראשונה שבה לוח הזמנים שמור בפרופילים ומכסה את כל התחנות.
PROFILE_SCHEMA: Final = 6

_SCHEMA: Final = """
CREATE TABLE stops (
    code INTEGER PRIMARY KEY, name TEXT NOT NULL, city TEXT,
    lat REAL, lon REAL, street TEXT
);
CREATE TABLE routes (
    route_id INTEGER PRIMARY KEY, short_name TEXT, long_name TEXT,
    agency TEXT, route_type TEXT, headsign TEXT, shape_id TEXT, agency_id TEXT,
    profile_id INTEGER
);
CREATE TABLE profiles (
    profile_id INTEGER PRIMARY KEY, valid INTEGER NOT NULL,
    origin_off INTEGER, dest_code INTEGER
);
CREATE TABLE profile_stops (
    profile_id INTEGER NOT NULL, pos INTEGER NOT NULL, seq INTEGER NOT NULL,
    stop_code INTEGER NOT NULL, arr INTEGER NOT NULL, dep INTEGER NOT NULL,
    dist INTEGER NOT NULL, pickup INTEGER NOT NULL, drop_off INTEGER NOT NULL,
    PRIMARY KEY (profile_id, pos)
) WITHOUT ROWID;
CREATE TABLE trips (
    trip_idx INTEGER PRIMARY KEY, profile_id INTEGER NOT NULL,
    start_sec INTEGER NOT NULL, route_id INTEGER NOT NULL,
    service_id INTEGER NOT NULL, journey_ref INTEGER
);
CREATE TABLE calendar (
    service_id INTEGER PRIMARY KEY, days INTEGER NOT NULL,
    start_date INTEGER NOT NULL, end_date INTEGER NOT NULL
);
CREATE TABLE calendar_dates (
    service_id INTEGER NOT NULL, date INTEGER NOT NULL,
    exception_type INTEGER NOT NULL,
    PRIMARY KEY (service_id, date)
) WITHOUT ROWID;
CREATE TABLE stop_routes (
    stop_code INTEGER NOT NULL, route_id INTEGER NOT NULL,
    PRIMARY KEY (stop_code, route_id)
) WITHOUT ROWID;
CREATE TABLE shapes (shape_id TEXT PRIMARY KEY, points BLOB);
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
"""

# נוצרים אחרי כל ההכנסות: מהיר יותר, ועצים דחוסים.
_INDEXES: Final = """
CREATE INDEX idx_profile_stops_stop
    ON profile_stops (stop_code, profile_id, dep, arr, seq, pickup);
CREATE INDEX idx_trips_profile ON trips (profile_id, start_sec, service_id);
"""

# טבלאות העזר של הבנייה, בקובץ נפרד שנמחק. כך הקובץ הסופי נשאר בלי עמודים
# ריקים, ואין צורך ב-VACUUM.
_STAGING_SCHEMA: Final = """
CREATE TABLE stg.src (
    trip_id TEXT PRIMARY KEY, route_id INTEGER, service_id INTEGER, shape_id TEXT
) WITHOUT ROWID;
CREATE TABLE stg.runs (
    trip_idx INTEGER PRIMARY KEY, trip_id TEXT, profile_id INTEGER,
    start_sec INTEGER, journey_ref INTEGER
);
"""

# ponytail: מעל זה הפיד נדחה. אם משרד התחבורה יפסיק לקבץ את stop_times לפי
# נסיעה, צריך מיון חיצוני של הקובץ כולו.
_MAX_SPLIT_TRIPS: Final = 10_000

# מנת פריסה אחת. בין מנה למנה בודקים ביטול ומשחררים את ה-GIL.
_INFLATE_CHUNK: Final = 1 << 21
# sleep(0) לא משפר את תגובתיות ה-event loop; 2ms מקצרים את ההשהיה בחצי ויותר.
_YIELD_SECONDS: Final = 0.002
_MAX_MEMBER_BYTES: Final = 8 << 30
_MAX_DIRECTORY_BYTES: Final = 16 << 20

# sock_read תופס חיבור מת, ו-total תופס טפטוף שלא נגמר.
_DOWNLOAD_TIMEOUT: Final = aiohttp.ClientTimeout(
    total=7200, sock_connect=30, sock_read=60
)
_DOWNLOAD_ATTEMPTS: Final = 3
_DOWNLOAD_RETRY_DELAY: Final = 2.0
# פער שמרני בין Date ל-Last-Modified שהופך את התאריך ל-validator חזק (RFC 9110).
_STRONG_DATE_GAP: Final = timedelta(seconds=60)

_CONTENT_RANGE_RE: Final = re.compile(r"bytes (\d+)-(\d+)/(\d+)")

# code, name, city, lat, lon, street -- the stops row, in column order.
_StopRow = tuple[int, str, str | None, float | None, float | None, str | None]


class GtfsError(IsraelTransitError):
    """The feed could not be read or indexed."""


class FeedChangedError(GtfsError):
    """השרת הפסיק להגיש את הקובץ שההורדה התחילה ממנו."""


class BuildCancelledError(GtfsError):
    """הבנייה הופסקה כי HA נכבה או שהאינטגרציה הוסרה."""


@dataclass(frozen=True, slots=True)
class ZipMember:
    """One member of the remote archive."""

    name: str
    compress_size: int
    file_size: int
    header_offset: int
    crc32: int = 0
    method: int = _DEFLATED


@dataclass(frozen=True, slots=True)
class FeedVersion:
    """Identifies a published feed, so an unchanged one is not rebuilt."""

    etag: str | None
    last_modified: str | None
    size: int
    # מה לשלוח ב-If-Range, או None כשאין validator חזק.
    if_range: str | None = None

    @property
    def token(self) -> str:
        return f"{self.etag or ''}|{self.last_modified or ''}|{self.size}"


# ---------------------------------------------------------------------------
# Reading the remote archive
# ---------------------------------------------------------------------------


def parse_central_directory(tail: bytes, directory: bytes) -> dict[str, ZipMember]:
    """Parse ZIP central directory records.

    The Ministry streams the archive, so every entry carries a ZIP64 extra field
    with the real sizes even though the archive itself is well under 4 GB. The
    base fields then read as 0xFFFFFFFF and must be taken from the extra field.
    """
    members: dict[str, ZipMember] = {}
    pos = 0
    while pos + 46 <= len(directory) and directory[pos : pos + 4] == b"PK\x01\x02":
        method = struct.unpack("<H", directory[pos + 10 : pos + 12])[0]
        crc32, compress_size, file_size = struct.unpack(
            "<III", directory[pos + 16 : pos + 28]
        )
        name_len, extra_len, comment_len = struct.unpack(
            "<HHH", directory[pos + 28 : pos + 34]
        )
        if pos + 46 + name_len + extra_len + comment_len > len(directory):
            raise GtfsError("the GTFS archive directory is truncated")
        header_offset = struct.unpack("<I", directory[pos + 42 : pos + 46])[0]
        name = directory[pos + 46 : pos + 46 + name_len].decode("utf-8", "replace")
        extra = directory[pos + 46 + name_len : pos + 46 + name_len + extra_len]

        offset = 0
        while offset + 4 <= len(extra):
            header_id, size = struct.unpack("<HH", extra[offset : offset + 4])
            if header_id == 0x0001:
                blob = extra[offset + 4 : offset + 4 + size]
                values = [
                    struct.unpack("<Q", blob[i : i + 8])[0]
                    for i in range(0, len(blob) - 7, 8)
                ]
                index = 0
                # The ZIP64 field carries only the values that overflowed, in a
                # fixed order.
                if file_size == _ZIP64_MARK and index < len(values):
                    file_size = values[index]
                    index += 1
                if compress_size == _ZIP64_MARK and index < len(values):
                    compress_size = values[index]
                    index += 1
                if header_offset == _ZIP64_MARK and index < len(values):
                    header_offset = values[index]
                    index += 1
            offset += 4 + size

        members[name] = ZipMember(
            name, compress_size, file_size, header_offset, crc32, method
        )
        pos += 46 + name_len + extra_len + comment_len

    if not members:
        raise GtfsError("no entries found in the GTFS archive directory")
    return members


def locate_directory(tail: bytes, total_size: int) -> tuple[int, int]:
    """Return (offset, size) of the central directory from the archive tail."""
    index = tail.rfind(b"PK\x05\x06")
    if index == -1 or index + 20 > len(tail):
        raise GtfsError("GTFS archive has no end-of-central-directory record")
    cd_size, cd_offset = struct.unpack("<II", tail[index + 12 : index + 20])
    if _ZIP64_MARK not in (cd_size, cd_offset):
        return cd_offset, cd_size
    locator = tail.rfind(b"PK\x06\x07")
    if locator == -1 or locator + 16 > len(tail):
        raise GtfsError("GTFS archive claims ZIP64 but has no locator")
    return -1, struct.unpack("<Q", tail[locator + 8 : locator + 16])[0]


def iter_lines(chunks: Iterable[bytes]) -> Iterator[str]:
    """Decode a byte stream into lines without buffering the whole thing.

    These files carry a UTF-8 BOM and CRLF endings, both of which would
    otherwise end up glued to the first column name.
    """
    buffer = b""
    first = True
    for chunk in chunks:
        if first:
            buffer += chunk.removeprefix(b"\xef\xbb\xbf")
            first = False
        else:
            buffer += chunk
        start = 0
        while (newline := buffer.find(b"\n", start)) != -1:
            yield buffer[start:newline].rstrip(b"\r").decode("utf-8", "replace")
            start = newline + 1
        buffer = buffer[start:]
    if buffer:
        yield buffer.decode("utf-8", "replace")


def inflate(
    chunks: Iterable[bytes], member: ZipMember | None = None
) -> Iterator[bytes]:
    """פורס raw deflate במנות חסומות, ומאמת אורך ו-CRC מול מדריך ה-ZIP."""
    decompressor = zlib.decompressobj(-zlib.MAX_WBITS)
    crc = size = 0
    try:
        for chunk in chunks:
            pending = chunk
            while pending:
                out = decompressor.decompress(pending, _INFLATE_CHUNK)
                pending = decompressor.unconsumed_tail
                if out:
                    crc = zlib.crc32(out, crc)
                    size += len(out)
                    if member is not None and size > member.file_size:
                        raise GtfsError(f"{member.name} is larger than declared")
                    yield out
        if tail := decompressor.flush():
            crc = zlib.crc32(tail, crc)
            size += len(tail)
            yield tail
    except zlib.error as err:
        name = member.name if member is not None else "GTFS member"
        raise GtfsError(f"{name} is corrupt: {err}") from err
    if not decompressor.eof:
        name = member.name if member is not None else "GTFS member"
        raise GtfsError(f"{name} is truncated")
    if member is not None and (size, crc) != (member.file_size, member.crc32):
        raise GtfsError(f"{member.name} failed its checksum")


def _if_range(headers: Mapping[str, str]) -> str | None:
    """ה-validator ל-If-Range. ETag חלש אסור שם, ותאריך מותר רק בלי ETag בכלל."""
    if etag := headers.get("ETag"):
        return None if etag.startswith("W/") else etag
    modified = headers.get("Last-Modified")
    try:
        gap = parsedate_to_datetime(headers["Date"]) - parsedate_to_datetime(
            modified or ""
        )
    except (KeyError, TypeError, ValueError):
        return None
    return modified if gap >= _STRONG_DATE_GAP else None


class GtfsDownloader:
    """Fetches just the members we need, over Home Assistant's HTTP session."""

    def __init__(self, session: aiohttp.ClientSession, url: str = GTFS_URL) -> None:
        self._session = session
        self._url = url

    @asynccontextmanager
    async def _open(
        self, start: int, end: int, version: FeedVersion
    ) -> AsyncIterator[aiohttp.ClientResponse]:
        """תגובת Range שנבדקה. גוף של תשובה אחרת לא נקרא אף פעם.

        השרת עונה 200 עם דף שגיאה גם כשהיה צריך לענות 412 או 416, ולכן רק 206
        עם הטווח והגודל הצפויים נחשב הצלחה.
        """
        headers = {
            "Range": f"bytes={start}-{end}",
            # דחיסה בדרך הייתה משנה את היסטי הבתים.
            "Accept-Encoding": "identity",
            "User-Agent": USER_AGENT,
        }
        if version.if_range is not None:
            headers["If-Range"] = version.if_range
        async with self._session.get(
            self._url, headers=headers, timeout=_DOWNLOAD_TIMEOUT
        ) as response:
            if response.status in (200, 416):
                raise FeedChangedError(
                    f"GTFS feed answered a range request with HTTP {response.status}"
                )
            if response.status != 206:
                raise GtfsError(f"GTFS feed returned HTTP {response.status}")
            if response.headers.get("Content-Encoding", "identity") != "identity":
                raise GtfsError("GTFS feed compressed a range response")
            found = _CONTENT_RANGE_RE.fullmatch(
                response.headers.get("Content-Range", "")
            )
            if found is None:
                raise GtfsError("GTFS feed sent no usable Content-Range")
            first, last, total = (int(part) for part in found.groups())
            etag = response.headers.get("ETag")
            if total != version.size or (
                etag and version.etag and etag != version.etag
            ):
                raise FeedChangedError("the GTFS feed changed during the download")
            if (first, last) != (start, end):
                raise GtfsError("GTFS feed returned a different range")
            yield response

    async def _range(self, start: int, end: int, version: FeedVersion) -> bytes:
        if not 0 <= start <= end < version.size:
            raise GtfsError("the GTFS archive points outside itself")
        try:
            async with self._open(start, end, version) as response:
                body = await response.read()
        except (TimeoutError, aiohttp.ClientError) as err:
            raise GtfsError(f"GTFS feed unreachable: {err}") from err
        if len(body) != end - start + 1:
            raise GtfsError("GTFS feed returned a short range")
        return body

    async def async_version(self) -> FeedVersion:
        """Identify the published feed without downloading it."""
        headers = {
            "Range": "bytes=0-0",
            "Accept-Encoding": "identity",
            "User-Agent": USER_AGENT,
        }
        try:
            async with self._session.get(
                self._url, headers=headers, timeout=aiohttp.ClientTimeout(total=60)
            ) as response:
                if response.status not in (200, 206):
                    raise GtfsError(f"GTFS feed returned HTTP {response.status}")
                found = _CONTENT_RANGE_RE.fullmatch(
                    response.headers.get("Content-Range", "")
                )
                if response.status == 200 or found is None:
                    raise GtfsError("GTFS feed does not support range requests")
                return FeedVersion(
                    etag=response.headers.get("ETag"),
                    last_modified=response.headers.get("Last-Modified"),
                    size=int(found.group(3)),
                    if_range=_if_range(response.headers),
                )
        except (TimeoutError, aiohttp.ClientError) as err:
            raise GtfsError(f"GTFS feed unreachable: {err}") from err

    async def async_members(self, version: FeedVersion) -> dict[str, ZipMember]:
        """Read the archive directory with three short range requests."""
        total_size = version.size
        tail_length = min(total_size, 65536 + 22)
        tail = await self._range(total_size - tail_length, total_size - 1, version)
        cd_offset, cd_size = locate_directory(tail, total_size)
        if cd_offset == -1:  # ZIP64: cd_size holds the EOCD64 record offset
            eocd = await self._range(cd_size, cd_size + 55, version)
            if eocd[:4] != b"PK\x06\x06":
                raise GtfsError("GTFS archive has a broken ZIP64 record")
            cd_size, cd_offset = struct.unpack("<QQ", eocd[40:56])
        if not 0 < cd_size <= _MAX_DIRECTORY_BYTES:
            raise GtfsError("GTFS archive directory has an unreasonable size")
        directory = await self._range(cd_offset, cd_offset + cd_size - 1, version)
        return parse_central_directory(tail, directory)

    async def async_fetch_member(
        self, member: ZipMember, target: Path, version: FeedVersion
    ) -> int:
        """Stream one member's compressed bytes to disk without holding them.

        חיבור שנפל ממשיך מהבית האחרון שנכתב, ולא מההתחלה.
        """
        if member.method != _DEFLATED:
            raise GtfsError(f"{member.name} uses an unsupported compression method")
        if member.file_size > _MAX_MEMBER_BYTES:
            raise GtfsError(f"{member.name} is unreasonably large")
        head = await self._range(
            member.header_offset, member.header_offset + 29, version
        )
        if head[:4] != b"PK\x03\x04":
            raise GtfsError(f"{member.name} has a broken local header")
        name_len, extra_len = struct.unpack("<HH", head[26:30])
        start = member.header_offset + 30 + name_len + extra_len
        end = start + member.compress_size - 1
        if end >= version.size:
            raise GtfsError("the GTFS archive points outside itself")
        # Opening and writing are blocking calls, and this streams ~170 MB, so
        # every one of them is handed to a worker thread. The chunk is a whole
        # megabyte, which keeps the number of hops to about two hundred.
        loop = asyncio.get_running_loop()
        written = failures = 0
        handle = await loop.run_in_executor(None, target.open, "wb")
        try:
            while written < member.compress_size:
                error: Exception | None = None
                try:
                    async with self._open(start + written, end, version) as response:
                        async for chunk in response.content.iter_chunked(1 << 20):
                            written += len(chunk)
                            if written > member.compress_size:
                                raise GtfsError(
                                    f"{member.name} is longer than declared"
                                )
                            await loop.run_in_executor(None, handle.write, chunk)
                except (TimeoutError, aiohttp.ClientError) as err:
                    error = err
                if written >= member.compress_size:
                    break
                failures += 1
                if failures >= _DOWNLOAD_ATTEMPTS:
                    raise GtfsError(
                        f"GTFS member download failed: {error or 'connection closed'}"
                    ) from error
                await asyncio.sleep(_DOWNLOAD_RETRY_DELAY * failures)
        finally:
            await loop.run_in_executor(None, handle.close)
        return written


# ---------------------------------------------------------------------------
# Building the index -- everything below blocks and runs in an executor
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _Source:
    """קבצי הפיד בדיסק, עם מה שצריך כדי לאמת אותם ולעצור באמצע."""

    files: Mapping[str, Path]
    members: Mapping[str, ZipMember]
    cancelled: Callable[[], bool]
    _opened: list[IO[bytes]] = field(default_factory=list)

    def __contains__(self, name: str) -> bool:
        return name in self.files

    def _chunks(self, name: str) -> Iterator[bytes]:
        with self.files[name].open("rb") as handle:
            self._opened.append(handle)
            for out in inflate(
                iter(lambda: handle.read(1 << 20), b""), self.members.get(name)
            ):
                self.check()
                time_module.sleep(_YIELD_SECONDS)
                yield out

    def close(self) -> None:
        """generator שנעצר באמצע מחזיק קובץ פתוח כל עוד מישהו מחזיק בשגיאה."""
        for handle in self._opened:
            handle.close()

    def check(self) -> None:
        if self.cancelled():
            raise BuildCancelledError("the timetable build was cancelled")

    def lines(self, name: str) -> Iterator[str]:
        return iter_lines(self._chunks(name))

    def rows(self, name: str) -> Iterator[dict[str, str]]:
        return csv.DictReader(self.lines(name))


def _seconds(value: str) -> int | None:
    """GTFS times run past midnight: 25:10:00 is 01:10 the following day."""
    parts = value.split(":")
    if len(parts) != 3:
        return None
    try:
        seconds = int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    except ValueError:
        return None
    return seconds if 0 <= seconds <= _MAX_SECONDS else None


def _day_mask(row: dict[str, str]) -> int:
    """Weekday flags as a bitmask; bit 0 is Sunday, as the GTFS columns are."""
    days = (
        "sunday",
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
    )
    return sum(1 << i for i, day in enumerate(days) if row.get(day) == "1")


def _float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _described(description: str, field: re.Pattern[str]) -> str | None:
    """One labelled field out of stop_desc, or None when it is blank."""
    found = field.search(description)
    return (found.group(1) or None) if found else None


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _in_israel(lat: int, lon: int) -> bool:
    """Microdegrees inside a box around Israel; (0, 0) and stray points fall out."""
    return 29_000_000 <= lat <= 34_000_000 and 34_000_000 <= lon <= 36_000_000


# (seq, lat, lon) של מסלול, לפי סדר הקובץ.
_Points = tuple[array[int], array[int], array[int]]


def shape_runs(lines: Iterator[str], wanted: set[str]) -> Iterator[tuple[str, _Points]]:
    """כל רצף שורות של מסלול מבוקש. מסלול שמפוצל בקובץ מוחזר בכמה רצפים.

    shapes.txt is the largest member after stop_times, so a row is tested by
    its shape_id before paying for any number conversion.
    """
    rows = csv.reader(lines)
    header = next(rows, None)
    if header is None:
        return
    try:
        i_id, i_lat, i_lon, i_seq = (
            header.index(name)
            for name in (
                "shape_id",
                "shape_pt_lat",
                "shape_pt_lon",
                "shape_pt_sequence",
            )
        )
    except ValueError as err:
        raise GtfsError(f"shapes.txt lacks a column: {err}") from err
    width = max(i_id, i_lat, i_lon, i_seq)
    current: str | None = None
    points: _Points = (array("i"), array("i"), array("i"))
    for row in rows:
        if len(row) <= width or (shape_id := row[i_id]) not in wanted:
            continue
        try:
            seq = int(row[i_seq])
            lat = round(float(row[i_lat]) * 1e6)
            lon = round(float(row[i_lon]) * 1e6)
        except (ValueError, OverflowError):
            continue
        # נקודה מחוץ לישראל לא תיכנס למסלול, וכך גם לא תגלוש מ-int32.
        if not _in_israel(lat, lon) or not 0 <= seq <= _MAX_INT32:
            continue
        if shape_id != current:
            if current is not None:
                yield current, points
            current = shape_id
            points = (array("i"), array("i"), array("i"))
        points[0].append(seq)
        points[1].append(lat)
        points[2].append(lon)
    if current is not None:
        yield current, points


def read_shapes(lines: Iterator[str], wanted: set[str]) -> dict[str, _Points]:
    """כל הנקודות של המסלולים המבוקשים, גם כשמסלול מפוצל בקובץ."""
    shapes: dict[str, _Points] = {}
    for shape_id, points in shape_runs(lines, wanted):
        if shape_id in shapes:
            for whole, part in zip(shapes[shape_id], points, strict=True):
                whole.extend(part)
        else:
            shapes[shape_id] = points
    return shapes


def simplify(lats: list[int], lons: list[int], tolerance: float) -> list[int]:
    """Douglas-Peucker over microdegrees; returns the indexes of the kept points.

    Iterative, with an explicit stack: a shape runs to thousands of points and
    recursion would hit Python's limit. Distances are squared, in metres, on a
    local flat projection, which is plenty at the scale of a bus route.
    """
    count = len(lats)
    if count < 3:
        return list(range(count))
    scale_x = _M_PER_MICRODEG * math.cos(math.radians(lats[0] / 1e6))
    xs = [lon * scale_x for lon in lons]
    ys = [lat * _M_PER_MICRODEG for lat in lats]
    limit = tolerance * tolerance
    keep = bytearray(count)
    keep[0] = keep[-1] = 1
    stack = [(0, count - 1)]
    while stack:
        start, end = stack.pop()
        if end - start < 2:
            continue
        ax, ay = xs[start], ys[start]
        dx, dy = xs[end] - ax, ys[end] - ay
        length = dx * dx + dy * dy
        worst, worst_at = -1.0, start
        for i in range(start + 1, end):
            px, py = xs[i] - ax, ys[i] - ay
            if length:
                # Distance to the segment, not to the infinite line.
                t = max(0.0, min(1.0, (px * dx + py * dy) / length))
                px, py = px - t * dx, py - t * dy
            # A closed loop has a zero-length chord; measure from its start.
            distance = px * px + py * py
            if distance > worst:
                worst, worst_at = distance, i
        if worst > limit:
            keep[worst_at] = 1
            stack.append((start, worst_at))
            stack.append((worst_at, end))
    return [i for i in range(count) if keep[i]]


def encode_shape(seqs: array[int], lats: array[int], lons: array[int]) -> bytes | None:
    """מסלול לפי סדר הרצף, כהפרשי microdegrees שלמים ודחוסים.

    הפישוט נעשה בקריאה: לפשט מראש את כל המסלולים בארץ מאריך את הבנייה פי כמה.
    None when fewer than two points survive.
    """
    order = sorted(range(len(seqs)), key=seqs.__getitem__)
    out = array("i")
    last_lat = last_lon = 0
    for i in order:
        lat, lon = lats[i], lons[i]
        if not _in_israel(lat, lon):
            continue
        out.append(lat - last_lat)
        out.append(lon - last_lon)
        last_lat, last_lon = lat, lon
    if len(out) < 4:
        return None
    if sys.byteorder == "big":
        out.byteswap()
    return zlib.compress(out.tobytes())


def _int32s(blob: bytes) -> array[int]:
    values = array("i")
    values.frombytes(blob)
    if sys.byteorder == "big":
        values.byteswap()
    return values


def decode_shape(blob: bytes) -> list[list[float]]:
    """המסלול המפושט כ-[[lat, lon], ...]."""
    values = _int32s(zlib.decompress(blob))
    lats: list[int] = []
    lons: list[int] = []
    lat = lon = 0
    for i in range(0, len(values) - 1, 2):
        lat += values[i]
        lon += values[i + 1]
        lats.append(lat)
        lons.append(lon)
    return [
        [lats[i] / 1e6, lons[i] / 1e6] for i in simplify(lats, lons, _SHAPE_TOLERANCE_M)
    ]


def decode_legacy_shape(blob: bytes) -> list[list[float]]:
    """מסלול מאינדקס ישן: זוגות microdegrees שכבר פושטו בבנייה."""
    values = _int32s(blob)
    return [
        [values[i] / 1e6, values[i + 1] / 1e6] for i in range(0, len(values) - 1, 2)
    ]


def staged_path(db_path: Path) -> Path:
    """Where an index is written before it takes the place of the live one."""
    return db_path.with_suffix(".building")


def staging_path(db_path: Path) -> Path:
    """קובץ טבלאות העזר של הבנייה."""
    return db_path.with_suffix(".staging")


def remove_leftovers(db_path: Path) -> None:
    """מוחק שאריות של בנייה שלא הסתיימה."""
    for path in (staged_path(db_path), staging_path(db_path)):
        path.unlink(missing_ok=True)


def _fsync(path: Path) -> None:
    # ב-Windows אי אפשר לפתוח תיקייה, ו-fsync דורש הרשאת כתיבה לקובץ.
    directory = path.is_dir()
    if directory and os.name == "nt":
        return
    handle = os.open(path, os.O_RDONLY if directory else os.O_RDWR)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def build_index(
    files: Mapping[str, Path],
    db_path: Path,
    version_token: str,
    members: Mapping[str, ZipMember] | None = None,
) -> dict[str, int]:
    """Build an index at ``db_path``, replacing whatever was there."""
    stats = stage_index(files, db_path, version_token, members)
    activate_index(db_path)
    return stats


def activate_index(db_path: Path) -> None:
    """מחליף את האינדקס החי בזה שנבנה, בצעד אטומי אחד.

    Any reader has to be closed first: on Windows the replace fails outright
    while a connection is open, and on POSIX it succeeds but leaves that
    connection serving a file with no name for as long as it lives.
    """
    staged_path(db_path).replace(db_path)
    _fsync(db_path.parent)


def stage_index(
    files: Mapping[str, Path],
    db_path: Path,
    version_token: str,
    members: Mapping[str, ZipMember] | None = None,
    cancelled: Callable[[], bool] = lambda: False,
) -> dict[str, int]:
    """בונה את האינדקס ליד ``db_path`` בלי להחליף אותו.

    האינדקס הקיים ממשיך לענות כל הבנייה, ורק :func:`activate_index` צריכה שהוא
    ייסגר. בנייה שנכשלה או בוטלה לא משאירה אחריה קבצים.
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    remove_leftovers(db_path)
    source = _Source(files, members or {}, cancelled)
    try:
        stats = _Build(source, db_path).run(version_token)
        _fsync(staged_path(db_path))
    except BaseException:
        remove_leftovers(db_path)
        raise
    finally:
        source.close()
    staging_path(db_path).unlink(missing_ok=True)
    stats["db_bytes"] = staged_path(db_path).stat().st_size
    return stats


# route_id, short, long, agency, type, agency_id
_RouteRow = tuple[int, str, str, str, str, str]
# seq, stop_code, arrival, departure, dist, pickup, drop_off. None: לא ידוע.
_CallRow = tuple[int, int | None, int | None, int | None, int, int, int]


class _Build:
    """בנייה אחת של האינדקס, שלב אחר שלב."""

    def __init__(self, source: _Source, db_path: Path) -> None:
        self._source = source
        self._db_path = db_path
        self._stats: dict[str, int] = {}
        self._times: dict[str, int | None] = {}
        # digest של פרופיל -> המספר שלו.
        self._profiles: dict[bytes, int] = {}
        self._runs_seen = 0
        self._dropped_rows = 0

    def run(self, version_token: str) -> dict[str, int]:
        self._connection = sqlite3.connect(staged_path(self._db_path))
        try:
            self._connection.execute(
                "ATTACH DATABASE ? AS stg", (str(staging_path(self._db_path)),)
            )
            # הקבצים נמחקים בכל כישלון, ולכן אין מה לשחזר בהם.
            self._connection.executescript(
                "PRAGMA main.journal_mode=OFF; PRAGMA main.synchronous=OFF;"
                "PRAGMA stg.journal_mode=OFF; PRAGMA stg.synchronous=OFF;"
                "PRAGMA main.cache_size=-16384; PRAGMA stg.cache_size=-65536;"
            )
            self._connection.executescript(_SCHEMA)
            self._connection.executescript(_STAGING_SCHEMA)
            self._open_writers()
            routes = self._read_routes()
            headsigns = self._read_trips(routes)
            coverage_end = self._read_calendar()
            self._scan_stop_times(self._read_stops())
            self._merge_split_trips()
            self._write_trips()
            self._write_routes(routes, headsigns)
            self._write_meta(version_token, coverage_end)
            self._connection.commit()
            self._connection.execute("DETACH DATABASE stg")
            self._connection.executescript(_INDEXES)
            # בלי סטטיסטיקה המתכנן עלול להתחיל את ה-JOIN מהטבלה הגדולה.
            self._connection.execute("ANALYZE")
            self._connection.commit()
            self._verify()
        finally:
            self._connection.close()
        return self._stats

    def _open_writers(self) -> None:
        connection = self._connection
        self._run_writer = _Writer(
            connection, "INSERT INTO stg.runs VALUES (?,?,?,?,?)"
        )
        self._profile_writer = _Writer(
            connection, "INSERT INTO profiles VALUES (?,?,?,?)"
        )
        self._call_writer = _Writer(
            connection, "INSERT INTO profile_stops VALUES (?,?,?,?,?,?,?,?,?)"
        )

    def _flush(self) -> None:
        for writer in (self._run_writer, self._profile_writer, self._call_writer):
            writer.flush()

    # -- הקבצים הקטנים ------------------------------------------------------

    def _read_routes(self) -> dict[str, _RouteRow]:
        agencies = {
            row["agency_id"]: row["agency_name"]
            for row in self._source.rows("agency.txt")
        }
        routes: dict[str, _RouteRow] = {}
        for row in self._source.rows("routes.txt"):
            if not _is_id(row.get("route_id")):
                continue
            routes[row["route_id"]] = (
                int(row["route_id"]),
                row.get("route_short_name") or "",
                row.get("route_long_name") or "",
                agencies.get(row.get("agency_id") or "", ""),
                row.get("route_type") or "",
                row.get("agency_id") or "",
            )
        self._stats["routes"] = len(routes)
        return routes

    def _read_trips(self, routes: dict[str, _RouteRow]) -> dict[str, str]:
        """כותב את הנסיעות לטבלת העזר, ומחזיר את שלט היעד של כל קו."""
        headsigns: dict[str, str] = {}
        writer = _Writer(
            self._connection, "INSERT OR IGNORE INTO stg.src VALUES (?,?,?,?)"
        )
        count = 0
        for row in self._source.rows("trips.txt"):
            route_key = row.get("route_id") or ""
            route = routes.get(route_key)
            trip_id = row.get("trip_id")
            if route is None or not trip_id:
                continue
            headsigns.setdefault(route_key, row.get("trip_headsign") or "")
            service = row.get("service_id")
            writer.add(
                (
                    trip_id,
                    route[0],
                    int(service) if service and _is_id(service) else 0,
                    row.get("shape_id") or "",
                )
            )
            count += 1
        writer.flush()
        self._listed_trips = count
        return headsigns

    def _read_stops(self) -> dict[str, int]:
        """כותב את התחנות, ומחזיר stop_id -> קוד. לכל רציף במסוף stop_id משלו."""
        codes: dict[str, int] = {}
        rows: list[_StopRow] = []
        for row in self._source.rows("stops.txt"):
            code_text = row.get("stop_code")
            stop_id = row.get("stop_id")
            if not code_text or not _is_id(code_text) or not stop_id:
                continue
            description = row.get("stop_desc") or ""
            codes[stop_id] = int(code_text)
            rows.append(
                (
                    int(code_text),
                    row.get("stop_name") or "",
                    _described(description, _CITY_RE),
                    _float(row.get("stop_lat")),
                    _float(row.get("stop_lon")),
                    _described(description, _STREET_RE),
                )
            )
        self._connection.executemany(
            "INSERT OR REPLACE INTO stops VALUES (?,?,?,?,?,?)", rows
        )
        self._stats["stops"] = len(codes)
        return codes

    def _read_calendar(self) -> int:
        """כותב את לוח השירות, ומחזיר את היום האחרון שיש בו שירות."""
        calendar: list[tuple[int, int, int, int]] = []
        exceptions: list[tuple[int, int, int]] = []
        if "calendar.txt" in self._source:
            calendar = [
                (
                    int(row["service_id"]),
                    _day_mask(row),
                    _int(row.get("start_date")),
                    _int(row.get("end_date")),
                )
                for row in self._source.rows("calendar.txt")
                if _is_id(row.get("service_id"))
            ]
        if "calendar_dates.txt" in self._source:
            exceptions = [
                (
                    int(row["service_id"]),
                    _int(row.get("date")),
                    _int(row.get("exception_type")),
                )
                for row in self._source.rows("calendar_dates.txt")
                if _is_id(row.get("service_id"))
            ]
        if not calendar and not exceptions:
            raise GtfsError("GTFS feed has no service calendar")
        self._connection.executemany(
            "INSERT OR REPLACE INTO calendar VALUES (?,?,?,?)", calendar
        )
        self._connection.executemany(
            "INSERT OR REPLACE INTO calendar_dates VALUES (?,?,?)", exceptions
        )
        self._stats["calendar"] = len(calendar)
        self._stats["calendar_dates"] = len(exceptions)
        # חריג מסוג 2 מבטל, ולכן לא מאריך את הכיסוי.
        return max(
            [end for _, _, _, end in calendar]
            + [day for _, day, kind in exceptions if kind == 1],
            default=0,
        )

    # -- stop_times ---------------------------------------------------------

    def _calls(
        self, codes: dict[str, int], only: frozenset[str] | None = None
    ) -> Iterator[tuple[str, _CallRow]]:
        """שורות stop_times מפוענחות. ``only`` מצמצם לנסיעות מסוימות."""
        lines = self._source.lines("stop_times.txt")
        columns = next(csv.reader([next(lines, "")]), [])
        try:
            i_trip, i_arr, i_dep, i_stop, i_seq = (
                columns.index(name)
                for name in (
                    "trip_id",
                    "arrival_time",
                    "departure_time",
                    "stop_id",
                    "stop_sequence",
                )
            )
        except ValueError as err:
            raise GtfsError(f"stop_times.txt lacks a column: {err}") from err
        # אופציונליים בתקן; ריק הוא "רגיל", ומרחק חסר הוא ‎-1.
        i_dist, i_pick, i_drop = (
            columns.index(name) if name in columns else -1
            for name in ("shape_dist_traveled", "pickup_type", "drop_off_type")
        )
        width = max(i_trip, i_arr, i_dep, i_stop, i_seq, i_dist, i_pick, i_drop)
        times = self._times
        for line in lines:
            # שדה במירכאות (stop_headsign) יכול להכיל פסיק.
            fields = line.split(",") if '"' not in line else next(csv.reader([line]))
            if len(fields) <= width:
                if line:
                    self._dropped_rows += 1
                continue
            trip_id = fields[i_trip]
            if only is not None and trip_id not in only:
                continue
            arrival_text, departure_text = fields[i_arr], fields[i_dep]
            if arrival_text not in times:
                times[arrival_text] = _seconds(arrival_text)
            if departure_text not in times:
                times[departure_text] = _seconds(departure_text)
            yield (
                trip_id,
                (
                    _small_int(fields[i_seq], -1),
                    codes.get(fields[i_stop]),
                    times[arrival_text],
                    times[departure_text],
                    _dist_value(fields[i_dist]) if i_dist >= 0 else -1,
                    _small_int(fields[i_pick], 0) if i_pick >= 0 else 0,
                    _small_int(fields[i_drop], 0) if i_drop >= 0 else 0,
                ),
            )

    def _scan_stop_times(self, codes: dict[str, int]) -> None:
        """מעבר יחיד על הקובץ: כל רצף שורות של נסיעה הוא run."""
        self._codes = codes
        limit = 2 * self._listed_trips + 1000
        trip: str | None = None
        rows: list[_CallRow] = []
        scanned = 0
        for trip_id, row in self._calls(codes):
            scanned += 1
            if trip_id != trip:
                if trip is not None:
                    self._close(trip, rows)
                    if self._runs_seen > limit:
                        raise GtfsError("stop_times.txt is not grouped by trip")
                trip = trip_id
                rows = []
            rows.append(row)
        if trip is not None:
            self._close(trip, rows)
        self._flush()
        self._stats["stop_times_scanned"] = scanned

    def _close(self, trip_id: str, rows: list[_CallRow]) -> None:
        """סוגר נסיעה: ממיין, מאתר או יוצר את הפרופיל שלה, ורושם את היציאה.

        הסדר בקובץ לא מובטח בתקן, ולכן ממיינים לפי stop_sequence. המוצא והיעד
        נלקחים מהשורה הראשונה והאחרונה, גם אם התחנה שלהן לא מוכרת.
        """
        seqs = [row[0] for row in rows]
        if any(after <= before for before, after in pairwise(seqs)):
            rows.sort(key=lambda row: row[0])
            seqs = [row[0] for row in rows]
        valid = 0 <= seqs[0] <= 1 and len(set(seqs)) == len(seqs)
        first, last = rows[0], rows[-1]
        origin = first[3] if first[3] is not None else first[2]
        # (seq, stop_code, arrival, departure, dist, pickup, drop_off)
        kept = [
            (seq, code, arr, dep if dep is not None else arr, dist, pickup, drop_off)
            for seq, code, arr, dep, dist, pickup, drop_off in rows
            if code is not None and arr is not None
        ]
        self._dropped_rows += len(rows) - len(kept)
        if not kept:
            return
        base = kept[0][2]
        calls = [
            (seq, code, arr - base, dep - base, dist, pickup, drop_off)
            for seq, code, arr, dep, dist, pickup, drop_off in kept
        ]
        origin_off = origin - base if valid and origin is not None else None
        dest = last[1] if valid else None
        # ה-digest הוא על הערכים שנכתבים ועליהם בלבד: שוויון שלו הוא שוויון שורות.
        flat = array(
            "q",
            (
                valid,
                origin_off is not None,
                origin_off or 0,
                dest is not None,
                dest or 0,
            ),
        )
        for call in calls:
            flat.extend(call)
        digest = hashlib.blake2b(flat.tobytes(), digest_size=16).digest()
        profile_id = self._profiles.get(digest)
        if profile_id is None:
            profile_id = self._profiles[digest] = len(self._profiles)
            self._profile_writer.add((profile_id, int(valid), origin_off, dest))
            for pos, call in enumerate(calls):
                self._call_writer.add((profile_id, pos, *call))
        self._run_writer.add(
            (self._runs_seen, trip_id, profile_id, base, _journey_ref(trip_id))
        )
        self._runs_seen += 1

    def _merge_split_trips(self) -> None:
        """נסיעה ששורותיה מפוזרות בקובץ נקראת שוב, ומאוחדת לאחת."""
        connection = self._connection
        connection.execute("CREATE INDEX stg.idx_runs_trip ON runs (trip_id)")
        split = frozenset(
            row[0]
            for row in connection.execute(
                "SELECT trip_id FROM stg.runs GROUP BY trip_id"
                " HAVING COUNT(*) > 1 LIMIT ?",
                (_MAX_SPLIT_TRIPS + 1,),
            )
        )
        self._stats["split_trips"] = len(split)
        if not split:
            return
        if len(split) > _MAX_SPLIT_TRIPS:
            raise GtfsError("stop_times.txt is not grouped by trip")
        _LOGGER.info("Merging %s GTFS trips whose rows are split", f"{len(split):,}")
        connection.execute(
            "CREATE TABLE stg.split_rows (trip_id TEXT, seq INTEGER, n INTEGER,"
            " code INTEGER, arr INTEGER, dep INTEGER, dist INTEGER,"
            " pickup INTEGER, drop_off INTEGER,"
            " PRIMARY KEY (trip_id, seq, n)) WITHOUT ROWID"
        )
        writer = _Writer(
            connection, "INSERT INTO stg.split_rows VALUES (?,?,?,?,?,?,?,?,?)"
        )
        dropped = self._dropped_rows
        for n, (trip_id, row) in enumerate(self._calls(self._codes, split)):
            writer.add((trip_id, row[0], n, *row[1:]))
        writer.flush()
        connection.executemany(
            "DELETE FROM stg.runs WHERE trip_id = ?", [(trip,) for trip in split]
        )
        current: str | None = None
        rows: list[_CallRow] = []
        for trip_id, _seq, _n, *call in connection.execute(
            "SELECT * FROM stg.split_rows ORDER BY trip_id, seq, n"
        ):
            if trip_id != current:
                if current is not None:
                    self._close(current, rows)
                current = trip_id
                rows = []
            rows.append((_seq, *call))
        if current is not None:
            self._close(current, rows)
        self._flush()
        # השורות האלה כבר נספרו במעבר הראשון.
        self._dropped_rows = dropped
        if connection.execute(
            "SELECT 1 FROM stg.runs GROUP BY trip_id HAVING COUNT(*) > 1 LIMIT 1"
        ).fetchone():
            raise GtfsError("GTFS trips could not be merged")

    # -- הטבלאות הסופיות ----------------------------------------------------

    def _write_trips(self) -> None:
        connection = self._connection
        connection.execute(
            "INSERT INTO main.trips SELECT r.trip_idx, r.profile_id, r.start_sec,"
            " s.route_id, s.service_id, r.journey_ref FROM stg.runs r"
            " CROSS JOIN stg.src s ON s.trip_id = r.trip_id ORDER BY r.trip_idx"
        )
        # פרופילים של נסיעות שלא ב-trips.txt, ושל חצאים שאוחדו.
        for table in ("profile_stops", "profiles"):
            connection.execute(
                f"DELETE FROM {table} WHERE profile_id NOT IN"
                " (SELECT profile_id FROM trips)"
            )
        # הקווים בכל תחנה, מחושבים פעם אחת כאן ולא בכל polling.
        connection.execute(
            "INSERT INTO stop_routes SELECT DISTINCT p.stop_code, t.route_id"
            " FROM (SELECT DISTINCT profile_id, route_id FROM trips) t"
            " CROSS JOIN profile_stops p ON p.profile_id = t.profile_id ORDER BY 1, 2"
        )
        for name, sql in (
            ("trips", "SELECT COUNT(*) FROM trips"),
            ("profiles", "SELECT COUNT(*) FROM profiles"),
            ("profile_stops", "SELECT COUNT(*) FROM profile_stops"),
            (
                "invalid_trips",
                "SELECT COUNT(*) FROM trips WHERE profile_id IN"
                " (SELECT profile_id FROM profiles WHERE NOT valid)",
            ),
        ):
            self._stats[name] = connection.execute(sql).fetchone()[0]
        self._stats["dropped_rows"] = self._dropped_rows
        if invalid := self._stats["invalid_trips"]:
            _LOGGER.warning(
                "%s GTFS trips have a broken stop sequence; their rows will "
                "not be matched to live arrivals by trip",
                f"{invalid:,}",
            )

    def _write_routes(
        self, routes: dict[str, _RouteRow], headsigns: dict[str, str]
    ) -> None:
        connection = self._connection
        # הדפוס של הקו הוא הפרופיל התקין השכיח בו.
        profiles: dict[int, int] = dict(
            connection.execute(
                "SELECT route_id, profile_id FROM ("
                " SELECT t.route_id, t.profile_id, ROW_NUMBER() OVER ("
                "  PARTITION BY t.route_id"
                "  ORDER BY p.valid DESC, COUNT(*) DESC, t.profile_id) AS place"
                " FROM trips t JOIN profiles p ON p.profile_id = t.profile_id"
                " GROUP BY t.route_id, t.profile_id) WHERE place = 1"
            ).fetchall()
        )
        # והמסלול הוא השכיח בין נסיעות הפרופיל הזה, ואם אין לו, בין נסיעות הקו.
        votes: dict[int, tuple[bool, int, str]] = {}
        for route_id, profile_id, shape_id, count in connection.execute(
            "SELECT s.route_id, r.profile_id, s.shape_id, COUNT(*) FROM stg.runs r"
            " CROSS JOIN stg.src s ON s.trip_id = r.trip_id"
            " WHERE s.shape_id != '' GROUP BY 1, 2, 3"
        ):
            vote = (profiles.get(route_id) == profile_id, count, shape_id)
            votes[route_id] = max(votes.get(route_id, vote), vote)
        shapes = {route_id: vote[2] for route_id, vote in votes.items()}
        connection.executemany(
            "INSERT OR REPLACE INTO routes VALUES (?,?,?,?,?,?,?,?,?)",
            [
                (
                    *row[:5],
                    headsigns.get(key, ""),
                    shapes.get(row[0]),
                    row[5],
                    profiles.get(row[0]),
                )
                for key, row in routes.items()
            ],
        )
        self._write_shapes(set(shapes.values()))

    def _write_shapes(self, wanted: set[str]) -> None:
        if not wanted or "shapes.txt" not in self._source:
            self._stats["shapes"] = 0
            return
        writer = _Writer(self._connection, "INSERT OR REPLACE INTO shapes VALUES (?,?)")
        seen: set[str] = set()
        repeated: set[str] = set()
        for shape_id, points in shape_runs(self._source.lines("shapes.txt"), wanted):
            if shape_id in seen:
                repeated.add(shape_id)
                continue
            seen.add(shape_id)
            if (blob := encode_shape(*points)) is not None:
                writer.add((shape_id, blob))
        if repeated:
            for shape_id, points in read_shapes(
                self._source.lines("shapes.txt"), repeated
            ).items():
                if (blob := encode_shape(*points)) is not None:
                    writer.add((shape_id, blob))
        writer.flush()
        self._stats["shapes"] = self._connection.execute(
            "SELECT COUNT(*) FROM shapes"
        ).fetchone()[0]

    def _write_meta(self, version_token: str, coverage_end: int) -> None:
        max_sec = self._connection.execute(
            "SELECT MAX(t.start_sec + p.last) FROM trips t JOIN ("
            " SELECT profile_id, MAX(MAX(arr, dep)) AS last FROM profile_stops"
            " GROUP BY profile_id) p ON p.profile_id = t.profile_id"
        ).fetchone()[0]
        self._connection.executemany(
            "INSERT OR REPLACE INTO meta VALUES (?,?)",
            [
                ("version", version_token),
                ("schema", str(SCHEMA_VERSION)),
                ("built", datetime.now().isoformat(timespec="seconds")),
                ("coverage_end", str(coverage_end)),
                ("max_sec", str(max_sec or 0)),
            ],
        )

    def _verify(self) -> None:
        """אינדקס ריק או פגום לא יחליף אינדקס שעובד."""
        empty = [
            name
            for name in ("stops", "routes", "trips", "profile_stops")
            if not self._stats[name]
        ]
        if empty:
            raise GtfsError(f"the GTFS feed has no usable {', '.join(empty)}")
        result = self._connection.execute("PRAGMA quick_check(1)").fetchone()[0]
        if result != "ok":
            raise GtfsError(f"the new GTFS index is corrupt: {result}")


class _Writer:
    """צובר שורות וכותב אותן במנות, כדי שהבנייה לא תחזיק את כולן בזיכרון."""

    def __init__(self, connection: sqlite3.Connection, sql: str) -> None:
        self._connection = connection
        self._sql = sql
        self._rows: list[tuple[Any, ...]] = []

    def add(self, row: tuple[Any, ...]) -> None:
        self._rows.append(row)
        if len(self._rows) >= _BATCH_ROWS:
            self.flush()

    def flush(self) -> None:
        if self._rows:
            self._connection.executemany(self._sql, self._rows)
            self._rows.clear()


def _journey_ref(trip_id: str) -> int | None:
    """הקידומת של trip_id עד '_', כפי ש-SIRI שולח ב-DatedVehicleJourneyRef.

    תואם רק בפורמט הישן: ב-v4 ה-trip_id הוא מספר אחר, ואז זה רק לא עוזר.
    """
    head = trip_id.split("_", 1)[0]
    return int(head) if _is_id(head) else None


def _dist_value(text: str) -> int:
    """shape_dist_traveled במטרים, או ‎-1 כשחסר, שלילי או לא מספר."""
    text = text.strip()
    try:
        value = int(text) if text.isdecimal() else round(float(text))
    except (ValueError, OverflowError):
        return -1
    return value if 0 <= value <= _MAX_INT32 else -1


def _small_int(text: str, default: int) -> int:
    """מספר שלם לא שלילי שנכנס ל-int32, או ``default``."""
    value = _int(text, default)
    return value if 0 <= value <= _MAX_INT32 else default


def _is_id(text: str | None) -> bool:
    """מזהה מספרי שנכנס ל-INTEGER של SQLite."""
    return text is not None and text.isascii() and text.isdigit() and len(text) < 19


# ---------------------------------------------------------------------------
# Querying the index
# ---------------------------------------------------------------------------


class IndexConnection(sqlite3.Connection):
    """חיבור שזוכר באיזו סכמה האינדקס שלו, במקום לשאול בכל שאילתה."""

    schema: int | None = SCHEMA_VERSION


def _is_legacy(connection: sqlite3.Connection) -> bool:
    """אינדקס מלפני הפרופילים, שבו לוח הזמנים שמור רק לחלק מהתחנות."""
    schema = getattr(connection, "schema", SCHEMA_VERSION)
    return schema is not None and schema < PROFILE_SCHEMA


def connect(db_path: Path, immutable: bool = False) -> IndexConnection:
    """Open the index read-only for Home Assistant's executor threads.

    ``immutable`` מדלג על נעילות, ומותר רק לקובץ שמוחלף ולא נכתב. בלי mode=ro
    הוא היה יוצר קובץ ריק כשהנתיב חסר.
    """
    flags = "mode=ro&immutable=1" if immutable else "mode=ro"
    connection = sqlite3.connect(
        f"{db_path.resolve().as_uri()}?{flags}",
        uri=True,
        check_same_thread=False,
        factory=IndexConnection,
    )
    try:
        connection.row_factory = sqlite3.Row
        connection.schema = stored_schema(connection)
    except BaseException:
        connection.close()
        raise
    return connection


def stored_version(connection: sqlite3.Connection) -> str | None:
    row = connection.execute("SELECT value FROM meta WHERE key='version'").fetchone()
    return row["value"] if row else None


def legacy_stop_codes(connection: sqlite3.Connection) -> frozenset[int]:
    """התחנות שלאינדקס ישן יש עבורן לוח זמנים של אוטובוסים."""
    row = connection.execute("SELECT value FROM meta WHERE key='stops'").fetchone()
    if not row or not row["value"]:
        return frozenset()
    return frozenset(
        int(part) for part in row["value"].split(",") if part.strip().isdigit()
    )


def stored_schema(connection: sqlite3.Connection) -> int | None:
    """The schema this index was built by, or None when it does not say."""
    row = connection.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
    return _int(row["value"], -1) if row else None


def schema_is_readable(schema: int | None) -> bool:
    """Whether the current queries can run on an index of this schema."""
    return schema is not None and MIN_READABLE_SCHEMA <= schema <= SCHEMA_VERSION


def stored_built(connection: sqlite3.Connection) -> str | None:
    """When this index was built, as written to meta."""
    row = connection.execute("SELECT value FROM meta WHERE key='built'").fetchone()
    return row["value"] if row else None


def _stored_int(connection: sqlite3.Connection, key: str) -> int | None:
    row = connection.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    value = _int(row["value"], -1) if row else -1
    return value if value >= 0 else None


def stored_coverage_end(connection: sqlite3.Connection) -> date | None:
    """היום האחרון שיש בו שירות באינדקס, או None באינדקס שלא רשם אותו."""
    stamp = _stored_int(connection, "coverage_end")
    if not stamp:
        return None
    try:
        return datetime.strptime(str(stamp), "%Y%m%d").date()
    except ValueError:
        return None


def stored_max_sec(connection: sqlite3.Connection) -> int | None:
    """השנייה המאוחרת ביותר של יום שירות שנשמרה בלוח הזמנים."""
    return _stored_int(connection, "max_sec")


def has_table(connection: sqlite3.Connection, name: str) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


def service_day_bit(day: date) -> int:
    """The calendar bit for a weekday; GTFS weeks start on Sunday."""
    return 1 << ((day.weekday() + 1) % 7)


def service_day_base(day: date) -> datetime:
    """נקודת האפס של יום שירות, ב-UTC.

    לפי תקן GTFS זמנים נמדדים מ-"noon minus 12h" של יום השירות. בדרך כלל זו
    חצות, אבל לא בימים שבהם השעון זז.
    """
    noon = datetime.combine(day, time(12), tzinfo=ISRAEL_TZ)
    return noon.astimezone(UTC) - timedelta(hours=12)


# שירות פעיל ביום מסוים: חריג מסוג 1 מוסיף, מסוג 2 מבטל, ובלי חריג קובע calendar.
# הבדיקה היא לכל נסיעה מועמדת ולא לרשימת השירותים כולה, וזה מהיר פי עשרות:
# באזור של תחנה יש מאות נסיעות, ובלוח השירות עשרות אלפי שורות.
# מסננים לפי היציאה, כדי שרכבת שעומדת בתחנה עוד תימצא.
_DEPARTURES_SQL: Final = """
SELECT t.trip_idx, t.route_id, t.service_id, t.journey_ref,
       t.start_sec + s.arr AS arrival_sec, s.seq,
       t.start_sec + p.origin_off AS origin_sec, p.dest_code,
       r.short_name, r.long_name, r.agency, r.route_type, r.headsign, r.agency_id
  FROM profile_stops s
 CROSS JOIN trips t ON t.profile_id = s.profile_id
       AND t.start_sec BETWEEN :low - s.dep AND :high - s.dep
 CROSS JOIN profiles p ON p.profile_id = s.profile_id
 CROSS JOIN routes r ON r.route_id = t.route_id
 WHERE s.stop_code = :stop
   AND CASE (SELECT x.exception_type FROM calendar_dates x
              WHERE x.service_id = t.service_id AND x.date = :day)
       WHEN 1 THEN 1
       WHEN 2 THEN 0
       ELSE EXISTS (SELECT 1 FROM calendar c
                     WHERE c.service_id = t.service_id AND (c.days & :bit) != 0
                       AND c.start_date <= :day AND c.end_date >= :day)
       END
 ORDER BY arrival_sec
"""

# אותה שאילתה על אינדקס מלפני הפרופילים, שממשיך לענות עד שהחדש נבנה.
_LEGACY_DEPARTURES_SQL: Final = """
SELECT d.*, r.short_name, r.long_name,
       r.agency, r.route_type, r.headsign, r.agency_id, t.*
  FROM departures d
  JOIN routes r ON r.route_id = d.route_id
  LEFT JOIN trips t ON t.trip_idx = d.trip_idx
 WHERE d.stop_code = :stop
   AND d.arrival_sec BETWEEN :low AND :high
   AND d.service_id IN (
       SELECT service_id FROM calendar
        WHERE (days & :bit) != 0 AND start_date <= :day AND end_date >= :day
          AND service_id NOT IN (
              SELECT service_id FROM calendar_dates
               WHERE date = :day AND exception_type = 2)
       UNION
       SELECT service_id FROM calendar_dates
        WHERE date = :day AND exception_type = 1)
 ORDER BY d.arrival_sec
"""


@dataclass(frozen=True, slots=True)
class ScheduledRow:
    """שורת לוח זמנים עם הזמנים המוחלטים שלה."""

    row: sqlite3.Row
    when: datetime
    origin: datetime | None
    # לזיהוי הרכב בתמונת ה-SIRI. None באינדקס מגרסת schema שלא שמרה אותם.
    trip_idx: int | None = None
    seq: int | None = None
    journey_ref: int | None = None


def departures_at(
    connection: sqlite3.Connection,
    stop_code: int,
    start: datetime,
    end: datetime,
    max_sec: int | None = None,
) -> list[ScheduledRow]:
    """Timetabled departures between ``start`` and ``end``, with absolute times.

    נבדקים אתמול, היום ומחר: נסיעה שהתחילה אתמול נשמרת עם זמן מעבר ל-24:00,
    ובפורמט הישן נסיעה של 00:30 שייכת ליום השירות של מחר. גבולות החלון
    מחושבים לכל יום מנקודת האפס שלו, כך שימים של 23 ו-25 שעות לא מאבדים שעה.
    יום שהחלון לא נוגע בו לא נשאל בכלל.
    """
    return _departures(connection, stop_code, (start, end), max_sec)


def _departures(
    connection: sqlite3.Connection,
    stop_code: int,
    window: tuple[datetime, datetime],
    max_sec: int | None,
    suffix: str = "",
) -> list[ScheduledRow]:
    sql = _LEGACY_DEPARTURES_SQL if _is_legacy(connection) else _DEPARTURES_SQL
    sql += suffix
    start, end = window
    limit = _DEFAULT_MAX_SEC if max_sec is None else max_sec
    first = start.astimezone(ISRAEL_TZ).date() - timedelta(days=1)
    days = (end.astimezone(ISRAEL_TZ).date() - first).days + 1
    results: list[ScheduledRow] = []
    for day_offset in range(days):
        day = first + timedelta(days=day_offset)
        base = service_day_base(day)
        low = math.floor((start - base).total_seconds())
        high = math.ceil((end - base).total_seconds())
        if high < 0 or low > limit:
            continue
        stamp = int(day.strftime("%Y%m%d"))
        rows = connection.execute(
            sql,
            {
                "stop": stop_code,
                "low": low,
                "high": high,
                "bit": service_day_bit(day),
                "day": stamp,
            },
        ).fetchall()
        # אינדקס ישן מאוד הוא בלי seq ו-journey_ref.
        keys = set(rows[0].keys()) if rows else set()
        has_seq, has_journey = "seq" in keys, "journey_ref" in keys
        for row in rows:
            origin = row["origin_sec"]
            results.append(
                ScheduledRow(
                    row,
                    (base + timedelta(seconds=row["arrival_sec"])).astimezone(
                        ISRAEL_TZ
                    ),
                    (base + timedelta(seconds=origin)).astimezone(ISRAEL_TZ)
                    if origin is not None
                    else None,
                    row["trip_idx"],
                    row["seq"] if has_seq else None,
                    row["journey_ref"] if has_journey else None,
                )
            )
    results.sort(key=lambda item: item.when)
    return results


# ---------------------------------------------------------------------------
# Queries. These take a connection and block, so callers run them off the loop.
# ---------------------------------------------------------------------------


def headsign_of(row: sqlite3.Row) -> str:
    """What the vehicle shows on the front.

    ``trip_headsign`` is written for riders and is preferred. Falling back to
    ``route_long_name`` means unpicking ``origin-city<->destination-city-direction``,
    whose far half carries a city and a direction code nobody sees on a vehicle.
    """
    if sign := (row["headsign"] or "").strip():
        return sign.replace("_", " ")
    long_name = row["long_name"] or ""
    if "<->" not in long_name:
        return long_name
    tail = long_name.split("<->", 1)[1].strip()
    parts = [part.strip() for part in tail.split("-") if part.strip()]
    if parts and parts[-1].rstrip("#").isdigit():
        parts.pop()
    if len(parts) > 1:
        parts.pop()
    return "-".join(parts) or tail


def route_of(row: sqlite3.Row) -> RouteInfo:
    """Build a route from a joined query row."""
    return RouteInfo(
        route_id=row["route_id"],
        line_ref=str(row["route_id"]),
        short_name=row["short_name"] or "",
        long_name=row["long_name"] or "",
        agency=row["agency"] or "",
        route_type=row["route_type"] or "",
        headsign=headsign_of(row),
    )


def _stop_of(row: sqlite3.Row) -> Stop:
    return Stop(
        row["code"], row["name"], row["city"], row["lat"], row["lon"], row["street"]
    )


def get_stop(connection: sqlite3.Connection, code: int) -> Stop | None:
    row = connection.execute(
        "SELECT code, name, city, lat, lon, street FROM stops WHERE code = ?", (code,)
    ).fetchone()
    return _stop_of(row) if row else None


def search_stops(
    connection: sqlite3.Connection, query: str, limit: int = 25
) -> list[Stop]:
    """Search by code, or by name / city / street, best matches first.

    Every word has to match something, in any order, which is what makes
    "כפר סבא ויצמן" -- a city and a street -- narrow down to the handful of
    stops on that road rather than to everything in the city. Israeli stops
    are usually named for a landmark rather than for the road they stand on,
    so the street from ``stop_desc`` is searched alongside the name.
    """
    needle = (query or "").strip()
    if not needle:
        return []
    if needle.isdigit() and (exact := get_stop(connection, int(needle))) is not None:
        return [exact]

    words = needle.split()[:_MAX_SEARCH_WORDS]
    params: list[Any] = []
    for word in words:
        params += [f"%{word}%"] * 3
    # The longest word is the most specific one, and the one worth ranking on:
    # in "בת ים הקוממיות" it is the stop, in "בת ים" it is the city.
    key = max(words, key=len)
    params += [f"{key}%", f"%{key}%", limit]

    rows = connection.execute(
        "SELECT code, name, city, lat, lon, street FROM stops WHERE "
        + " AND ".join(["(name LIKE ? OR city LIKE ? OR street LIKE ?)"] * len(words))
        # A stop whose own name opens with the query is what was meant; a match
        # only on the city or the street is the weakest of the three.
        + " ORDER BY CASE WHEN name LIKE ? THEN 0 WHEN name LIKE ? THEN 1"
        " ELSE 2 END, name, code LIMIT ?",
        params,
    ).fetchall()
    return [_stop_of(row) for row in rows]


def stops_in_box(
    connection: sqlite3.Connection, lat: float, lon: float, half: float
) -> list[Stop]:
    """התחנות בריבוע של ``half`` מעלות סביב נקודה. המיון לפי מרחק נעשה אצל הקורא."""
    rows = connection.execute(
        "SELECT code, name, city, lat, lon, street FROM stops "
        "WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?",
        (lat - half, lat + half, lon - half, lon + half),
    ).fetchall()
    return [_stop_of(row) for row in rows]


def routes_at_stop(connection: sqlite3.Connection, code: int) -> list[RouteInfo]:
    """כל הקווים בתחנה. אינדקס מסכמה ישנה, בלי stop_routes, נשען על הדפוסים."""
    source = (
        "patterns"
        if _is_legacy(connection) and not has_table(connection, "stop_routes")
        else "stop_routes"
    )
    rows = connection.execute(
        "SELECT DISTINCT r.route_id, r.short_name, r.long_name, r.agency, "
        f"r.route_type, r.headsign FROM {source} p "
        "JOIN routes r ON r.route_id = p.route_id WHERE p.stop_code = ?",
        (code,),
    ).fetchall()
    return sorted(
        (route_of(row) for row in rows),
        # החלופה הראשית של כל כיוון ראשונה, והיעד שלה מייצג אותו בעורך הכרטיס.
        key=lambda route: (line_sort_key(route.short_name), route.alternative),
    )


def route_stops(connection: sqlite3.Connection, route_id: int) -> list[RouteStop]:
    sql = (
        "SELECT p.seq, p.offset_sec, s.code, s.name, s.city, s.lat, s.lon, s.street "
        "FROM patterns p JOIN stops s ON s.code = p.stop_code "
        "WHERE p.route_id = ? ORDER BY p.seq"
        if _is_legacy(connection)
        else "SELECT p.seq, p.arr AS offset_sec,"
        " s.code, s.name, s.city, s.lat, s.lon, s.street FROM routes r"
        " CROSS JOIN profile_stops p ON p.profile_id = r.profile_id"
        " CROSS JOIN stops s ON s.code = p.stop_code"
        " WHERE r.route_id = ? ORDER BY p.pos"
    )
    rows = connection.execute(sql, (route_id,)).fetchall()
    return [
        RouteStop(
            sequence=row["seq"],
            stop=_stop_of(row),
            offset_seconds=row["offset_sec"],
        )
        for row in rows
    ]


def route_shape(
    connection: sqlite3.Connection, route_id: int
) -> list[list[float]] | None:
    """The street path of a route as [[lat, lon], ...], or None without one.

    An index from schema 2 has no shapes table, and keeps answering until the
    rebuild replaces it.
    """
    legacy = _is_legacy(connection)
    if legacy and not has_table(connection, "shapes"):
        return None
    row = connection.execute(
        "SELECT s.points FROM routes r JOIN shapes s ON s.shape_id = r.shape_id "
        "WHERE r.route_id = ?",
        (route_id,),
    ).fetchone()
    if row is None:
        return None
    return (decode_legacy_shape if legacy else decode_shape)(row["points"])


def scheduled_arrivals(
    connection: sqlite3.Connection,
    code: int,
    start: datetime,
    end: datetime,
    max_sec: int | None = None,
) -> list[Arrival]:
    """Timetabled arrivals as the card and the entities consume them."""
    return [
        _scheduled_arrival(item)
        for item in departures_at(connection, code, start, end, max_sec)
    ]


_PROFILE_CHUNK: Final = 500


def trip_profiles(
    connection: sqlite3.Connection, trip_idxs: Iterable[int]
) -> dict[int, Profile]:
    """הפרופילים של הנסיעות האלה. נסיעות על אותו פרופיל חולקות אובייקט אחד.

    הזמנים יחסיים לתחילת הנסיעה, וההערכה עובדת בהפרשים בלבד. נסיעה עם רצף
    תחנות פגום לא מוחזרת.
    """
    wanted = sorted(set(trip_idxs))
    if _is_legacy(connection):
        return _legacy_trip_profiles(connection, wanted)
    found: dict[int, Profile] = {}
    by_id: dict[int, Profile] = {}
    for start in range(0, len(wanted), _PROFILE_CHUNK):
        chunk = wanted[start : start + _PROFILE_CHUNK]
        marks = ",".join("?" * len(chunk))
        for row in connection.execute(
            "SELECT t.trip_idx, t.profile_id FROM trips t"
            " CROSS JOIN profiles p ON p.profile_id = t.profile_id"
            f" WHERE p.valid AND t.trip_idx IN ({marks})",
            chunk,
        ).fetchall():
            profile_id = row["profile_id"]
            if profile_id not in by_id:
                by_id[profile_id] = _profile(connection, profile_id)
            found[row["trip_idx"]] = by_id[profile_id]
    return found


def _profile(connection: sqlite3.Connection, profile_id: int) -> Profile:
    rows = connection.execute(
        "SELECT seq, dist, arr, dep FROM profile_stops"
        " WHERE profile_id = ? ORDER BY pos",
        (profile_id,),
    ).fetchall()
    return Profile.of(*(array("i", (row[i] for row in rows)) for i in range(4)))


def _legacy_trip_profiles(
    connection: sqlite3.Connection, wanted: list[int]
) -> dict[int, Profile]:
    """הפרופילים מאינדקס ישן, שבו לכל נסיעה פרופיל משלה כ-BLOB."""
    found: dict[int, Profile] = {}
    try:
        for start in range(0, len(wanted), _PROFILE_CHUNK):
            chunk = wanted[start : start + _PROFILE_CHUNK]
            marks = ",".join("?" * len(chunk))
            for row in connection.execute(
                "SELECT trip_idx, seqs, dists, arrs, deps FROM trip_profiles "
                f"WHERE trip_idx IN ({marks})",
                chunk,
            ):
                try:
                    found[row["trip_idx"]] = Profile.from_blobs(
                        row["seqs"], row["dists"], row["arrs"], row["deps"]
                    )
                except ValueError:
                    continue
    except sqlite3.OperationalError:
        # schema ישן בלי trip_profiles: אין ממה לגזור הערכה עד הבנייה הבאה.
        return {}
    return found


def next_scheduled(
    connection: sqlite3.Connection,
    code: int,
    start: datetime,
    end: datetime,
    max_sec: int | None = None,
) -> Arrival | None:
    """הנסיעה המתוכננת הראשונה בחלון, בשאילתה של שורה אחת לכל יום שירות."""
    rows = _departures(connection, code, (start, end), max_sec, " LIMIT 1")
    return _scheduled_arrival(rows[0]) if rows else None


def _scheduled_arrival(item: ScheduledRow) -> Arrival:
    row = item.row
    route = route_of(row)
    return Arrival(
        line_name=route.short_name or route.line_ref,
        eta=item.when,
        is_realtime=False,
        destination=route.destination,
        operator=route.agency,
        line_ref=route.line_ref,
        route_type=route.route_type,
        scheduled=item.when,
        origin=item.origin,
        operator_id=row["agency_id"] or None,
        dest_code=row["dest_code"],
        trip_idx=item.trip_idx,
        stop_seq=item.seq,
        journey_ref=item.journey_ref,
    )
