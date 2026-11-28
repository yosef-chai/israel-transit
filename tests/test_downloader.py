"""Fetching selected members out of the remote archive.

The feed is about 170 MB, so the downloader reads the ZIP directory over byte
ranges and then streams one member at a time. These tests serve a real ZIP out
of memory through a fake session, so the range arithmetic and the local-header
skip are exercised for real.
"""

from __future__ import annotations

import asyncio
import importlib
import io
import threading
import zipfile
from collections.abc import Callable
from pathlib import Path

import aiohttp
import pytest
from conftest import PACKAGE

gtfs = importlib.import_module(f"{PACKAGE}.gtfs")

CONTENTS = {
    "agency.txt": b"agency_id,agency_name\n25,Tevel\n",
    "routes.txt": b"route_id,route_type\n34447,0\n",
    "stop_times.txt": b"trip_id,arrival_time\n"
    + b"".join(b"tram-%d,12:00:00\n" % i for i in range(3000)),
    "shapes.txt": b"shape_id,lat\n" + b"1,32.0\n" * 2000,  # never fetched
}
ETAG = '"abc:0"'


def _archive(compression: int = zipfile.ZIP_DEFLATED) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as archive:
        for name, payload in CONTENTS.items():
            archive.writestr(name, payload)
    return buffer.getvalue()


class _Response:
    def __init__(
        self,
        status: int,
        body: bytes,
        headers: dict[str, str],
        fail_after: int | None = None,
    ) -> None:
        self.status = status
        self.headers = headers
        self._body = body
        self._fail_after = fail_after

    async def __aenter__(self) -> _Response:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def read(self) -> bytes:
        assert self.status == 206, "the body of a refused response was read"
        return self._body

    @property
    def content(self) -> _Response:
        return self

    async def iter_chunked(self, size: int):
        assert self.status == 206, "the body of a refused response was read"
        if self._fail_after is not None:
            yield self._body[: self._fail_after]
            raise aiohttp.ClientPayloadError("connection lost")
        for start in range(0, len(self._body), size):
            yield self._body[start : start + size]


class _Session:
    """Serves byte ranges out of an in-memory archive, counting requests.

    ``change`` מקבל כל תשובה ומחזיר אחרת במקומה, כדי לדמות שרת שמתנהג אחרת.
    """

    def __init__(self, archive: bytes, fail_with: int | None = None) -> None:
        self.archive = archive
        self.fail_with = fail_with
        self.requests: list[tuple[int, int]] = []
        self.sent: list[dict[str, str]] = []
        self.headers = {"ETag": ETAG}
        self.change: Callable[[int, _Response], _Response] | None = None

    def get(self, url: str, headers: dict[str, str], timeout: object = None):
        if self.fail_with is not None:
            return _Response(self.fail_with, b"", {})
        first, last = headers["Range"].removeprefix("bytes=").split("-")
        start, end = int(first), int(last)
        self.requests.append((start, end))
        self.sent.append(headers)
        body = self.archive[start : end + 1]
        response = _Response(
            206,
            body,
            {
                **self.headers,
                "Content-Range": f"bytes {start}-{end}/{len(self.archive)}",
            },
        )
        if self.change is not None:
            response = self.change(len(self.requests), response)
        return response


@pytest.fixture
def archive() -> bytes:
    return _archive()


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gtfs, "_DOWNLOAD_RETRY_DELAY", 0)


async def _ready(session: _Session):
    """(מוריד, גרסה, members) אחרי קריאת המדריך, והמונה מאופס."""
    downloader = gtfs.GtfsDownloader(session, "http://feed")
    version = await downloader.async_version()
    members = await downloader.async_members(version)
    session.requests.clear()
    session.sent.clear()
    return downloader, version, members


async def test_the_feed_version_identifies_a_publication(archive: bytes) -> None:
    session = _Session(archive)
    version = await gtfs.GtfsDownloader(session, "http://feed").async_version()

    assert version.size == len(archive)
    assert version.token == f"{ETAG}||{len(archive)}"


@pytest.mark.parametrize(
    ("status", "headers"),
    [
        (200, {}),
        (200, {"Content-Range": "bytes 0-0/10"}),
        (206, {}),
        (206, {"Content-Range": "bytes 0-0/*"}),
    ],
)
async def test_a_feed_that_refuses_ranges_is_an_error(
    archive: bytes, status: int, headers: dict[str, str]
) -> None:
    session = _Session(archive)
    session.change = lambda _n, _r: _Response(status, b"", headers)
    with pytest.raises(gtfs.GtfsError, match="range requests"):
        await gtfs.GtfsDownloader(session, "http://feed").async_version()


