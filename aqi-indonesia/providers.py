"""
Air-quality data providers.

Three sources, deliberately different in kind:

  open-meteo   CAMS global model (~45 km), no key, full hourly series. The only
               source with the history the forecast needs, and the only one that
               gives a value at every coordinate -- but its night-time particulate
               output over Java contains a modelled spike that is not real air
               (see detect_night_spike in health.py).
  aqicn        Ground monitoring stations (WAQI). Real measurements where a
               station exists, nothing where one does not. Needs a token.
  openweather  CAMS-based model at ~10-25 km, "current" only. Needs a key.

Every provider is normalised into the same shape Open-Meteo already produced:

    {"current": {<pollutant>: microgram-value, "time": iso, ...},
     "hourly":  {"time": [...], <pollutant>: [...]}}   # optional

so the rest of the app (zones, rolling AQI, spike detection, forecast) does not
care which source a reading came from. Concentrations are always converted to
ug/m3, because that is what the EPA breakpoint tables expect.

Keys are only ever used on the server process that was given them; they are
never logged and never written into a payload.
"""
from __future__ import annotations

import concurrent.futures as futures
import time
import datetime as dt
import json
import urllib.parse
import urllib.request

WIB = dt.timezone(dt.timedelta(hours=7))

SOURCES = {
    "open-meteo": {
        "label": "Open-Meteo (CAMS model)",
        "needs_key": False,
        "kind": "model",
        "resolution": "~45 km global model, hourly series",
        "note": "No key needed. Only source with history + a value everywhere, "
                "but its night-time particulate output is unreliable (see basis).",
    },
    "aqicn": {
        "label": "AQICN / World Air Quality Index",
        "needs_key": True,
        "key_name": "token",
        "kind": "station",
        "resolution": "ground stations, city-scale, gaps between cities",
        "note": "Real measurements where a station exists. Stations can be far "
                "away, so each reading is reported with its distance.",
    },
    "local": {
        "label": "Local sensor network",
        "needs_key": False,
        "kind": "station",
        "resolution": "your own ESP32 nodes, tens to hundreds of metres apart",
        "note": "Direct measurements from your PMS5003/MQ-135/DHT11 nodes. "
                "Between nodes the map interpolates, which is a guess; the UI "
                "says how far the nearest real measurement is.",
    },
    "openweather": {
        "label": "OpenWeather Air Pollution",
        "needs_key": True,
        "key_name": "appid",
        "kind": "model",
        "resolution": "~10-25 km model, current hour only",
        "note": "Finer grid than CAMS but current-hour only, so no history.",
    },
}


# Station providers have no bulk endpoint, so one request per point would mean 83
# requests for DIY -- ~30 s on AQICN, which reads as "could not fetch". Points are
# therefore collapsed onto a grid first: neighbouring kecamatan sit in the same
# ~0.1 degree cell and would be answered by the same nearest station anyway.
GRID_DEG = 0.1
# station coverage is stable, so the nearest-station lookup is cached far longer
# than the readings themselves: only the cheap per-station poll repeats
_STATION_CACHE: dict[tuple, dict] = {}
_STATION_TTL = 6 * 3600


def dedupe_points(points: list[tuple[float, float]]) -> tuple[list, list]:
    """Collapse coordinates onto GRID_DEG cells.

    Returns (unique_points, index_map) where index_map[i] is the position in
    unique_points that original point i should read.
    """
    cell_of, unique, index_map = {}, [], []
    for lat, lon in points:
        key = (round(lat / GRID_DEG), round(lon / GRID_DEG))
        if key not in cell_of:
            cell_of[key] = len(unique)
            unique.append((lat, lon))
        index_map.append(cell_of[key])
    return unique, index_map


class ProviderError(RuntimeError):
    """A provider failed in a way worth showing the user."""


def _fetch_json(url: str, timeout: int = 30) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "nafas-diy/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", "replace")[:200]
        except Exception:
            pass
        raise ProviderError(f"HTTP {exc.code} {body}".strip()) from exc
    except Exception as exc:  # network / timeout / bad JSON
        raise ProviderError(str(exc)) from exc


