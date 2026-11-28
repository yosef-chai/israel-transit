"""Home Assistant side of the GTFS index: refreshing it, and querying it.

Everything expensive -- the download, the parse, the SQLite writes and the
reads -- happens off the event loop. The download is async over Home
Assistant's own session; the blocking work runs in the executor. The SQL itself
lives in :mod:`.gtfs`, which has no Home Assistant dependency and is therefore
testable on its own.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shutil
import sqlite3
import threading
import time
import zlib
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, TypeVar

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later
from homeassistant.util.location import distance

from .api import ISRAEL_TZ, Arrival, RouteInfo, RouteStop, Stop
from .const import (
    DOMAIN,
    GTFS_DB_FILENAME,
    INDEX_CORRUPT_WINDOW,
    INDEX_COVERAGE_WARNING,
    INDEX_MIN_FREE_BYTES,
    INDEX_RETRY_DELAYS,
    ISSUE_INDEX_FAILED,
    ISSUE_INDEX_STALE,
    NEARBY_SEARCH_BOXES,
    NEXT_SERVICE_DAYS,
    PROFILE_CACHE_SIZE,
    TIMETABLE_LOOKBACK,
)
from .estimate import Profile
from .gtfs import (
    CALENDAR_MEMBERS,
    MEMBERS,
    OPTIONAL_MEMBERS,
    PROFILE_SCHEMA,
    SCHEMA_VERSION,
    BuildCancelledError,
    FeedChangedError,
    FeedVersion,
    GtfsDownloader,
    GtfsError,
    IndexConnection,
    ZipMember,
    activate_index,
    connect,
    get_stop,
    legacy_stop_codes,
    next_scheduled,
    remove_leftovers,
    route_shape,
    route_stops,
    routes_at_stop,
    scheduled_arrivals,
    schema_is_readable,
    search_stops,
    stage_index,
    stops_in_box,
    stored_built,
    stored_coverage_end,
    stored_max_sec,
    stored_version,
    trip_profiles,
)

_LOGGER = logging.getLogger(__name__)

_T = TypeVar("_T")

# הקודים שאומרים שהקובץ עצמו פגום, להבדיל מחיבור שנסגר או דיסק שלא ענה.
_CORRUPT_CODES = frozenset({sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB})


@dataclass(frozen=True, slots=True)
class _State:
    """מה שנקרא מהאינדקס פעם אחת, בפתיחה."""

    path: Path
    version: str | None
    schema: int
    built: str | None
    coverage_end: date | None
    max_sec: int | None
    # באינדקס ישן בלבד: התחנות שיש להן לוח זמנים של אוטובוסים.
    stops: frozenset[int]


class GtfsIndex:
    """The local copy of the Ministry feed, and the queries the card makes."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._downloader = GtfsDownloader(async_get_clientsession(hass))
        # מטמון שאפשר ליצור מחדש, ולכן ב-.cache, שלא נכנס לגיבויים.
        self._db_path = Path(hass.config.cache_path(DOMAIN)) / GTFS_DB_FILENAME
        # המיקום של גרסאות קודמות. נקרא עד שנבנה אינדקס חדש, ואז נמחק.
        self._legacy_path = Path(hass.config.path(DOMAIN)) / GTFS_DB_FILENAME
        # ההורדה (100–200MB) נשמרת ליד האינדקס ולא ב-/tmp, שבחלק מההתקנות יושב
        # ב-RAM או במחיצה קטנה.
        self._download_dir = self._db_path.parent / ".download"
        self._connection: IndexConnection | None = None
        self._state: _State | None = None
        self._building = False
        self._downloading = False
        self._lock = asyncio.Lock()
        # חיבור SQLite אחד משותף לכל ה-executor threads, ושתי שאילתות
        # במקביל עליו מחזירות שורות שבורות. גם החלפת הקובץ קורית תחתיו.
        self._db_lock = threading.Lock()
        # מורם בכיבוי ובהסרה; הבנייה ב-executor בודקת אותו ונעצרת.
        self._cancel = threading.Event()
        self._task: asyncio.Task[bool] | None = None
        # ניסיון חוזר אחרי בנייה שנכשלה, בהמתנה שגדלה; מתאפס בהצלחה.
        self._failures = 0
        self._retry: CALLBACK_TYPE | None = None
        self._last_corrupt: float | None = None
        self.last_build: dict[str, int] | None = None
        self.last_error: str | None = None
        # פרופילים מפוענחים: אותן נסיעות נשאלות כל דקה כש-curlbus למטה.
        self._profiles: OrderedDict[int, Profile] = OrderedDict()
        self._profiles_of: IndexConnection | None = None

    @property
    def available(self) -> bool:
        return self._connection is not None

    def covers(self, stop_code: int) -> bool:
        """האם לוח ריק בתחנה הזו אומר שאין שירות, ולא שהוא לא נשמר."""
        state = self._state
        return state is not None and (
            state.schema >= PROFILE_SCHEMA or stop_code in state.stops
        )

    @property
    def schema(self) -> int | None:
        return self._state.schema if self._state else None

    @property
    def built(self) -> str | None:
        """מתי נבנה האינדקס הפתוח, כפי שנרשם ב-meta."""
        return self._state.built if self._state else None

    @property
    def building(self) -> bool:
        """האם רענון רץ עכשיו. האינדקס הקיים ממשיך לענות בזמן הזה."""
        return self._building

    @property
    def build_task(self) -> asyncio.Task[bool] | None:
        """The refresh in flight, which a config flow can show progress for."""
        return None if self._task is None or self._task.done() else self._task

    @property
    def db_path(self) -> Path:
        """הקובץ הפתוח, או המקום שבו ייבנה הבא."""
        return self._state.path if self._state else self._db_path

    @property
    def coverage_end(self) -> date | None:
        """היום האחרון שיש לו שירות באינדקס הפתוח."""
        return self._state.coverage_end if self._state else None

    # -- lifecycle ----------------------------------------------------------

    async def async_load(self) -> bool:
        """Open an existing index, if there is one and it is still readable."""
        await self._hass.async_add_executor_job(self._load)
        if self._state is None:
            return False
        if self._state.schema != SCHEMA_VERSION:
            # Still answers every query; the next refresh replaces it.
            _LOGGER.info("GTFS index predates this version; rebuilding")
        self.async_check_coverage()
        return True

    def _load(self) -> None:
        # שאריות מבנייה שקרסה באמצע לא ישמשו אף אחד, ותופסות מאות MB.
        shutil.rmtree(self._download_dir, True)
        try:
            remove_leftovers(self._db_path)
        except OSError as err:
            _LOGGER.warning("Could not remove an unfinished GTFS index: %s", err)
        with self._db_lock:
            self._open_best()
        if self._state is not None and self._state.path == self._db_path:
            self._remove_legacy()

    def _open_best(self) -> None:
        """פותח את האינדקס החדש, ובלעדיו את הישן. תחת ``_db_lock``."""
        self._close_locked()
        for path in (self._db_path, self._legacy_path):
            # רק הקובץ החדש לעולם לא נכתב אחרי שהוחלף.
            connection: IndexConnection | None = None
            try:
                if not path.exists():
                    continue
                connection = connect(path, immutable=path == self._db_path)
                schema = connection.schema
                if schema is None or not schema_is_readable(schema):
                    # Querying it would mean crashing on a missing column.
                    _LOGGER.info("GTFS index schema %s is unreadable", schema)
                    connection.close()
                    continue
                state = _State(
                    path,
                    stored_version(connection),
                    schema,
                    stored_built(connection),
                    stored_coverage_end(connection),
                    stored_max_sec(connection),
                    legacy_stop_codes(connection),
                )
            except (sqlite3.Error, OSError) as err:
                _LOGGER.warning("GTFS index %s is unusable: %s", path, err)
                if connection is not None:
                    connection.close()
                continue
            self._connection, self._state = connection, state
            return

    def _close_locked(self) -> None:
        connection, self._connection, self._state = self._connection, None, None
        if connection is not None:
            connection.close()

    def _remove_legacy(self) -> None:
        """מוחק את האינדקס מהמיקום הישן. כשל כאן לא פוגע בכלום, ורק נרשם."""
        folder = self._legacy_path.parent
        try:
            if not folder.exists():
                return
            shutil.rmtree(folder / ".download", True)
            remove_leftovers(self._legacy_path)
            self._legacy_path.unlink(missing_ok=True)
            # נכשל אם נשאר בתיקייה קובץ שאינו שלנו, ואז היא נשארת.
            folder.rmdir()
        except OSError as err:
            _LOGGER.warning("Could not remove the old GTFS index folder: %s", err)

    @callback
    def async_check_coverage(self, today: date | None = None) -> None:
        """פותח תקלה כשלוח הזמנים הפתוח עומד להיגמר, ומוחק אותה כשהוא תקין.

        רץ בטעינה, בכל בדיקה יומית ובסוף כל בנייה, ולא רק כשבנייה נכשלת: אם משרד
        התחבורה יפסיק לעדכן את הקובץ, ה-ETag לא ישתנה ושום בנייה לא תנוסה.
        """
        coverage_end = self.coverage_end
        if coverage_end is None:
            return
        today = today or datetime.now(ISRAEL_TZ).date()
        if coverage_end < today + INDEX_COVERAGE_WARNING:
            ir.async_create_issue(
                self._hass,
                DOMAIN,
                ISSUE_INDEX_STALE,
                is_fixable=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_INDEX_STALE,
                translation_placeholders={"date": coverage_end.isoformat()},
                # דיאלוג התיקון מציג את התאריך, והוא מקבל רק את data של התקלה.
                data={"date": coverage_end.isoformat()},
            )
        else:
            ir.async_delete_issue(self._hass, DOMAIN, ISSUE_INDEX_STALE)

    @callback
    def async_cancel_retry(self) -> None:
        if self._retry is not None:
            self._retry()
            self._retry = None

    @callback
    def _async_schedule_retry(self) -> None:
        """בנייה שנכשלה מנוסה שוב בעוד 15 דק', שעה, 6 שעות, ואז פעם ביום."""
        self.async_cancel_retry()
        delay = INDEX_RETRY_DELAYS[min(self._failures, len(INDEX_RETRY_DELAYS)) - 1]

        @callback
        def _async_retry(_now: Any) -> None:
            self._retry = None
            self.async_schedule_refresh()

        _LOGGER.info("Retrying the GTFS index in %s", delay)
        self._retry = async_call_later(self._hass, delay, _async_retry)

    async def async_close(self) -> None:
        await self._hass.async_add_executor_job(self._close)

    def _close(self) -> None:
        with self._db_lock:
            self._close_locked()

    @callback
    def async_shutdown(self) -> None:
        """HA נכבה: בנייה ב-executor נעצרת עכשיו, ולא אחרי שהיא תסתיים."""
        self._cancel.set()
        self.async_cancel_retry()

    async def async_discard(self) -> None:
        """האינטגרציה הוסרה: עוצר הכול, ורק אז מוחק את הקבצים.

        מחיקה באמצע בנייה הייתה מחזירה את התיקייה בסופה.
        """
        self._cancel.set()
        self.async_cancel_retry()
        if self._downloading and self._task is not None:
            self._task.cancel()
        async with self._lock:
            await self.async_close()
            await self._hass.async_add_executor_job(self._delete_files)
            self._failures = 0
            self.last_error = None
            self._cancel.clear()

    def _delete_files(self) -> None:
        folder = self._db_path.parent
        try:
            if folder.exists():
                shutil.rmtree(folder)
        except OSError as err:
            _LOGGER.warning("Could not remove the GTFS index folder: %s", err)
        self._remove_legacy()

    @callback
    def async_ensure(self) -> None:
        """בונה אינדקס אם אין, ואם שום בנייה לא רצה או מתוזמנת כבר."""
        if not self.available and self.build_task is None and self._retry is None:
            self.async_schedule_refresh()

    @callback
    def async_schedule_refresh(self, force: bool = False) -> asyncio.Task[bool]:
        """Refresh in the background, and hand back the task to wait on.

        Every refresh goes through here so that anything needing the index --
        a config flow above all -- can find the one in flight instead of
        concluding there is none and giving up. רענון רגיל מצטרף לזה שכבר רץ,
        ורק בנייה כפויה ממתינה בתור אחריו.
        """
        if not force and (running := self.build_task) is not None:
            return running
        self._task = self._hass.async_create_background_task(
            self.async_refresh(force), f"{DOMAIN}-gtfs-refresh"
        )
        return self._task

    async def async_refresh(self, force: bool = False) -> bool:
        """בונה מחדש אם הפיד או הסכמה השתנו. מחזיר True אם נבנה.

        התחנות שהוגדרו לא משחקות כאן תפקיד: האינדקס מכסה את כולן.
        """
        async with self._lock:
            if self._cancel.is_set():
                return False
            rebuilt = await self._async_refresh(force)
            if self._cancel.is_set():
                return rebuilt
            if self.last_error is None:
                self._failures = 0
                self.async_cancel_retry()
            else:
                self._failures += 1
                self._async_schedule_retry()
            self.async_check_coverage()
            return rebuilt

    async def _async_refresh(self, force: bool) -> bool:
        self._building = True
        try:
            version = await self._downloader.async_version()
            state = self._state
            if (
                not force
                and state is not None
                and state.version == version.token
                and state.schema == SCHEMA_VERSION
            ):
                _LOGGER.debug("GTFS feed unchanged (%s)", version.token)
                self.last_error = None
                return False
            await self._async_build(version)
            self.last_error = None
            ir.async_delete_issue(self._hass, DOMAIN, ISSUE_INDEX_FAILED)
            return True
        except BuildCancelledError:
            _LOGGER.debug("GTFS index build cancelled")
            self.last_error = None
            return False
        except (GtfsError, OSError, sqlite3.Error) as err:
            self.last_error = str(err) or type(err).__name__
            _LOGGER.error("GTFS index refresh failed: %s", self.last_error)
        # גבול משימת הרקע: תקלה לא צפויה היא עדיין בנייה שנכשלה, ובלי זה היא
        # הייתה נבלעת, בלי ניסיון חוזר ובלי הודעה למשתמש.
        except Exception as err:
            self.last_error = f"{type(err).__name__}: {err}"
            _LOGGER.exception("Unexpected failure building the GTFS index")
        finally:
            self._building = False
        if not self.available:
            # Without an index there is no timetable at all, so light rail,
            # the cable lines and rail have nothing to show. Worth telling
            # the user about rather than silently degrading.
            ir.async_create_issue(
                self._hass,
                DOMAIN,
                ISSUE_INDEX_FAILED,
                # repairs.py מריץ את הבנייה מתוך הדיאלוג עצמו.
                is_fixable=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_INDEX_FAILED,
                translation_placeholders={"error": self.last_error},
            )
        return False

    async def _async_build(self, version: FeedVersion) -> None:
        try:
            self._downloading = True
            try:
                version, files, members = await self._async_download(version)
            finally:
                self._downloading = False
            # האינדקס הקיים פתוח ועונה כל הבנייה, עד ההחלפה.
            stats = await self._async_stage(version, files, members)
            await self._hass.async_add_executor_job(self._swap)
        finally:
            await self._hass.async_add_executor_job(
                shutil.rmtree, self._download_dir, True
            )
        self.last_build = stats
        _LOGGER.info(
            "Built GTFS index: %s stops, %s routes, %s trips on %s profiles, "
            "%s shapes from %s scanned rows (%.1f MB)",
            f"{stats['stops']:,}",
            f"{stats['routes']:,}",
            f"{stats['trips']:,}",
            f"{stats['profiles']:,}",
            f"{stats['shapes']:,}",
            f"{stats['stop_times_scanned']:,}",
            stats["db_bytes"] / 1048576,
        )

    async def _async_download(
        self, version: FeedVersion
    ) -> tuple[FeedVersion, dict[str, Path], dict[str, ZipMember]]:
        """מוריד את קבצי הפיד. פיד שהוחלף באמצע מתחיל מחדש, פעם אחת.

        גם דף שגיאה נראה כמו קובץ שהוחלף, ולכן בודקים שהגרסה באמת השתנתה.
        """
        try:
            return (version, *await self._async_fetch(version))
        except FeedChangedError as err:
            latest = await self._downloader.async_version()
            if latest.token == version.token:
                raise
            _LOGGER.info("The GTFS feed was replaced mid-download (%s)", err)
        return (latest, *await self._async_fetch(latest))

    async def _async_fetch(
        self, version: FeedVersion
    ) -> tuple[dict[str, Path], dict[str, ZipMember]]:
        members = await self._downloader.async_members(version)
        missing = [name for name in MEMBERS if name not in members]
        if not any(name in members for name in CALENDAR_MEMBERS):
            missing.append(" or ".join(CALENDAR_MEMBERS))
        if missing:
            raise GtfsError(f"GTFS feed is missing {', '.join(missing)}")
        wanted = [*MEMBERS, *(name for name in OPTIONAL_MEMBERS if name in members)]
        await self._hass.async_add_executor_job(
            self._prepare_download, sum(members[name].compress_size for name in wanted)
        )
        files: dict[str, Path] = {}
        for name in wanted:
            if self._cancel.is_set():
                raise BuildCancelledError("the timetable build was cancelled")
            files[name] = self._download_dir / f"{name}.deflate"
            await self._downloader.async_fetch_member(
                members[name], files[name], version
            )
        return files, members

    def _prepare_download(self, download_bytes: int) -> None:
        """יוצר את התיקייה, ומוודא מקום לפני שממלאים את הדיסק של HA."""
        self._download_dir.mkdir(parents=True, exist_ok=True)
        current = self._db_path.stat().st_size if self._db_path.exists() else 0
        # קבצי הפיד, ועוד האינדקס החדש וטבלאות העזר שלו.
        needed = download_bytes + 3 * max(current, INDEX_MIN_FREE_BYTES)
        free = shutil.disk_usage(self._download_dir).free
        if free < needed:
            raise GtfsError(
                f"not enough disk space to build the timetable: {needed >> 20} MB "
                f"needed, {free >> 20} MB free"
            )

    async def _async_stage(
        self,
        version: FeedVersion,
        files: dict[str, Path],
        members: dict[str, ZipMember],
    ) -> dict[str, int]:
        abandoned = threading.Event()
        job = self._hass.async_add_executor_job(
            stage_index,
            files,
            self._db_path,
            version.token,
            members,
            lambda: abandoned.is_set() or self._cancel.is_set(),
        )
        try:
            # wait ולא shield, שב-Python 3.14 רושם ביומן שגיאה שכבר טופלה
            # (gh-156321). שניהם לא מבטלים את ה-job.
            await asyncio.wait({job})
        except asyncio.CancelledError:
            # ביטול המשימה לא עוצר את ה-thread. מסמנים לו, ומחכים שיצא לפני
            # שמוחקים לו את הקבצים.
            abandoned.set()
            with contextlib.suppress(Exception):
                await job
            raise
        return job.result()

    def _swap(self) -> None:
        """מחליף את האינדקס תחת המנעול: שאילתה ממתינה רגע, ולא נכשלת."""
        if self._cancel.is_set():
            remove_leftovers(self._db_path)
            raise BuildCancelledError("the timetable build was cancelled")
        with self._db_lock:
            self._close_locked()
            try:
                activate_index(self._db_path)
            finally:
                self._open_best()
        if self._state is None or self._state.path != self._db_path:
            raise GtfsError("the new GTFS index could not be opened")
        self._remove_legacy()

    # -- an index that turns out to be damaged --------------------------------

    @callback
    def _async_handle_corrupt(self, connection: IndexConnection) -> None:
        """קובץ פגום נסגר, נמחק ונבנה מחדש. פגיעה חוזרת באותו יום ממתינה יותר.

        בלי ההמתנה, דיסק תקול היה גורר הורדה של 170MB שוב ושוב.
        """
        if self._connection is not connection or self._cancel.is_set():
            return
        now = time.monotonic()
        repeated = (
            self._last_corrupt is not None
            and now - self._last_corrupt < INDEX_CORRUPT_WINDOW.total_seconds()
        )
        self._last_corrupt = now
        self._hass.async_create_background_task(
            self._async_recover(connection, repeated), f"{DOMAIN}-gtfs-recover"
        )

    async def _async_recover(self, connection: IndexConnection, repeated: bool) -> None:
        dropped = await self._hass.async_add_executor_job(self._drop, connection)
        if not dropped:
            return
        _LOGGER.error("The GTFS index is corrupt; it was removed and will be rebuilt")
        async with self._lock:
            # בנייה שכבר רצה אולי פתרה את זה בינתיים.
            if self.available or self._cancel.is_set():
                return
            if repeated:
                self._failures += 1
                self._async_schedule_retry()
                return
        self.async_schedule_refresh()

    def _drop(self, connection: IndexConnection) -> bool:
        with self._db_lock:
            if self._connection is not connection or self._state is None:
                return False
            path = self._state.path
            self._close_locked()
            try:
                path.unlink(missing_ok=True)
            except OSError as err:
                _LOGGER.warning("Could not remove the corrupt GTFS index: %s", err)
        return True

    # -- queries ------------------------------------------------------------

    def _read(
        self, func: Callable[..., _T], *args: Any
    ) -> tuple[IndexConnection, _T | sqlite3.Error | zlib.error]:
        """מריץ שאילתה על החיבור הפתוח. חוסם, ולכן רק מתוך ה-executor."""
        with self._db_lock:
            connection = self._connection
            if connection is None:
                raise GtfsError("the GTFS index is not built yet")
            try:
                return connection, func(connection, *args)
            except (sqlite3.Error, zlib.error) as err:
                return connection, err

    async def _query(self, func: Callable[..., _T], *args: Any) -> _T:
        connection, result = await self._hass.async_add_executor_job(
            self._read, func, *args
        )
        if isinstance(result, sqlite3.Error | zlib.error):
            code = getattr(result, "sqlite_errorcode", None)
            if code is not None and (code & 0xFF) in _CORRUPT_CODES:
                self._async_handle_corrupt(connection)
            raise GtfsError(f"the GTFS index could not be read: {result}") from result
        return result

    async def async_stop(self, code: int) -> Stop | None:
        return await self._query(get_stop, int(code))

    async def async_search(self, query: str, limit: int = 25) -> list[Stop]:
        return await self._query(search_stops, query, limit)

    async def async_routes_at_stop(self, code: int) -> list[RouteInfo]:
        return await self._query(routes_at_stop, int(code))

    async def async_route_stops(self, route_id: int) -> list[RouteStop]:
        return await self._query(route_stops, int(route_id))

    async def async_route_shape(self, route_id: int) -> list[list[float]] | None:
        return await self._query(route_shape, int(route_id))

    async def async_nearest_stops(
        self, lat: float, lon: float, limit: int
    ) -> list[tuple[Stop, float]]:
        """התחנות הקרובות לנקודה, עם המרחק במטרים, מהקרובה לרחוקה.

        ריבוע שגדל בשלבים במקום סריקה של כל 35 אלף התחנות: בעיר הריבוע הראשון
        כבר מספיק. נקודה מחוץ לישראל לא מוצאת כלום ומחזירה רשימה ריקה.
        """
        found: list[Stop] = []
        for half in NEARBY_SEARCH_BOXES:
            found = await self._query(stops_in_box, lat, lon, half)
            if len(found) >= limit:
                break
        measured = [
            (stop, metres)
            for stop in found
            if stop.lat is not None
            and stop.lon is not None
            and (metres := distance(lat, lon, stop.lat, stop.lon)) is not None
        ]
        measured.sort(key=lambda item: item[1])
        return measured[:limit]

    async def async_next_departure(
        self, code: int, now: datetime | None = None
    ) -> Arrival | None:
        """הנסיעה המתוכננת הבאה בתחנה, עד כמה ימים קדימה (שבת וחג צמודים)."""
        moment = (now or datetime.now(ISRAEL_TZ)).astimezone(ISRAEL_TZ)
        return await self._query(
            next_scheduled,
            int(code),
            moment,
            moment + NEXT_SERVICE_DAYS,
            self._state.max_sec if self._state else None,
        )

    async def async_departures(
        self,
        code: int,
        now: datetime | None = None,
        hours: int = 3,
        lookback: timedelta = TIMETABLE_LOOKBACK,
    ) -> list[Arrival]:
        """לוח הזמנים מ-``lookback`` אחורה, כדי שגם נסיעה באיחור תזוהה."""
        moment = (now or datetime.now(ISRAEL_TZ)).astimezone(ISRAEL_TZ)
        return await self._query(
            scheduled_arrivals,
            int(code),
            moment - lookback,
            moment + timedelta(hours=hours),
            self._state.max_sec if self._state else None,
        )

    async def async_trip_profiles(self, trip_idxs: Iterable[int]) -> dict[int, Profile]:
        """פרופילי הזמנים של הנסיעות, מה-cache או בקריאת executor אחת לחסרים."""
        wanted = set(trip_idxs)
        if not wanted:
            return {}
        cache = self._profiles
        # trip_idx הוא מספר פנימי של האינדקס, ולא עובר לאינדקס שמחליף אותו.
        if self._profiles_of is not self._connection:
            cache.clear()
            self._profiles_of = self._connection
        found = {idx: cache[idx] for idx in wanted if idx in cache}
        for idx in found:
            cache.move_to_end(idx)
        missing = wanted - found.keys()
        if not missing:
            return found
        connection = self._connection
        loaded = await self._query(trip_profiles, missing)
        # אינדקס שהוחלף באמצע לא ממלא את ה-cache של החדש.
        if connection is self._connection:
            for idx, profile in loaded.items():
                cache[idx] = profile
            while len(cache) > PROFILE_CACHE_SIZE:
                cache.popitem(last=False)
        found.update(loaded)
        return found