async def test_an_http_error_is_reported_not_swallowed(archive: bytes) -> None:
    session = _Session(archive, fail_with=503)
    with pytest.raises(gtfs.GtfsError, match="503"):
        await gtfs.GtfsDownloader(session, "http://feed").async_version()


async def test_the_directory_is_read_with_a_couple_of_short_requests(
    archive: bytes,
) -> None:
    session = _Session(archive)
    downloader = gtfs.GtfsDownloader(session, "http://feed")
    version = await downloader.async_version()
    session.requests.clear()

    members = await downloader.async_members(version)

    assert set(members) == set(CONTENTS)
    assert members["stop_times.txt"].file_size == len(CONTENTS["stop_times.txt"])
    # A handful of bounded reads, never the whole archive. Each one is capped
    # by the 64 KB tail window.
    assert len(session.requests) <= 3
    assert all(end - start + 1 <= 65536 + 22 for start, end in session.requests)


async def test_fetching_a_member_yields_exactly_its_bytes(
    archive: bytes, tmp_path: Path
) -> None:
    downloader, version, members = await _ready(_Session(archive))

    target = tmp_path / "stop_times.deflate"
    member = members["stop_times.txt"]
    written = await downloader.async_fetch_member(member, target, version)

    assert written == member.compress_size
    # The saved bytes are a raw deflate stream: inflating them must give the
    # original member back, which proves the local header was skipped correctly.
    inflated = b"".join(gtfs.inflate([target.read_bytes()], member))
    assert inflated == CONTENTS["stop_times.txt"]


async def test_only_the_wanted_members_are_downloaded(
    archive: bytes, tmp_path: Path
) -> None:
    """A member nobody asked for must never be touched."""
    session = _Session(archive)
    downloader, version, members = await _ready(session)

    wanted = ("agency.txt", "routes.txt")
    for name in wanted:
        await downloader.async_fetch_member(members[name], tmp_path / name, version)

    # Exactly the two members, plus a 30-byte local-header probe for each.
    fetched = sum(end - start + 1 for start, end in session.requests)
    assert fetched == sum(members[n].compress_size for n in wanted) + 2 * 30

    # And nothing read overlaps the bytes belonging to shapes.txt.
    shapes = members["shapes.txt"]
    body_start = shapes.header_offset + 30 + len("shapes.txt")
    body_end = body_start + shapes.compress_size
    assert not any(
        start < body_end and end >= body_start for start, end in session.requests
    )


async def test_a_member_that_errors_midway_is_reported(
    archive: bytes, tmp_path: Path
) -> None:
    session = _Session(archive)
    downloader, version, members = await _ready(session)
    session.fail_with = 500

    with pytest.raises(gtfs.GtfsError, match="500"):
        await downloader.async_fetch_member(
            members["agency.txt"], tmp_path / "a", version
        )


# --- a connection that drops --------------------------------------------------


async def test_a_dropped_connection_resumes_where_it_stopped(
    archive: bytes, tmp_path: Path
) -> None:
    session = _Session(archive)
    downloader, version, members = await _ready(session)
    member = members["stop_times.txt"]

    def drop(n: int, response: _Response) -> _Response:
        if n != 2:  # 1 הוא הכותרת המקומית
            return response
        return _Response(206, response._body, response.headers, fail_after=100)

    session.change = drop
    target = tmp_path / "member"
    assert (
        await downloader.async_fetch_member(member, target, version)
        == member.compress_size
    )
    assert session.requests[2][0] == session.requests[1][0] + 100
    assert (
        b"".join(gtfs.inflate([target.read_bytes()], member))
        == (CONTENTS["stop_times.txt"])
    )


@pytest.mark.parametrize("raises", [True, False])
async def test_a_connection_that_keeps_dropping_gives_up(
    archive: bytes, tmp_path: Path, raises: bool
) -> None:
    session = _Session(archive)
    downloader, version, members = await _ready(session)

    def drop(n: int, response: _Response) -> _Response:
        if n == 1:
            return response
        if raises:
            return _Response(206, response._body, response.headers, fail_after=1)
        return _Response(206, response._body[:1], response.headers)

    session.change = drop
    with pytest.raises(gtfs.GtfsError, match="download failed"):
        await downloader.async_fetch_member(
            members["stop_times.txt"], tmp_path / "m", version
        )
    assert len(session.requests) == 1 + gtfs._DOWNLOAD_ATTEMPTS


async def test_a_member_longer_than_declared_is_refused(
    archive: bytes, tmp_path: Path
) -> None:
    session = _Session(archive)
    downloader, version, members = await _ready(session)
    session.change = lambda n, r: (
        r if n == 1 else _Response(206, r._body + b"extra", r.headers)
    )
    with pytest.raises(gtfs.GtfsError, match="longer"):
        await downloader.async_fetch_member(
            members["agency.txt"], tmp_path / "m", version
        )