# --------------------------------------------------------------------- AQICN
# WAQI reports trace gases as an individual AQI sub-index, not a concentration.
# The table below inverts the US EPA sub-index curves (the same breakpoints
# health.py uses forward) so every source ends up in ug/m3.
_U = "ug/m3"
_AQICN_GAS = {
    # pollutant: (unit of the inverted table, table as (sub_index, value, value))
    "pm25": ("pm2_5", [
        (0, 0.0), (50, 12.0), (100, 35.4), (150, 55.4), (200, 150.4),
        (300, 250.4), (500, 500.4)]),
    "pm10": ("pm10", [
        (0, 0.0), (50, 54.0), (100, 154.0), (150, 254.0), (200, 354.0),
        (300, 424.0), (500, 604.0)]),
    "o3": ("ozone", [
        (0, 0.0), (50, 54.0), (100, 70.0), (150, 85.0), (200, 105.0),
        (300, 200.0)]),
    "no2": ("nitrogen_dioxide", [
        (0, 0.0), (50, 53.0), (100, 100.0), (150, 360.0), (200, 649.0),
        (300, 1249.0), (500, 2049.0)]),
    "so2": ("sulphur_dioxide", [
        (0, 0.0), (50, 35.0), (100, 75.0), (150, 185.0), (200, 304.0),
        (300, 604.0), (500, 1004.0)]),
    "co": ("carbon_monoxide", [
        (0, 0.0), (50, 4.4), (100, 9.4), (150, 12.4), (200, 15.4),
        (300, 30.4), (500, 50.4)]),
}
# gas sub-index tables are in ppb (CO in ppm); convert back to ug/m3
_GAS_PPB_FACTOR = {
    "ozone": 24.45 / 48.00,
    "nitrogen_dioxide": 24.45 / 46.0055,
    "sulphur_dioxide": 24.45 / 64.066,
}
_CO_PPM_FACTOR = 24.45 / 28.010 / 1000.0


def _invert(index_values: list, value: float) -> float:
    """Sub-index -> concentration, linear inside the EPA band."""
    if value is None:
        return None
    value = max(0.0, float(value))
    table = sorted(index_values)
    for (i_lo, c_lo), (i_hi, c_hi) in zip(table, table[1:]):
        if value <= i_hi:
            span = (i_hi - i_lo) or 1.0
            return c_lo + (c_hi - c_lo) * (value - i_lo) / span
    return table[-1][1]


def _aqicn_concentration(key: str, sub_index: float, unit: str) -> float | None:
    """Convert one WAQI iaqi entry to ug/m3."""
    spec = _AQICN_GAS.get(key)
    if spec is None:
        return None
    pollutant, table = spec
    value = _invert(table, sub_index)
    if value is None:
        return None
    if pollutant in _GAS_PPB_FACTOR:          # ppb -> ug/m3
        return value / _GAS_PPB_FACTOR[pollutant]
    if pollutant == "carbon_monoxide":        # ppm -> ug/m3
        return value * 1000.0 * 28.010 / 24.45
    return value                              # pm values already ug/m3


def _haversine_km(lat1, lon1, lat2, lon2) -> float:
    from math import asin, cos, radians, sin, sqrt
    dlat, dlon = radians(lat2 - lat1), radians(lon2 - lon1)
    a = (sin(dlat / 2) ** 2
         + cos(radians(lat1)) * cos(radians(lat2)) * sin(dlon / 2) ** 2)
    return round(2 * 6371.0 * asin(sqrt(a)), 1)


