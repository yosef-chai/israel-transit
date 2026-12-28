import { LitElement, html, nothing } from "lit";

import { ICONS, icon, modePath } from "./icons.js";
import { localize } from "./localize.js";
import { clockOffset } from "./map-geometry.js";
import { cardStyles, sharedStyles } from "./styles.js";
import {
  DOMAIN,
  dataAgeMinutes,
  errorMessage,
  formatClock,
  formatDelay,
  isDark,
  leaveMinutes,
  lineIndex,
  minutesUntil,
  modeColor,
  modeLabel,
  whenPhrase,
} from "./util.js";

// The backend answers every stop from a shared 60 s cache (or straight from a
// configured stop's coordinator), so several open dashboards still add up to one
// upstream request. Minutes are recounted locally in between so the countdown
// stays honest without asking again.
const REFRESH_MS = 30000;
const TICK_MS = 10000;
// A vehicle stays on the board this long past its time, the same grace the
// backend gives: "now" is often still pulling in. After that it has left.
const DEPARTED_MS = 60000;
// לוח שלא התעדכן יותר מזה מקבל תווית גיל: השרת מרענן כל דקה כברירת מחדל.
// בלילה ובשבת השרת מרענן לאט יותר בכוונה, ואז הסף הוא הקצב שהוא הודיע עליו.
const OLD_DATA_MINUTES = 2;
// מי שהיה צריך לצאת לפני פחות מדקה עוד יכול להספיק, כמו בשרת.
const LEAVE_GRACE_MINUTES = 1;
// Heights in styles.js (cardStyles): the header with its city and code line,
// one arrival row, and the padding under the list. Sizing follows them.
const HEADER_PX = 72;
const ROW_PX = 56;
const ROWS_PAD_PX = 8;

// Every visible part of a row can be switched off, and everything is on by
// default except the two that add clutter more often than they add information.
export const DEFAULTS = {
  max_arrivals: 6,
  max_lines: 0, // 0 = however many the stop has
  order: "time", // "time" | "lines"
  show_header: true,
  show_city: true,
  show_stop_code: true,
  show_destination: true,
  show_operator: true,
  show_mode_icon: false,
  show_realtime_tag: true,
  show_platform: true,
  show_delay: true,
  show_clock: false,
  show_map: true,
  alert_minutes: 5,
};

// כמה תחנות לפני מציע כפתור ההתראה, כשהרכב משדר מיקום.
const ALERT_STOPS = 2;

export class IsraelTransitCard extends LitElement {
  static properties = {
    _config: { state: true },
    _data: { state: true },
    _error: { state: true },
    _tick: { state: true },
    _stopDialog: { state: true },
    _routeDialog: { state: true },
    _overview: { state: true },
  };

  static styles = [sharedStyles, cardStyles];

  constructor() {
    super();
    this._data = null;
    this._error = null;
    this._tick = 0;
    this._stopDialog = false;
    this._routeDialog = null;
    this._overview = false;
  }

