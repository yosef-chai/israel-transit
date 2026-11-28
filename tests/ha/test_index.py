"""The GTFS index as Home Assistant drives it: loading, querying, refreshing.

Unlike the rest of the Home Assistant tests these use a real index built from
the miniature feed, so the executor plumbing and the SQL are exercised together.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import zlib
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from gtfs_fixture import MEMBERS as FEED
from gtfs_fixture import write_feed, zip_members
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from legacy_fixture import write_legacy

from custom_components.israel_transit import gtfs
from custom_components.israel_transit import index as gtfs_index
from custom_components.israel_transit.const import (
    DOMAIN,
    GTFS_DB_FILENAME,
    ISSUE_INDEX_FAILED,
    ISSUE_INDEX_STALE,
)
from custom_components.israel_transit.gtfs import (
    FeedChangedError,
    FeedVersion,
    GtfsError,
    ZipMember,
    build_index,
)
from custom_components.israel_transit.index import GtfsIndex

IL = timezone(timedelta(hours=3))
INDEX = "custom_components.israel_transit.index"
# הגרסה שהאינדקס של built_index נבנה ממנה.
V1 = FeedVersion("v1", None, 1234)


@pytest.fixture(autouse=True)
def _own_config_dir(hass: HomeAssistant, tmp_path: Path) -> None:
    """תיקיית ההגדרות של הטסטים משותפת, והאינדקס כאן אמיתי."""
    hass.config.config_dir = str(tmp_path / "config")


class FakeDownloader:
    """השרת של משרד התחבורה, בלי רשת: פיד אמיתי מהדיסק, וספירת הורדות."""

    def __init__(self, feed: dict[str, Path], etag: str) -> None:
        self.feed = feed
        self.version = FeedVersion(etag, None, 1234)
        self.fetched: list[str] = []
        self.before_fetch: Callable[[ZipMember], Any] | None = None

    async def async_version(self) -> FeedVersion:
        return self.version

    async def async_members(self, version: FeedVersion) -> dict[str, ZipMember]:
        return {
            name: ZipMember(name, packed, size, 0, crc)
            for name, (packed, size, crc) in zip_members(self.feed).items()
        }

    async def async_fetch_member(
        self, member: ZipMember, target: Path, version: FeedVersion
    ) -> int:
        if self.before_fetch is not None:
            await self.before_fetch(member)
        self.fetched.append(member.name)
        target.write_bytes(self.feed[member.name].read_bytes())
        return member.compress_size


def _serve(index: GtfsIndex, tmp_path: Path, etag: str = "v2", **members: Any) -> Any:
    """מחבר לאינדקס שרת שמגיש את הפיד הקטן."""
    folder = tmp_path / f"feed-{etag}"
    folder.mkdir(exist_ok=True)
    feed = write_feed(folder, {f"{k}.txt": v for k, v in members.items()})
    index._downloader = FakeDownloader(feed, etag)  # type: ignore[assignment]
    return index._downloader


def _block_staging(hass: HomeAssistant) -> tuple[asyncio.Event, threading.Event, Any]:
    """בנייה שנעצרת ב-executor עד ששחררו אותה."""
    staging, release = asyncio.Event(), threading.Event()
    real = gtfs.stage_index

    def stage(*args: Any) -> dict[str, int]:
        hass.loop.call_soon_threadsafe(staging.set)
        assert release.wait(10)
        return real(*args)

    return staging, release, patch(f"{INDEX}.stage_index", stage)


def _leftovers(index: GtfsIndex) -> list[str]:
    folder = index._db_path.parent
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


@pytest.fixture(autouse=True)
def _cancel_index_retries(hass: HomeAssistant):
    """בנייה שנכשלה קובעת ניסיון חוזר. בהתקנה הוא מבוטל בפריקה, כאן בסוף הטסט."""
    created: list[GtfsIndex] = []
    original = GtfsIndex.__init__

    def init(self: GtfsIndex, hass: HomeAssistant) -> None:
        original(self, hass)
        created.append(self)

    with patch.object(GtfsIndex, "__init__", init):
        yield
    for index in created:
        index.async_cancel_retry()


@pytest.fixture
async def built_index(hass: HomeAssistant, tmp_path: Path):
    """A GtfsIndex backed by a real, freshly built database.

    Closed afterwards: on Windows an open sqlite connection stops the next
    test from replacing the file, and under coverage nothing else closes it.
    """
    index = GtfsIndex(hass)
    build_index(write_feed(tmp_path), index.db_path, V1.token)
    yield index
    await index.async_close()


async def test_an_existing_index_is_opened(built_index: GtfsIndex) -> None:
    assert await built_index.async_load() is True
    assert built_index.available is True


async def test_an_index_older_than_the_queries_can_read_is_refused(
    built_index: GtfsIndex,
) -> None:
    """Otherwise the first query crashes on a column that is not there."""
    writable = sqlite3.connect(built_index.db_path)
    writable.execute("UPDATE meta SET value='0' WHERE key='schema'")
    writable.commit()
    writable.close()

    assert await built_index.async_load() is False
    assert built_index.available is False


async def test_a_missing_index_is_not_an_error(hass: HomeAssistant) -> None:
    """First run, before anything has been downloaded."""
    index = GtfsIndex(hass)
    index.db_path.unlink(missing_ok=True)

    assert await index.async_load() is False
    assert index.available is False


@pytest.mark.parametrize("present", [True, False])
async def test_loading_never_touches_the_disk_on_the_event_loop(
    built_index: GtfsIndex, present: bool
) -> None:
    """בדיקת קיום הקובץ חוסמת על אחסון איטי, כמו כל גישה אחרת לדיסק."""
    if not present:
        built_index.db_path.unlink()
    loop_thread = threading.current_thread()
    used: list[threading.Thread] = []
    real_exists = Path.exists

    def spy(self: Path, *args: object, **kwargs: object) -> bool:
        used.append(threading.current_thread())
        return real_exists(self, *args, **kwargs)  # type: ignore[arg-type]

    with patch.object(Path, "exists", spy):
        assert await built_index.async_load() is present

    assert used, "the index file was never checked"
    assert all(thread is not loop_thread for thread in used)


async def test_queries_before_the_index_exists_are_refused(
    hass: HomeAssistant,
) -> None:
    """The coordinator catches this and falls back to real-time alone."""
    index = GtfsIndex(hass)
    with pytest.raises(GtfsError, match="not built"):
        await index.async_stop(21023)


async def test_the_index_answers_every_query_the_card_makes(
    built_index: GtfsIndex,
) -> None:
    await built_index.async_load()

    stop = await built_index.async_stop(35962)
    assert stop is not None and stop.name == "הקוממיות" and stop.city == "בת ים"

    assert [s.code for s in await built_index.async_search("קוממיות")] == [35962]

    routes = await built_index.async_routes_at_stop(35962)
    assert {r.route_id for r in routes} == {34447, 34448, 960}

    pattern = await built_index.async_route_stops(34447)
    assert [p.stop.code for p in pattern] == [35962, 36307, 21023]
    assert [p.offset_seconds for p in pattern] == [0, 480, 1320]

    noon = datetime(2026, 8, 30, 11, 30, tzinfo=IL)  # a Sunday
    departures = await built_index.async_departures(35962, noon, hours=2)
    assert [d.eta.strftime("%H:%M") for d in departures] == ["12:00", "12:15", "12:30"]
    assert all(d.is_realtime is False for d in departures)


async def test_the_nearest_stops_come_closest_first(built_index: GtfsIndex) -> None:
    await built_index.async_load()

    # ליד הקוממיות. קרית אריה רחוקה ב-0.12 מעלות אורך, מחוץ לריבוע הגדול ביותר.
    found = await built_index.async_nearest_stops(32.0105, 34.7505, 3)

    assert [stop.code for stop, _ in found] == [35962, 21023]
    assert found[0][1] < 100
    assert await built_index.async_nearest_stops(52.37, 4.89, 3) == []


async def test_after_friday_service_the_next_one_is_on_sunday(
    built_index: GtfsIndex,
) -> None:
    """בפיד הקטן אין שירות בשישי ובשבת, מלבד נסיעת הלילה של חמישי (01:20)."""
    await built_index.async_load()
    friday_night = datetime(2026, 9, 4, 2, 0, tzinfo=IL)

    following = await built_index.async_next_departure(35962, friday_night)

    assert following is not None
    assert following.eta.strftime("%a %H:%M") == "Sun 12:00"


async def test_closing_releases_the_database(built_index: GtfsIndex) -> None:
    await built_index.async_load()
    await built_index.async_close()

    assert built_index.available is False
    with pytest.raises(GtfsError):
        await built_index.async_stop(35962)


async def test_an_unchanged_feed_is_not_rebuilt(
    built_index: GtfsIndex, tmp_path: Path
) -> None:
    """The whole point of storing the feed version with the index."""
    await built_index.async_load()
    server = _serve(built_index, tmp_path, "v1")

    assert await built_index.async_refresh() is False
    assert server.fetched == []


async def test_a_failed_build_raises_a_repair_issue(
    hass: HomeAssistant, issue_registry: ir.IssueRegistry
) -> None:
    """Losing the index silently removes light rail and rail from the card."""
    index = GtfsIndex(hass)
    with patch.object(
        index,
        "_downloader",
        **{"async_version": AsyncMock(side_effect=GtfsError("feed unreachable"))},
    ):
        assert await index.async_refresh() is False

    assert index.last_error == "feed unreachable"
    assert issue_registry.async_get_issue(DOMAIN, ISSUE_INDEX_FAILED) is not None


@pytest.mark.parametrize(
    "error",
    [
        OSError(28, "No space left on device"),
        sqlite3.OperationalError("database or disk is full"),
        KeyError("trip_id"),
        zlib.error("invalid stored block lengths"),
        RuntimeError("unexpected"),
    ],
)
async def test_any_failure_mid_build_is_reported_and_fixable(
    hass: HomeAssistant, issue_registry: ir.IssueRegistry, error: Exception
) -> None:
    """Not only feed errors: a full disk or a malformed row fails a build too.

    Left uncaught they ended the background task with nothing recorded -- no
    error for diagnostics, no issue, and a config flow waiting on a build that
    had already died.
    """
    index = GtfsIndex(hass)
    index.db_path.unlink(missing_ok=True)
    with (
        patch.object(index, "_downloader", **{"async_version": AsyncMock()}),
        patch.object(index, "_async_build", side_effect=error),
    ):
        assert await index.async_refresh() is False

    assert index.last_error
    assert index.building is False
    issue = issue_registry.async_get_issue(DOMAIN, ISSUE_INDEX_FAILED)
    assert issue is not None
    assert issue.is_fixable is True
    assert issue.translation_placeholders == {"error": index.last_error}


async def test_the_repair_issue_clears_once_a_build_succeeds(
    hass: HomeAssistant, tmp_path: Path, issue_registry: ir.IssueRegistry
) -> None:
    index = GtfsIndex(hass)
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_INDEX_FAILED,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_INDEX_FAILED,
    )

    _serve(index, tmp_path)
    assert await index.async_refresh() is True

    assert issue_registry.async_get_issue(DOMAIN, ISSUE_INDEX_FAILED) is None
    await index.async_close()


async def test_refreshes_join_the_one_in_flight_and_a_forced_one_queues(
    hass: HomeAssistant,
) -> None:
    index = GtfsIndex(hass)
    order: list[str] = []
    started, release = asyncio.Event(), asyncio.Event()

    async def fake_refresh(force: bool) -> bool:
        order.append(f"start {force}")
        started.set()
        await release.wait()
        order.append(f"done {force}")
        return True

    with patch.object(index, "_async_refresh", side_effect=fake_refresh):
        first = index.async_schedule_refresh()
        await started.wait()
        assert index.async_schedule_refresh() is first
        forced = index.async_schedule_refresh(force=True)
        assert forced is not first
        # מי שמחכה, מחכה לאחרון, והמנעול גורם לו לחכות לכל מה שלפניו.
        assert index.build_task is forced
        release.set()
        assert await first is True
        assert await forced is True

    assert order == ["start False", "done False", "start True", "done True"]
    assert index.build_task is None


async def test_ensure_builds_only_when_nothing_else_will(
    built_index: GtfsIndex,
) -> None:
    release = asyncio.Event()

    async def hold(_force: bool) -> bool:
        return await release.wait()

    with patch.object(built_index, "async_refresh", side_effect=hold) as refresh:
        built_index.async_ensure()
        running = built_index.build_task
        built_index.async_ensure()
        assert running is not None and built_index.build_task is running
        release.set()
        await running
        assert refresh.await_count == 1

        built_index._retry = lambda: None
        built_index.async_ensure()
        assert built_index.build_task is None
        built_index._retry = None

        await built_index.async_load()
        built_index.async_ensure()
        assert built_index.build_task is None


async def test_a_full_refresh_downloads_the_members_and_builds_the_index(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """The whole path: directory, per-member download, executor build, reload."""
    index = GtfsIndex(hass)
    server = _serve(index, tmp_path, "v9")
    assert await index.async_refresh() is True

    # The fixture is in the current format, so it has no calendar_dates.txt.
    assert sorted(server.fetched) == sorted(FEED)
    assert index.available is True
    assert index.last_build is not None
    assert index.last_build["stops"] == 4
    assert index.last_error is None
    assert index.covers(21023) and index.covers(1)

    # And it is genuinely queryable afterwards.
    stop = await index.async_stop(35962)
    assert stop is not None and stop.name == "הקוממיות"
    assert await index.async_route_shape(34447) is not None
    assert index.built is not None
    # מחוץ לגיבויים, ובלי שאריות.
    assert index.db_path == Path(hass.config.cache_path(DOMAIN)) / GTFS_DB_FILENAME
    assert _leftovers(index) == [GTFS_DB_FILENAME]
    await index.async_close()


async def test_a_feed_without_the_optional_members_still_builds(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """shapes.txt only adds the map; a feed without it is still a timetable."""
    index = GtfsIndex(hass)
    _serve(index, tmp_path, shapes=None)
    assert await index.async_refresh() is True

    assert index.last_build is not None and index.last_build["shapes"] == 0
    assert await index.async_route_shape(34447) is None
    await index.async_close()


async def test_a_stop_nobody_configured_has_its_buses(
    built_index: GtfsIndex, tmp_path: Path
) -> None:
    """שורש הבעיה: הוספת תחנה היא קריאה מהאינדקס, בלי הורדה ובלי בנייה."""
    await built_index.async_load()
    server = _serve(built_index, tmp_path)
    noon = datetime(2026, 8, 30, 12, 0, tzinfo=IL)

    for code, expected in ((21023, ["12:05", "12:45"]), (35962, ["12:15"])):
        arrivals = await built_index.async_departures(code, noon)
        buses = [a.eta.strftime("%H:%M") for a in arrivals if a.line_ref == "960"]
        assert buses == expected
        assert await built_index.async_next_departure(code, noon) is not None
    assert server.fetched == [] and built_index.build_task is None


# --- an index from an earlier version ---------------------------------------


@pytest.fixture
async def legacy_index(hass: HomeAssistant):
    """אינדקס סכמה 5 אמיתי, במיקום שבו גרסה 1.7 שמרה אותו."""
    index = GtfsIndex(hass)
    write_legacy(index._legacy_path)
    yield index
    await index.async_close()


async def test_the_old_index_answers_until_the_first_build(
    legacy_index: GtfsIndex, tmp_path: Path
) -> None:
    assert await legacy_index.async_load() is True
    assert legacy_index.schema == 5
    assert legacy_index.db_path == legacy_index._legacy_path
    # באינדקס הזה לוח ריק בתחנה שלא הוגדרה לא אומר שאין שירות.
    assert legacy_index.covers(21023) and not legacy_index.covers(35962)
    noon = datetime(2026, 8, 30, 11, 50, tzinfo=IL)
    [bus] = await legacy_index.async_departures(21023, noon, hours=1)
    assert bus.journey_ref == 123

    _serve(legacy_index, tmp_path)
    assert await legacy_index.async_refresh() is True
    assert legacy_index.db_path == legacy_index._db_path
    assert legacy_index.covers(35962)
    assert not legacy_index._legacy_path.parent.exists()
    assert await legacy_index.async_refresh() is False


async def test_a_failed_build_leaves_the_old_index_in_place(
    hass: HomeAssistant, legacy_index: GtfsIndex, tmp_path: Path
) -> None:
    await legacy_index.async_load()
    _serve(legacy_index, tmp_path, stop_times="trip_id\n")
    assert await legacy_index.async_refresh() is False
    assert legacy_index.last_error
    assert (await legacy_index.async_stop(21023)) is not None
    assert _leftovers(legacy_index) == []

    # וגם אחרי הפעלה מחדש.
    await legacy_index.async_close()
    restarted = GtfsIndex(hass)
    assert await restarted.async_load() is True
    assert restarted.schema == 5
    await restarted.async_close()


async def test_an_old_folder_that_cannot_be_deleted_is_only_reported(
    legacy_index: GtfsIndex, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    await legacy_index.async_load()
    foreign = legacy_index._legacy_path.parent / "notes.txt"
    foreign.write_text("mine")
    _serve(legacy_index, tmp_path)

    assert await legacy_index.async_refresh() is True
    assert legacy_index.last_error is None
    assert "Could not remove the old GTFS index folder" in caplog.text
    assert not legacy_index._legacy_path.exists()
    assert foreign.exists()


async def test_a_damaged_new_index_falls_back_to_the_old_one(
    legacy_index: GtfsIndex,
) -> None:
    legacy_index._db_path.parent.mkdir(parents=True)
    legacy_index._db_path.write_bytes(b"not a database" * 100)
    assert await legacy_index.async_load() is True
    assert legacy_index.schema == 5


async def test_a_leftover_old_folder_goes_once_the_new_index_opens(
    built_index: GtfsIndex,
) -> None:
    write_legacy(built_index._legacy_path)
    assert await built_index.async_load() is True
    assert not built_index._legacy_path.parent.exists()


# --- what goes wrong mid-build ----------------------------------------------


async def test_a_feed_replaced_mid_download_is_started_over_once(
    built_index: GtfsIndex, tmp_path: Path
) -> None:
    await built_index.async_load()
    server = _serve(built_index, tmp_path)
    newer = FeedVersion("v3", None, 1234)

    async def replaced(_member: ZipMember) -> None:
        if len(server.fetched) == 2 and server.version != newer:
            server.version = newer
            raise FeedChangedError("200")

    server.before_fetch = replaced
    assert await built_index.async_refresh() is True
    assert built_index._state is not None
    assert built_index._state.version == newer.token
    assert len(server.fetched) == 2 + len(FEED)


@pytest.mark.parametrize("keeps_changing", [True, False])
async def test_a_feed_that_stays_broken_fails_the_build(
    built_index: GtfsIndex, tmp_path: Path, keeps_changing: bool
) -> None:
    """דף שגיאה באותה גרסה, או פיד שמוחלף שוב ושוב: לא לולאה של הורדות."""
    await built_index.async_load()
    server = _serve(built_index, tmp_path)
    attempts = 0

    async def broken(_member: ZipMember) -> None:
        nonlocal attempts
        attempts += 1
        if keeps_changing:
            server.version = FeedVersion(f"v{attempts + 2}", None, 1234)
        raise FeedChangedError("the server answered 200 instead of 206")

    server.before_fetch = broken
    assert await built_index.async_refresh() is False
    assert attempts == (2 if keeps_changing else 1)
    assert built_index.last_error is not None and "200" in built_index.last_error
    assert (await built_index.async_stop(21023)) is not None
    assert _leftovers(built_index) == [GTFS_DB_FILENAME]


async def test_a_full_disk_is_refused_before_downloading(
    built_index: GtfsIndex, tmp_path: Path
) -> None:
    await built_index.async_load()
    server = _serve(built_index, tmp_path)
    with patch(f"{INDEX}.shutil.disk_usage") as usage:
        usage.return_value.free = 10 << 20
        assert await built_index.async_refresh() is False
    assert server.fetched == []
    assert built_index.last_error is not None
    assert "not enough disk space" in built_index.last_error
    assert built_index.available


async def test_a_damaged_download_never_replaces_the_index(
    built_index: GtfsIndex, tmp_path: Path
) -> None:
    await built_index.async_load()
    server = _serve(built_index, tmp_path)
    directory = await server.async_members(server.version)
    server.feed["trips.txt"].write_bytes(b"\xff" * 50)
    with patch.object(server, "async_members", AsyncMock(return_value=directory)):
        assert await built_index.async_refresh() is False
    assert built_index.last_error
    assert (await built_index.async_stop(21023)) is not None
    assert _leftovers(built_index) == [GTFS_DB_FILENAME]


async def test_a_failed_swap_leaves_the_index_answering(
    built_index: GtfsIndex, tmp_path: Path
) -> None:
    await built_index.async_load()
    _serve(built_index, tmp_path)
    with patch(f"{INDEX}.activate_index", side_effect=OSError(5, "I/O error")):
        assert await built_index.async_refresh() is False
    assert (await built_index.async_stop(21023)) is not None
    assert built_index._state is not None
    assert built_index._state.version == V1.token


async def test_queries_never_fail_while_the_index_is_replaced(
    built_index: GtfsIndex, tmp_path: Path
) -> None:
    await built_index.async_load()
    _serve(built_index, tmp_path)
    noon = datetime(2026, 8, 30, 11, 30, tzinfo=IL)
    done = False
    answered = 0

    async def ask() -> None:
        nonlocal answered
        while not done:
            arrivals = await built_index.async_departures(35962, noon, hours=2)
            assert len(arrivals) == 3
            found = await built_index.async_trip_profiles(a.trip_idx for a in arrivals)
            assert len(found) == 3
            assert await built_index.async_stop(21023) is not None
            answered += 1
            # ב-debug ה-executor לפעמים מסיים לפני ה-await, והוא לא מוותר על התור.
            await asyncio.sleep(0)

    askers = [asyncio.create_task(ask()) for _ in range(4)]
    try:
        for _ in range(5):
            assert await built_index.async_refresh(force=True) is True
    finally:
        done = True
    await asyncio.gather(*askers)
    assert answered > 5


# --- stopping ---------------------------------------------------------------


async def test_shutdown_stops_a_build_that_is_running(
    hass: HomeAssistant, built_index: GtfsIndex, tmp_path: Path
) -> None:
    await built_index.async_load()
    _serve(built_index, tmp_path)
    staging, release, blocked = _block_staging(hass)
    with blocked:
        task = built_index.async_schedule_refresh()
        await staging.wait()
        built_index.async_shutdown()
        release.set()
        assert await task is False
    # לא תקלה: אין הודעה למשתמש, אין ניסיון חוזר, והקודם נשאר.
    assert built_index.last_error is None and built_index._retry is None
    assert _leftovers(built_index) == [GTFS_DB_FILENAME]
    assert await built_index.async_refresh() is False


async def test_cancelling_the_build_task_waits_for_its_thread(
    hass: HomeAssistant, built_index: GtfsIndex, tmp_path: Path
) -> None:
    await built_index.async_load()
    _serve(built_index, tmp_path)
    staging, release, blocked = _block_staging(hass)
    with blocked:
        task = built_index.async_schedule_refresh()
        await staging.wait()
        task.cancel()
        hass.loop.call_later(0.05, release.set)
        with pytest.raises(asyncio.CancelledError):
            await task
    assert _leftovers(built_index) == [GTFS_DB_FILENAME]
    assert built_index.building is False
    # והבא בתור לא נתקע.
    assert await built_index.async_refresh() is True


@pytest.mark.parametrize("phase", ["download", "build"])
async def test_removal_mid_build_leaves_nothing_behind(
    hass: HomeAssistant, built_index: GtfsIndex, tmp_path: Path, phase: str
) -> None:
    await built_index.async_load()
    write_legacy(built_index._legacy_path)
    server = _serve(built_index, tmp_path)
    staging, release, blocked = _block_staging(hass)
    if phase == "download":

        async def hang(_member: ZipMember) -> None:
            staging.set()
            await asyncio.Event().wait()

        server.before_fetch = hang
    with blocked:
        task = built_index.async_schedule_refresh()
        await staging.wait()
        timer = hass.loop.call_later(0.05, release.set)
        await built_index.async_discard()
        timer.cancel()
    await asyncio.wait({task})
    assert not built_index.available
    assert not built_index._db_path.parent.exists()
    assert not built_index._legacy_path.parent.exists()

    # הוספה מחדש בלי הפעלה מחדש בונה כרגיל.
    server.before_fetch = None
    assert await built_index.async_refresh() is True


async def test_removal_before_the_first_new_build_deletes_the_old_folder(
    legacy_index: GtfsIndex,
) -> None:
    await legacy_index.async_load()
    await legacy_index.async_discard()
    assert not legacy_index._legacy_path.parent.exists()


async def test_one_folder_that_cannot_be_deleted_does_not_keep_the_other(
    legacy_index: GtfsIndex, caplog: pytest.LogCaptureFixture
) -> None:
    legacy_index._db_path.parent.mkdir(parents=True)
    real = gtfs_index.shutil.rmtree

    def denied(path: Path, ignore_errors: bool = False) -> None:
        if path == legacy_index._db_path.parent:
            raise OSError(13, "denied")
        real(path, ignore_errors)

    with patch(f"{INDEX}.shutil.rmtree", denied):
        await legacy_index.async_discard()
    assert "Could not remove the GTFS index folder" in caplog.text
    assert not legacy_index._legacy_path.parent.exists()


# --- a damaged index --------------------------------------------------------


def _corrupt(_connection: sqlite3.Connection) -> None:
    error = sqlite3.DatabaseError("database disk image is malformed")
    error.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
    raise error


async def test_a_corrupt_index_is_dropped_and_rebuilt_once(
    hass: HomeAssistant, built_index: GtfsIndex, tmp_path: Path
) -> None:
    await built_index.async_load()
    server = _serve(built_index, tmp_path, "v1")
    with pytest.raises(GtfsError):
        await built_index._query(_corrupt)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert built_index.available
    assert len(server.fetched) == len(FEED)

    # שוב באותו יום: ממתין, ולא מוריד 170MB בלולאה.
    with pytest.raises(GtfsError):
        await built_index._query(_corrupt)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not built_index.available
    assert built_index._retry is not None
    assert len(server.fetched) == len(FEED)


async def test_a_passing_read_error_keeps_the_index(built_index: GtfsIndex) -> None:
    await built_index.async_load()

    def busy(_connection: sqlite3.Connection) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    with pytest.raises(GtfsError):
        await built_index._query(busy)
    assert built_index.available


async def test_a_damaged_shape_is_an_index_error(built_index: GtfsIndex) -> None:
    await built_index.async_load()
    with pytest.raises(GtfsError):
        await built_index._query(lambda _connection: zlib.decompress(b"junk"))
    assert built_index.available


async def test_a_feed_missing_a_member_is_refused(
    hass: HomeAssistant, issue_registry: ir.IssueRegistry
) -> None:
    """A truncated publication must not produce a half-built index."""
    index = GtfsIndex(hass)
    index.db_path.unlink(missing_ok=True)

    with patch.object(
        index,
        "_downloader",
        **{
            "async_version": AsyncMock(),
            "async_members": AsyncMock(return_value={"agency.txt": None}),
        },
    ):
        assert await index.async_refresh() is False

    assert index.last_error is not None
    assert "stop_times.txt" in index.last_error
    assert issue_registry.async_get_issue(DOMAIN, ISSUE_INDEX_FAILED) is not None


# --- trying again after a failure, and a timetable running out --------------


async def test_a_failed_build_is_retried_sooner_than_tomorrow(
    hass: HomeAssistant,
) -> None:
    """15 דקות, שעה, 6 שעות, ואז פעם ביום; הצלחה מאפסת ומבטלת."""
    index = GtfsIndex(hass)
    index.db_path.unlink(missing_ok=True)
    delays: list[timedelta] = []

    def record(_hass: HomeAssistant, delay: timedelta, _action: object):
        delays.append(delay)
        return lambda: None

    failing = AsyncMock(side_effect=GtfsError("feed unreachable"))
    with (
        patch("custom_components.israel_transit.index.async_call_later", record),
        patch.object(index, "_downloader", **{"async_version": failing}),
    ):
        for _ in range(5):
            await index.async_refresh()
        assert delays == [
            timedelta(minutes=15),
            timedelta(hours=1),
            timedelta(hours=6),
            timedelta(hours=24),
            timedelta(hours=24),
        ]

        failing.side_effect = None
        with patch.object(index, "_async_build", AsyncMock()):
            await index.async_refresh()
    assert index._failures == 0
    assert index._retry is None


async def test_a_timetable_about_to_run_out_raises_an_issue_on_load(
    built_index: GtfsIndex, issue_registry: ir.IssueRegistry
) -> None:
    """הבדיקה רצה גם בלי שום בנייה: אם הקובץ קפא, ה-ETag לא ישתנה לעולם."""
    writable = sqlite3.connect(built_index.db_path)
    stale = (datetime.now(IL).date() + timedelta(days=1)).strftime("%Y%m%d")
    writable.execute("UPDATE meta SET value=? WHERE key='coverage_end'", (stale,))
    writable.commit()
    writable.close()

    assert await built_index.async_load() is True

    issue = issue_registry.async_get_issue(DOMAIN, ISSUE_INDEX_STALE)
    assert issue is not None and issue.is_fixable is True
    assert issue.data == {"date": built_index.coverage_end.isoformat()}

    # The same check with a later "today" -- or a fresh build -- clears it.
    built_index.async_check_coverage(today=datetime(2026, 1, 1).date())
    assert issue_registry.async_get_issue(DOMAIN, ISSUE_INDEX_STALE) is None


async def test_leftovers_of_an_interrupted_download_are_removed_on_load(
    built_index: GtfsIndex,
) -> None:
    leftover = built_index.db_path.parent / ".download" / "stop_times.txt.deflate"
    leftover.parent.mkdir(parents=True, exist_ok=True)
    leftover.write_bytes(b"x" * 1024)

    await built_index.async_load()

    assert not leftover.parent.exists()


# --- the index answers all the way through a rebuild ------------------------


async def test_the_index_keeps_answering_while_a_rebuild_runs(
    hass: HomeAssistant, tmp_path: Path, built_index: GtfsIndex
) -> None:
    """A build used to close the reader before it started.

    Regression: every card and every stop lost its timetable for the several
    minutes a build takes, which is most of what adding a stop cost -- and
    a read caught by the close crashed with sqlite3.InterfaceError, which
    reached the frontend as an unhandled WebSocket error.
    """
    assert await built_index.async_load() is True
    _serve(built_index, tmp_path)
    staging, release, blocked = _block_staging(hass)
    with blocked:
        task = built_index.async_schedule_refresh()
        await staging.wait()
        assert built_index.building is True
        # The whole point: still open, still answering, mid-build.
        assert built_index.available is True
        assert (await built_index.async_stop(21023)) is not None
        release.set()
        assert await task is True

    assert built_index.available is True
    assert (await built_index.async_stop(21023)) is not None


async def test_a_read_caught_by_the_swap_is_an_index_error_not_a_crash(
    built_index: GtfsIndex,
) -> None:
    """The swap closes the reader, and a read already on its way finds it shut.

    sqlite3 raises InterfaceError there, which is not an IsraelTransitError and
    so escaped every caller's handling.
    """
    assert await built_index.async_load() is True

    def close_then_query(connection: sqlite3.Connection, code: int) -> object:
        connection.close()
        return gtfs.get_stop(connection, code)

    with pytest.raises(GtfsError):
        await built_index._query(close_then_query, 21023)
