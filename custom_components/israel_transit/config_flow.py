"""Config flow.

The integration itself takes no configuration: adding it is one click, and
that is deliberate. The stop table lives in a local index built from the
Ministry feed, which is a 170 MB download the first time, so a setup that
demanded a stop up front could only fail on a fresh install -- there was
nothing to search yet.

Stops are subentries instead. They appear as "Add stop" on the integration
page, each one gets its own device and entities, and each can be reconfigured
or removed on its own.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    SOURCE_USER,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    FlowType,
    SubentryFlowContext,
    SubentryFlowResult,
)
from homeassistant.core import callback
from homeassistant.helpers import selector

from .api import IsraelTransitError, Stop, line_sort_key
from .const import (
    CONF_LINES,
    CONF_NEARBY,
    CONF_QUERY,
    CONF_RAIL_DESTINATION,
    CONF_SCAN_INTERVAL,
    CONF_STOP_CODE,
    CONF_STOP_NAME,
    CONF_TRACKED_ROUTES,
    CONF_WALK_MINUTES,
    DATA_CLIENTS,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    INTEGRATION_TITLE,
    MAX_WALK_MINUTES,
    MIN_SCAN_INTERVAL,
    NEARBY_STOPS,
    SUBENTRY_TYPE_STOP,
)
from .coordinator import Clients
from .index import GtfsIndex
from .rail_stations import RAIL_STATIONS

_LOGGER = logging.getLogger(__name__)

# What the settings form edits. Anything else in a stop's data is its identity.
_SETTINGS_KEYS = frozenset(
    {
        CONF_LINES,
        CONF_RAIL_DESTINATION,
        CONF_SCAN_INTERVAL,
        CONF_TRACKED_ROUTES,
        CONF_WALK_MINUTES,
    }
)


def _stop_title(stop: Stop) -> str:
    """`Name, City (12345)` -- the subentry title, kept short."""
    city = f", {stop.city}" if stop.city else ""
    return f"{stop.name}{city} ({stop.code})"


def _stop_option(stop: Stop) -> str:
    """The same, plus the street: one city can hold several stops of a name."""
    parts = [stop.name, stop.street, stop.city]
    return f"{' · '.join(part for part in parts if part)} ({stop.code})"


def _distance(metres: float, lang: str) -> str:
    """'350 מ׳' או '1.2 ק״מ'. התוויות של בורר נכתבות כפי שהן, בלי תרגום של HA."""
    he = lang.lower().startswith("he")
    if metres < 1000:
        return f"{round(metres / 10) * 10:.0f} {'מ׳' if he else 'm'}"
    return f"{metres / 1000:.1f} {'ק״מ' if he else 'km'}"


def _rail_options() -> list[selector.SelectOptionDict]:
    return [
        selector.SelectOptionDict(value=station_id, label=name)
        for station_id, name in sorted(RAIL_STATIONS.items(), key=lambda kv: kv[1])
    ]


class IsraelTransitConfigFlow(ConfigFlow, domain=DOMAIN):
    """One entry for the integration; every stop is a subentry of it."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm, and nothing more: the integration has no settings.

        The one thing worth saying first is that accepting starts a 170 MB
        download, so this is a confirmation rather than a silent create.
        """
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        if user_input is None:
            return self.async_show_form(step_id="user")
        return self.async_create_entry(title=INTEGRATION_TITLE, data={})

    async def async_on_create_entry(self, result: ConfigFlowResult) -> ConfigFlowResult:
        """Go straight on to adding the first stop, rather than stopping dead."""
        subentry = await self.hass.config_entries.subentries.async_init(
            (result["result"].entry_id, SUBENTRY_TYPE_STOP),
            context=SubentryFlowContext(source=SOURCE_USER),
        )
        result["next_flow"] = (FlowType.CONFIG_SUBENTRIES_FLOW, subentry["flow_id"])
        return result

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Stops are what the user adds inside this integration."""
        return {SUBENTRY_TYPE_STOP: StopSubentryFlowHandler}


