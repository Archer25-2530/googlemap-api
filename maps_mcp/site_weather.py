"""Site weather for one visit morning, Open-Meteo only (no Google calls).

Serves GET /api/weather for Home Assistant (System 55, 55A v2 work attire):
the temperature at the visit's start time plus the day's low, high, chance
of rain, max wind gust and snow. These are the inputs packing.md W6/W8/S6
and work-attire.md section 5 test.

Kept apart from weather.py (get_weather, which uses Google Weather) so this
route never spends Google calls: the site is located with Open-Meteo's free
geocoder from the address's city and state, and the forecast comes from
Open-Meteo. "lat,lng" skips the geocoder. Never fills in numbers on failure.
"""
import datetime as dt
import re

import requests

from .cache import ttl_cache

OPEN_METEO_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
OPEN_METEO_GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
MAX_DAYS_AHEAD = 15  # Open-Meteo forecast window
SNOW_MIN_INCHES = 0.04

US_STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois",
    "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon",
    "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota",
    "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia",
    "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
}
_STATE_RE = re.compile(r"^([A-Za-z]{2})(\s+\d{5}(-\d{4})?)?$")
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


class SiteWeatherError(RuntimeError):
    """Raised for any failure; the route turns it into {"error": ...}."""


def city_state(address: str) -> tuple[str, str] | None:
    """'14250 Hitzfield Ct, Roanoke, IN 46783' -> ('Roanoke', 'IN')."""
    parts = [p.strip() for p in address.split(",") if p.strip()]
    if parts and parts[-1].upper() in ("USA", "US", "UNITED STATES"):
        parts = parts[:-1]
    if len(parts) < 2:
        return None
    m = _STATE_RE.match(parts[-1])
    if not m:
        return None
    state = m.group(1).upper()
    if state not in US_STATES:
        return None
    return parts[-2], state


@ttl_cache(ttl_seconds=24 * 3600)
def geocode_city(city: str, state: str) -> tuple[float, float, str]:
    try:
        response = requests.get(
            OPEN_METEO_GEOCODE_URL,
            params={"name": city, "count": 10, "country": "US", "language": "en", "format": "json"},
            timeout=15,
        )
    except requests.RequestException as exc:
        raise SiteWeatherError(f"geocode_failed: {exc}") from exc
    if not response.ok:
        raise SiteWeatherError(f"geocode_failed: {response.status_code}")
    want = US_STATES[state]
    for r in response.json().get("results") or []:
        if r.get("admin1") == want:
            return r["latitude"], r["longitude"], f"{r.get('name', city)}, {state}"
    raise SiteWeatherError("geocode_failed: city not found in state")


def resolve(location: str) -> tuple[float, float, str]:
    parts = location.split(",")
    if len(parts) == 2:
        try:
            return float(parts[0]), float(parts[1]), location
        except ValueError:
            pass
    cs = city_state(location)
    if cs is None:
        raise SiteWeatherError("geocode_failed: need 'street, city, ST' or 'lat,lng'")
    return geocode_city(cs[0], cs[1])


def _round(value):
    return None if value is None else round(value)


def compute_site_weather(location: str, date: str, at: str) -> dict:
    try:
        day = dt.date.fromisoformat(date)
    except ValueError as exc:
        raise SiteWeatherError(f"invalid_date: {exc}") from exc
    m = _TIME_RE.match(at or "")
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise SiteWeatherError("invalid_at: use HH:MM")
    today = dt.datetime.now(dt.timezone.utc).date()
    if not (today - dt.timedelta(days=1) <= day <= today + dt.timedelta(days=MAX_DAYS_AHEAD)):
        raise SiteWeatherError("date outside the forecast window")

    lat, lng, label = resolve(location)
    try:
        response = requests.get(
            OPEN_METEO_FORECAST_URL,
            params={
                "latitude": lat,
                "longitude": lng,
                "hourly": "temperature_2m",
                "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max,"
                         "snowfall_sum,wind_gusts_10m_max",
                "temperature_unit": "fahrenheit",
                "wind_speed_unit": "mph",
                "precipitation_unit": "inch",
                "timezone": "auto",
                "start_date": date,
                "end_date": date,
            },
            timeout=15,
        )
    except requests.RequestException as exc:
        raise SiteWeatherError(f"forecast_failed: {exc}") from exc
    if not response.ok:
        raise SiteWeatherError(f"forecast_failed: {response.status_code}")
    data = response.json()

    daily = data.get("daily", {})

    def first(key):
        values = daily.get(key) or []
        return values[0] if values else None

    low, high = first("temperature_2m_min"), first("temperature_2m_max")
    if low is None or high is None:
        raise SiteWeatherError("forecast_failed: no daily data")

    # Open-Meteo is hourly; round HH:MM to the nearest hour on that date.
    hour, minute = int(m.group(1)), int(m.group(2))
    target = dt.datetime.combine(day, dt.time(hour, 0))
    if minute >= 30 and hour < 23:
        target += dt.timedelta(hours=1)
    hourly = data.get("hourly", {})
    temps = dict(zip(hourly.get("time", []), hourly.get("temperature_2m", [])))
    temp = temps.get(target.strftime("%Y-%m-%dT%H:%M"))

    snow_in = first("snowfall_sum") or 0.0
    return {
        "location": label,
        "lat": lat,
        "lng": lng,
        "timezone": data.get("timezone"),
        "date": date,
        "at": at,
        "temp_f": _round(temp),
        "low_f": _round(low),
        "high_f": _round(high),
        "rain_pct": _round(first("precipitation_probability_max")) or 0,
        "gust_mph": _round(first("wind_gusts_10m_max")) or 0,
        "snow_in": round(snow_in, 2),
        "snow": snow_in >= SNOW_MIN_INCHES,
        "source": "open-meteo",
    }