def _aqicn_one(lat: float, lon: float, token: str, max_station_km: float) -> dict:
    cache_key = (round(lat, 2), round(lon, 2))
    hit = _STATION_CACHE.get(cache_key)
    if hit and time.time() - hit["t"] < _STATION_TTL:
        return hit["v"]
    url = (f"https://api.waqi.info/feed/geo:{lat};{lon}/"
           f"?token={urllib.parse.quote(token)}")
    data = _fetch_json(url, timeout=20)
    if data.get("status") != "ok":
        raise ProviderError(str(data.get("data"))[:160])
    d = data["data"]
    iaqi = d.get("iaqi") or {}
    city = d.get("city") or {}
    geo = city.get("geo") or [None, None]
    dist = (_haversine_km(lat, lon, geo[0], geo[1])
            if geo[0] is not None else None)
    if dist is not None and dist > max_station_km:
        return {"current": {}}          # no coverage here: say so, do not invent one
    pol: dict[str, float] = {}
    for k, v in iaqi.items():
        val = v.get("v") if isinstance(v, dict) else None
        conc = _aqicn_concentration(k, val, _U)
        if conc is not None:
            pol[_name_map(k)] = round(conc, 1)
    stamp = ((d.get("time") or {}).get("iso")
             or (d.get("time") or {}).get("s"))
    out = {"current": {**pol, "time": stamp,
                       "station": city.get("name"),
                       "station_id": d.get("idx"),
                       "station_distance_km": dist,
                       "station_url": city.get("url"),
                       "aqi": d.get("aqi") if isinstance(d.get("aqi"), int) else None}}
    _STATION_CACHE[cache_key] = {"t": time.time(), "v": out}
    return out


def fetch_aqicn(points: list[tuple[float, float]], token: str,
                max_station_km: float = 60.0,
                workers: int = 8) -> list[dict]:
    """Nearest reporting station for each coordinate, collapsed and parallel.

    WAQI has no bulk endpoint. Unique grid cells are fetched concurrently and
    mapped back, so DIY costs ~29 requests instead of 83. Individual failures are
    tolerated; if every point fails the error is surfaced.
    """
    if not token:
        raise ProviderError("AQICN token is required")
    unique, index_map = dedupe_points(points)
    results: dict[int, dict] = {}
    errors: list[str] = []
    with futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(_aqicn_one, lat, lon, token, max_station_km): i
                for i, (lat, lon) in enumerate(unique)}
        for f in futures.as_completed(futs):
            i = futs[f]
            try:
                results[i] = f.result()
            except Exception as exc:
                errors.append(str(exc))
    if len(errors) == len(unique):
        raise ProviderError(errors[0] if errors else "AQICN returned nothing")
    readings = [results.get(i, {"current": {}}) for i in range(len(unique))]
    return [readings[j] for j in index_map]


def _name_map(waqi_key: str) -> str:
    return {"pm25": "pm2_5", "pm10": "pm10", "o3": "ozone",
            "no2": "nitrogen_dioxide", "so2": "sulphur_dioxide",
            "co": "carbon_monoxide"}.get(waqi_key, waqi_key)


# --------------------------------------------------------------- OpenWeather
def _openweather_one(lat: float, lon: float, appid: str) -> dict:
    url = ("https://api.openweathermap.org/data/2.5/air_pollution"
           f"?lat={lat:.5f}&lon={lon:.5f}&appid={urllib.parse.quote(appid)}")
    data = _fetch_json(url, timeout=20)
    if "list" not in data or not data["list"]:
        raise ProviderError(str(data.get("message") or "unexpected response")[:160])
    item = data["list"][0]
    comp = item.get("components") or {}
    stamp = None
    if item.get("dt"):
        stamp = dt.datetime.fromtimestamp(item["dt"], WIB).strftime("%Y-%m-%dT%H:%M")
    return {"current": {
        "pm2_5": comp.get("pm2_5"),
        "pm10": comp.get("pm10"),
        "nitrogen_dioxide": comp.get("no2"),
        "sulphur_dioxide": comp.get("so2"),
        "carbon_monoxide": comp.get("co"),
        "ozone": comp.get("o3"),
        "time": stamp,
        "ow_aqi": item.get("main", {}).get("aqi"),
    }}


def fetch_openweather(points: list[tuple[float, float]], appid: str,
                      workers: int = 8) -> list[dict]:
    """OpenWeather air_pollution, collapsed onto cells and fetched concurrently."""
    if not appid:
        raise ProviderError("OpenWeather API key is required")
    unique, index_map = dedupe_points(points)
    results: dict[int, dict] = {}
    errors: list[str] = []
    with futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(_openweather_one, lat, lon, appid): i
                for i, (lat, lon) in enumerate(unique)}
        for f in futures.as_completed(futs):
            i = futs[f]
            try:
                results[i] = f.result()
            except Exception as exc:
                errors.append(str(exc))
    if len(errors) == len(unique):
        raise ProviderError(errors[0] if errors else "OpenWeather returned nothing")
    readings = [results.get(i, {"current": {}}) for i in range(len(unique))]
    return [readings[j] for j in index_map]