  /**
   * Home Assistant assigns this on every state change in the whole instance,
   * which on a busy system is several times a second. Nothing the card renders
   * follows from it but the language, the time settings and the theme, so it
   * is a plain field that asks for a render only when one of those changes:
   * as a reactive property it would re-render every card on screen whenever
   * any unrelated entity changed, and as a bare field it missed the user
   * switching language or turning on dark mode.
   */
  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    if (hass?.connection !== this._connection) this._watch(hass?.connection);
    const look = [
      hass?.language,
      hass?.locale?.language,
      hass?.locale?.time_format,
      hass?.locale?.time_zone,
      isDark(hass),
    ].join("|");
    if (look !== this._look) {
      this._look = look;
      this.requestUpdate();
    }
    if (first) this._refresh();
  }

  get hass() {
    return this._hass;
  }

  static getConfigElement() {
    return document.createElement("israel-transit-card-editor");
  }

  static getStubConfig(hass) {
    // Prefer a stop the user has already set up, so the preview shows real data.
    const configured = Object.values(hass?.states || {}).find(
      (state) => state.attributes?.stop_code,
    );
    // Just the stop: setConfig fills the rest in, and a stub that spelled out
    // every default would drop thirteen lines of noise into the user's YAML.
    return {
      stop_code: configured?.attributes.stop_code ?? null,
      max_arrivals: DEFAULTS.max_arrivals,
    };
  }

  setConfig(config) {
    // No stop yet is a card still being set up, not a broken one: the card
    // picker adds it exactly like that, and it renders as "no stop selected".
    if (!config || typeof config !== "object") {
      throw new Error(localize(this.hass, "errorNoStop"));
    }
    this._config = { ...DEFAULTS, ...config };
    this._data = null;
    this._error = null;
    this._refresh();
  }

  /** The card's natural height in pixels, for `arrivals` rows. */
  _contentHeight(arrivals) {
    const header = this._config?.show_header === false ? 0 : HEADER_PX;
    return header + arrivals * ROW_PX + ROWS_PAD_PX;
  }

  getCardSize() {
    // The masonry view counts in 50px units.
    return Math.ceil(this._contentHeight(this._config?.max_arrivals ?? DEFAULTS.max_arrivals) / 50);
  }

  /**
   * Sections view: grid rows are 56px with 8px between them, so n rows are
   * 64n - 8 pixels. The default fits the configured arrivals (up to eight,
   * after which the list scrolls inside the card, as the built-in list cards
   * do); the minimum still fits the header and one arrival.
   */
  getGridOptions() {
    const arrivals = Math.min(this._config?.max_arrivals ?? DEFAULTS.max_arrivals, 8);
    const rowsFor = (n) => Math.ceil((this._contentHeight(n) + 8) / 64);
    return { columns: 12, rows: rowsFor(arrivals), min_columns: 6, min_rows: rowsFor(1) };
  }

  connectedCallback() {
    super.connectedCallback();
    this._startTimers();
    this._onVisibility = () => {
      if (document.visibilityState === "visible") {
        this._startTimers();
        this._refresh();
      } else {
        this._stopTimers();
      }
    };
    document.addEventListener("visibilitychange", this._onVisibility);
    this._connection?.addEventListener("ready", this._onReconnect);
    this._refresh();
  }

  disconnectedCallback() {
    super.disconnectedCallback();
    this._stopTimers();
    document.removeEventListener("visibilitychange", this._onVisibility);
    this._connection?.removeEventListener("ready", this._onReconnect);
  }

  // Home Assistant restarting, or the network dropping, leaves the board
  // frozen at the last answer. Asking again the moment the socket is back
  // beats waiting out the rest of the polling interval.
  _onReconnect = () => this._refresh();

  _watch(connection) {
    this._connection?.removeEventListener("ready", this._onReconnect);
    this._connection = connection;
    if (this.isConnected) connection?.addEventListener("ready", this._onReconnect);
  }

  _startTimers() {
    this._stopTimers();
    // A hidden dashboard should not be polling a free community service.
    if (document.visibilityState === "hidden") return;
    this._refreshTimer = setInterval(() => this._refresh(), REFRESH_MS);
    this._tickTimer = setInterval(() => {
      this._tick = Date.now();
    }, TICK_MS);
  }

  _stopTimers() {
    clearInterval(this._refreshTimer);
    clearInterval(this._tickTimer);
    this._refreshTimer = undefined;
    this._tickTimer = undefined;
  }

  async _refresh() {
    if (!this.hass || !this._config?.stop_code) return;
    const asked = Number(this._config.stop_code);
    // תשובה ישנה שמגיעה אחרי חדשה (חיבור חוזר, נראות, טיימר) לא דורסת אותה.
    const request = (this._request = (this._request ?? 0) + 1);
    const superseded = () =>
      request !== this._request || asked !== Number(this._config?.stop_code);
    try {
      const lines = (this._config.lines || []).map(String);
      const fetchBoard = (extra) =>
        this.hass.callWS({
          type: `${DOMAIN}/stop`,
          stop_code: asked,
          rail_destination: this._config.rail_destination || null,
          ...extra,
        });
      // בתחנה עמוסה השרת שולח חלק מהלוח, ואז הקווים שנבחרו נשלחים אליו כדי
      // שיסנן לפני החיתוך. רק כשהוא אמר שחתך: אחרי עדכון, ועד הפעלה מחדש, הכרטיס
      // החדש מדבר עם שרת ישן שלא מכיר את השדה.
      const narrow = lines.length > 0 && this._truncated === asked;
      let data = await fetchBoard(narrow ? { lines } : {});
      if (data.truncated && lines.length && !narrow && !superseded()) {
        data = await fetchBoard({ lines });
      }
      // Changing the stop in the editor calls setConfig while the previous
      // stop's request is still in flight. Without this the slower answer wins
      // and the card goes on showing the stop the user just replaced, which
      // looks exactly like the change having been ignored.
      if (superseded()) return;
      // Positions are aged on the server's clock, so a phone whose clock is
      // off still knows how old one is.
      this._clockOffset = clockOffset(data.server_time, Date.now());
      this._data = data;
      this._truncated = data.truncated ? asked : null;
      this._error = null;
      this._followVehicle();
    } catch (err) {
      if (superseded()) return;
      // The last good board stays up: one failed poll -- a restart, a dropped
      // connection -- says nothing about the buses already on it.
      this._error = errorMessage(this.hass, err);
      // בנייה ראשונה של לוח הזמנים היא המתנה, לא תקלה.
      this._waiting = (err?.code ?? err?.error?.code) === "index_building";
    }
  }

  /**
   * Keep an open line detail view pointed at the current sighting.
   *
   * The dialog holds one arrival, and every refresh replaces the whole list, so
   * without this the map would freeze at wherever the vehicle was when it was
   * opened -- which is the opposite of what a live position is for.
   */
  _followVehicle() {
    const open = this._routeDialog;
    if (!open) return;
    const arrivals = this._data?.arrivals || [];
    const next = open.vehicle_ref
      ? arrivals.find((a) => a.vehicle_ref === open.vehicle_ref)
      : arrivals.find((a) => a.line_ref === open.line_ref);
    if (next) this._routeDialog = next;
  }

  _t(key, values) {
    return localize(this.hass, key, values);
  }

  /** דקות ההליכה: מהגדרת הכרטיס, ואם אין, מהגדרות התחנה באינטגרציה. */
  get _walk() {
    const own = this._config?.walk_minutes;
    const value = own === undefined || own === null || own === "" ? this._data?.walk_minutes : own;
    return Math.max(0, Number(value) || 0);
  }

  /** Arrivals after the configured line filter, ordering and limits. */
  get _arrivals() {
    const config = this._config;
    // Read on every tick, so a vehicle that has left drops off between polls
    // instead of lingering as "now" until the next answer.
    const cutoff = Date.now() - DEPARTED_MS;
    const all = (this._data?.arrivals || []).filter(
      (arrival) => !(Date.parse(arrival.eta) < cutoff),
    );
    const chosen = (config.lines || []).map(String);
    let rows = chosen.length
      ? all.filter((arrival) => lineIndex(chosen, arrival) >= 0)
      : all;

    // Sorting is stable and the backend sorts by time, so lines stay in the
    // order the user arranged them and each line stays in time order within it.
    if (config.order === "lines" && chosen.length) {
      rows = [...rows].sort(
        (a, b) => lineIndex(chosen, a) - lineIndex(chosen, b),
      );
    }

    const maxLines = Number(config.max_lines) || 0;
    if (maxLines > 0) {
      const kept = new Set();
      rows = rows.filter((arrival) => {
        const line = String(arrival.line_name);
        if (kept.has(line)) return true;
        if (kept.size >= maxLines) return false;
        kept.add(line);
        return true;
      });
    }

    return rows.slice(0, config.max_arrivals ?? DEFAULTS.max_arrivals);
  }

  render() {
    if (!this._config) return nothing;
    if (!this._config.stop_code) {
      return html`<ha-card>
        ${this._renderEmpty(ICONS.busStop, this._t("editorNoStop"), this._t("editorSearch"))}
      </ha-card>`;
    }

    const stop = this._data?.stop;
    // _tick is read so departed rows drop off, and countdowns move, on time.
    void this._tick;
    const arrivals = this._data ? this._arrivals : [];
    const offline = Boolean(this._error && this._data);
    const age = this._data
      ? dataAgeMinutes(this._data.updated_at, this._clockOffset ?? 0)
      : null;
    const expected = Math.ceil((Number(this._data?.refresh_seconds) || 0) / 60) + 1;
    const old = age !== null && age > Math.max(OLD_DATA_MINUTES, expected);
    const stale = offline || old;
    const warning = [
      offline ? this._t("staleData") : "",
      old ? localize(this.hass, "dataAge", { n: age }) : "",
    ]
      .filter(Boolean)
      .join(" ");

    return html`
      <ha-card>
        ${this._config.show_header === false ? nothing : this._renderHeader(stop)}
        ${stale
          ? html`<div class="notice">
              <div class="alert warning" role="status">
                ${icon(ICONS.offline, { size: 18 })}<span>${warning}</span>
              </div>
            </div>`
          : arrivals.length && this._timetableOnly()
            ? html`<div class="notice">
                <div class="alert info" role="status">
                  ${icon(ICONS.timetable, { size: 18 })}<span>${this._t("timetableOnly")}</span>
                </div>
              </div>`
            : nothing}
        <div
          class="rows ${stale ? "stale" : ""}"
          aria-busy=${!this._data && !this._error ? "true" : "false"}
        >
          ${!this._data
            ? this._error
              ? html`<div class="notice">
                  <div
                    class="alert ${this._waiting ? "info" : "error"}"
                    role=${this._waiting ? "status" : "alert"}
                  >
                    ${icon(this._waiting ? ICONS.timetable : ICONS.alert, { size: 18 })}<span
                      >${this._error}</span
                    >
                  </div>
                </div>`
              : this._renderSkeleton()
            : arrivals.length === 0
              ? this._renderEmptyBoard()
              : arrivals.map((arrival) => this._renderRow(arrival))}
        </div>
        ${this._renderDialogs(stop)}
      </ha-card>
    `;
  }

  /** Rows of the shape that is coming, while it comes. */
  _renderSkeleton() {
    const count = Math.min(this._config.max_arrivals ?? 3, 3);
    return html`<div role="progressbar" aria-label=${this._t("loading")}>
      ${Array.from(
        { length: count },
        () => html`<div class="skeleton" aria-hidden="true">
          <span class="bone pill"></span><span class="bone text"></span
          ><span class="bone eta"></span>
        </div>`,
      )}
    </div>`;
  }

  _renderEmpty(path, title, text) {
    return html`<div class="empty">
      ${icon(path, { size: 40 })}
      <p class="empty-title">${title}</p>
      ${text ? html`<p class="empty-text">${text}</p>` : nothing}
    </div>`;
  }

  /**
   * לילה, שבת או חג: לא "אין מה להציג", אלא מתי השירות חוזר, לפי לוח הזמנים.
   * השרת שולח את זה רק כשבכל התחנה אין שום נסיעה פעילה בשעות הקרובות.
   */
  _renderEmptyBoard() {
    const next = this._data?.next_service;
    const chosen = (this._config.lines || []).map(String);
    // כרטיס של קווים מסוימים לא מבטיח נסיעה של קו אחר.
    if (next && (!chosen.length || chosen.includes(String(next.line_name)))) {
      return this._renderEmpty(
        ICONS.noService,
        this._t("noService"),
        this._t("nextService", { line: next.line_name, when: whenPhrase(this.hass, next.eta) }),
      );
    }
    return this._renderEmpty(ICONS.empty, this._t("emptyTitle"), this._emptyMessage());
  }

  /**
   * Nothing to show can mean three different things, and saying which one is
   * the difference between a card that looks broken and one that is honest.
   */
  _emptyMessage() {
    if (this._config.lines?.length) return this._t("noArrivals");
    // Neither feed publishes anything for this stop -- the Tel Aviv light rail
    // platforms are the known case. Not a temporary outage.
    if (this._data.realtime_error && !this._data.routes?.length) {
      return this._t("noData");
    }
    if (this._timetableOnly()) return this._t("noRealtime");
    return this._t("noArrivals");
  }

  /** זמן אמת נפל בלי גיבוי, ובתחנה יש קו שבדרך כלל משדר אותו. */
  _timetableOnly() {
    return Boolean(
      this._data?.realtime_error &&
        !this._data.has_realtime &&
        this._data.routes?.some((route) => route.has_realtime),
    );
  }

  /** "דווח לפני פחות מדקה" או "לפני N דק׳". הכרטיס מתעדכן כל 10 שנ', ולכן בלי שניות. */
  _estimatedHint(arrival) {
    const age = dataAgeMinutes(arrival.vehicle_seen, this._clockOffset ?? 0);
    return !age ? this._t("estimatedHintNow") : this._t("estimatedHint", { n: age });
  }

  _renderHeader(stop) {
    // A stop that could not be loaded is named by its code, not left "loading".
    const fallback = this._error ? `${this._t("stop")} ${this._config.stop_code}` : this._t("loading");
    const title = this._config.title || stop?.name || fallback;
    const city = this._config.show_city !== false && stop?.city;
    const code = this._config.show_stop_code !== false && stop?.code;

    // כפתור בתוך כפתור אינו HTML תקין, ולכן הכותרת היא שני כפתורים זה לצד זה.
    return html`
      <div class="header" part="header">
        <button
          class="header-main"
          @click=${(ev) => this._open("_stopDialog", true, ev)}
          aria-label=${`${title}. ${this._t("stopDetails")}`}
        >
          <div class="titles">
            <div class="stop-name">${title}</div>
            ${city || code
              ? html`<div class="stop-meta">
                  ${city ? html`<span>${stop.city}</span>` : nothing}
                  ${code ? html`<span class="code ltr">${stop.code}</span>` : nothing}
                </div>`
              : nothing}
          </div>
          ${icon(ICONS.info, { size: 24, cls: "icon info" })}
        </button>
        ${this._config.show_map !== false && stop
          ? html`<button
              class="header-action"
              title=${this._t("overviewOpen")}
              aria-label=${this._t("overviewOpen")}
              @click=${(ev) => this._open("_overview", true, ev)}
            >
              ${icon(ICONS.vehicles, { size: 24 })}
            </button>`
          : nothing}
      </div>
    `;
  }

  /** Open a dialog, remembering what to give focus back to when it closes. */
  _open(which, value, ev) {
    this._opener = ev?.currentTarget ?? null;
    this[which] = value;
  }

  _renderRow(arrival) {
    const config = this._config;
    const minutes = minutesUntil(arrival.eta);
    // Past an hour a countdown stops meaning anything; show the clock instead.
    const asClock = minutes === null || minutes > 59;
    const clock = formatClock(arrival.eta, this.hass);
    const destination = arrival.destination || arrival.line_name;
    const when = asClock
      ? clock
      : minutes === 0
        ? this._t("now")
        : `${minutes} ${this._t("minutesLong")}`;
    const delay = formatDelay(arrival.delay_minutes);
    const delayText =
      delay === null || config.show_delay === false
        ? ""
        : delay === 0
          ? this._t("onTime")
          : `${Math.abs(arrival.delay_minutes)} ${this._t(
              arrival.delay_minutes > 0 ? "delayMinutes" : "earlyMinutes",
            )}`;
    const leave = arrival.cancelled ? null : leaveMinutes(arrival.eta, this._walk);
    const missed = leave !== null && leave < -LEAVE_GRACE_MINUTES;

    return html`
      <button
        class="row ${arrival.cancelled ? "cancelled" : ""} ${missed ? "missed" : ""}"
        @click=${(ev) => this._open("_routeDialog", arrival, ev)}
        aria-label=${[
          `${modeLabel(this.hass, arrival.route_type) || this._t("lineDetails")} ${arrival.line_name}`,
          destination,
          arrival.cancelled ? this._t("cancelled") : "",
          when,
          delayText,
          arrival.estimated
            ? this._estimatedHint(arrival)
            : arrival.is_realtime
              ? this._t("live")
              : this._t("scheduled"),
          this._leaveText(leave),
        ]
          .filter(Boolean)
          .join(", ")}
      >
        ${config.show_mode_icon
          ? icon(modePath(arrival.route_type), { cls: "icon mode" })
          : nothing}
        <div
          class="badge"
          style=${`--it-badge-color:${modeColor(arrival.route_type)}`}
        >
          ${arrival.line_name}
        </div>
        <div class="row-body">
          ${config.show_destination !== false
            ? html`<div class="destination">${destination}</div>`
            : nothing}
          ${this._renderSub(arrival, leave)}
        </div>
        <div class="eta ${minutes === 0 ? "eta-now" : ""}" aria-hidden="true">
          <div class="eta-main">
            ${asClock
              ? html`<span class="eta-value eta-clock ltr">${clock}</span>`
              : minutes === 0
                ? html`<span class="eta-value">${this._t("now")}</span>`
                : html`<span class="eta-value">${minutes}</span>
                    <span class="eta-unit">${this._t("minutes")}</span>`}
          </div>
          ${this._renderEtaExtra(arrival, asClock, clock)}
        </div>
        ${icon(ICONS.chevron, { size: 20, cls: "icon chevron flip" })}
      </button>
    `;
  }

  /** Under the minutes: live or not, the clock, the delay. */
  _renderEtaExtra(arrival, asClock, clock) {
    const config = this._config;
    const delay = formatDelay(arrival.delay_minutes);
    const parts = [
      arrival.is_realtime ? icon(ICONS.live, { size: 12, cls: "icon live" }) : nothing,
      config.show_clock && !asClock ? html`<span class="ltr">${clock}</span>` : nothing,
      // 0 הוא "בזמן" שנמדד, לא חוסר מידע; null לא מוצג בכלל.
      config.show_delay === false || delay === null
        ? nothing
        : delay === 0
          ? html`<span class="delay on-time">${this._t("onTime")}</span>`
          : html`<span class="delay ltr ${arrival.delay_minutes < 0 ? "early" : ""}"
              >${delay}</span
            >`,
    ].filter((part) => part !== nothing);
    return parts.length ? html`<div class="eta-extra">${parts}</div>` : nothing;
  }

  /** "לצאת בעוד 3 דק׳", "לצאת עכשיו", או "כבר לא תספיקו". ריק בלי זמן הליכה. */
  _leaveText(leave) {
    // מעבר לשעה מציגים שעון ולא ספירה לאחור, וגם "לצאת בעוד 70 דק׳" לא אומר כלום.
    if (leave === null || leave > 59) return "";
    if (leave < -LEAVE_GRACE_MINUTES) return this._t("tooLate");
    return leave <= 0 ? this._t("leaveNow") : this._t("leaveIn", { n: leave });
  }

  /** The second line of a row: when to leave, operator, timetable tag, platform. */
  _renderSub(arrival, leave = null) {
    const config = this._config;
    const leaveText = this._leaveText(leave);
    const parts = [
      arrival.cancelled
        ? html`<span class="tag cancelled-tag">${this._t("cancelled")}</span>`
        : nothing,
      leaveText
        ? html`<span
            class="tag leave ${leave < -LEAVE_GRACE_MINUTES ? "too-late" : leave <= 0 ? "leave-now" : ""}"
            >${icon(ICONS.walk, { size: 14 })}${leaveText}</span
          >`
        : nothing,
      config.show_operator !== false && arrival.operator
        ? html`<span class="operator">${arrival.operator}</span>`
        : nothing,
      arrival.train_number
        ? html`<span>${this._t("train")} <span class="ltr">${arrival.train_number}</span></span>`
        : nothing,
      // Only the timetabled rows carry a tag. A live arrival is the normal
      // case, so labelling every one of them said nothing while crowding out
      // the operator and the platform.
      config.show_realtime_tag !== false && !arrival.is_realtime
        ? html`<span class="tag timetable"
            >${icon(ICONS.timetable, { size: 14 })}${this._t("scheduled")}</span
          >`
        : nothing,
      // זמן שנגזר ממיקום הרכב ולא מהמפעיל: מסומן תמיד, עם גיל הדיווח.
      arrival.estimated
        ? html`<span class="tag estimated" title=${this._estimatedHint(arrival)}
            >${this._t("estimated")}</span
          >`
        : nothing,
      config.show_platform !== false && arrival.platform
        ? html`<span>${this._t("platform")} ${arrival.platform}</span>`
        : nothing,
    ].filter((part) => part !== nothing);

    if (!parts.length) return nothing;
    // Separators go between what is actually there. Baking one into each part
    // left a stray dot on every row whose later parts were switched off.
    return html`<div class="sub">
      ${parts.map((part, index) =>
        index ? html`<span class="sep" aria-hidden="true">·</span>${part}` : part,
      )}
    </div>`;
  }

  /** כל מה שבדרך, בסינון הקווים של הכרטיס אבל בלי הגבלת מספר השורות. */
  _onTheWay() {
    const chosen = (this._config.lines || []).map(String);
    const cutoff = Date.now() - DEPARTED_MS;
    return (this._data?.arrivals || []).filter(
      (arrival) =>
        !arrival.cancelled &&
        !(Date.parse(arrival.eta) < cutoff) &&
        (!chosen.length || lineIndex(chosen, arrival) >= 0),
    );
  }

  _renderDialogs(stop) {
    return html`
      ${this._stopDialog
        ? html`<israel-transit-stop-dialog
            .hass=${this.hass}
            .stop=${stop}
            .opener=${this._opener}
            .open=${true}
            @israel-transit-dialog-closed=${() => (this._stopDialog = false)}
          ></israel-transit-stop-dialog>`
        : nothing}
      ${this._overview
        ? html`<israel-transit-overview-dialog
            .hass=${this.hass}
            .stop=${stop}
            .arrivals=${this._onTheWay()}
            .clockOffset=${this._clockOffset ?? 0}
            .opener=${this._opener}
            .open=${true}
            @israel-transit-dialog-closed=${() => (this._overview = false)}
            @israel-transit-open-arrival=${(ev) => {
              this._overview = false;
              this._routeDialog = ev.detail.arrival;
            }}
          ></israel-transit-overview-dialog>`
        : nothing}
      ${this._routeDialog
        ? html`<israel-transit-route-dialog
            .hass=${this.hass}
            .arrival=${this._routeDialog}
            .stopCode=${stop?.code ?? this._config.stop_code}
            .showMap=${this._config.show_map !== false}
            .clockOffset=${this._clockOffset ?? 0}
            .alert=${{
              minutes: Number(this._config.alert_minutes) || DEFAULTS.alert_minutes,
              stops: ALERT_STOPS,
              notify: this._config.notify_entity || null,
            }}
            .opener=${this._opener}
            .open=${true}
            @israel-transit-dialog-closed=${() => (this._routeDialog = null)}
          ></israel-transit-route-dialog>`
        : nothing}
    `;
  }
}
