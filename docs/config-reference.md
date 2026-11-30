# Pulse Configuration Reference

This guide lists every `pulse.conf` variable, its default value from `pulse.conf.sample`, and what it controls. Copy the sample file, adjust the keys that apply to your kiosk, then rerun `./setup.sh` so services reload with the new values.

> 🔐 `setup.sh` enforces `chmod 600` and matches ownership to `PULSE_USER`, but keep `pulse.conf` out of version control and any shared backups—the file usually contains MQTT credentials, API tokens, and private URLs.

> **Tip:** anything left blank inherits safe defaults. Only override values that differ on your network (MQTT host, calendar feeds, Wyoming endpoints, etc.).

## Core Configuration

| Key | Default | Description |
| --- | --- | --- |
| `PULSE_VERSION` | git tag | Automatically derived from the repo's git tag; used for OTA/update checks. |
| `PULSE_USER` | `pulse` | Linux account that auto logs in and runs the kiosk + services. |
| `PULSE_HOSTNAME` | *(system hostname)* | Override the system hostname used for MQTT topics and entity IDs. |
| `PULSE_NAME` | *(derived from hostname)* | Friendly device name (defaults to titlecased hostname with hyphens replaced by spaces). |

## Kiosk & Browser

| Key | Default | Description |
| --- | --- | --- |
| `PULSE_URL` | `http://homeassistant.local:8123/dashboard-pulse/home` | Chromium start page (also the target of the MQTT “Home” button). |
| `PULSE_REVIVE_INTERVAL` | `2` | Minutes between cron-based watchdog sweeps that restart the kiosk stack if unhealthy. |
| `PULSE_WATCHDOG_URL` | `http://homeassistant.local:8123/static/icons/favicon.ico` | Lightweight URL Chromium fetches to prove connectivity. |
| `PULSE_WATCHDOG_LIMIT` | `5` | Consecutive watchdog fetch failures before Chromium is restarted. |
| `PULSE_WATCHDOG_INTERVAL` | `60` | Seconds between watchdog fetches. |
| `PULSE_KIOSK_LOCALE` | `en_US.UTF-8` | Locale exported to the kiosk session and passed to Chromium as `--lang` / `--accept-lang` (converted to BCP 47, so `en_US.UTF-8` becomes `en-US`). Raspberry Pi OS ships `en_GB.UTF-8`, which Chromium otherwise uses for every date, number and sort it renders. Generate the locale on the device first: `sudo locale-gen <locale> && sudo update-locale LANG=<locale>`. |
| `CHROMIUM_DEVTOOLS_URL` | `http://localhost:9222/json` | Remote debugging endpoint for kiosk automation. |
| `CHROMIUM_DEVTOOLS_TIMEOUT` | `3` | Timeout (seconds) for DevTools HTTP/WebSocket operations. |

> **Home Assistant port (2026.8+):** new Home Assistant OS installs serve on **port 80**, so drop `:8123` from `PULSE_URL` / `PULSE_WATCHDOG_URL` (e.g. `http://homeassistant.local/dashboard-pulse/home`) if your instance uses the new default. Existing installs keep the port they already used (`:8123` unless changed).

## Overlay & Photo Frame