# --- a feed that changes, or a server that answers something else -------------


@pytest.mark.parametrize("status", [200, 416])
async def test_anything_but_the_range_means_the_feed_changed(
    archive: bytes, tmp_path: Path, status: int
) -> None:
    """If-Range שלא תואם נותן 200 עם הכול, ואסור לקרוא את הגוף הזה."""
    session = _Session(archive)
    downloader, version, members = await _ready(session)
    session.change = lambda _n, _r: _Response(status, b"<html>", {})
    with pytest.raises(gtfs.FeedChangedError):
        await downloader.async_fetch_member(
            members["agency.txt"], tmp_path / "m", version
        )


@pytest.mark.parametrize(
    "headers",
    [
        {"ETag": '"other:0"', "Content-Range": None},
        {"ETag": ETAG, "Content-Range": "bytes {0}-{1}/999999"},
    ],
)
async def test_a_replaced_feed_is_caught_at_the_first_response(
    archive: bytes, tmp_path: Path, headers: dict[str, str | None]
) -> None:
    session = _Session(archive)
    downloader, version, members = await _ready(session)

    def change(n: int, response: _Response) -> _Response:
        start, end = session.requests[-1]
        template = headers["Content-Range"]
        return _Response(
            206,
            response._body,
            {
                "ETag": str(headers["ETag"]),
                "Content-Range": template.format(start, end)
                if template
                else response.headers["Content-Range"],
            },
        )

    session.change = change
    with pytest.raises(gtfs.FeedChangedError, match="changed"):
        await downloader.async_fetch_member(
            members["agency.txt"], tmp_path / "m", version
        )


@pytest.mark.parametrize(
    ("headers", "message"),
    [
        ({}, "Content-Range"),
        ({"Content-Range": "bytes 0-0/{total}"}, "different range"),
        ({"Content-Encoding": "gzip"}, "compressed"),
    ],
)
async def test_a_range_response_is_checked_before_it_is_used(
    archive: bytes, tmp_path: Path, headers: dict[str, str], message: str
) -> None:
    session = _Session(archive)
    downloader, version, members = await _ready(session)
    session.change = lambda _n, r: _Response(
        206, r._body, {k: v.format(total=len(archive)) for k, v in headers.items()}
    )
    with pytest.raises(gtfs.GtfsError, match=message):
        await downloader.async_fetch_member(
            members["agency.txt"], tmp_path / "m", version
        )


async def test_a_short_range_is_an_error(archive: bytes) -> None:
    session = _Session(archive)
    downloader = gtfs.GtfsDownloader(session, "http://feed")
    version = await downloader.async_version()
    session.change = lambda _n, r: _Response(206, r._body[:-1], r.headers)
    with pytest.raises(gtfs.GtfsError, match="short"):
        await downloader.async_members(version)


async def test_an_archive_that_points_outside_itself_is_an_error(
    archive: bytes, tmp_path: Path
) -> None:
    downloader, version, members = await _ready(_Session(archive))
    for changes in ({"header_offset": 1 << 40}, {"compress_size": 1 << 40}):
        fields = {
            name: getattr(members["agency.txt"], name)
            for name in gtfs.ZipMember.__slots__
        }
        with pytest.raises(gtfs.GtfsError, match="outside"):
            await downloader.async_fetch_member(
                gtfs.ZipMember(**{**fields, **changes}), tmp_path / "m", version
            )


