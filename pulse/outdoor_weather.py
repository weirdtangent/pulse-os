"""Current outdoor conditions for the clock card's title row ("Office · ☀️ 44°F · Clear").

Two sources, because neither is good enough alone, plus optional local ones:

- A sensor on the property beats a station miles away, so a LOCAL temperature wins over
  everything below. Three ways to get one, tried in this order, first fresh one wins:
  a Home Assistant sensor (PULSE_OVERLAY_OUTDOOR_TEMP_ENTITY); an Ecowitt gateway read
  directly over the LAN (PULSE_OVERLAY_OUTDOOR_TEMP_ECOWITT, its /get_livedata_info
  JSON, no HA or cloud needed); or an MQTT topic (PULSE_OVERLAY_OUTDOOR_TEMP_MQTT, for
  rtl_433, WeeWX, ESPHome and the like). When every local source is down or silent, the
  NWS/Open-Meteo path takes over.
- The TEMPERATURE comes from the nearest NWS observation station when there is one (US
  only, api.weather.gov, the same keyless API as pulse/weather_alerts.py). That is a real
  thermometer reading. Open-Meteo's number is model output for a grid cell, and on a clear
  morning with a valley inversion it ran ~8°F warm against the airport three miles away:
  the cell for a ZIP centroid on a hillside sat 70 m higher than the valley floor.
- The SKY (icon + condition) and the fallback temperature come from Open-Meteo's
  `current` block, the keyless service behind the assistant's forecast in
  pulse/assistant/info_sources.py. Sky cover doesn't swing over a few miles the way an
  inversion swings temperature, and Open-Meteo works everywhere.

The assistant's client is async and lives in another process; the overlay runs in the
kiosk listener, so this is a small synchronous client polled from a daemon thread there,
mirroring pulse/weather_alerts.py. Both upstreams refresh at most every 15 minutes or so.
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

import httpx

LOGGER = logging.getLogger("pulse.outdoor_weather")

DEFAULT_URL = "https://api.open-meteo.com/v1/forecast"
NWS_URL = "https://api.weather.gov"
# Same identification as the alerts client; NWS asks every caller for one.
DEFAULT_CONTACT = "https://github.com/weirdtangent/pulse-os"
# Stations report hourly (more often in changing weather). Past two hours the station is
# probably down, and the model is the better guess.
MAX_OBSERVATION_AGE_SECONDS = 7200
# A yard sensor pushes every minute or so. Half an hour of silence means it is down,
# and the station is the better guess.
MAX_SENSOR_AGE_SECONDS = 1800
# Record low (Vostok, -89.2) and high (Death Valley, 56.7), with a little margin.
PLAUSIBLE_CELSIUS = (-95.0, 65.0)
# A reading older than this is dropped rather than shown. A wall display quietly sitting
# on a morning temperature all afternoon is worse than showing no temperature at all.
MAX_STALE_SECONDS = 3600

# WMO weather code -> (day icon, night icon, label). Grouped the same way as
# _weather_icon_key in pulse/assistant/info_service.py so the spoken forecast and the
# clock never describe the same sky differently. Labels are kept short: they share one
# line with the room name above a clock that is already as wide as its cell.
_CONDITIONS: tuple[tuple[frozenset[int], str, str, str], ...] = (
    (frozenset({0}), "☀️", "\U0001f319", "Clear"),
    (frozenset({1}), "\U0001f324️", "\U0001f319", "Mostly clear"),
    (frozenset({2}), "⛅", "☁️", "Partly cloudy"),
    (frozenset({3}), "☁️", "☁️", "Cloudy"),
    (frozenset({45, 48}), "\U0001f32b️", "\U0001f32b️", "Fog"),
    (frozenset({51, 53, 55}), "\U0001f326️", "\U0001f327️", "Drizzle"),
    (frozenset({56, 57, 66, 67}), "\U0001f328️", "\U0001f328️", "Sleet"),
    (frozenset({61, 63, 80, 81}), "\U0001f327️", "\U0001f327️", "Rain"),
    (frozenset({65, 82}), "\U0001f327️", "\U0001f327️", "Heavy rain"),
    (frozenset({71, 73, 75, 77, 85, 86}), "❄️", "❄️", "Snow"),
    (frozenset({95, 96, 99}), "⛈️", "⛈️", "Storms"),
)


def describe(code: int | None, *, is_day: bool = True) -> tuple[str, str]:
    """Return (icon, label) for a WMO weather code; ("", "") when it is unknown."""
    if code is None:
        return "", ""
    for codes, day_icon, night_icon, label in _CONDITIONS:
        if code in codes:
            return (day_icon if is_day else night_icon), label
    return "", ""


def temperature_unit(units: str | None) -> str:
    """Map PULSE_WEATHER_UNITS onto Open-Meteo's unit. `auto` means Fahrenheit, as it
    does for the assistant's forecast (pulse/assistant/info_sources.py)."""
    return "celsius" if (units or "").strip().lower() == "metric" else "fahrenheit"