# ----------------------------------------------------------------- Open-Meteo
OPEN_METEO_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"
OPEN_METEO_POLLUTANTS = ["pm2_5", "pm10", "nitrogen_dioxide", "sulphur_dioxide",
                         "carbon_monoxide", "ozone"]


def fetch_open_meteo(points: list[tuple[float, float]], window_hours: int,
                     lookahead_hours: int, chunk: int = 60) -> list[dict]:
    """Batched request: many coordinates, each with its trailing window."""
    out: list[dict] = []
    for i in range(0, len(points), chunk):
        part = points[i:i + chunk]
        params = {
            "latitude": ",".join(f"{p[0]:.5f}" for p in part),
            "longitude": ",".join(f"{p[1]:.5f}" for p in part),
            "current": ",".join(OPEN_METEO_POLLUTANTS) + ",us_aqi,uv_index",
            "hourly": ",".join(OPEN_METEO_POLLUTANTS),
            "past_hours": window_hours,
            "forecast_hours": lookahead_hours,
            "timezone": "Asia/Jakarta",
        }
        url = OPEN_METEO_URL + "?" + urllib.parse.urlencode(params)
        data = _fetch_json(url, timeout=60)
        out.extend(data if isinstance(data, list) else [data])
    return out


# At campus scale the nodes are 30-900 m apart, so a 1.5 km interpolation radius
# is generous. Anything beyond it is reported as "nearest", not interpolated --
# a value invented 5 km from the closest sensor is a different claim.
LOCAL_MAX_KM = 1.5


def fetch_local(points: list[tuple[float, float]],
                max_km: float = LOCAL_MAX_KM) -> list[dict]:
    """Interpolate the local node network onto every requested coordinate.

    This is the one provider that reads a database instead of the network: the
    nodes push to us, so "fetching" means looking up what they last said and
    estimating the space in between. The estimate carries its own provenance --
    how many nodes contributed and how far the nearest one is -- because a value
    invented 5 km from any sensor is not the same kind of thing as a measurement.
    """
    import local_store
    nodes = local_store.latest_per_node()
    usable = [n for n in nodes if n.get("pm2_5_dry") is not None]
    if not usable:
        raise ProviderError("no local node has reported a usable PM2.5 value yet")
    # IDW works on the dry-corrected particulate values
    for n in usable:
        n["pm2_5"] = n["pm2_5_dry"]
        n["pm10"] = n["pm10_dry"]
    out = []
    for lat, lon in points:
        pm25 = local_store.idw(lat, lon, usable, "pm2_5", max_km=max_km)
        pm10 = local_store.idw(lat, lon, usable, "pm10", max_km=max_km)
        if pm25 is None:
            out.append({"current": {}})
            continue
        cur = {
            "pm2_5": pm25["estimate"],
            "pm10": pm10["estimate"] if pm10 else None,
            "time": dt.datetime.now(WIB).strftime("%Y-%m-%dT%H:%M"),
            "station": ("interpolated from %d nodes" % pm25["sources"]
                        if pm25["kind"] == "idw"
                        else "nearest node"),
            "station_id": ("idw" if pm25["kind"] == "idw"
                           else "node:" + (pm25["values"][0][0] if pm25["values"] else "?")),
            "station_distance_km": pm25["nearest_km"],
            "local_sources": pm25["sources"],
            "local_kind": pm25["kind"],
            "local_nodes": [{"node_id": nid, "pm2_5": v, "km": d}
                            for nid, v, d in pm25["values"]],
            "network": local_store.coverage(usable, max_km=max_km),
        }
        out.append({"current": cur})
    return out


def fetch(source: str, points: list[tuple[float, float]], key: str | None = None,
          window_hours: int = 24, lookahead_hours: int = 6) -> list[dict]:
    """Dispatch to a provider and return a list of normalised readings."""
    if source == "local":
        return fetch_local(points)
    if source == "aqicn":
        return fetch_aqicn(points, key or "")
    if source == "openweather":
        return fetch_openweather(points, key or "")
    if source == "open-meteo":
        return fetch_open_meteo(points, window_hours, lookahead_hours)
    raise ProviderError(f"unknown source '{source}'")
