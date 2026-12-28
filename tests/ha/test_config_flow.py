"""The config flow, and the stop subentry flow that does the real work.

The integration itself takes no configuration; a stop is a subentry, added
from the "Add stop" button on the integration page. That split exists because
the stop table lives in a locally built index: a setup that demanded a stop up
front could only fail on a fresh install.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock

from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import (
    EVENT_DATA_ENTRY_FLOW_PROGRESSED,
    FlowResultType,
)
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.israel_transit.api import IsraelTransitError, RouteInfo
from custom_components.israel_transit.const import (
    CONF_DIRECTIONS,
    CONF_LINES,
    CONF_NEARBY,
    CONF_QUERY,
    CONF_RAIL_DESTINATION,
    CONF_SCAN_INTERVAL,
    CONF_STOP_CODE,
    CONF_STOP_NAME,
    CONF_WALK_MINUTES,
    DOMAIN,
    SUBENTRY_TYPE_STOP,
)

from .common import MockConfigEntry, async_capture_events
from .conftest import BUS_ROUTE, DANKAL, STOP, make_arrival, stop_device, stop_subentry

RAIL_ROUTE = RouteInfo(
    route_id=29950,
    line_ref="29950",
    short_name="",
    long_name="א<->נהריה-נהריה",
    agency="רכבת ישראל",
    route_type="2",
)


async def _add_integration(hass: HomeAssistant) -> MockConfigEntry:
    """Walk the one-click config flow, stopping before the chained subentry."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    return result["result"]


async def _add_stop(hass: HomeAssistant, entry: MockConfigEntry):
    """Start the "Add stop" flow the integration page offers."""
    return await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_TYPE_STOP), context={"source": SOURCE_USER}
    )


# --- the integration itself -------------------------------------------------


async def test_adding_the_integration_asks_for_nothing(
    hass: HomeAssistant, mock_index: AsyncMock
) -> None:
    """A stop cannot be chosen before the stop table exists, so it is not."""
    entry = await _add_integration(hass)

    assert entry.data == {}
    assert entry.unique_id == DOMAIN
    assert entry.subentries == {}