class OutdoorWeatherClient:
    """Fetches the current temperature and sky for one point."""

    def __init__(
        self,
        latitude: float,
        longitude: float,
        *,
        units: str | None = "auto",
        base_url: str = DEFAULT_URL,
        use_nws: bool = False,
        contact: str | None = None,
        ha_entity: str | None = None,
        ha_base_url: str | None = None,
        ha_token: str | None = None,
        ha_verify_ssl: bool = True,
        ecowitt_host: str | None = None,
        mqtt_topic: str | None = None,
        mqtt_unit: str = "C",
        mqtt_key: str | None = None,
        public_interval: float = 0.0,
        timeout: float = 10.0,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self.latitude = float(latitude)
        self.longitude = float(longitude)
        self.unit = temperature_unit(units)
        self.base_url = (base_url or DEFAULT_URL).rstrip("/")
        self.use_nws = use_nws
        self.contact = (contact or "").strip() or DEFAULT_CONTACT
        self.timeout = timeout
        # Nearest NWS station id, looked up once; "" until found. A failed lookup is
        # retried on the next poll rather than giving up on observations for good.
        self._station = ""
        self._log = log or LOGGER.info
        # The HA sensor is only consulted with all three set; a half-configured one is off.
        self.ha_entity = (ha_entity or "").strip()
        self.ha_base_url = (ha_base_url or "").strip().rstrip("/")
        self.ha_token = (ha_token or "").strip()
        self.ha_verify_ssl = ha_verify_ssl
        self._client: httpx.Client | None = None
        self._ha_client: httpx.Client | None = None
        # Ecowitt gateway: a host or IP ("ecowitt.lan") or a full "http://..." base URL.
        host = (ecowitt_host or "").strip().rstrip("/")
        self.ecowitt_url = (host if "://" in host else f"http://{host}") if host else ""
        self._ecowitt_client: httpx.Client | None = None
        # MQTT values are pushed in from the listener's MQTT thread via push_mqtt().
        self.mqtt_topic = (mqtt_topic or "").strip()
        self.mqtt_unit = "F" if (mqtt_unit or "").strip().upper().lstrip("°") == "F" else "C"
        self.mqtt_key = (mqtt_key or "").strip()
        self._mqtt_lock = threading.Lock()
        self._mqtt_reading: tuple[float, float] | None = None  # (celsius, received_at)
        self._failing: set[str] = set()
        self._cache: dict[str, Any] | None = None
        # Minimum seconds between Open-Meteo / NWS calls (0 = every fetch). Their
        # latest answers are held in between, so fetch() can run as often as the
        # local sensor deserves without polling free services any faster.
        self.public_interval = max(0.0, float(public_interval))
        self._model: dict[str, Any] | None = None
        self._model_due = 0.0
        self._nws: tuple[float, str, float] | None = None  # (temp, station, fetched_at)
        self._nws_due = 0.0

    @property
    def uses_ha_sensor(self) -> bool:
        return bool(self.ha_entity and self.ha_base_url and self.ha_token)

    @property
    def uses_local_source(self) -> bool:
        """True when any on-property source is configured, so polling fast is worth it."""
        return bool(self.uses_ha_sensor or self.ecowitt_url or self.mqtt_topic)

    def close(self) -> None:
        for client in (self._client, self._ha_client, self._ecowitt_client):
            if client is not None:
                client.close()
        self._client = None
        self._ha_client = None
        self._ecowitt_client = None

    def push_mqtt(self, payload: bytes | str) -> None:
        """Record a temperature message from PULSE_OVERLAY_OUTDOOR_TEMP_MQTT.

        Called from the MQTT network thread; fetch() picks it up on the next poll."""
        celsius = parse_mqtt_temperature(payload, unit=self.mqtt_unit, key=self.mqtt_key)
        if celsius is None:
            self._note_failure(f"mqtt topic {self.mqtt_topic}", "sent an unusable message")
            return
        with self._mqtt_lock:
            self._mqtt_reading = (celsius, time.time())

    def _get_client(self) -> httpx.Client:
        # Only the polling thread calls fetch(), so one reused client is safe.
        if self._client is None:
            self._client = httpx.Client(
                timeout=self.timeout,
                headers={"User-Agent": f"pulse-os ({self.contact})"},
                follow_redirects=True,
            )
        return self._client

    def fetch(self) -> dict[str, Any] | None:
        """Return the latest reading, never raising.

        A fresh Home Assistant sensor reading wins, then the station's measured
        temperature, then the model's. With every source down, the previous reading is
        reused until it is MAX_STALE_SECONDS old, so a network blip doesn't blink the
        temperature off and on.
        """
        now = time.monotonic()
        # The public services are asked at most once per public_interval, however often
        # fetch() runs: a fast poll is for the local sensor, not for free APIs.
        model_fresh = False
        if now >= self._model_due:
            self._model_due = now + self.public_interval
            try:
                model = self._request()
            except (httpx.HTTPError, ValueError) as exc:
                self._log(f"outdoor-weather: open-meteo fetch failed: {exc}")
                model = None
            if model is not None:
                self._model, model_fresh = model, True
        sky = self._model if self._model and _age(self._model.get("fetched_at")) < MAX_STALE_SECONDS else None
        # Every temperature carries the time it was actually measured or fetched, so a
        # cached value can never look newer than it is and outlive MAX_STALE_SECONDS.
        observed = self._local_temperature()
        # The station is only asked when the yard sensor has nothing to say.
        if observed is None and self.use_nws:
            if now >= self._nws_due:
                self._nws_due = now + self.public_interval
                value = self._observed_temperature()
                self._nws = (value, self._station, time.time()) if value is not None else None
            if self._nws and _age(self._nws[2]) < MAX_STALE_SECONDS:
                observed = self._nws
        if observed is not None:
            value, source, observed_at = observed
            reading = {"icon": "", "condition": ""} | (dict(sky) if sky else {})
            reading.update(
                temp=round(value),
                unit="C" if self.unit == "celsius" else "F",
                source=source,
                fetched_at=observed_at,
            )
        elif model_fresh:
            reading = dict(self._model)  # type: ignore[arg-type]
        else:
            # Nothing new this poll: keep the last combined reading (until it is too old)
            # rather than swap in an older cached model temperature.
            return self._stale_fallback()
        self._cache = reading
        return reading

    def _local_temperature(self) -> tuple[float, str, float] | None:
        """(temperature in self.unit, source label, measured_at) from the first configured
        on-property source with a fresh, plausible reading; None when none has one."""
        if self.uses_ha_sensor:
            value = self._ha_temperature()
            if value is not None:
                return value, self.ha_entity, time.time()
        if self.ecowitt_url:
            value = self._ecowitt_temperature()
            if value is not None:
                return value, "ecowitt", time.time()
        if self.mqtt_topic:
            label = f"mqtt topic {self.mqtt_topic}"
            with self._mqtt_lock:
                pushed = self._mqtt_reading
            if pushed is not None and _age(pushed[1]) <= MAX_SENSOR_AGE_SECONDS:
                self._note_ok(label)
                return _from_celsius(pushed[0], self.unit), self.mqtt_topic, pushed[1]
            self._note_failure(label, "has no message in the last 30 minutes")
        return None

    def _ha_temperature(self) -> float | None:
        label = f"home assistant sensor {self.ha_entity}"
        try:
            if self._ha_client is None:
                self._ha_client = httpx.Client(
                    timeout=self.timeout,
                    headers={"Authorization": f"Bearer {self.ha_token}", "Accept": "application/json"},
                    verify=self.ha_verify_ssl,
                )
            response = self._ha_client.get(f"{self.ha_base_url}/api/states/{self.ha_entity}")
            response.raise_for_status()
            value = parse_ha_state(response.json(), unit=self.unit)
        except (httpx.HTTPError, ValueError) as exc:
            self._note_failure(label, f"failed: {exc}")
            return None
        if value is None:
            self._note_failure(label, "has no usable reading")
        else:
            self._note_ok(label)
        return value

    def _ecowitt_temperature(self) -> float | None:
        label = f"ecowitt gateway {self.ecowitt_url}"
        try:
            if self._ecowitt_client is None:
                self._ecowitt_client = httpx.Client(timeout=self.timeout)
            # Only the live-data endpoint. Never get_device_info: it carries the
            # gateway's access-point password.
            response = self._ecowitt_client.get(f"{self.ecowitt_url}/get_livedata_info")
            response.raise_for_status()
            value = parse_ecowitt_livedata(response.json(), unit=self.unit)
        except (httpx.HTTPError, ValueError) as exc:
            self._note_failure(label, f"failed: {exc}")
            return None
        if value is None:
            self._note_failure(label, "has no outdoor temperature")
        else:
            self._note_ok(label)
        return value

    def _note_failure(self, label: str, why: str) -> None:
        # Local sources are polled every minute, so log the transition, not every poll.
        if label not in self._failing:
            self._failing.add(label)
            self._log(f"outdoor-weather: {label} {why} — falling back")

    def _note_ok(self, label: str) -> None:
        if label in self._failing:
            self._failing.discard(label)
            self._log(f"outdoor-weather: {label} is back")

    def _observed_temperature(self) -> float | None:
        try:
            if not self._station:
                self._station = self._nearest_station()
            if not self._station:
                return None
            response = self._get_client().get(f"{NWS_URL}/stations/{self._station}/observations/latest")
            response.raise_for_status()
            return parse_observation(response.json(), unit=self.unit)
        except (httpx.HTTPError, ValueError) as exc:
            self._log(f"outdoor-weather: nws observation failed: {exc}")
            return None

    def _nearest_station(self) -> str:
        client = self._get_client()
        point = client.get(f"{NWS_URL}/points/{self.latitude:.4f},{self.longitude:.4f}")
        point.raise_for_status()
        stations_url = ((point.json() or {}).get("properties") or {}).get("observationStations")
        if not isinstance(stations_url, str) or not stations_url.startswith(NWS_URL):
            return ""
        # NWS returns the grid's stations nearest first.
        stations = client.get(stations_url, params={"limit": 1})
        stations.raise_for_status()
        features = (stations.json() or {}).get("features") or []
        props = (features[0].get("properties") or {}) if features and isinstance(features[0], dict) else {}
        station = str(props.get("stationIdentifier") or "")
        if station:
            self._log(f"outdoor-weather: using NWS station {station} ({props.get('name', '')})")
        return station

    def _stale_fallback(self) -> dict[str, Any] | None:
        if self._cache and time.time() - float(self._cache.get("fetched_at") or 0) < MAX_STALE_SECONDS:
            return self._cache
        self._cache = None
        return None

    def _request(self) -> dict[str, Any] | None:
        response = self._get_client().get(
            self.base_url,
            params={
                "latitude": f"{self.latitude:.4f}",
                "longitude": f"{self.longitude:.4f}",
                "current": "temperature_2m,weather_code,is_day",
                "temperature_unit": self.unit,
                "timezone": "auto",
            },
        )
        response.raise_for_status()
        return parse_current(response.json(), unit=self.unit)


def parse_observation(payload: Any, *, unit: str = "fahrenheit", now: float | None = None) -> float | None:
    """The temperature from an NWS latest-observation response, in `unit`; None when the
    station sent no temperature (they often omit it), flagged it as bad, or is too old."""
    props = payload.get("properties") if isinstance(payload, dict) else None
    if not isinstance(props, dict):
        return None
    temperature = props.get("temperature")
    if not isinstance(temperature, dict):
        return None
    value = temperature.get("value")
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    # NWS quality control: "X" failed, "Q" questioned. Anything else has passed or is
    # still pending, and pending is the normal state of the newest observation.
    if temperature.get("qualityControl") in {"X", "Q"}:
        return None
    try:
        observed_at = datetime.fromisoformat(str(props.get("timestamp"))).timestamp()
    except ValueError:
        return None
    if (now if now is not None else time.time()) - observed_at > MAX_OBSERVATION_AGE_SECONDS:
        return None
    unit_code = str(temperature.get("unitCode") or "")
    celsius = float(value) if unit_code.endswith("degC") else None
    if celsius is None:
        return None
    return celsius if unit == "celsius" else celsius * 9 / 5 + 32


def _age(fetched_at: Any) -> float:
    """Seconds since a wall-clock fetched_at; infinite when missing or malformed."""
    try:
        return time.time() - float(fetched_at)
    except (TypeError, ValueError):
        return float("inf")


def parse_ha_state(payload: Any, *, unit: str = "fahrenheit", now: float | None = None) -> float | None:
    """The temperature from a Home Assistant /api/states/<entity> response, in `unit`;
    None when the sensor is unavailable, not numeric, in an unknown unit, or silent.

    Staleness uses last_reported (bumped on every report, even an unchanged value) and
    falls back to last_updated on HA versions that don't send it."""
    if not isinstance(payload, dict):
        return None
    try:
        value = float(payload.get("state"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None  # "unavailable", "unknown", missing
    if not math.isfinite(value):
        return None
    attributes = payload.get("attributes")
    source_unit = str((attributes or {}).get("unit_of_measurement") or "") if isinstance(attributes, dict) else ""
    celsius = _to_celsius(value, source_unit)
    if celsius is None:
        return None
    try:
        reported_at = datetime.fromisoformat(
            str(payload.get("last_reported") or payload.get("last_updated"))
        ).timestamp()
    except ValueError:
        return None
    if (now if now is not None else time.time()) - reported_at > MAX_SENSOR_AGE_SECONDS:
        return None
    return _from_celsius(celsius, unit)


def _to_celsius(value: float, source_unit: str) -> float | None:
    """`value` in °C from a °F/°C reading; None for another unit, a non-finite value, or
    anything outside what has ever been recorded on Earth (a glitch, not weather). The
    bound also keeps a huge finite value from overflowing to inf in the °F conversion."""
    if not math.isfinite(value):
        return None
    unit = source_unit.strip().upper().lstrip("°")
    if unit == "F":
        celsius = (value - 32) * 5 / 9
    elif unit in {"C", "℃"}:
        celsius = value
    else:
        return None
    return celsius if PLAUSIBLE_CELSIUS[0] <= celsius <= PLAUSIBLE_CELSIUS[1] else None


def _from_celsius(celsius: float, unit: str) -> float:
    return celsius if unit == "celsius" else celsius * 9 / 5 + 32


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip().split()[0]) if value.strip() else None
        except ValueError:
            return None
    return None


# Ecowitt live-data id for the outdoor temperature (WS90, WH32, WS69 and friends).
ECOWITT_OUTDOOR_TEMP_ID = "0x02"


def parse_ecowitt_livedata(payload: Any, *, unit: str = "fahrenheit") -> float | None:
    """The outdoor temperature from an Ecowitt gateway's /get_livedata_info JSON, in `unit`.

    The reading lives in `common_list` as {"id": "0x02", "val": "52.7", "unit": "F"}; the
    unit follows the gateway's own display setting, so it is read, not assumed."""
    items = payload.get("common_list") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return None
    for item in items:
        if isinstance(item, dict) and str(item.get("id", "")).lower() == ECOWITT_OUTDOOR_TEMP_ID:
            value = _number(item.get("val"))
            if value is None:
                return None
            celsius = _to_celsius(value, str(item.get("unit") or ""))
            return None if celsius is None else _from_celsius(celsius, unit)
    return None


def parse_mqtt_temperature(payload: bytes | str, *, unit: str = "C", key: str = "") -> float | None:
    """°C from an MQTT message, or None when it carries no usable temperature.

    Accepts a bare number ("12.5", in `unit`) or a JSON object. With `key`, that field
    (dotted path for nesting, in `unit`) is used. Without it, the common names are tried:
    rtl_433's temperature_F / temperature_C first (their unit is in the name), then
    temperature, temp and value in `unit`."""
    text = payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else str(payload)
    text = text.strip()
    if not text:
        return None
    bare = _number(text) if text[0] not in "{[" else None
    if bare is not None:
        return _to_celsius(bare, unit)
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if key:
        node: Any = data
        for part in key.split("."):
            node = node.get(part) if isinstance(node, dict) else None
        value = _number(node)
        return None if value is None else _to_celsius(value, unit)
    for name, name_unit in (
        ("temperature_F", "F"),
        ("temperature_C", "C"),
        ("temperature", unit),
        ("temp", unit),
        ("value", unit),
    ):
        value = _number(data.get(name))
        if value is not None:
            return _to_celsius(value, name_unit)
    return None


def parse_current(payload: Any, *, unit: str = "fahrenheit") -> dict[str, Any] | None:
    """Turn an Open-Meteo response into the overlay's reading, or None if unusable."""
    if not isinstance(payload, dict):
        return None
    current = payload.get("current")
    if not isinstance(current, dict):
        return None
    temperature = current.get("temperature_2m")
    if not isinstance(temperature, (int, float)) or isinstance(temperature, bool):
        return None
    code = current.get("weather_code")
    code = int(code) if isinstance(code, (int, float)) and not isinstance(code, bool) else None
    # Missing is_day means daytime: a sun at night is a smaller error than no icon.
    is_day = current.get("is_day") != 0
    icon, condition = describe(code, is_day=is_day)
    return {
        "temp": round(float(temperature)),
        "unit": "C" if unit == "celsius" else "F",
        "icon": icon,
        "condition": condition,
        "fetched_at": time.time(),
    }
