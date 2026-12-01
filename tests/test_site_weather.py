"""/api/weather (site_weather.py): Open-Meteo only, never Google. No network."""
import datetime as dt

import pytest
from starlette.testclient import TestClient

from maps_mcp import server, site_weather as sw

HA_KEY = "ha-key"


class FakeResp:
    def __init__(self, payload, ok=True, status=200):
        self._p, self.ok, self.status_code = payload, ok, status

    def json(self):
        return self._p


def tomorrow():
    return (dt.datetime.now(dt.timezone.utc).date() + dt.timedelta(days=1)).isoformat()


def forecast_payload(date, temp9=33.6, low=27.9, high=41.2, rain=20, gust=18.4, snow=0.0):
    hours = [f"{date}T{h:02d}:00" for h in range(24)]
    temps = [30.0] * 24
    temps[9] = temp9
    return {
        "timezone": "America/Indiana/Indianapolis",
        "hourly": {"time": hours, "temperature_2m": temps},
        "daily": {
            "temperature_2m_min": [low], "temperature_2m_max": [high],
            "precipitation_probability_max": [rain], "snowfall_sum": [snow],
            "wind_gusts_10m_max": [gust],
        },
    }


@pytest.fixture
def fake_net(monkeypatch):
    calls = []

    def fake_get(url, params=None, timeout=None):
        calls.append((url, params))
        if url == sw.OPEN_METEO_GEOCODE_URL:
            return FakeResp({"results": [
                {"name": "Roanoke", "admin1": "Virginia", "latitude": 37.27, "longitude": -79.94},
                {"name": "Roanoke", "admin1": "Indiana", "latitude": 40.96, "longitude": -85.37},
            ]})
        return FakeResp(forecast_payload(params["start_date"]))

    monkeypatch.setattr(sw.requests, "get", fake_get)
    return calls


def test_city_state_parsing():
    assert sw.city_state("14250 Hitzfield Ct, Roanoke, IN 46783") == ("Roanoke", "IN")
    assert sw.city_state("3125 Burro Blvd, Pittsboro, IN 46075, USA") == ("Pittsboro", "IN")
    assert sw.city_state("Somewhere") is None
    assert sw.city_state("1 Main St, Nowhere, ZZ") is None


def test_site_weather_picks_state_and_hour(fake_net):
    out = sw.compute_site_weather("14250 Hitzfield Ct, Roanoke, IN 46783", tomorrow(), "09:10")
    assert out["lat"] == 40.96  # Indiana, not Virginia
    assert out["temp_f"] == 34 and out["low_f"] == 28 and out["high_f"] == 41
    assert out["rain_pct"] == 20 and out["gust_mph"] == 18
    assert out["snow"] is False and out["source"] == "open-meteo"
    assert all("googleapis" not in url for url, _ in fake_net)


def test_lat_lng_skips_geocoder(fake_net):
    sw.compute_site_weather("39.17,-86.53", tomorrow(), "08:00")
    assert [u for u, _ in fake_net] == [sw.OPEN_METEO_FORECAST_URL]


def test_snow_flag(monkeypatch):
    monkeypatch.setattr(sw.requests, "get", lambda url, params=None, timeout=None: FakeResp(forecast_payload(params["start_date"], snow=0.5)))
    assert sw.compute_site_weather("39.17,-86.53", tomorrow(), "09:00")["snow"] is True


def test_bad_inputs_raise():
    with pytest.raises(sw.SiteWeatherError):
        sw.compute_site_weather("39.17,-86.53", tomorrow(), "9am")
    with pytest.raises(sw.SiteWeatherError):
        sw.compute_site_weather("39.17,-86.53", "2020-01-01", "09:00")
    with pytest.raises(sw.SiteWeatherError):
        sw.compute_site_weather("no commas here", tomorrow(), "09:00")


def test_route_requires_key_and_params(monkeypatch, fake_net):
    monkeypatch.setenv("HA_MAPS_KEY", HA_KEY)
    client = TestClient(server.mcp.http_app())
    assert client.get("/api/weather?location=x&date=y&at=z").status_code == 401
    r = client.get("/api/weather", headers={"X-API-Key": HA_KEY}, params={"location": "a"})
    assert r.status_code == 400
    r = client.get("/api/weather", headers={"X-API-Key": HA_KEY},
                   params={"location": "39.17,-86.53", "date": tomorrow(), "at": "09:00"})
    assert r.status_code == 200 and r.json()["temp_f"] == 34
    r = client.get("/api/weather", headers={"X-API-Key": HA_KEY},
                   params={"location": "39.17,-86.53", "date": tomorrow(), "at": "nine"})
    assert r.status_code == 400
