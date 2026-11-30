"""Tests for pulse.outdoor_weather (Open-Meteo parsing, icons, stale fallback, NWS, HA sensor)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pulse.outdoor_weather as ow
import pytest


def _payload(temp=43.9, code=0, is_day=1) -> dict:
    return {"current": {"time": "2026-10-22T08:45", "temperature_2m": temp, "weather_code": code, "is_day": is_day}}


def _observation(celsius=8.0, *, age_minutes=20, qc="V", unit="wmoUnit:degC") -> dict:
    stamp = (datetime.now(UTC) - timedelta(minutes=age_minutes)).isoformat()
    return {
        "properties": {"timestamp": stamp, "temperature": {"unitCode": unit, "value": celsius, "qualityControl": qc}}
    }


class _Feed:
    """Stateful MockTransport handler routing Open-Meteo and NWS URLs; swap payloads or fail."""

    def __init__(self) -> None:
        self.payload: dict = _payload()
        self.observation: dict = _observation()
        self.fail = False
        self.nws_fail = False
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "api.weather.gov":
            if self.nws_fail:
                return httpx.Response(503)
            path = request.url.path
            if path.startswith("/points/"):
                return httpx.Response(
                    200,
                    json={"properties": {"observationStations": "https://api.weather.gov/gridpoints/XXX/1,1/stations"}},
                )
            if path.endswith("/stations"):
                return httpx.Response(
                    200, json={"features": [{"properties": {"stationIdentifier": "KXYZ", "name": "Test"}}]}
                )
            if path == "/stations/KXYZ/observations/latest":
                return httpx.Response(200, json=self.observation)
            return httpx.Response(404)
        if self.fail:
            return httpx.Response(503)
        return httpx.Response(200, json=self.payload)


@pytest.fixture
def feed(monkeypatch) -> _Feed:
    handler = _Feed()
    real_client = httpx.Client  # capture before patching to avoid self-recursion
    monkeypatch.setattr(ow.httpx, "Client", lambda *a, **k: real_client(transport=httpx.MockTransport(handler), **k))
    return handler


def test_fetch_rounds_temperature_and_describes_the_sky(feed: _Feed) -> None:
    reading = ow.OutdoorWeatherClient(40.71, -74.01, log=lambda _: None).fetch()
    assert reading is not None
    assert (reading["temp"], reading["unit"], reading["icon"], reading["condition"]) == (44, "F", "☀️", "Clear")


def test_fetch_asks_for_the_configured_unit(feed: _Feed) -> None:
    ow.OutdoorWeatherClient(40.71, -74.01, units="metric", log=lambda _: None).fetch()
    params = feed.requests[0].url.params
    assert params["temperature_unit"] == "celsius"
    assert params["current"] == "temperature_2m,weather_code,is_day"


@pytest.mark.parametrize(
    ("units", "expected"),
    [("auto", "fahrenheit"), ("imperial", "fahrenheit"), ("metric", "celsius"), (None, "fahrenheit")],
)
def test_temperature_unit_matches_the_assistant_forecast(units, expected) -> None:
    # `auto` is Fahrenheit for the spoken forecast too; the two must never disagree.
    assert ow.temperature_unit(units) == expected


def test_clear_night_shows_a_moon_not_a_sun() -> None:
    assert ow.describe(0, is_day=False) == ("\U0001f319", "Clear")
    assert ow.describe(0, is_day=True)[0] == "☀️"


def test_unknown_code_has_no_icon_or_label() -> None:
    assert ow.describe(None) == ("", "")
    assert ow.describe(42) == ("", "")


@pytest.mark.parametrize(
    "payload",
    [None, [], {}, {"current": {}}, {"current": {"temperature_2m": "warm"}}, {"current": {"temperature_2m": True}}],
)
def test_unusable_payloads_parse_to_none(payload) -> None:
    assert ow.parse_current(payload) is None


def test_missing_weather_code_still_shows_the_temperature() -> None:
    reading = ow.parse_current({"current": {"temperature_2m": 10.4}}, unit="celsius")
    assert reading is not None
    assert (reading["temp"], reading["unit"], reading["icon"], reading["condition"]) == (10, "C", "", "")


def test_fetch_error_reuses_a_recent_reading(feed: _Feed) -> None:
    client = ow.OutdoorWeatherClient(40.71, -74.01, log=lambda _: None)
    first = client.fetch()
    feed.fail = True
    assert client.fetch() == first


def test_fetch_error_drops_a_stale_reading(feed: _Feed, monkeypatch) -> None:
    # A morning temperature still on the wall in the afternoon is worse than none at all.
    client = ow.OutdoorWeatherClient(40.71, -74.01, log=lambda _: None)
    client.fetch()
    feed.fail = True
    real_time = ow.time.time
    monkeypatch.setattr(ow.time, "time", lambda: real_time() + ow.MAX_STALE_SECONDS + 1)
    assert client.fetch() is None


def _nws_client(**kwargs) -> ow.OutdoorWeatherClient:
    return ow.OutdoorWeatherClient(40.71, -74.01, use_nws=True, log=lambda _: None, **kwargs)


def test_station_temperature_wins_over_the_model(feed: _Feed) -> None:
    # The model ran ~8F warm on an inversion morning; a thermometer reading beats it.
    feed.payload = _payload(temp=54.3)
    feed.observation = _observation(8.0)  # 46.4F
    reading = _nws_client().fetch()
    assert reading is not None
    assert (reading["temp"], reading["source"]) == (46, "KXYZ")
    # The sky still comes from Open-Meteo.
    assert (reading["icon"], reading["condition"]) == ("\u2600\ufe0f", "Clear")


def test_station_temperature_in_celsius(feed: _Feed) -> None:
    feed.observation = _observation(8.4)
    reading = _nws_client(units="metric").fetch()
    assert reading is not None
    assert (reading["temp"], reading["unit"]) == (8, "C")


def test_station_is_looked_up_once(feed: _Feed) -> None:
    client = _nws_client()
    client.fetch()
    client.fetch()
    assert sum(r.url.path.startswith("/points/") for r in feed.requests) == 1


@pytest.mark.parametrize(
    "observation",
    [
        _observation(None),
        _observation(8.0, qc="X"),
        _observation(8.0, qc="Q"),
        _observation(8.0, age_minutes=180),
        _observation(46.4, unit="wmoUnit:degF"),
        {"properties": {}},
    ],
)
def test_unusable_observation_falls_back_to_the_model(feed: _Feed, observation: dict) -> None:
    feed.payload = _payload(temp=54.3)
    feed.observation = observation
    reading = _nws_client().fetch()
    assert reading is not None
    assert reading["temp"] == 54
    assert "source" not in reading


def test_nws_outage_falls_back_to_the_model_and_retries_the_lookup(feed: _Feed) -> None:
    feed.nws_fail = True
    client = _nws_client()
    reading = client.fetch()
    assert reading is not None and reading["temp"] == 44
    feed.nws_fail = False
    reading = client.fetch()
    assert reading is not None and reading["source"] == "KXYZ"


def test_station_alone_still_shows_a_temperature(feed: _Feed) -> None:
    feed.fail = True
    reading = _nws_client().fetch()
    assert reading is not None
    assert (reading["temp"], reading["icon"], reading["condition"]) == (46, "", "")


def test_nws_is_not_called_outside_the_us(feed: _Feed) -> None:
    ow.OutdoorWeatherClient(40.71, -74.01, log=lambda _: None).fetch()
    assert all(r.url.host != "api.weather.gov" for r in feed.requests)


def _ha_state(state="50.0", *, unit="°F", age_minutes=1, reported=True) -> dict:
    stamp = (datetime.now(UTC) - timedelta(minutes=age_minutes)).isoformat()
    payload: dict = {"state": state, "attributes": {"unit_of_measurement": unit}, "last_updated": stamp}
    if reported:
        payload["last_reported"] = stamp
    return payload


class _HaFeed(_Feed):
    """_Feed plus a Home Assistant /api/states endpoint."""

    def __init__(self) -> None:
        super().__init__()
        self.ha_state: dict = _ha_state()
        self.ha_fail = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "ha.test":
            self.requests.append(request)
            if self.ha_fail:
                return httpx.Response(503)
            if request.url.path == "/api/states/sensor.yard_temperature":
                return httpx.Response(200, json=self.ha_state)
            return httpx.Response(404)
        return super().__call__(request)


@pytest.fixture
def ha_feed(monkeypatch) -> _HaFeed:
    handler = _HaFeed()
    real_client = httpx.Client
    monkeypatch.setattr(ow.httpx, "Client", lambda *a, **k: real_client(transport=httpx.MockTransport(handler), **k))
    return handler


def _ha_client(**kwargs) -> ow.OutdoorWeatherClient:
    defaults = {
        "use_nws": True,
        "ha_entity": "sensor.yard_temperature",
        "ha_base_url": "http://ha.test/",
        "ha_token": "secret",
        "log": lambda _: None,
    }
    return ow.OutdoorWeatherClient(40.71, -74.01, **{**defaults, **kwargs})


def test_ha_sensor_wins_over_station_and_model(ha_feed: _HaFeed) -> None:
    ha_feed.payload = _payload(temp=54.3)
    ha_feed.ha_state = _ha_state("51.6")
    reading = _ha_client().fetch()
    assert reading is not None
    assert (reading["temp"], reading["source"]) == (52, "sensor.yard_temperature")
    # The sky still comes from Open-Meteo, and the station is never asked.
    assert (reading["icon"], reading["condition"]) == ("☀️", "Clear")
    assert all(r.url.host != "api.weather.gov" for r in ha_feed.requests)


def test_ha_request_carries_the_token(ha_feed: _HaFeed) -> None:
    _ha_client().fetch()
    ha_request = next(r for r in ha_feed.requests if r.url.host == "ha.test")
    assert ha_request.headers["Authorization"] == "Bearer secret"


def test_ha_sensor_in_celsius_is_converted(ha_feed: _HaFeed) -> None:
    ha_feed.ha_state = _ha_state("10.0", unit="°C")
    reading = _ha_client().fetch()
    assert reading is not None and reading["temp"] == 50


def test_ha_sensor_honours_metric_units(ha_feed: _HaFeed) -> None:
    ha_feed.ha_state = _ha_state("50.0", unit="°F")
    reading = _ha_client(units="metric").fetch()
    assert reading is not None and (reading["temp"], reading["unit"]) == (10, "C")


@pytest.mark.parametrize(
    "state",
    [
        _ha_state("unavailable"),
        _ha_state("unknown"),
        _ha_state("50.0", unit="K"),
        _ha_state("50.0", age_minutes=45),
        _ha_state("nan"),
        _ha_state("inf"),
        _ha_state("1e309"),
        _ha_state("1e308"),  # finite, but overflows to inf in the °F round trip
        _ha_state("-1e308"),
        _ha_state("400.0"),
        _ha_state("-200.0", unit="°C"),
        {"attributes": {}},
    ],
)
def test_unusable_ha_sensor_falls_back_to_the_station(ha_feed: _HaFeed, state: dict) -> None:
    ha_feed.ha_state = state
    reading = _ha_client().fetch()
    assert reading is not None
    assert (reading["temp"], reading["source"]) == (46, "KXYZ")


def test_ha_outage_falls_back_to_the_station(ha_feed: _HaFeed) -> None:
    ha_feed.ha_fail = True
    reading = _ha_client().fetch()
    assert reading is not None and reading["source"] == "KXYZ"


def test_ha_staleness_uses_last_updated_without_last_reported(ha_feed: _HaFeed) -> None:
    ha_feed.ha_state = _ha_state("51.6", reported=False)
    reading = _ha_client().fetch()
    assert reading is not None and reading["source"] == "sensor.yard_temperature"


@pytest.mark.parametrize("missing", ["ha_entity", "ha_base_url", "ha_token"])
def test_half_configured_ha_sensor_is_off(ha_feed: _HaFeed, missing: str) -> None:
    client = _ha_client(**{missing: ""})
    assert not client.uses_ha_sensor
    reading = client.fetch()
    assert reading is not None and reading["source"] == "KXYZ"
    assert all(r.url.host != "ha.test" for r in ha_feed.requests)


def test_public_interval_throttles_open_meteo_but_not_the_ha_sensor(ha_feed: _HaFeed) -> None:
    client = _ha_client(public_interval=900)
    for value in ("50.0", "51.0", "52.0"):
        ha_feed.ha_state = _ha_state(value)
        reading = client.fetch()
    assert reading is not None and reading["temp"] == 52
    hosts = [r.url.host for r in ha_feed.requests]
    assert hosts.count("ha.test") == 3
    assert hosts.count("api.open-meteo.com") == 1
    # The sky from the one Open-Meteo call is reused on every fast poll.
    assert (reading["icon"], reading["condition"]) == ("☀️", "Clear")


def test_nws_fallback_is_throttled_while_the_sensor_is_down(ha_feed: _HaFeed) -> None:
    ha_feed.ha_fail = True
    client = _ha_client(public_interval=900)
    for _ in range(3):
        reading = client.fetch()
        assert reading is not None and reading["source"] == "KXYZ"
    observations = [r for r in ha_feed.requests if r.url.path.endswith("/observations/latest")]
    assert len(observations) == 1


def test_sensor_recovery_takes_over_from_the_station(ha_feed: _HaFeed) -> None:
    logs: list[str] = []
    ha_feed.ha_fail = True
    client = _ha_client(public_interval=900, log=logs.append)
    client.fetch()
    client.fetch()
    ha_feed.ha_fail = False
    reading = client.fetch()
    assert reading is not None and reading["source"] == "sensor.yard_temperature"
    # One line when it fails, one when it comes back; not one per poll.
    assert sum("falling back" in line for line in logs) == 1
    assert sum("is back" in line for line in logs) == 1


def test_public_interval_elapsed_calls_open_meteo_again(ha_feed: _HaFeed, monkeypatch) -> None:
    client = _ha_client(public_interval=900)
    client.fetch()
    real_monotonic = ow.time.monotonic
    monkeypatch.setattr(ow.time, "monotonic", lambda: real_monotonic() + 901)
    client.fetch()
    assert [r.url.host for r in ha_feed.requests].count("api.open-meteo.com") == 2


def test_total_outage_keeps_the_last_combined_reading(feed: _Feed) -> None:
    # A 46F station reading must not turn into the cached 54F model when every source fails.
    feed.payload = _payload(temp=54.3)
    feed.observation = _observation(8.0)  # 46.4F
    client = _nws_client(public_interval=900)
    first = client.fetch()
    assert first is not None and first["temp"] == 46
    feed.fail = feed.nws_fail = True
    client._model_due = client._nws_due = 0.0  # force the next refresh, which fails
    assert client.fetch() == first


def test_cached_station_reading_keeps_its_original_timestamp(feed: _Feed, monkeypatch) -> None:
    client = _nws_client(public_interval=900)
    first = client.fetch()
    assert first is not None
    fetched_at = first["fetched_at"]
    real_time = ow.time.time
    monkeypatch.setattr(ow.time, "time", lambda: real_time() + 600)
    again = client.fetch()  # within public_interval: served from the cache
    assert again is not None and again["fetched_at"] == fetched_at


def test_cached_station_reading_expires_after_the_stale_limit(feed: _Feed, monkeypatch) -> None:
    # A public interval longer than the stale limit must not keep an old observation alive.
    feed.fail = True  # no model either
    client = _nws_client(public_interval=7200)
    assert client.fetch() is not None
    real_time = ow.time.time
    monkeypatch.setattr(ow.time, "time", lambda: real_time() + ow.MAX_STALE_SECONDS + 1)
    assert client.fetch() is None


# --- Ecowitt gateway and MQTT local sources -------------------------------------------


def _livedata(val="52.7", unit="F") -> dict:
    # Trimmed from a real GW3000 /get_livedata_info response.
    return {
        "common_list": [
            {"id": "0x02", "val": val, "unit": unit},
            {"id": "0x07", "val": "62%"},
            {"id": "0x0B", "val": "6.49 mph"},
        ],
        "wh25": [{"intemp": "70.3", "unit": "F"}],
    }


class _EcowittFeed(_Feed):
    """_Feed plus an Ecowitt gateway at gw.test."""

    def __init__(self) -> None:
        super().__init__()
        self.livedata: dict = _livedata()
        self.gw_fail = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "gw.test":
            self.requests.append(request)
            if self.gw_fail:
                return httpx.Response(503)
            if request.url.path == "/get_livedata_info":
                return httpx.Response(200, json=self.livedata)
            return httpx.Response(404)
        return super().__call__(request)


@pytest.fixture
def gw_feed(monkeypatch) -> _EcowittFeed:
    handler = _EcowittFeed()
    real_client = httpx.Client
    monkeypatch.setattr(ow.httpx, "Client", lambda *a, **k: real_client(transport=httpx.MockTransport(handler), **k))
    return handler


def _gw_client(**kwargs) -> ow.OutdoorWeatherClient:
    defaults = {"use_nws": True, "ecowitt_host": "gw.test", "log": lambda _: None}
    return ow.OutdoorWeatherClient(40.71, -74.01, **{**defaults, **kwargs})


def test_ecowitt_gateway_wins_over_station(gw_feed: _EcowittFeed) -> None:
    gw_feed.payload = _payload(temp=54.3)
    reading = _gw_client().fetch()
    assert reading is not None
    assert (reading["temp"], reading["source"]) == (53, "ecowitt")
    assert (reading["icon"], reading["condition"]) == ("☀️", "Clear")
    assert all(r.url.host != "api.weather.gov" for r in gw_feed.requests)


def test_ecowitt_only_reads_the_livedata_endpoint(gw_feed: _EcowittFeed) -> None:
    # get_device_info carries the gateway's AP password; it must never be requested.
    _gw_client().fetch()
    paths = {r.url.path for r in gw_feed.requests if r.url.host == "gw.test"}
    assert paths == {"/get_livedata_info"}


def test_ecowitt_accepts_a_full_url_and_celsius(gw_feed: _EcowittFeed) -> None:
    gw_feed.livedata = _livedata("10.0", "C")
    reading = _gw_client(ecowitt_host="http://gw.test/").fetch()
    assert reading is not None and reading["temp"] == 50


@pytest.mark.parametrize(
    "livedata",
    [
        _livedata("--", "F"),
        _livedata("52.7", "K"),
        _livedata("999", "F"),
        {"common_list": [{"id": "0x07", "val": "62%"}]},
        {"debug": []},
    ],
)
def test_unusable_ecowitt_data_falls_back(gw_feed: _EcowittFeed, livedata: dict) -> None:
    gw_feed.livedata = livedata
    reading = _gw_client().fetch()
    assert reading is not None and reading["source"] == "KXYZ"


def test_ecowitt_outage_falls_back_and_recovers(gw_feed: _EcowittFeed) -> None:
    logs: list[str] = []
    gw_feed.gw_fail = True
    client = _gw_client(public_interval=900, log=logs.append)
    assert client.fetch()["source"] == "KXYZ"  # type: ignore[index]
    client.fetch()
    gw_feed.gw_fail = False
    assert client.fetch()["source"] == "ecowitt"  # type: ignore[index]
    assert sum("falling back" in line for line in logs) == 1
    assert sum("is back" in line for line in logs) == 1


def test_ha_entity_is_tried_before_the_gateway(ha_feed: _HaFeed, monkeypatch) -> None:
    ha_feed.ha_state = _ha_state("60.0")
    reading = _ha_client(ecowitt_host="gw.test").fetch()
    assert reading is not None and reading["source"] == "sensor.yard_temperature"


@pytest.mark.parametrize(
    ("payload", "unit", "key", "celsius"),
    [
        (b"12.5", "C", "", 12.5),
        (b"50", "F", "", 10.0),
        (b'{"model":"Acurite-Tower","temperature_C":4.2,"humidity":71}', "C", "", 4.2),
        (b'{"temperature_F": 50.0}', "C", "", 10.0),
        (b'{"temperature": "21.0"}', "C", "", 21.0),
        (b'{"outdoor": {"temp": 68}}', "F", "outdoor.temp", 20.0),
        (b'{"value": 3}', "C", "", 3.0),
    ],
)
def test_parse_mqtt_temperature(payload: bytes, unit: str, key: str, celsius: float) -> None:
    assert ow.parse_mqtt_temperature(payload, unit=unit, key=key) == pytest.approx(celsius)


@pytest.mark.parametrize(
    "payload", [b"", b"unavailable", b"nan", b"inf", b'{"humidity": 50}', b"[1, 2]", b'{"temperature_C": 400}']
)
def test_unusable_mqtt_messages_parse_to_none(payload: bytes) -> None:
    assert ow.parse_mqtt_temperature(payload) is None


def test_mqtt_reading_wins_over_station(feed: _Feed) -> None:
    client = _nws_client(mqtt_topic="rtl_433/+/events")
    assert client.uses_local_source
    client.push_mqtt(b'{"temperature_C": 10.0}')
    reading = client.fetch()
    assert reading is not None and (reading["temp"], reading["source"]) == (50, "rtl_433/+/events")


def test_mqtt_reading_keeps_its_receive_time(feed: _Feed, monkeypatch) -> None:
    client = _nws_client(mqtt_topic="t")
    client.push_mqtt(b"10")
    real_time = ow.time.time
    monkeypatch.setattr(ow.time, "time", lambda: real_time() + 600)
    reading = client.fetch()
    assert reading is not None and reading["source"] == "t"
    assert real_time() - 5 < reading["fetched_at"] <= real_time()


def test_silent_mqtt_topic_falls_back_to_the_station(feed: _Feed, monkeypatch) -> None:
    client = _nws_client(mqtt_topic="t")
    client.push_mqtt(b"10")
    real_time = ow.time.time
    monkeypatch.setattr(ow.time, "time", lambda: real_time() + ow.MAX_SENSOR_AGE_SECONDS + 1)
    reading = client.fetch()
    assert reading is not None and reading["source"] == "KXYZ"


def test_unusable_mqtt_message_keeps_the_last_good_one(feed: _Feed) -> None:
    client = _nws_client(mqtt_topic="t")
    client.push_mqtt(b"10")
    client.push_mqtt(b"garbage")
    reading = client.fetch()
    assert reading is not None and (reading["temp"], reading["source"]) == (50, "t")


def test_no_local_source_means_slow_polling(feed: _Feed) -> None:
    assert not _nws_client().uses_local_source
    assert _nws_client(ecowitt_host="gw.test").uses_local_source