async def test_a_member_that_would_not_fit_is_refused(
    archive: bytes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    downloader, version, members = await _ready(_Session(archive))
    monkeypatch.setattr(gtfs, "_MAX_MEMBER_BYTES", 10)
    with pytest.raises(gtfs.GtfsError, match="large"):
        await downloader.async_fetch_member(
            members["agency.txt"], tmp_path / "m", version
        )


async def test_an_uncompressed_member_is_refused(tmp_path: Path) -> None:
    session = _Session(_archive(zipfile.ZIP_STORED))
    downloader, version, members = await _ready(session)
    with pytest.raises(gtfs.GtfsError, match="compression"):
        await downloader.async_fetch_member(
            members["agency.txt"], tmp_path / "m", version
        )


# --- what is sent -------------------------------------------------------------


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"ETag": ETAG}, ETAG),
        # ETag חלש אסור ב-If-Range, וגם תאריך אסור כשיש ETag.
        (
            {
                "ETag": 'W/"abc"',
                "Last-Modified": "Fri, 27 Nov 2026 17:50:09 GMT",
                "Date": "Sat, 28 Nov 2026 19:00:00 GMT",
            },
            None,
        ),
        (
            {
                "Last-Modified": "Fri, 27 Nov 2026 17:50:09 GMT",
                "Date": "Sat, 28 Nov 2026 19:00:00 GMT",
            },
            "Fri, 27 Nov 2026 17:50:09 GMT",
        ),
        # עודכן ממש עכשיו, ולכן התאריך אינו validator חזק.
        (
            {
                "Last-Modified": "Fri, 27 Nov 2026 17:50:09 GMT",
                "Date": "Fri, 27 Nov 2026 17:50:10 GMT",
            },
            None,
        ),
        ({"Last-Modified": "junk", "Date": "junk"}, None),
        ({"Last-Modified": "Fri, 27 Nov 2026 17:50:09 GMT"}, None),
        ({}, None),
    ],
)
async def test_if_range_is_sent_only_with_a_strong_validator(
    archive: bytes, headers: dict[str, str], expected: str | None
) -> None:
    session = _Session(archive)
    session.headers = headers
    downloader = gtfs.GtfsDownloader(session, "http://feed")
    await downloader.async_members(await downloader.async_version())

    assert "If-Range" not in session.sent[0]
    for sent in session.sent[1:]:
        assert sent.get("If-Range") == expected
    assert all(sent["Accept-Encoding"] == "identity" for sent in session.sent)


# --- the network itself -------------------------------------------------------


async def test_a_network_failure_becomes_a_gtfs_error(tmp_path: Path) -> None:
    class Broken:
        def get(self, url, headers, timeout=None):
            raise aiohttp.ClientError("connection reset")

    with pytest.raises(gtfs.GtfsError, match="unreachable"):
        await gtfs.GtfsDownloader(Broken(), "http://feed").async_version()


class _TimesOut:
    """A request that never answers within its ClientTimeout.

    aiohttp raises plain TimeoutError for that, which is not a ClientError;
    on a slow link it is the most likely failure of the largest member.
    """

    def get(self, url, headers, timeout=None):
        return self

    async def __aenter__(self):
        raise TimeoutError

    async def __aexit__(self, *exc: object) -> bool:
        return False


async def test_a_timed_out_version_check_becomes_a_gtfs_error() -> None:
    with pytest.raises(gtfs.GtfsError, match="unreachable"):
        await gtfs.GtfsDownloader(_TimesOut(), "http://feed").async_version()


async def test_a_timed_out_member_becomes_a_gtfs_error(
    archive: bytes, tmp_path: Path
) -> None:
    _, version, members = await _ready(_Session(archive))
    with pytest.raises(gtfs.GtfsError):
        await gtfs.GtfsDownloader(_TimesOut(), "http://feed").async_fetch_member(
            members["agency.txt"], tmp_path / "a", version
        )


async def test_leaving_a_huge_answer_does_not_download_it(tmp_path: Path) -> None:
    """socket אמיתי: שרת שמתעלם מ-Range ומתחיל לשלוח 170MB."""
    sent = 0
    closed = asyncio.Event()
    total = 170_000_000

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal sent
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % total)
        try:
            while sent < total:
                writer.write(b"x" * 65536)
                await writer.drain()
                sent += 65536
        except OSError:
            pass
        writer.close()
        closed.set()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with aiohttp.ClientSession() as session:
        downloader = gtfs.GtfsDownloader(session, f"http://127.0.0.1:{port}/")
        with pytest.raises(gtfs.FeedChangedError):
            await downloader._range(0, 9, gtfs.FeedVersion(ETAG, None, total, ETAG))
    await asyncio.wait_for(closed.wait(), 10)
    server.close()
    assert sent < total // 10


async def test_the_download_never_writes_on_the_event_loop(
    archive: bytes, tmp_path: Path
) -> None:
    """Home Assistant's loop protection catches this, and rightly.

    Opening the file and writing every chunk of it on the event loop stalls
    everything else in Home Assistant for the duration.
    """
    downloader, version, members = await _ready(_Session(archive))

    loop_thread = threading.current_thread()
    used: list[threading.Thread] = []
    real_open = Path.open

    def spy(self: Path, *args: object, **kwargs: object) -> object:
        used.append(threading.current_thread())
        return real_open(self, *args, **kwargs)

    Path.open = spy  # type: ignore[method-assign]
    try:
        await downloader.async_fetch_member(
            members["stop_times.txt"], tmp_path / "stop_times.deflate", version
        )
    finally:
        Path.open = real_open  # type: ignore[method-assign]

    assert used, "the member was never written"
    assert all(thread is not loop_thread for thread in used)