async def test_the_integration_is_added_only_once(
    hass: HomeAssistant, mock_index: AsyncMock, config_entry: MockConfigEntry
) -> None:
    config_entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_setup_leads_straight_into_adding_a_stop(
    hass: HomeAssistant, mock_index: AsyncMock
) -> None:
    """Otherwise setup finishes on an integration with nothing in it."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    flow_type, flow_id = result["next_flow"]
    assert flow_type == "config_subentries_flow"
    assert any(
        flow["flow_id"] == flow_id
        for flow in hass.config_entries.subentries.async_progress()
    )


# --- adding a stop ----------------------------------------------------------


async def test_a_single_match_is_added_straight_away(
    hass: HomeAssistant, mock_index: AsyncMock, config_entry: MockConfigEntry
) -> None:
    # The fixture entry already holds 21023, so add a different stop.
    mock_index.async_search.return_value = [DANKAL]
    config_entry.add_to_hass(hass)
    result = await _add_stop(hass, config_entry)
    assert result["step_id"] == "user"

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {CONF_QUERY: "35962"}
    )
    assert result["step_id"] == "settings"

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {CONF_LINES: ["1"], CONF_SCAN_INTERVAL: 90}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_STOP_CODE] == DANKAL.code
    assert result["data"][CONF_LINES] == ["1"]
    assert result["unique_id"] == str(DANKAL.code)


async def test_several_matches_offer_a_choice(
    hass: HomeAssistant, mock_index: AsyncMock, config_entry: MockConfigEntry
) -> None:
    mock_index.async_search.return_value = [STOP, DANKAL]
    config_entry.add_to_hass(hass)

    result = await _add_stop(hass, config_entry)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {CONF_QUERY: "ה"}
    )
    assert result["step_id"] == "pick_stop"

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {CONF_STOP_CODE: str(DANKAL.code)}
    )
    assert result["step_id"] == "settings"

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {CONF_SCAN_INTERVAL: 60}
    )
    assert result["data"][CONF_STOP_CODE] == DANKAL.code


async def test_a_search_with_no_results_asks_again(
    hass: HomeAssistant, mock_index: AsyncMock, config_entry: MockConfigEntry
) -> None:
    mock_index.async_search.return_value = []
    config_entry.add_to_hass(hass)

    result = await _add_stop(hass, config_entry)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {CONF_QUERY: "שדרות הבלתי אפשרי"}
    )

    assert result["step_id"] == "user"
    assert result["errors"] == {CONF_QUERY: "no_stops_found"}


async def test_a_broken_index_read_is_reported_not_swallowed(
    hass: HomeAssistant, mock_index: AsyncMock, config_entry: MockConfigEntry
) -> None:
    mock_index.async_search.side_effect = IsraelTransitError("database is locked")
    config_entry.add_to_hass(hass)

    result = await _add_stop(hass, config_entry)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {CONF_QUERY: "השלום"}
    )

    assert result["errors"] == {"base": "cannot_connect"}


async def test_the_same_stop_cannot_be_added_twice(
    hass: HomeAssistant, mock_index: AsyncMock, config_entry: MockConfigEntry
) -> None:
    """The fixture entry already carries stop 21023."""
    config_entry.add_to_hass(hass)

    result = await _add_stop(hass, config_entry)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {CONF_QUERY: "21023"}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


# --- reconfiguring one ------------------------------------------------------


async def test_reconfigure_updates_the_stop_in_place(
    hass: HomeAssistant, mock_index: AsyncMock, config_entry: MockConfigEntry
) -> None:
    config_entry.add_to_hass(hass)
    subentry = next(iter(config_entry.subentries.values()))

    result = await hass.config_entries.subentries.async_init(
        (config_entry.entry_id, SUBENTRY_TYPE_STOP),
        context={"source": "reconfigure", "subentry_id": subentry.subentry_id},
    )
    assert result["step_id"] == "reconfigure"

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {CONF_LINES: ["36", "91"], CONF_SCAN_INTERVAL: 120}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    updated = config_entry.subentries[subentry.subentry_id]
    assert updated.data[CONF_LINES] == ["36", "91"]
    assert updated.data[CONF_SCAN_INTERVAL] == 120
    # The stop itself is untouched; only its settings changed.
    assert updated.data[CONF_STOP_CODE] == 21023


TO_BEITAR = replace(
    BUS_ROUTE,
    route_id=28770,
    line_ref="28770",
    short_name="410",
    long_name="כפר עציון<->עירייה-ביתר עילית-1#",
    headsign="ביתר עילית",
)
TO_BEITAR_ALTERNATIVE = replace(
    TO_BEITAR,
    route_id=43247,
    line_ref="43247",
    long_name="כפר עציון<->עירייה-ביתר עילית-12",
)
TO_ETZION = replace(
    TO_BEITAR,
    route_id=28771,
    line_ref="28771",
    long_name="עירייה-ביתר עילית<->כפר עציון-2#",
    headsign="כפר עציון",
)


async def _reconfigure(
    hass: HomeAssistant, entry: MockConfigEntry, settings: dict
) -> tuple[dict[str, str], dict]:
    """שולח את הגדרות התחנה, ומחזיר את הכיוונים שהוצעו ואת מה שנשמר."""
    subentry = next(iter(entry.subentries.values()))
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_TYPE_STOP),
        context={"source": "reconfigure", "subentry_id": subentry.subentry_id},
    )
    assert result["type"] is FlowResultType.FORM
    field = result["data_schema"].schema[CONF_DIRECTIONS]
    offered = {o["value"]: o["label"] for o in field.config["options"]}
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], settings
    )
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    return offered, dict(entry.subentries[subentry.subentry_id].data)


def _sensor(hass: HomeAssistant, scope: str, kind: str = "next_arrival") -> str | None:
    return er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{STOP.code}_{scope}_{kind}"
    )


async def test_a_direction_covers_all_of_its_alternatives(
    hass: HomeAssistant,
    mock_index: AsyncMock,
    mock_curlbus: AsyncMock,
    mock_card_registration: None,
    config_entry: MockConfigEntry,
) -> None:
    """שני כיוונים של קו 410, שאחד מהם מתפרס על שני route_id."""
    mock_index.async_routes_at_stop.return_value = [
        TO_BEITAR_ALTERNATIVE,
        TO_BEITAR,
        TO_ETZION,
    ]
    # הקרוב ביותר לביתר עילית הוא דווקא של החלופה.
    mock_curlbus.arrivals.return_value = (STOP, [])
    mock_index.async_departures.return_value = [
        replace(
            make_arrival(minutes, realtime=False),
            line_name="410",
            line_ref=route.line_ref,
            route_type="3",
            destination=route.headsign,
        )
        for minutes, route in (
            (6, TO_ETZION),
            (12, TO_BEITAR_ALTERNATIVE),
            (40, TO_BEITAR),
        )
    ]
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    offered, data = await _reconfigure(
        hass,
        config_entry,
        {
            CONF_DIRECTIONS: ["410-1", "410-2"],
            CONF_LINES: ["410"],
            CONF_WALK_MINUTES: 2,
        },
    )
    names = {"410-1": "410 - ביתר עילית", "410-2": "410 - כפר עציון"}
    assert offered == names
    assert data[CONF_DIRECTIONS] == names

    states = {
        scope: hass.states.get(_sensor(hass, scope))
        for scope in ("line_410", "direction_410-1", "direction_410-2")
    }
    assert {k: v.attributes["destination"] for k, v in states.items()} == {
        "line_410": "כפר עציון",
        "direction_410-1": "ביתר עילית",
        "direction_410-2": "כפר עציון",
    }
    towards = dt_util.parse_datetime(states["direction_410-1"].state)
    assert towards is not None
    assert towards - dt_util.utcnow() < timedelta(minutes=15)
    for scope in states:
        assert _sensor(hass, scope, "leave_by") is not None

    # ביטול הבחירה מוריד את החיישנים של הכיוון, ורק אותם.
    _, data = await _reconfigure(
        hass, config_entry, {CONF_DIRECTIONS: ["410-2"], CONF_LINES: ["410"]}
    )
    assert data[CONF_DIRECTIONS] == {"410-2": "410 - כפר עציון"}
    assert _sensor(hass, "direction_410-1") is None
    assert _sensor(hass, "direction_410-2") is not None
    assert _sensor(hass, "line_410") is not None


async def test_chosen_directions_survive_an_index_that_cannot_answer(
    hass: HomeAssistant,
    mock_index: AsyncMock,
    mock_curlbus: AsyncMock,
    mock_card_registration: None,
    config_entry: MockConfigEntry,
) -> None:
    mock_index.async_routes_at_stop.return_value = [TO_BEITAR, TO_ETZION]
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    await _reconfigure(hass, config_entry, {CONF_DIRECTIONS: ["410-1"]})

    mock_index.async_routes_at_stop.side_effect = IsraelTransitError("locked")
    offered, data = await _reconfigure(hass, config_entry, {CONF_SCAN_INTERVAL: 90})
    assert offered == {"410-1": "410 - ביתר עילית"}
    assert data[CONF_SCAN_INTERVAL] == 90
    assert data[CONF_DIRECTIONS] == {"410-1": "410 - ביתר עילית"}
    assert _sensor(hass, "direction_410-1") is not None


async def test_reconfigure_can_clear_the_train_destination(
    hass: HomeAssistant,
    mock_index: AsyncMock,
    mock_curlbus: AsyncMock,
    mock_card_registration: None,
) -> None:
    """An emptied optional field is absent from the answer, so merging kept it.

    Replacing the settings whole must still leave the stop's identity, and the
    device and entities hanging off it, exactly as they were.
    """
    mock_index.async_routes_at_stop.return_value = [RAIL_ROUTE]
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DOMAIN,
        data={},
        subentries_data=[stop_subentry(**{CONF_RAIL_DESTINATION: "3700"})],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    subentry = next(iter(entry.subentries.values()))
    assert subentry.data[CONF_RAIL_DESTINATION] == "3700"
    device = stop_device(hass, "21023")
    assert device is not None

    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, SUBENTRY_TYPE_STOP),
        context={"source": "reconfigure", "subentry_id": subentry.subentry_id},
    )
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {CONF_LINES: [], CONF_SCAN_INTERVAL: 60}
    )
    await hass.async_block_till_done()

    assert result["reason"] == "reconfigure_successful"
    updated = entry.subentries[subentry.subentry_id]
    assert CONF_RAIL_DESTINATION not in updated.data
    assert updated.data[CONF_STOP_CODE] == 21023
    assert updated.data[CONF_STOP_NAME] == STOP.name
    assert (updated.unique_id, updated.title) == (subentry.unique_id, subentry.title)
    after = stop_device(hass, "21023")
    assert after is not None and after.id == device.id
    # Through the entities: newer releases deprecate the device's subentry map.
    entities = er.async_entries_for_device(er.async_get(hass), after.id)
    assert entities
    assert {e.config_subentry_id for e in entities} == {subentry.subentry_id}


# --- the very first run -----------------------------------------------------


async def test_the_first_stop_can_be_added_while_the_index_is_still_building(
    hass: HomeAssistant, mock_index: AsyncMock, config_entry: MockConfigEntry
) -> None:
    """The stop table lives in the index, and the search reads it.

    Regression: the index used to be built by async_setup_entry, so on a fresh
    install it was never built, the search always failed, and there was no way
    to add a stop at all.
    """
    release = asyncio.Event()

    async def _build(_force: bool = False) -> bool:
        await release.wait()
        mock_index.available = True
        return True

    mock_index.available = False
    mock_index.async_load = AsyncMock(return_value=False)
    mock_index.async_refresh = AsyncMock(side_effect=_build)

    assert await async_setup_component(hass, DOMAIN, {})
    assert mock_index.async_schedule_refresh.called
    config_entry.add_to_hass(hass)

    result = await _add_stop(hass, config_entry)
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    assert result["progress_action"] == "building_index"
    # הממשק מרענן את החלון רק כשהאירוע הזה נשלח. בלעדיו הוא נשאר על "בונה..."
    # לנצח, גם אחרי שהבנייה נגמרה.
    progressed = async_capture_events(hass, EVENT_DATA_ENTRY_FLOW_PROGRESSED)

    building = mock_index.build_task
    release.set()
    await building
    await hass.async_block_till_done()
    assert [e.data["flow_id"] for e in progressed] == [result["flow_id"]]

    result = await hass.config_entries.subentries.async_configure(result["flow_id"])
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"


async def test_closing_the_dialog_does_not_stop_the_build(
    hass: HomeAssistant, mock_index: AsyncMock, config_entry: MockConfigEntry
) -> None:
    release = asyncio.Event()

    async def _build(_force: bool = False) -> bool:
        await release.wait()
        mock_index.available = True
        return True

    mock_index.available = False
    mock_index.async_load = AsyncMock(return_value=False)
    mock_index.async_refresh = AsyncMock(side_effect=_build)
    assert await async_setup_component(hass, DOMAIN, {})
    config_entry.add_to_hass(hass)
    result = await _add_stop(hass, config_entry)
    building = mock_index.build_task

    hass.config_entries.subentries.async_abort(result["flow_id"])
    await asyncio.sleep(0)
    assert not building.done()

    release.set()
    assert await building is True
    await hass.async_block_till_done()


async def test_a_build_that_failed_says_so_instead_of_offering_a_search(
    hass: HomeAssistant, mock_index: AsyncMock, config_entry: MockConfigEntry
) -> None:
    """Searching a table that will never exist is worse than an honest abort."""
    mock_index.available = False
    mock_index.async_load = AsyncMock(return_value=False)
    mock_index.async_refresh = AsyncMock(return_value=False)
    mock_index.last_error = "feed unreachable"

    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()
    config_entry.add_to_hass(hass)

    result = await _add_stop(hass, config_entry)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "index_unavailable"
    assert result["description_placeholders"] == {"error": "feed unreachable"}


async def test_the_index_is_prepared_without_any_stop(
    hass: HomeAssistant, mock_index: AsyncMock
) -> None:
    """Setting the integration up is enough; it must not wait for a stop."""
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()

    assert mock_index.async_load.await_count == 1


async def test_a_stop_can_be_added_after_the_index_was_removed_with_an_entry(
    hass: HomeAssistant, mock_index: AsyncMock, config_entry: MockConfigEntry
) -> None:
    """Removing the integration deletes the index; re-adding must rebuild it.

    Regression: the build only ever ran from async_setup, which runs once per
    Home Assistant start. So after a removal the index was gone and nothing
    would build another until a restart, and every attempt to add a stop
    answered "there are no stops to search: unknown" -- with no error to name,
    because nothing had failed. Nothing had been tried.
    """
    assert await async_setup_component(hass, DOMAIN, {})
    await hass.async_block_till_done()

    async def _rebuild(_force: bool = False) -> bool:
        mock_index.available = True
        return True

    # The state left behind by async_remove_entry: no index, and no failure to
    # report either.
    mock_index.available = False
    mock_index.last_error = None
    mock_index.async_refresh = AsyncMock(side_effect=_rebuild)
    mock_index.async_schedule_refresh.reset_mock()

    config_entry.add_to_hass(hass)
    result = await _add_stop(hass, config_entry)
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    assert result["progress_action"] == "building_index"
    await hass.async_block_till_done()

    result = await hass.config_entries.subentries.async_configure(result["flow_id"])
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert mock_index.async_schedule_refresh.called


# --- stops near home --------------------------------------------------------


def _fields(result: dict) -> list[str]:
    return [str(key) for key in result["data_schema"].schema]


async def test_the_stops_near_home_are_offered_and_one_tap_picks_one(
    hass: HomeAssistant, mock_index: AsyncMock, config_entry: MockConfigEntry
) -> None:
    hass.config.latitude, hass.config.longitude = 32.0105, 34.7505
    mock_index.async_nearest_stops.return_value = [(DANKAL, 120.0), (STOP, 7900.0)]
    config_entry.add_to_hass(hass)

    result = await _add_stop(hass, config_entry)

    assert _fields(result) == [CONF_NEARBY, CONF_QUERY]
    mock_index.async_nearest_stops.assert_awaited_with(32.0105, 34.7505, 8)
    options = result["data_schema"].schema[CONF_NEARBY].config["options"]
    assert options[0]["value"] == str(DANKAL.code)
    assert options[0]["label"].endswith("· 120 m")
    assert options[1]["label"].endswith("· 7.9 km")

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {CONF_NEARBY: str(DANKAL.code)}
    )
    assert result["step_id"] == "settings"
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {CONF_WALK_MINUTES: 6}
    )
    assert result["data"][CONF_STOP_CODE] == DANKAL.code
    assert result["data"][CONF_WALK_MINUTES] == 6


async def test_a_search_beats_a_stop_picked_from_the_list(
    hass: HomeAssistant, mock_index: AsyncMock, config_entry: MockConfigEntry
) -> None:
    mock_index.async_nearest_stops.return_value = [(DANKAL, 120.0)]
    mock_index.async_search.return_value = [STOP, DANKAL]
    config_entry.add_to_hass(hass)

    result = await _add_stop(hass, config_entry)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], {CONF_NEARBY: str(DANKAL.code), CONF_QUERY: "ה"}
    )

    assert result["step_id"] == "pick_stop"


async def test_neither_a_pick_nor_a_search_asks_again(
    hass: HomeAssistant, mock_index: AsyncMock, config_entry: MockConfigEntry
) -> None:
    mock_index.async_nearest_stops.return_value = [(DANKAL, 120.0)]
    config_entry.add_to_hass(hass)

    result = await _add_stop(hass, config_entry)
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {})

    assert result["errors"] == {"base": "choose_or_search"}


async def test_far_from_any_stop_only_the_search_is_offered(
    hass: HomeAssistant, mock_index: AsyncMock, config_entry: MockConfigEntry
) -> None:
    """מיקום ברירת המחדל של HA הוא באמסטרדם: אין שם תחנות, ואין רשימה."""
    config_entry.add_to_hass(hass)

    result = await _add_stop(hass, config_entry)

    assert _fields(result) == [CONF_QUERY]