class StopSubentryFlowHandler(ConfigSubentryFlow):
    """Add or reconfigure one stop."""

    def __init__(self) -> None:
        self._matches: list[Stop] = []
        self._nearby: list[tuple[Stop, float]] | None = None
        self._stop: Stop | None = None
        self._route_labels: dict[str, str] = {}
        # השלב שממתין לאינדקס, וממשיכים אליו כשהבנייה נגמרת.
        self._after_index: str | None = None
        self._built = False

    # -- shared plumbing ------------------------------------------------------

    def _clients(self) -> Clients:
        shared: Clients | None = self.hass.data.get(DOMAIN, {}).get(DATA_CLIENTS)
        return shared if shared else Clients(self.hass)

    def _index(self) -> GtfsIndex:
        return self._clients().index

    def _async_index_step(self, step_id: str) -> SubentryFlowResult | None:
        """Hold the flow while the index is built, or None to carry on.

        The stop table lives in that index, so until a build finishes there is
        nothing to search. It downloads about 170 MB, which is a progress step
        rather than an error.

        The wait is a step of its own (``wait_index``): Home Assistant tells the
        frontend to reload a progress dialog only when the step id changes, so
        a progress shown under ``user`` that finished back into ``user`` left
        the dialog spinning after the index was ready.
        """
        index = self._index()

        if index.available:
            return None

        if self._built or index.last_error:
            # A build has already run and still left nothing to search, so
            # waiting for another would only repeat it in front of the user.
            return self.async_abort(
                reason="index_unavailable",
                description_placeholders={"error": index.last_error or "unknown"},
            )

        # No index, and nothing building one. That is a fresh install, or one
        # whose index went with a config entry the user removed: either way the
        # answer is to build it, not to report that there is nothing to search.
        self._after_index = step_id
        return self._async_progress(index.async_schedule_refresh())

    def _async_progress(self, task: asyncio.Task[bool]) -> SubentryFlowResult:
        async def wait() -> None:
            await asyncio.wait({task})

        return self.async_show_progress(
            step_id="wait_index",
            progress_action="building_index",
            # סגירת הדיאלוג מבטלת את המשימה שלו, ואסור שהיא תהיה הבנייה עצמה.
            progress_task=self.hass.async_create_task(wait()),
        )

    async def async_step_wait_index(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Home Assistant calls this when the build task ends."""
        index = self._index()
        # רענון נוסף שנכנס לתור (תחנה, בדיקה יומית) לא סיבה להמשיך להמתין.
        if not index.available and (task := index.build_task) is not None:
            return self._async_progress(task)
        self._built = True
        assert self._after_index is not None
        return self.async_show_progress_done(next_step_id=self._after_index)

    # -- adding a stop --------------------------------------------------------

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """The stops nearest home, or a search by name, city, street or code.

        מה שהוקלד בחיפוש גובר על בחירה ברשימה: הקלדה היא פעולה מפורשת, ובחירה
        ברשימה אי אפשר לבטל.
        """
        if (waiting := self._async_index_step("user")) is not None:
            return waiting
        nearby = await self._async_nearby()

        errors: dict[str, str] = {}
        if user_input is not None:
            query = str(user_input.get(CONF_QUERY) or "").strip()
            picked = user_input.get(CONF_NEARBY)
            if query:
                try:
                    self._matches = await self._index().async_search(query, limit=25)
                except IsraelTransitError as err:
                    _LOGGER.warning("Stop search failed: %s", err)
                    errors["base"] = "cannot_connect"
                else:
                    if not self._matches:
                        errors[CONF_QUERY] = "no_stops_found"
                    elif len(self._matches) == 1:
                        return await self._async_chosen(self._matches[0])
                    else:
                        return await self.async_step_pick_stop()
            elif chosen := next(
                (stop for stop, _ in nearby if str(stop.code) == picked), None
            ):
                return await self._async_chosen(chosen)
            else:
                errors["base"] = "choose_or_search"

        schema: dict[Any, Any] = {}
        if nearby:
            lang = self.hass.config.language
            schema[vol.Optional(CONF_NEARBY)] = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[
                        selector.SelectOptionDict(
                            value=str(stop.code),
                            label=f"{_stop_option(stop)} · {_distance(metres, lang)}",
                        )
                        for stop, metres in nearby
                    ],
                    mode=selector.SelectSelectorMode.LIST,
                )
            )
        # בלי רשימה, החיפוש הוא הדרך היחידה ולכן חובה.
        key = vol.Optional(CONF_QUERY) if nearby else vol.Required(CONF_QUERY)
        schema[key] = selector.TextSelector()
        return self.async_show_form(
            step_id="user", data_schema=vol.Schema(schema), errors=errors
        )

    async def _async_nearby(self) -> list[tuple[Stop, float]]:
        """התחנות הקרובות למיקום הבית, פעם אחת לכל זרימה."""
        if self._nearby is None:
            try:
                self._nearby = await self._index().async_nearest_stops(
                    self.hass.config.latitude,
                    self.hass.config.longitude,
                    NEARBY_STOPS,
                )
            except IsraelTransitError as err:
                _LOGGER.debug("No stops near home: %s", err)
                self._nearby = []
        return self._nearby

    async def async_step_pick_stop(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Choose one stop out of the search results."""
        if user_input is not None:
            code = int(user_input[CONF_STOP_CODE])
            chosen = next((s for s in self._matches if s.code == code), None)
            if chosen is not None:
                return await self._async_chosen(chosen)

        return self.async_show_form(
            step_id="pick_stop",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_STOP_CODE): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                selector.SelectOptionDict(
                                    value=str(stop.code), label=_stop_option(stop)
                                )
                                for stop in self._matches
                            ],
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        )
                    )
                }
            ),
        )

    async def _async_chosen(self, stop: Stop) -> SubentryFlowResult:
        """A stop was picked; refuse a duplicate, then ask for its settings."""
        entry = self._get_entry()
        if any(
            subentry.unique_id == str(stop.code)
            for subentry in entry.subentries.values()
        ):
            return self.async_abort(reason="already_configured")
        self._stop = stop
        return await self.async_step_settings()

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Which lines get their own entities, and how often to poll."""
        assert self._stop is not None
        if user_input is not None:
            return self.async_create_entry(
                title=_stop_title(self._stop),
                data={
                    CONF_STOP_CODE: self._stop.code,
                    CONF_STOP_NAME: self._stop.name,
                    **self._settings_data(user_input),
                },
                unique_id=str(self._stop.code),
            )

        return self.async_show_form(
            step_id="settings",
            data_schema=await self._async_settings_schema(self._stop.code, {}),
            description_placeholders={"stop": _stop_title(self._stop)},
        )

    # -- reconfiguring one --------------------------------------------------

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Change the tracked lines, the interval or the rail destination."""
        if (waiting := self._async_index_step("reconfigure")) is not None:
            return waiting

        subentry = self._get_reconfigure_subentry()
        if user_input is not None:
            # The stop's identity stays as it was; the settings are replaced
            # whole, since merging could never clear one -- an emptied train
            # destination is simply absent from the form's answer.
            return self.async_update_and_abort(
                self._get_entry(),
                subentry,
                data={
                    **{
                        k: v
                        for k, v in subentry.data.items()
                        if k not in _SETTINGS_KEYS
                    },
                    **self._settings_data(user_input),
                },
            )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=await self._async_settings_schema(
                int(subentry.data[CONF_STOP_CODE]), dict(subentry.data)
            ),
            description_placeholders={"stop": subentry.title},
        )

    def _settings_data(self, user_input: dict[str, Any]) -> dict[str, Any]:
        """Store selected route IDs with labels so sensors can start offline."""
        settings = {k: v for k, v in user_input.items() if k in _SETTINGS_KEYS}
        if CONF_TRACKED_ROUTES in settings:
            settings[CONF_TRACKED_ROUTES] = {
                ref: self._route_labels[ref]
                for ref in settings[CONF_TRACKED_ROUTES]
                if ref in self._route_labels
            }
        return settings

    async def _async_settings_schema(
        self, stop_code: int, current: dict[str, Any]
    ) -> vol.Schema:
        """The per-stop settings, with the line list read from the stop itself."""
        try:
            routes = await self._index().async_routes_at_stop(stop_code)
        except IsraelTransitError:
            routes = []
        lines = sorted({route.short_name or route.line_ref for route in routes})
        has_rail = any(route.route_type == "2" for route in routes)
        labels = {}
        for route in sorted(
            routes,
            key=lambda r: (line_sort_key(r.short_name or r.line_ref), r.destination),
        ):
            line = route.short_name or route.line_ref
            labels[route.line_ref] = f"{line} → {route.destination or route.line_ref}"
        counts = Counter(labels.values())
        current_routes: dict[str, str] = current.get(CONF_TRACKED_ROUTES, {})
        self._route_labels = {
            ref: f"{label} ({ref})" if counts[label] > 1 else label
            for ref, label in labels.items()
        }
        for ref, label in current_routes.items():
            self._route_labels.setdefault(ref, label)

        schema: dict[Any, Any] = {
            vol.Optional(
                CONF_LINES, default=list(current.get(CONF_LINES, []))
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=lines,
                    multiple=True,
                    custom_value=True,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(
                CONF_SCAN_INTERVAL,
                default=current.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=MIN_SCAN_INTERVAL,
                    max=600,
                    step=10,
                    unit_of_measurement="s",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
            vol.Optional(
                CONF_WALK_MINUTES, default=current.get(CONF_WALK_MINUTES, 0)
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0,
                    max=MAX_WALK_MINUTES,
                    step=1,
                    unit_of_measurement="min",
                    mode=selector.NumberSelectorMode.BOX,
                )
            ),
        }
        if self._route_labels:
            route_field = vol.Optional(
                CONF_TRACKED_ROUTES, default=list(current_routes)
            )
            schema[route_field] = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[
                        selector.SelectOptionDict(value=ref, label=label)
                        for ref, label in self._route_labels.items()
                    ],
                    multiple=True,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            )
        # Only trains have a destination to choose, and asking everyone else
        # for one is noise.
        if has_rail:
            schema[
                vol.Optional(
                    CONF_RAIL_DESTINATION,
                    description={"suggested_value": current.get(CONF_RAIL_DESTINATION)},
                )
            ] = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=_rail_options(),
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            )
        return vol.Schema(schema)