| Key | Default | Description |
| --- | --- | --- |
| `PULSE_OVERLAY_ENABLED` | `true` | Enables the overlay HTTP server. |
| `PULSE_OVERLAY_PORT` | `8800` | TCP port serving `/overlay`. |
| `PULSE_OVERLAY_BIND` | `127.0.0.1` | Bind address for the overlay server (use `0.0.0.0` to allow remote access). |
| `PULSE_OVERLAY_ALLOWED_ORIGINS` | `*` | Comma-separated CORS allow list for overlay requests. |
| `PULSE_OVERLAY_THEME` | `original` | The overlay's look — colours, corner radii, blur and typeface. See [Themes](#themes). Also picked from [Device controls](#on-screen-device-controls) or Home Assistant, and a pick is written back here. |
| `PULSE_OVERLAY_ACCENT_COLOR` | *(empty)* | Overrides just the accent without leaving the theme. Empty = the theme's own accent. |
| `PULSE_OVERLAY_FONT` | *(empty)* | Font picked from [Device controls](#on-screen-device-controls) or Home Assistant. Empty = the theme's face. A pick beats the theme. |
| `PULSE_OVERLAY_CLOCK_FONT` | *(empty)* | Font for the big clock only. Empty = the theme's clock face, else the overlay font. |
| `PULSE_OVERLAY_NOTIFICATION_BAR` | `true` | Toggles the badge row at the top of the overlay. |
| `PULSE_OVERLAY_CLOCK_24H` | `false` | Forces 24-hour clock labels when `true`. |
| `PULSE_OVERLAY_CLOCK_DATE_FORMAT` | `long` | Date under the clock. A preset name — `long` (Tuesday, September 1, 2026), `long-no-year`, `ordinal` (Tuesday, September 1st), `ordinal-year`, `day-first` (Tuesday 1 September 2026), `day-first-no-year` — or a template of `{weekday}` `{month}` `{day}` `{ordinal}` `{year}`, e.g. `{weekday}, {day} {month}`. Unrecognised values fall back to `long`. |
| `PULSE_OVERLAY_OUTDOOR_TEMP` | `true` | Shows the current outdoor temperature and sky beside the room name above the clock, for `PULSE_LOCATION` in `PULSE_WEATHER_UNITS`. In the US the temperature is the nearest NWS station's measured reading; otherwise, or when the station is silent, Open-Meteo's model value. The sky comes from Open-Meteo. Hidden when the location doesn't resolve or the last reading is over an hour old. |
| `PULSE_OVERLAY_OUTDOOR_TEMP_ENTITY` | *(empty)* | Optional Home Assistant temperature sensor (e.g. a backyard weather station) whose reading replaces the NWS / Open-Meteo temperature. Requires `HOME_ASSISTANT_BASE_URL` and `HOME_ASSISTANT_TOKEN`. Falls back to NWS / Open-Meteo when the sensor is unavailable, in a unit other than °F/°C, or silent for 30 minutes. The sky still comes from Open-Meteo. |
| `PULSE_OVERLAY_OUTDOOR_TEMP_ECOWITT` | *(empty)* | Optional Ecowitt gateway (GW1100/GW2000/GW3000 and rebrands) host or IP. Its outdoor temperature is read directly over the LAN from `/get_livedata_info`, with no Home Assistant or cloud account needed. Same fallback and 30-minute silence rule as the entity. |
| `PULSE_OVERLAY_OUTDOOR_TEMP_MQTT` | *(empty)* | Optional MQTT topic (wildcards allowed) carrying an outdoor temperature, e.g. from rtl_433, WeeWX or ESPHome. Accepts a bare number or JSON. rtl_433's `temperature_F` / `temperature_C` are understood as-is; otherwise `temperature`, `temp` and `value` are tried. Falls back after 30 minutes without a message. |
| `PULSE_OVERLAY_OUTDOOR_TEMP_MQTT_UNIT` | `C` | `C` or `F`: the unit of bare numbers and of the generic JSON keys on that topic. |
| `PULSE_OVERLAY_OUTDOOR_TEMP_MQTT_KEY` | *(empty)* | Optional JSON field holding the temperature (dotted path for nested objects, e.g. `outdoor.temp`), in `PULSE_OVERLAY_OUTDOOR_TEMP_MQTT_UNIT`. |
| `PULSE_OVERLAY_OUTDOOR_TEMP_SENSOR_INTERVAL` | `60` | Seconds between reads of the local source (min 15). Only used when the entity, Ecowitt gateway or MQTT topic is set. If several are set, the first fresh one in that order wins. Open-Meteo and the NWS fallback still wait `PULSE_OVERLAY_OUTDOOR_TEMP_INTERVAL` between calls. |
| `PULSE_OVERLAY_OUTDOOR_TEMP_INTERVAL` | `900` | Seconds between outdoor-temperature polls (min 300; Open-Meteo refreshes every 15 minutes). With a Home Assistant sensor configured, this is the minimum gap between Open-Meteo / NWS calls instead. |
| `PULSE_OVERLAY_AUTH_TOKEN` | _(unset)_ | Bearer token for overlay POST endpoints. When set, state-changing requests require `Authorization: Bearer <token>`. |

## Themes

`PULSE_OVERLAY_THEME` picks the overlay's whole look at once: colours, corner radii,
blur, shadows and typeface. It can also be changed from the display (Config → Device
controls) or from the `Overlay Theme` select in Home Assistant, and a pick is written
back to `pulse.conf`.

| Theme | What it is |
| --- | --- |
| `original` | The stock look: cool cyan accent, rounded corners, translucent cards. |
| `nord` | The palette the stock accent (`#88C0D0`) was borrowed from, finished properly. |
| `slate` | Neutral and quiet. Softened chrome, grey accent, for a room where the display should stop asking for attention. |
| `noir` | Greyscale. With no chroma anywhere else, a weather warning or a dead speaker is the only coloured thing on the wall. |
| `solarized` | Solarized Dark. The stock weather watch and warning colours were already Solarized yellow and red. |
| `terminal` | Amber phosphor: square corners, no blur, mono face, wide tracking. |
| `neon` | Cyan on near-black. Condensed, tight radii, heavy blur — where `terminal` removes depth, this leans into it. |
| `synthwave` | Magenta and violet, set in URW Gothic. |
| `ember` | Warm. Reads as lamplight rather than screen light. |
| `forest` | Cool green, low chroma; sits well under photographs. |
| `contrast` | High contrast, opaque, no blur. An accessibility setting more than a style. |

A theme change takes effect within a couple of seconds, with no restart and no page
reload. That is not a coincidence: a theme is a set of `--overlay-*` CSS custom
properties and nothing else, and the overlay's refresh loop copies those onto the live
document on every poll. A new CSS *rule* would need a reload, which is why themes are
not allowed to contain one.

### Adding a theme

Add an entry to `THEMES` in `pulse/overlay_themes.py`. It is a dict of token overrides
against `assets/overlay/overlay.css`, so name only what actually changes — `original` is
deliberately empty, and every other theme is a diff against the stylesheet's own
`:root`.

Four things are worth knowing before writing one:

- **Status colours are optional.** Leave `--overlay-positive`, `--overlay-negative`,
  `--overlay-caution`, `--overlay-fault`, `--overlay-severe` and `--overlay-watch` out
  and the stock signal palette applies, which is usually what you want. They are the
  only at-a-glance meaning the notification bar carries, so a theme should have to want
  them changed rather than get it by accident. A test enforces that whatever a theme
  does pick stays distinguishable.
- **Translucent chrome comes from one triple.** `--overlay-tint-rgb` re-bases every
  border, hover and subtle surface in the sheet at whatever alpha each already uses, so
  a theme sets it once instead of listing twenty shades.
- **The badges, the panel and the clock move on their own.** `--overlay-badge-bg`,
  `--overlay-badge-text` and
  `--overlay-badge-outline` for the notification pills, `--overlay-panel-bg` for the
  info card and the other modals, and `--overlay-clock-color` for the clock. Each
  defaults to the core background it used to be hardwired to, so a theme that says
  nothing is unchanged — but a theme can now tint its pills without dragging the alert
  cards and the ticker along with them. The badge outline is drawn as an inset shadow
  rather than a border, because the connectivity pill pins its height to the badge's
  padding and a border box would throw that off.

  The badge row is the one surface on screen permanently, over whatever photo or camera
  feed is up, so it takes the opaque-biased background rather than the lighter ambient
  one. A test stops a theme making it see-through.
- **Fonts have to exist on the Pi.** A missing face renders as the fallback with no
  warning at all. `config/apt/manual-packages.txt` installs the ten font packages the
  themes use; a theme that needs a new face means adding the package there in the same
  change, and `ThemeRegistryTests` checks the two agree.

Per-device overrides are applied over the theme: `PULSE_OVERLAY_ACCENT_COLOR` for the
accent, and the two font pickers for the typeface.

### Typefaces

A stock Raspberry Pi OS image cannot carry eleven themes: Liberation Sans, Nimbus Sans
and DejaVu Sans are all Helvetica/Arial-adjacent grotesques that never read as
meaningfully different, so most themes ended up looking the same. Ten font packages
(~95 MB) fix that, and each theme gets a face chosen for it:

| Theme | Face | |
| --- | --- | --- |
| `original` | Inter | The stock font stack has named Inter since the beginning; it is finally installed. |
| `nord` | Cabin | Humanist, softer terminals. |
| `slate` | Manrope | Quiet modern geometric. |
| `noir` | Nimbus Sans | Helvetica — the photo-caption face, which is what this theme is. |
| `solarized` | IBM Plex Sans | IBM's face on a palette every developer recognises. |
| `terminal` | JetBrains Mono, with **DSEG14 Classic** on the clock | See below. |
| `neon` | IBM Plex Sans Condensed | Tight and technical. |
| `synthwave` | Quicksand | Rounded geometry: Miami, not 1990s corporate. |
| `ember` | Vollkorn | Warm, sturdy serif. |
| `forest` | EB Garamond | Calm serif. |
| `contrast` | League Spartan | Heavy geometric; weight and open counters survive distance. |

Two things about the LCD face on `terminal`:

- It is **DSEG14**, not DSEG7. Seven segments cannot form an M, so DSEG7 renders a
  12-hour `1:53 PM` as `1:53 Pn`.
- It is assigned to `--overlay-clock-font-family` only. Even DSEG14 renders prose as
  unreadable blocks, so the date underneath uses
  `--overlay-clock-date-font-family` — which exists for exactly this, and defaults to
  the clock font so a theme that says nothing is unaffected.

## Sleep mode

A wall-clock window during which the overlay stops being a transparent layer over the
photos and becomes the whole screen: opaque black, one large clock in a dimmed red, the
date, and the next alarm. Covering the photos is what darkens the room — they are the
light source, not the overlay.

A ringing alarm, a running timer, and an active weather alert each break through and show
the normal overlay until they clear. **Alarms still sound regardless**; sleep mode only
changes what the screen shows.

Off by default, and independent of `PULSE_DAY_BRIGHTNESS` / `PULSE_NIGHT_BRIGHTNESS`
(which dim the backlight at sunset) — the two pair well and neither needs the other.

| Key | Default | Description |
| --- | --- | --- |
| `PULSE_SLEEP_START` | *(empty)* | Start of the window, 24-hour `HH:MM` local time. Empty disables sleep mode. |
| `PULSE_SLEEP_END` | *(empty)* | End of the window, same format. Wrapping past midnight (`20:00` → `07:00`) is the normal case. A start equal to the end is treated as *off* rather than as a 24-hour black screen. |
| `PULSE_SLEEP_WAKE_SECONDS` | `60` | How long a tap restores the normal overlay before it returns to the night clock. `0` disables tap-to-wake entirely (and with it the `/overlay/sleep-wake` endpoint). Values from 1–4 are raised to 5. |

The window is evaluated in the browser against the kiosk's local time, so it flips at the
configured minute rather than waiting for the next overlay refresh.

The wake deadline itself is held **on the device, not in the browser**: `pulse-photo-card`
replaces the overlay iframe's entire `srcdoc` on every refresh, which builds a new window
and would otherwise discard an in-progress wake. A tap POSTs to `/overlay/sleep-wake` and
the deadline rides the next render back out as `data-sleep-wake-until`.

## Stock ticker

An optional scrolling ticker bar across the bottom of the overlay. Quotes are fetched
on-device from Yahoo Finance (near-real-time, no API key) using two independent endpoints
(v7 quote, then v8 chart) plus a last-good cache, so the bar never goes blank on a
transient upstream failure. Any symbol Yahoo lists works — including non-US indices
(`^N225`, `^FTSE`, `^GDAXI`, `^HSI`, `^FCHI`, `^STOXX50E`) and foreign tickers with an
exchange suffix (`SAP.DE`, `7203.T`). Friendly labels are built in for common indices;
other symbols show their Yahoo short name.

> **Data source & usage.** The Yahoo endpoints are *unofficial and undocumented* — Yahoo
> retired its free public Finance API years ago, and this module uses the same endpoints
> the [`yfinance`](https://pypi.org/project/yfinance/) library does (obtaining Yahoo's
> cookie + crumb transparently). That is appropriate for **personal, non-commercial,
> low-volume home display** — which is what we do here (one request per device every
> 60s/15min, cached, not redistributed) — but it is **not a licensed or ToS-sanctioned
> use**, and Yahoo may change or block the endpoints at any time. For a licensed source,
> set `PULSE_TICKER_API_KEY` to a free [Finnhub](https://finnhub.io) key: Finnhub is then
> the preferred provider for the symbols it can price (US equities/ETFs on the free tier),
> and Yahoo fills in the rest (indices, which Finnhub's free tier doesn't cover).
>
> Note: after-hours prices (`AH`) come only from the Yahoo v7 path — Finnhub's free
> `/quote` endpoint has no after-hours field, so symbols priced by Finnhub won't show an
> `AH` value even with `PULSE_TICKER_AFTERHOURS=true`. Leave the key unset if after-hours
> display matters more to you than a licensed source.

| Key | Default | Description |
| --- | --- | --- |
| `PULSE_TICKER_ENABLED` | `false` | Master switch for the ticker bar (optional per device). |
| `PULSE_TICKER_SYMBOLS` | `^SPX,^DJI,^NDX` | Comma-separated symbols to display (indices use a `^` prefix). |
| `PULSE_TICKER_INTERVAL` | `60` | Seconds between fetches while US markets are open (min 15). |
| `PULSE_TICKER_INTERVAL_CLOSED` | `900` | Seconds between fetches when US markets are closed (min 60). Non-US symbols refresh on this cadence during their own sessions — lower it if you mainly watch overseas markets. |
| `PULSE_TICKER_HOURS` | `market` | When the bar is visible (it hides and reclaims its screen strip otherwise): `market` (regular US session only, hidden overnight/weekends/holidays), `extended` (also pre-market and after-hours), or `always` (24/7; pre-0.90 behavior). Session is read from the feed's live market state, so holidays and half-days are honored automatically, falling back to an ET clock when unavailable. Distinct from `PULSE_TICKER_AFTERHOURS`, which only annotates a quote while the bar is up. |
| `PULSE_TICKER_AFTERHOURS` | `true` | Append the post-market price (marked `AH`) when the provider reports one. |
| `PULSE_TICKER_SPEED` | `60` | Scroll speed in pixels per second (min 10; higher = faster). |
| `PULSE_TICKER_EMOJI` | `true` | Add an accent emoji for outsized moves (🚀 ≥ +10%, 🔥 ≥ +5%, 📉 ≤ -5%, 🧊 ≤ -10%). |
| `PULSE_TICKER_LABEL` | `auto` | Label before each price: `auto` (friendly name for indices like "S&P 500", ticker symbol for everything else — avoids long/truncated ETF names), `name` (friendly name for all), or `ticker` (symbol for all). |
| `PULSE_TICKER_API_KEY` | _(unset)_ | Optional free [Finnhub](https://finnhub.io) API key. When set, Finnhub is the preferred (licensed) source for symbols it can price; Yahoo covers the rest. |
| `PULSE_TICKER_STALE_AFTER` | `300` | Seconds before a quote is marked stale with a `⏱`. Set `0` to disable the marker. Only evaluated during the regular session (see notes). |

Notes:
- **Freshness markers.** The bar never goes blank — a symbol its provider fails to price
  keeps its last-good value — so a quote that has gone cold is marked rather than shown as
  if it were current. Two markers, both muted and both absent on a healthy bar:
  - `⏱` — the price is older than `PULSE_TICKER_STALE_AFTER`. Checked **only during the
    regular session**; outside it every quote is legitimately hours old (both providers
    stamp the last regular trade), so flagging then would mark the whole bar and mean
    nothing.
  - `15m` — the exchange itself reports the feed as delayed by that many minutes (Yahoo's
    `exchangeDataDelayedBy`). Shown whenever non-zero, and it takes precedence over `⏱`
    since it's the more specific statement. Finnhub's `/quote` has no delay field, so
    Finnhub-priced symbols never show this one.
- Gains render green with a ▲, losses red with a ▼; the bar matches the overlay's
  translucent card styling and is pinned to the bottom over whatever is on screen.
- **Market pill.** Whenever the bar is up, a matching 📈 pill joins the notification
  badges at the top of the overlay with an at-a-glance read on the market: the day's
  percent move for up to three symbols (indices first — e.g. `📈 ▲0.42 ▲0.31 ▼0.12` for
  the default `^SPX,^DJI,^NDX`), green/red with the same ▲/▼ as the bar. Names are left
  off to keep the pill narrow; they're in its tooltip (following `PULSE_TICKER_LABEL`) and
  spelled out in full on the bar below. The pill hides with the bar, so
  `PULSE_TICKER_HOURS` governs both.
- The fast/slow fetch cadence is keyed to US regular-session hours (holidays are not
  tracked — an extra harmless fast poll may occur). Data itself is global.
- **DNS/ad-blocker allowlist:** the device fetches quotes from these hosts — if you run
  Pi-hole/AdGuard or similar, make sure they resolve: `query1.finance.yahoo.com` (quote +
  chart) and `fc.yahoo.com` (cookie/crumb). A blocked host shows up as `ticker:` fetch
  warnings in the logs and a bar that only ever shows cached/last-good values. See
  [troubleshooting.md](troubleshooting.md#stock-ticker).

## Weather alerts

> **Requires `PULSE_LOCATION`.** Alerts are looked up by coordinate, so this feature is
> entirely dependent on that setting resolving to a lat/long — it accepts `lat,lon`
> directly, or a ZIP, `City, ST`, plus code, or what3words string that it resolves once at
> startup. If it doesn't resolve, the alerts thread logs `weather-alerts: enabled but
> PULSE_LOCATION did not resolve — alerts disabled` and stays off rather than guessing at
> a location. Nothing else needs configuring: there is no API key.

A banner across the top of the display whenever the National Weather Service has an active
alert covering `PULSE_LOCATION`, with a compact pill on the notification bar as the
alternative presentation. Tapping either opens a card with the full NWS description and
instructions.

Alerts are long-lived — a winter storm warning routinely runs for days — so nothing here
covers content. The banner is a single row above the notification bar carrying the event
name, the NWS hazard line, and the end time; by default it stays up for as long as the
alert is active, and the pill is suppressed while it's there (both at once is the same
sentence twice). When several alerts are active the banner rotates through them every
`PULSE_WEATHER_ALERTS_ROTATE_SECONDS` with an "n of N" counter, so the strip is always
exactly one row tall however many products are running.

Set `PULSE_WEATHER_ALERTS_BANNER_MINUTES` to a number instead and the banner becomes a
"this just happened" announcement that retires into the pill after N minutes. That window
is measured from when this kiosk first *saw* the alert rather than from the NWS onset, so
a display booting mid-storm doesn't re-announce a two-day-old warning and reloading the
overlay can't resurrect a banner that already expired. NWS mints a new alert ID when a
watch is upgraded to a warning, so a real escalation gets its own window; the routine
"extended until 6 AM" reissues carry the same ID and don't.

> **Data source.** [api.weather.gov](https://www.weather.gov/documentation/services-web-api)
> is a free, unauthenticated US government API — no key, no quota, no ToS grey area. It
> asks only that clients identify themselves in the `User-Agent`, which is what
> `PULSE_WEATHER_ALERTS_CONTACT` is for. It is **US-only**: a non-US `PULSE_LOCATION`
> resolves fine and simply never has alerts. Open-Meteo, which powers the assistant's
> forecast, has no alerts product at all, so this is a separate client.

Filtering runs on two axes because NWS's own two axes disagree. **Tier** comes from the
last word of the event name (`Tornado Warning` → warning, `Special Weather Statement` →
statement) and is how people actually talk about alerts. **Severity** is NWS's own
Extreme…Minor scale. A Heat Advisory and a Winter Storm Warning are both `Moderate`, so
severity alone can't separate them; conversely a `Severe`-rated Watch and a `Moderate`
Warning are different things. Set both. Alerts that state *no* severity are always shown
— `unknown` is NWS declining to answer, not a low rating.

| Key | Default | Description |
| --- | --- | --- |
| `PULSE_WEATHER_ALERTS_ENABLED` | `false` | Master switch for the pill and banner. |
| `PULSE_WEATHER_ALERTS_TIERS` | `warning,watch` | Comma-separated subset of `warning` (incl. `… Emergency`), `watch`, `advisory` (incl. `… Alert`), `statement`. An unrecognized value falls back to the default rather than to "everything". |
| `PULSE_WEATHER_ALERTS_MIN_SEVERITY` | `severe` | NWS severity floor: `extreme`, `severe`, `moderate`, `minor`, or `any`. |
| `PULSE_WEATHER_ALERTS_EXCLUDE` | *(empty)* | Comma-separated NWS event names to never show (e.g. `Heat Advisory,Air Quality Alert`), whatever the filters above allow. |
| `PULSE_WEATHER_ALERTS_INTERVAL` | `300` | Seconds between polls of api.weather.gov (min 60). |
| `PULSE_WEATHER_ALERTS_BANNER_MINUTES` | `always` | `always` = banner for the alert's whole life (the pill never shows); `0` = pill only, never a banner; `N` = banner for N minutes, then the pill takes over. |
| `PULSE_WEATHER_ALERTS_ROTATE_SECONDS` | `30` | Seconds each alert holds the banner when several are active (min 5). `0` shows only the most urgent. |
| `PULSE_WEATHER_ALERTS_SOUND` | `false` | Play a sound once when an alert first appears. |
| `PULSE_SOUND_WEATHER_ALERT` | `notify-two-tone` | Which sound that is — any library id or a path to a `.wav`/`.ogg`. |
| `PULSE_WEATHER_ALERTS_CONTACT` | repo URL | Email or URL sent in the NWS-required `User-Agent`. |

Where NWS gives one, the banner carries a short caption saying what the alert is actually
about — "Rip Current Statement · Dangerous rip currents expected", "Small Craft Advisory ·
Northwest winds 10 to 20 kt". NWS writes that line four different ways depending on which
desk issued the product (`* WHAT...`, `HAZARD...`, star-bulleted `* WINDS...` fields, or a
`.TODAY...` marine period line), so the caption tries each in turn. Across a nationwide
sample of 259 active alerts, about 80% got one. The rest — free-prose Air Quality Alerts,
tropical headlines in block capitals — show the event name alone, which is deliberate:
only structured fields are used, and a caption that would run past one short phrase is
dropped rather than truncated, because half a sentence trailing into an ellipsis costs a
reader more than no caption at all.

Repeats of one product covering the same point are collapsed to a single alert. NWS
issues one alert per zone, county, or river gauge, so a location routinely sits under
four Small Craft Advisories or eight Flood Warnings at once — every one of which is the
same fact about the same room. The survivor is the most severe of the group, then the one
that runs latest, so collapsing never shortens the window shown or downgrades what's on
screen. Genuinely different products are never merged.

Only watches and warnings get a colored pill; advisories and statements keep the neutral
badge background and rely on the ⚠ glyph. Painting every Special Weather Statement amber
would spend the display's alarm vocabulary on "it might get windy".

The chime fires on the arrival of an alert ID this kiosk hasn't seen before — one chime
per poll however many products arrive together — and never on the first poll after a
restart, so a display rebooted mid-storm doesn't re-announce a warning everyone has been
looking at for two days. Unlike the other `PULSE_SOUND_*` settings it isn't restricted to
one sound kind, so the attention-getting alarm sounds are selectable alongside the
notification ones. It is not gated on earmuffs: that switch turns microphone/LLM
listening off and is not a mute.

## Telemetry & MQTT

| Key | Default | Description |
| --- | --- | --- |
| `MQTT_HOST` | `mosquitto.local` | MQTT broker hostname/IP. |
| `MQTT_PORT` | `1883` | Broker TCP port. |
| `MQTT_USER` | *(empty)* | Optional MQTT username (also accepts `MQTT_USERNAME`). |
| `MQTT_PASS` | *(empty)* | Optional MQTT password (also accepts `MQTT_PASSWORD`). |
| `MQTT_TLS_ENABLED` | `false` | Enable TLS for MQTT when `true`. |
| `MQTT_CERT` | *(empty)* | Client certificate path (TLS only). |
| `MQTT_KEY` | *(empty)* | Client key path (TLS only). |
| `MQTT_CA_CERT` | *(empty)* | CA certificate path (TLS only). |
| `PULSE_VERSION_CHECKS_PER_DAY` | `12` | Daily frequency for checking GitHub releases (2/4/6/8/12/24). |
| `PULSE_TELEMETRY_INTERVAL_SECONDS` | `15` | Seconds between telemetry publishes (minimum 5s). |

## Device Preferences & Toggles

> **Tip:** Many of these preferences can be changed at runtime via MQTT and are automatically persisted back to `pulse.conf`. See [MQTT and Telemetry → Assistant Preferences](mqtt-and-telemetry.md#assistant-preferences-mqtt--config) for the full mapping between MQTT topic keys and config variable names.

| Key | Default | Description |
| --- | --- | --- |
| `PULSE_LOCATION` | *(empty)* | Preferred location string for weather, [weather alerts](#weather-alerts), and sunrise/sunset (`lat,lon`, ZIP, `City, ST`, plus code, or what3words). |
| `PULSE_LANGUAGE` | `en` | Default language for assistant, news, and weather. |
| `PULSE_DAY_NIGHT_AUTO` | `true` | Sunrise/sunset-driven backlight changes. |
| `PULSE_DAY_BRIGHTNESS` | `85` | Daytime brightness target (%) used by sunrise/sunset automation. Also settable from [Device controls](#on-screen-device-controls) on the display. |
| `PULSE_NIGHT_BRIGHTNESS` | `25` | Nighttime brightness target (%) used by sunrise/sunset automation. Also settable from [Device controls](#on-screen-device-controls) on the display. |
| `PULSE_TWILIGHT_MODE` | `OFFICIAL` | Twilight definition (`OFFICIAL`, `CIVIL`, `NAUTICAL`, `ASTRONOMICAL`). |
| `PULSE_BACKLIGHT_DEVICE` | `/sys/class/backlight/11-0045` | Backlight device path (auto-detect if unset). |
| `PULSE_VOLUME_TEST_SOUND` | `true` | Plays a short “thump” after MQTT volume changes. |
| `PULSE_BLUETOOTH_AUTOCONNECT` | `true` | Reconnects to the last paired Bluetooth speaker and sends keepalives. Set `false` when using a wired USB speaker, which is the recommended setup — see [speakers](speakers.md). |
| `PULSE_BT_MAC` | *(empty)* | Optional explicit Bluetooth MAC to target. |
| `PULSE_SPEAKER_ALERT` | `true` | Shows a notification-bar badge while the configured speaker is unreachable. |
| `PULSE_SPEAKER_SINK` | *(empty)* | Substring of the expected wired sink name (`pactl list sinks short`) to watch on non-Bluetooth displays, e.g. `Jieli` or `C-Media`. Required for the offline badge to work on a wired display. |
| `PULSE_SPEAKER_INTERVAL` | `60` | Seconds between speaker reachability checks (minimum 15). |
| `PULSE_NETWORK_PILL` | `true` | Shows the always-on WiFi/Ethernet pill at the far left of the notification bar. |
| `PULSE_NETWORK_INTERVAL` | `30` | Seconds between connectivity readings (minimum 10). |

### On-screen device controls

Tapping **Config → Device controls** on the display opens the settings below without
needing Home Assistant, which matters for a touchscreen hanging on a wall. Everything here
reuses the same handlers as the MQTT entities, so the screen and Home Assistant cannot
drift apart.

| Control | What it changes | Persisted? |
| --- | --- | --- |
| Brightness | The backlight, right now | No — the sunrise/sunset schedule overwrites it. Set the targets below to make it stick |
| Day / night targets | `PULSE_DAY_BRIGHTNESS` / `PULSE_NIGHT_BRIGHTNESS` | Yes, to `pulse.conf` and the generated backlight conf |
| Volume | The audio sink, right now | No — left to the audio stack |
| Overlay font | `PULSE_OVERLAY_FONT` | Yes, to `pulse.conf` |
| Clock font | `PULSE_OVERLAY_CLOCK_FONT` | Yes, to `pulse.conf` |
| Go home | Navigates back to `PULSE_URL` | n/a |
| Reboot | Safe reboot | n/a — armed by the first tap, fired by the second, and disarms itself after five seconds so a stray touch can't restart the room |

Persisted values survive both a reboot and an update: `setup.sh` merges new template
variables into `pulse.conf` on every update while preserving what is already set.

There are two font pickers: one for the clock and one for everything else. The clock is
the only element rendered at 100px+, where a face chosen to stay legible in a 14px badge
often looks wrong, so the two are chosen separately; leaving the clock on "Same as overlay"
makes it follow the other. Picking a font writes `PULSE_OVERLAY_FONT` (or
`PULSE_OVERLAY_CLOCK_FONT`) and never touches the theme, so "Theme default" always means
the theme's own face and any pick can be undone.

A pick beats the theme, which matters when trying themes out: `terminal` and `synthwave`
are half typeface, and neither looks like itself until the font picker is back on "Theme
default".

Both lists show the families actually installed on that Pi, each previewed in its own
face, with symbol, dingbat, math, and emoji families filtered out — they render the overlay
as gibberish if chosen. It is an inline scrolling list rather than a dropdown on purpose: a
popup holding every installed font is taller than a 720px kiosk screen, so it opens against
the top edge and covers the display. Changing the font re-renders the overlay immediately;
there is no save step.

The day/night targets are hidden entirely on a display with no backlight, since it cannot
act on a schedule.

### Connectivity pill

`PULSE_NETWORK_PILL` puts a WiFi/Ethernet indicator at the far left of the notification bar,
left of **Help**. It is the only badge on that bar shown in its healthy state, and that is
deliberate: every other pill there reports something otherwise invisible, so appearing at all
is the message. Connectivity instead degrades *gradually*, and the reading worth having is the
trend — a display that normally sits at four bars and is now at two has a problem worth chasing
before it drops off the network entirely and takes the overlay with it. A pill that only shows
up at zero cannot tell you that.

- **WiFi** — four rungs, filled 1–4 by signal strength (≥ −55 dBm = 4, ≥ −65 = 3, ≥ −75 = 2,
  below that = 1). One bar turns amber: that is where this fleet's roam stalls and power-save
  drops start, not merely "a bit worse than two". No link at all crosses the rungs out in red.
- **Ethernet** — a dot: green for a working cable, red for a cable that is plugged in but has
  no IP address (carrier up, DHCP never completed), grey for no cable. Grey rather than red is
  the point — every Pulse kiosk runs on WiFi with an empty Ethernet port, and a permanent red
  dot on every display would teach everyone to ignore the pill, costing exactly the one
  Ethernet fault worth catching.

Tapping the pill opens a card with SSID, access point (BSSID), signal strength in dBm, IP
address, and Ethernet state. The access point is there because a kiosk pinned to a specific AP
silently loses that pin when the AP reboots, and "which radio am I actually on" is then the
only thing distinguishing a healthy roam from a stalled one — and it is precisely what you
cannot go look up over SSH, because SSH is what stops working when the answer is bad.

State is read straight from `/sys/class/net` and `/proc/net/wireless` (plus two ioctls for the
SSID/BSSID) rather than by shelling out to `iw` or `nmcli`: no fork per poll on a Pi, no
dependency on tools that aren't installed uniformly, and no multi-second block against a wedged
driver. A probe that cannot run reports "unknown" and renders nothing, never a healthy pill.

### Speaker-offline badge

A speaker that has been switched off or unplugged fails silently — playback "succeeds",
snapclient stays connected, and nothing surfaces the fault. `PULSE_SPEAKER_ALERT` surfaces it
as an amber badge at the front of the notification bar, ahead of the alarm badges, because a
silent speaker also means a silent alarm.

Which speaker is watched:

- `PULSE_BLUETOOTH_AUTOCONNECT="false"` (**recommended**, wired USB) → the wired check, and
  only if `PULSE_SPEAKER_SINK` is set. The named sink vanishing from `pactl list sinks short`
  is the signal.
- `PULSE_BLUETOOTH_AUTOCONNECT="true"` → `PULSE_BT_MAC` if set, otherwise the connected device,
  otherwise the first paired one. This mirrors `bin/bt-autoconnect.sh` exactly, so the badge
  and the reconnect loop can't disagree about which speaker a room owns. The corroborating
  evidence in the journal is bluetoothd retrying
  (`avdtp_connect_cb() connect to …: Host is down (112)`).

The wired check is the more trustworthy of the two, and is one of several reasons
[speakers](speakers.md) recommends USB over Bluetooth.

Displays with neither configured are never checked, so stale pairings left over from a
re-purposed display can't produce a badge that never clears. Note this only holds once
autoconnect is off: with the default `PULSE_BLUETOOTH_AUTOCONNECT="true"` and no
`PULSE_BT_MAC`, `resolve_bt_mac()` still falls back to the first paired device, so a stale
pairing *is* treated as the watched speaker and can raise the badge. The badge needs two consecutive
failed checks to appear (riding out the A2DP renegotiation blips and the post-reboot
autoconnect window) and clears on the first successful one.

## Display Selection (DSI vs HDMI)

| Key | Default | Description |
| --- | --- | --- |
| `PULSE_DISPLAY_TYPE` | `dsi` | Select `dsi` for the ribbon Touch Display 2, or `hdmi` for external HDMI panels. Setup configures boot args accordingly. |
| `PULSE_HDMI_CONNECTOR` | `HDMI-A-1` | Connector name for the kernel video arg (check `kmsprint`). |
| `PULSE_HDMI_MODE` | `1280x800M@60` | Kernel video mode for cmdline (e.g., `1920x1080M@60`). |
| `PULSE_HDMI_GROUP` | `2` | `hdmi_group` value for `config.txt`. |
| `PULSE_HDMI_MODE_ID` | `28` | `hdmi_mode` value for `config.txt` (28 = 1280x800@60). |
| `PULSE_HDMI_ROTATE` | `0` | Rotation for `display_hdmi_rotate` (0/1/2/3 = 0/90/180/270). |
| `PULSE_HDMI_KMSDEV` | `/dev/dri/card1` | KMS device that owns the HDMI connector (Pi 5/CM5 often exposes HDMI on card1). |

## Sounds

| Key | Default | Description |
| --- | --- | --- |
| `PULSE_SOUNDS_DIR` | `~/.local/share/pulse/sounds` | Directory for user-provided WAV/OGG files. |
| `PULSE_SOUND_ALARM` | `alarm-digital-rise` | Default alarm sound (id or filename from the sound pack or custom dir). |
| `PULSE_SOUND_TIMER` | `timer-woodblock` | Default timer sound (falls back to `PULSE_SOUND_ALARM` if unset). |
| `PULSE_SOUND_REMINDER` | `reminder-marimba` | Default reminder sound. |
| `PULSE_SOUND_NOTIFICATION` | `notify-soft-chime` | Default notification/volume chime sound. |

## Logging & Reliability

| Key | Default | Description |
| --- | --- | --- |
| `PULSE_REMOTE_LOGGING` | `true` | Forwards syslog entries to a remote host. |
| `PULSE_REMOTE_LOG_HOST` | `192.168.1.100` | Remote syslog target. |
| `PULSE_REMOTE_LOG_PORT` | `5514` | Remote syslog UDP port. |
| `PULSE_DAILY_REBOOT_ENABLED` | `false` | Enables the legacy 3 AM safe reboot timer. |
| `PULSE_REBOOT_MIN_UPTIME_SECONDS` | `300` | Minimum uptime before allowing another automatic reboot. |
| `PULSE_REBOOT_WINDOW_SECONDS` | `900` | Rolling window (seconds) to count automated reboots. |
| `PULSE_REBOOT_MAX_COUNT` | `3` | Maximum automated reboots within the window above. |

## Voice Assistant — Pipeline & Routing

> **Note:** Settings marked with ⚡ can be changed at runtime via MQTT selects/switches in Home Assistant and are automatically persisted to `pulse.conf`. See [MQTT and Telemetry → Assistant Preferences](mqtt-and-telemetry.md#assistant-preferences-mqtt--config) for the mapping between MQTT keys and config variables.

| Key | Default | Description |
| --- | --- | --- |
| `PULSE_VOICE_ASSISTANT` | `false` | Enables the Wyoming + LLM assistant stack. |
| `PULSE_ASSISTANT_WAKE_WORDS_PULSE` | `hey_jarvis` | Comma-separated wake models handled locally. |
| `PULSE_ASSISTANT_WAKE_WORDS_HA` | `ok_nabu` | Models that should route through Home Assistant Assist. |
| `PULSE_ASSISTANT_WAKE_ROUTES` | *(empty)* | Explicit `model=pipeline` overrides. |
| `PULSE_ASSISTANT_LANGUAGE` | `en` | Language hint passed to STT/LLM layers. |
| `PULSE_ASSISTANT_WAKE_SOUND` | `true` | Plays a chime when a wake word fires. |
| `PULSE_ASSISTANT_SPEAKING_STYLE` | `normal` | Assistant persona (`relaxed`, `normal`, `aggressive`). |
| `PULSE_ASSISTANT_WAKE_SENSITIVITY` | `normal` | openWakeWord trigger sensitivity (`low`, `normal`, `high`). |
| `PULSE_ASSISTANT_HA_RESPONSE_MODE` | `full` | ⚡ Spoken response style for HA actions (`none`, `tone`, `minimal`, `full`). |
| `PULSE_ASSISTANT_HA_TONE_SOUND` | `notify-soft-chime` | ⚡ Sound id to play when `HA_RESPONSE_MODE` is `tone` (built-in or custom sound id). |
| `PULSE_ASSISTANT_SELF_AUDIO_TRIGGER_LEVEL` | `7` | Trigger level enforced while kiosk audio is playing (min 2). |
| `PULSE_ASSISTANT_LOG_LEVEL` | `INFO` | Python logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`). Set to `DEBUG` to see detailed logs including transcripts, responses, LLM actions, and calendar sync/event processing. |
| `PULSE_ASSISTANT_LOG_LLM` | `true` | Publish transcripts/responses to MQTT (for dashboards/automation). |
| `PULSE_ASSISTANT_LOG_TRANSCRIPTS` | `false` | Log transcripts/responses locally at INFO. |
| `PULSE_ASSISTANT_TOPIC_BASE` | `pulse/<hostname>/assistant` | Override MQTT topic base (leave blank unless you need a custom layout). |
| `PULSE_ASSISTANT_MIC_RATE` | `16000` | Override mic sample rate (advanced). |
| `PULSE_ASSISTANT_MIC_WIDTH` | `2` | Override mic sample width bytes (advanced). |
| `PULSE_ASSISTANT_MIC_CHANNELS` | `1` | Override mic channels (advanced). |
| `PULSE_ASSISTANT_MIC_CHUNK_MS` | `30` | Override mic chunk size in ms (advanced). |
| `PULSE_ASSISTANT_STT_MODEL` | *(empty)* | Optional STT model hint when backend exposes multiple models. |

## Media & Alerts

| Key | Default | Description |
| --- | --- | --- |
| `PULSE_MEDIA_PLAYER_ENTITY` | *(empty)* | Primary media_player/sensor for kiosk audio; defaults to media_player.\<hostname\> if blank. |
| `PULSE_MEDIA_PLAYER_ENTITIES` | *(empty)* | Comma-separated list of additional media players. |
| `PULSE_ALERT_TOPICS` | *(empty)* | Comma-separated MQTT alert topics to subscribe to. |
| `PULSE_INTERCOM_TOPIC` | `pulse/<hostname>/assistant/intercom` | Custom intercom topic override. |

### Wyoming Endpoints

| Key | Default | Description |
| --- | --- | --- |
| `WYOMING_WHISPER_HOST` | *(empty)* | wyoming-whisper host (speech-to-text). |
| `WYOMING_WHISPER_PORT` | `10300` | wyoming-whisper port. |
| `WYOMING_PIPER_HOST` | *(empty)* | wyoming-piper host (text-to-speech). |
| `WYOMING_PIPER_PORT` | `10200` | wyoming-piper port. |
| `WYOMING_OPENWAKEWORD_HOST` | *(empty)* | wyoming-openwakeword host. |
| `WYOMING_OPENWAKEWORD_PORT` | `10400` | wyoming-openwakeword port. |

### Mic Capture & Phrase Detection

| Key | Default | Description |
| --- | --- | --- |
| `PULSE_ASSISTANT_MIC_CMD` | `arecord -q -t raw -f S16_LE -c 1 -r 16000 -` | Command used to stream PCM audio into the assistant pipeline. |
| `PULSE_ASSISTANT_MIN_PHRASE_SECONDS` | `1.5` | Minimum captured speech length before accepting a phrase. |
| `PULSE_ASSISTANT_MAX_PHRASE_SECONDS` | `8` | Maximum capture duration for a single phrase. |
| `PULSE_ASSISTANT_SILENCE_MS` | `1200` | Silence threshold that ends a phrase. |
| `PULSE_ASSISTANT_RMS_THRESHOLD` | `120` | RMS floor for background noise rejection. |

### LLM Provider & Prompting

| Key | Default | Description |
| --- | --- | --- |
| `PULSE_ASSISTANT_PROVIDER` | `openai` | Active LLM backend: `openai`, `gemini`, `anthropic`, `groq`, `mistral`, or `openrouter`. |
| `OPENAI_API_KEY` | *(empty)* | API key used when provider is OpenAI. |
| `OPENAI_MODEL` | `gpt-4o-mini` | OpenAI chat/completions model. |
| `OPENAI_BASE_URL` | `https://api.openai.com/v1` | Optional OpenAI-compatible proxy. |
| `OPENAI_TIMEOUT_SECONDS` | `45` | Timeout for OpenAI requests. |
| `GEMINI_API_KEY` | *(empty)* | API key for Gemini provider. |
| `GEMINI_MODEL` | `gemini-1.5-flash-latest` | Gemini model name. |
| `GEMINI_BASE_URL` | `https://generativelanguage.googleapis.com/v1beta` | Optional Gemini proxy URL. |
| `GEMINI_TIMEOUT_SECONDS` | `45` | Timeout for Gemini requests. |
| `ANTHROPIC_API_KEY` | *(empty)* | API key for Anthropic Claude models. |
| `ANTHROPIC_MODEL` | `claude-3-5-haiku-20241022` | Anthropic Claude model identifier. |
| `ANTHROPIC_BASE_URL` | `https://api.anthropic.com/v1` | Anthropic API endpoint. |
| `ANTHROPIC_TIMEOUT_SECONDS` | `45` | Request timeout for Anthropic calls. |
| `GROQ_API_KEY` | *(empty)* | API key for Groq inference service. |
| `GROQ_MODEL` | `llama-3.3-70b-versatile` | Groq model identifier. |
| `GROQ_BASE_URL` | `https://api.groq.com/openai/v1` | Groq API endpoint. |
| `GROQ_TIMEOUT_SECONDS` | `30` | Request timeout for Groq calls. |
| `MISTRAL_API_KEY` | *(empty)* | API key for Mistral AI. |
| `MISTRAL_MODEL` | `mistral-small-latest` | Mistral model identifier. |
| `MISTRAL_BASE_URL` | `https://api.mistral.ai/v1` | Mistral API endpoint. |
| `MISTRAL_TIMEOUT_SECONDS` | `45` | Request timeout for Mistral calls. |
| `OPENROUTER_API_KEY` | *(empty)* | API key for OpenRouter. |
| `OPENROUTER_MODEL` | `meta-llama/llama-3.3-70b-instruct` | OpenRouter model identifier (see openrouter.ai/models). |
| `OPENROUTER_BASE_URL` | `https://openrouter.ai/api/v1` | OpenRouter API endpoint. |
| `OPENROUTER_TIMEOUT_SECONDS` | `45` | Request timeout for OpenRouter calls. |
| `PULSE_ASSISTANT_SYSTEM_PROMPT` | *(empty)* | Inline system prompt string. |
| `PULSE_ASSISTANT_SYSTEM_PROMPT_FILE` | *(empty)* | Path to a file containing the system prompt. |
| `PULSE_ASSISTANT_TTS_VOICE` | *(empty)* | Preferred Piper voice (falls back to server default). |
| `PULSE_ASSISTANT_ACTIONS_FILE` | `/opt/pulse-os/pulse-assistant-actions.json` | JSON file defining shortcut actions. |
| `PULSE_ASSISTANT_ACTIONS` | *(empty)* | Inline JSON string for shortcuts (same schema as the file). |

### On-screen Responses & Media

| Key | Default | Description |
| --- | --- | --- |
| `PULSE_ASSISTANT_DISPLAY_SECONDS` | `8` | Duration (seconds) that the Tk response overlay remains visible. |
| `PULSE_ASSISTANT_FONT_SIZE` | `28` | Font size for the response overlay. |
| `PULSE_MEDIA_PLAYER_ENTITY` | *(empty)* | HA media_player entity ID that represents this kiosk (defaults to `media_player.<hostname>`). |

## Information Services

### News (NewsAPI-compatible)

| Key | Default | Description |
| --- | --- | --- |
| `PULSE_NEWS_API_KEY` | *(empty)* | API key for NewsAPI.org (or compatible) endpoints. |
| `PULSE_NEWS_BASE_URL` | `https://newsapi.org/v2` | Base URL for news calls. |
| `PULSE_NEWS_COUNTRY` | `us` | Two-letter country code for top headlines. |
| `PULSE_NEWS_CATEGORY` | `general` | News category (general, sports, etc.). |
| `PULSE_NEWS_MAX_ARTICLES` | `5` | Maximum number of articles to read per request. |
| *(override)* `PULSE_NEWS_LANGUAGE` | *(empty)* | Optional language override (defaults to `PULSE_LANGUAGE`). |

### Weather (Open-Meteo)

| Key | Default | Description |
| --- | --- | --- |
| `PULSE_LOCATION` | *(empty)* | Lat/long, city, ZIP, plus code, or what3words string. |
| `PULSE_WEATHER_BASE_URL` | `https://api.open-meteo.com/v1/forecast` | Base API URL. |
| `PULSE_WEATHER_UNITS` | `auto` | Units (`auto`, `imperial`, `metric`). |
| `PULSE_WEATHER_FORECAST_DAYS` | `3` | Number of daily forecasts (1–5). |
| `WHAT3WORDS_API_KEY` | *(empty)* | Optional key to resolve `what3words://` inputs. |
| *(override)* `PULSE_WEATHER_LANGUAGE` | *(empty)* | Optional language override (defaults to `PULSE_LANGUAGE`). |

### Sports (ESPN)

| Key | Default | Description |
| --- | --- | --- |
| `PULSE_SPORTS_BASE_URL` | `https://site.api.espn.com/apis` | ESPN public API base. |
| `PULSE_SPORTS_DEFAULT_COUNTRY` | `us` | Default region for scoreboard lookups. |
| `PULSE_SPORTS_HEADLINE_COUNTRY` | `us` | Region for headline feeds. |
| `PULSE_SPORTS_DEFAULT_LEAGUES` | `nfl,nba,mlb,nhl` | Comma-separated leagues to pull automatically. |
| `PULSE_SPORTS_FAVORITE_TEAMS` | *(empty)* | Comma-separated “favorite teams” list for highlight bias. |

## Calendar Sync (ICS/WebCal)

| Key | Default | Description |
| --- | --- | --- |
| `PULSE_CALENDAR_ICS_URLS` | *(empty)* | Comma-separated ICS/WebCal feed URLs (`webcal://` or `https://`). |
| `PULSE_CALENDAR_REFRESH_MINUTES` | `5` | Minutes between feed polls (minimum 1). |
| `PULSE_CALENDAR_LOOKAHEAD_HOURS` | `72` | Look-ahead window used for scheduling reminders and overlay snapshots. |
| `PULSE_CALENDAR_OWNER_EMAILS` | *(empty)* | Comma-separated attendee emails treated as "me" (declined events are shown but reminders are suppressed). |
| `PULSE_CALENDAR_DEFAULT_NOTIFICATIONS` | *(empty)* | Comma-separated default notification times (minutes before event start) to apply to all events. Supplements VALARM entries in ICS files. **Note:** Google Calendar's default notification (usually 10 minutes before) is NOT included in the ICS export, so you should set at least `"10"` here to mimic that behavior. Example: `"10,5"` adds 10-minute and 5-minute reminders to all events. You can add additional default notifications that will apply to ALL events. Duplicates (within 30 seconds) are automatically deduplicated. |
| `PULSE_CALENDAR_HIDE_DECLINED` | `false` | Set to `true` to hide declined events entirely. When `false` (default), declined events are shown but reminders are suppressed. |
| `PULSE_CALENDAR_OOO_MARKER` | `OOO` | Case-insensitive marker matched against all-day event summaries to treat them as “out of office” and skip alarms on those dates. |
| `PULSE_WORK_ALARM_SKIP_DATES` | *(empty)* | Comma-separated ISO dates (`YYYY-MM-DD`) to skip all alarms (useful for holidays). |
| `PULSE_WORK_ALARM_SKIP_DAYS` | *(empty)* | Comma-separated weekdays to skip alarms (`0`=Mon … `6`=Sun or names such as `Mon,Fri`). |

## Snapcast Client (Optional)

| Key | Default | Description |
| --- | --- | --- |
| `PULSE_SNAPCLIENT` | `false` | Enables Snapclient on the kiosk. |
| `PULSE_SNAPCAST_HOST` | *(empty)* | Snapserver host. |
| `PULSE_SNAPCAST_PORT` | `1704` | Snapserver PCM stream port. |
| `PULSE_SNAPCAST_CONTROL_PORT` | `1705` | Snapserver control port. |
| `PULSE_SNAPCAST_HTTP_PORT` | `1780` | Snapserver JSON-RPC/HTTP port, used by the audio watchdog to check whether this client should be playing. |
| `PULSE_SNAPCLIENT_SOUNDCARD` | `default` | Soundcard argument passed to snapclient. |
| `PULSE_SNAPCLIENT_LATENCY_MS` | *(empty)* | Optional latency override (milliseconds). |
| `PULSE_SNAPCLIENT_EXTRA_ARGS` | `--player pulse` | Extra CLI flags for snapclient. |
| `PULSE_SNAPCLIENT_HOST_ID` | *(empty)* | Override the host ID that Snapserver sees (defaults to hostname). |

## Home Assistant Integration

| Key | Default | Description |
| --- | --- | --- |
| `HOME_ASSISTANT_BASE_URL` | `http://homeassistant.local:8123` | HA base URL for Assist/API calls. Drop `:8123` if your HA instance uses the 2026.8+ port-80 default (see the Kiosk & Browser note above). |
| `HOME_ASSISTANT_TOKEN` | *(empty)* | Long-lived token used for HA REST and Assist requests (also accepts `HOME_ASSISTANT_LONG_LIVED_TOKEN`). |
| `HOME_ASSISTANT_VERIFY_SSL` | `true` | Enforce TLS certificate validation. |
| `HOME_ASSISTANT_ASSIST_PIPELINE` | *(empty)* | Optional Assist pipeline ID override. |
| `HOME_ASSISTANT_OPENWAKEWORD_HOST` | *(empty)* | HA-hosted wyoming-openwakeword host. |
| `HOME_ASSISTANT_OPENWAKEWORD_PORT` | *(empty)* | HA-hosted wyoming-openwakeword port. |
| `HOME_ASSISTANT_WHISPER_HOST` | *(empty)* | HA-hosted wyoming-whisper host. |
| `HOME_ASSISTANT_WHISPER_PORT` | *(empty)* | HA-hosted wyoming-whisper port. |
| `HOME_ASSISTANT_STT_MODEL` | *(empty)* | Model requested from the HA wyoming-whisper endpoint. |
| `HOME_ASSISTANT_PIPER_HOST` | *(empty)* | HA-hosted wyoming-piper host. |
| `HOME_ASSISTANT_PIPER_PORT` | *(empty)* | HA-hosted wyoming-piper port. |
| `HOME_ASSISTANT_TIMER_ENTITY` | *(empty)* | HA timer entity to manage via MQTT/voice (falls back to local scheduler when empty). |
| `HOME_ASSISTANT_REMINDER_SERVICE` | *(empty)* | HA notification service used for reminders. |
| `HOME_ASSISTANT_PRESENCE_ENTITY` | *(empty)* | HA presence entity for detecting occupancy. |

---

Need a quick refresher on what each feature does? Check the [README](../README.md) for the high-level overview, then come back to this reference when you're wiring up a new kiosk or migrating settings. Any new variables will always appear in `pulse.conf.sample`, and this document mirrors that file so you can diff the two during upgrades.
