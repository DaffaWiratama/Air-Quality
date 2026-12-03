"""
Nafas DIY — air quality + health meter for Yogyakarta, down to kecamatan level.

Data source: Open-Meteo Air Quality API (CAMS-based, free, no key)
  https://air-quality-api.open-meteo.com/v1/air-quality

Resolution reality check (this drives the whole design):
the API accepts any coordinate but its model output repeats in ~0.3 deg blocks,
so across DIY there are only ~9 distinct readings. Rather than pretend 78
sub-districts have 78 different air qualities, every kecamatan is assigned to an
"air zone" -- a group of sub-districts that currently share one reading. Zones
get their own forecast model; kecamatan inherit their zone.

Endpoints
  GET /                        dashboard UI
  GET /api/dashboard[?refresh=1]
  GET /api/methodology
  GET /api/health
"""
from __future__ import annotations

import concurrent.futures as futures
import datetime as dt
import json
import os
import time
import threading

import requests
from flask import Flask, jsonify, render_template, request
from zoneinfo import ZoneInfo

from health import (AVERAGING_HOURS, CATEGORY_COLORS, assess, health_score,
                    pollutant_basis, us_aqi, SPIKE_FILTER, detect_night_spike)
import providers
import local_store
import local_nodes
from model import train_and_forecast

API_URL = providers.OPEN_METEO_URL
DEFAULT_SOURCE = os.environ.get("AQI_SOURCE", "open-meteo")
POLLUTANTS = ["pm2_5", "pm10", "nitrogen_dioxide", "sulphur_dioxide",
              "carbon_monoxide", "ozone"]
CACHE_TTL = 600

# The local sensor network is a campus instrument, not a province one. Five
# kecamatan touch UGM; the rest of DIY is out of its reach and is not claimed.
CAMPUS_KEC_IDS = {"3404070", "3404120", "3471060", "3471130", "3471140"}
CAMPUS_KEC_NAMES = ("Depok", "Ngaglik", "Gondokusuman", "Jetis", "Tegalrejo")
WIB = ZoneInfo("Asia/Jakarta")

HERE = os.path.dirname(os.path.abspath(__file__))
CAMPUS = json.load(open(os.path.join(HERE, "static", "data", "campus.json")))
GEOM_PATH = os.path.join(HERE, "static", "data", "diy.json")

# Regencies of DIY with their administrative capitals (representative point).
KABUPATEN = [
    {"slug": "yogyakarta", "name": "Kota Yogyakarta", "kind": "kota",
     "capital": "Yogyakarta", "lat": -7.7971, "lon": 110.3706, "code": "3471"},
    {"slug": "sleman", "name": "Sleman", "kind": "kabupaten",
     "capital": "Sleman", "lat": -7.7326, "lon": 110.3559, "code": "3404"},
    {"slug": "bantul", "name": "Bantul", "kind": "kabupaten",
     "capital": "Bantul", "lat": -7.8884, "lon": 110.3288, "code": "3402"},
    {"slug": "kulon-progo", "name": "Kulon Progo", "kind": "kabupaten",
     "capital": "Wates", "lat": -7.8601, "lon": 110.1571, "code": "3401"},
    {"slug": "gunung-kidul", "name": "Gunung Kidul", "kind": "kabupaten",
     "capital": "Wonosari", "lat": -7.9658, "lon": 110.6022, "code": "3403"},
]

app = Flask(__name__)
_cache: dict[str, tuple[float, dict]] = {}
_lock = threading.Lock()
STARTED_AT = time.time()


def load_geometry() -> dict:
    with open(GEOM_PATH) as fh:
        return json.load(fh)


GEO = load_geometry()
KECAMATAN = GEO["kecamatan"]  # id, name, kabupaten, kab_code, lat, lon, centroid


# --------------------------------------------------------------------- fetch
def _get(params: dict, timeout: int = 60):
    last = None
    for attempt in range(3):
        try:
            r = requests.get(API_URL, params=params, timeout=timeout)
            r.raise_for_status()
            return r.json()
        except requests.RequestException as exc:
            last = exc
            time.sleep(1.2 * (attempt + 1))
    raise RuntimeError(f"Air Quality API failed: {last}")


# EPA AQI is defined on an averaging window, not on one instant, so every point
# carries its own trailing 24 hours. The longest window we need is 24 h; the
# shorter ones (O3/CO 8 h, NO2/SO2 1 h) are taken from the tail of the same series.
WINDOW_HOURS = max(AVERAGING_HOURS.values())
LOOKAHEAD_HOURS = 6   # shape detection only, never averaged
# a source that covers less than this share of the 83 points cannot render the
# grid: every table row and map polygon would be blank
MIN_COVERAGE = 3


def fetch_window_batch(points: list[tuple[float, float]]) -> list[dict]:
    """One request, many coordinates, each with its trailing 24 h of hourly data."""
    out: list[dict] = []
    step = 60
    for i in range(0, len(points), step):
        chunk = points[i:i + step]
        data = _get({
            "latitude": ",".join(f"{p[0]:.5f}" for p in chunk),
            "longitude": ",".join(f"{p[1]:.5f}" for p in chunk),
            "current": ",".join(POLLUTANTS) + ",us_aqi,uv_index",
            "hourly": ",".join(POLLUTANTS),
            "past_hours": WINDOW_HOURS,
            # the spike is identified by the collapse AFTER sunrise, so a few
            # future hours must be visible; they are never averaged into the
            # reported values
            "forecast_hours": LOOKAHEAD_HOURS,
            "timezone": "Asia/Jakarta",
        })
        out.extend(data if isinstance(data, list) else [data])
    return out


def fetch_history(lat: float, lon: float) -> dict:
    return _get({
        "latitude": lat, "longitude": lon,
        "current": ",".join(POLLUTANTS) + ",us_aqi,uv_index",
        "hourly": ",".join(POLLUTANTS) + ",us_aqi",
        "past_days": 7, "forecast_days": 2, "timezone": "Asia/Jakarta",
    })


# ------------------------------------------------------------------- helpers
def current_block(reading: dict) -> dict:
    """The API nests values under "current"; tolerate an already-flat dict."""
    return reading.get("current", reading) if isinstance(reading, dict) else {}


def pollutants_of(reading: dict) -> dict:
    cur = current_block(reading)
    return {k: cur.get(k) for k in POLLUTANTS}


# Carbon monoxide is excluded from the zone signature on purpose: it varies
# cell-to-cell at a scale that never drives the AQI here (~0.3 ppm, sub-index ~3)
# but would fragment the province into 30+ meaningless micro-zones.
ZONE_KEYS = ("pm2_5", "pm10", "ozone", "nitrogen_dioxide", "sulphur_dioxide")


def zone_signature(reading: dict) -> tuple:
    """Group coordinates that return the same atmosphere.

    Coordinates within one model cell return identical values, so comparing
    rounded pollutant concentrations collapses the 78 sub-districts onto the
    handful of genuinely distinct readings the provider actually has.
    """
    _, basis = reading_basis(reading)
    averaged = basis["standard"]
    return tuple(None if averaged.get(k) is None else round(float(averaged[k]), 1)
                 for k in ZONE_KEYS)


def reading_basis(reading: dict) -> tuple[dict, dict]:
    """Latest hour, plus the concentrations the AQI is actually judged on.

    Each point arrives with a trailing 24 h of hourly data. That window is turned
    into three views (see health.pollutant_basis): the raw latest hour for the
    concentration readout, the plain EPA 24 h mean, and the filtered "standard"
    basis that drives the headline number once the model's night-time boundary
    layer artefact is removed. Everything is carried into the payload so the UI
    can show all three instead of silently picking one.
    """
    cur = current_block(reading)
    hourly = {k: cur.get(k) for k in POLLUTANTS}
    series = (reading.get("hourly") or {}) if isinstance(reading, dict) else {}
    if series and any(v is not None for v in (series.get("pm2_5") or [])):
        # the series runs past "now" into the lookahead; anchor on the current
        # hour so past and future are not mixed into an average
        times = series.get("time") or []
        now_t = cur.get("time")
        end = times.index(now_t) if (now_t and now_t in times) else len(times) - 1
        basis = pollutant_basis(series, times, POLLUTANTS,
                                window_end=end, lookahead=LOOKAHEAD_HOURS)
        return hourly, basis
    # provider sent no series: judge the instant, flag it
    flat = {"standard": dict(hourly), "raw_24h": dict(hourly), "latest": dict(hourly),
            "dropped_hours": 0}
    return hourly, flat


def rolling_aqi(hourly: dict, times: list | None = None) -> tuple[list[float], list[float]]:
    """Per-hour AQI (this hour) and the EPA rolling-average AQI, whole series.

    The dashboard's headline number is a 24-hour average, so a trend chart that
    plots per-hour readings cannot simply be stitched onto it. This returns both
    so the chart can carry one continuous line and still explain the headline.
    """
    series = {k: [v for v in (hourly.get(k) or [])] for k in POLLUTANTS}
    if not series.get("pm2_5"):
        return [], []
    step = []; roll = []
    for i in range(len(series["pm2_5"])):
        window = {}
        for k in POLLUTANTS:
            span = series[k][:i + 1][-(AVERAGING_HOURS[k]):]
            stamps = times[:i + 1][-(AVERAGING_HOURS[k]):]
            pairs = [(t, v) for t, v in zip(stamps, span) if v is not None]
            if SPIKE_FILTER and k in ("pm2_5", "pm10") and len(pairs) >= 12:
                bad = set(detect_night_spike([v for _, v in pairs],
                                             [t or "" for t, _ in pairs]))
                if bad and len(pairs) - len(bad) >= 4:
                    pairs = [p for i, p in enumerate(pairs) if i not in bad]
            window[k] = (sum(v for _, v in pairs) / len(pairs)) if pairs else None
        point = {k: series[k][i] for k in POLLUTANTS}
        if any(v is not None for v in point.values()):
            step.append(round(us_aqi(point)[0]))
        else:
            step.append(0)
        roll.append(round(us_aqi(window)[0]) if any(v is not None for v in window.values()) else 0)
    return step, roll


def zone_letter(idx: int) -> str:
    """A, B, ... Z, then AA, AB. Sources with a finer grid produce far more
    zones than the 26 a single letter can name."""
    name = ""
    idx += 1
    while idx:
        idx, rem = divmod(idx - 1, 26)
        name = chr(65 + rem) + name
    return name


def summarise(reading: dict, lat: float, lon: float, anchor_src: dict | None = None) -> dict:
    cur = current_block(reading)
    hourly, basis = reading_basis(reading)
    pol = basis["standard"]
    assessment = assess(pol)
    a = assessment
    return {
        "aqi": a["aqi"],
        "aqi_now": round(assess(hourly)["aqi"]) if any(v is not None for v in hourly.values()) else a["aqi"],
        "aqi_basis": "daytime 24-hour average (US EPA)",
        "averaging_hours": AVERAGING_HOURS,
        "score": a["score"],
        "category": a["category"],
        "category_label": a["category_label"],
        "color": CATEGORY_COLORS[a["category"]],
        "responsible_pollutant": a["responsible_pollutant"],
        "responsible_label": a["responsible_label"],
        "sub_indices": a["sub_indices"],
        "guidance": a["guidance"],
        "sensitive_safe_minutes": a["sensitive_safe_minutes"],
        "pollutants": hourly,
        "averaged_pollutants": pol,
        "raw_24h_pollutants": basis["raw_24h"],
        "aqi_raw_24h": round(assess(basis["raw_24h"])["aqi"]),
        "dropped_night_hours": basis["dropped_hours"],
        "uv_index": cur.get("uv_index"),
        "reading_time": cur.get("time"),
        "lat": lat, "lon": lon,
    }


def build_payload(force: bool = False, source: str = DEFAULT_SOURCE,
                  api_key: str | None = None) -> dict:
    source = source if source in providers.SOURCES else DEFAULT_SOURCE
    cache_key = f"dashboard:{source}:{(api_key or '')[-8:]}"
    with _lock:
        hit = _cache.get(cache_key)
        if hit and not force and time.time() - hit[0] < CACHE_TTL:
            return hit[1]

    now_wib = dt.datetime.now(WIB)

    # provenance bookkeeping: what was asked for, and whether it delivered
    fallback_note = None
    requested_source = source
    attempted_coverage = 0

    # --- one batched call for every sub-district + regency capital -----------
    # The local network is a campus instrument, not a province instrument: at
    # 20 nodes in a 1.6 km2 campus, asking it about Gunung Kidul would produce a
    # confident number built from a sensor 40 km away. So the local source gets
    # a point set that matches what it can actually see -- the campus and the
    # kecamatan that touch it -- and the map zooms to that.
    local_mode = source == "local"
    point_kec = ([k for k in KECAMATAN if k["id"] in CAMPUS_KEC_IDS]
                 if local_mode else KECAMATAN)
    points: list[tuple[float, float]] = []
    labels: list[tuple[str, str]] = []
    for k in point_kec:
        points.append((k["lat"], k["lon"])); labels.append(("kec", k["id"]))
    if not local_mode:
        for k in KABUPATEN:
            points.append((k["lat"], k["lon"])); labels.append(("kab", k["slug"]))
    else:
        # the campus ring is the unit of interest here, so those are the "regencies"
        campus = local_store.latest_per_node()
        nodes_here = [n for n in campus if n.get("pm2_5_dry") is not None]
        points.extend([(n["lat"], n["lon"]) for n in nodes_here])
        labels.extend([("node", n["node_id"]) for n in nodes_here])

    fallback_note = None
    def _coverage(rs: list[dict]) -> int:
        """How many of the points came back with at least one pollutant."""
        return sum(1 for r in rs if any(
            v is not None for k2, v in (r.get("current") or {}).items()
            if k2 in providers.OPEN_METEO_POLLUTANTS))

    def _fetch_with_retry(fn_source, fn_key):
        """Open-Meteo rate-limits per minute; a single 429 must not blank the app."""
        last = None
        for attempt in range(3):
            try:
                return providers.fetch(fn_source, points, key=fn_key,
                                       window_hours=WINDOW_HOURS,
                                       lookahead_hours=LOOKAHEAD_HOURS)
            except providers.ProviderError as exc:
                last = exc
                if "429" not in str(exc) and "limit" not in str(exc).lower():
                    raise
                time.sleep(20 * (attempt + 1))
        raise last

    try:
        readings = _fetch_with_retry(source, api_key)
        covered = _coverage(readings)
        attempted_coverage = covered
        if source != "open-meteo" and covered < MIN_COVERAGE:
            # A station provider that covers almost nothing cannot render the
            # dashboard: every kecamatan would be blank. Say exactly that instead
            # of producing an empty page.
            raise providers.ProviderError(
                f"only {covered} of {len(points)} points had a usable reading")
    except providers.ProviderError as exc:
        # one bad source must not blank the page: fall back to Open-Meteo, which
        # needs no key, and say so in the payload
        if source != "open-meteo":
            fallback_note = (f"{providers.SOURCES[source]['label']} could not cover "
                             f"DIY ({exc}); showing Open-Meteo instead")
            readings = _fetch_with_retry("open-meteo", None)
            requested_source, source = source, "open-meteo"
            covered = _coverage(readings)   # the fallback's own coverage
        else:
            raise
    if local_mode:
        return build_local_payload(now_wib, readings, labels, local_store.latest_per_node())

    current = {labels[i]: readings[i]
               for i in range(min(len(labels), len(readings)))
               if any(v is not None for k2, v in (readings[i].get("current") or {}).items()
                      if k2 in providers.OPEN_METEO_POLLUTANTS)}

    # --- assign kecamatan to air zones ---------------------------------------
    zone_by_sig: dict[tuple, dict] = {}
    kec_rows = []
    for k in KECAMATAN:
        rd = current.get(("kec", k["id"]))
        if not rd:
            continue
        sig = zone_signature(rd)
        if sig not in zone_by_sig:
            zone_by_sig[sig] = {
                "id": None,
                "members": [],
                "lat": k["lat"], "lon": k["lon"],
                "reading": rd,
                "kabupaten": set(),
            }
        zone_by_sig[sig]["members"].append(k["id"])
        zone_by_sig[sig]["kabupaten"].add(k["kabupaten"])

    zones = []
    ordered = sorted(zone_by_sig.items(),
                     key=lambda kv: -max((pollutants_of(kv[1]["reading"]).get("pm2_5") or 0), 0))
    for idx, (sig, z) in enumerate(ordered):
        zid = f"z{idx + 1}"
        rd = z["reading"]
        s = summarise(rd, z["lat"], z["lon"])
        zones.append({
            "id": zid,
            "label": f"Air zone {zone_letter(idx)}",
            "members": z["members"],
            "member_count": len(z["members"]),
            "kabupaten": sorted(z["kabupaten"]),
            "representative": {"lat": z["lat"], "lon": z["lon"]},
            "grid": {"lat": rd.get("latitude"), "lon": rd.get("longitude")},
            **s,
        })
    zone_id_of = {}
    for z in zones:
        for mid in z["members"]:
            zone_id_of[mid] = z["id"]
    zone_by_id = {z["id"]: z for z in zones}

    for k in KECAMATAN:
        rd = current.get(("kec", k["id"]))
        if not rd:
            continue
        s = summarise(rd, k["lat"], k["lon"])
        kec_rows.append({
            "id": k["id"], "slug": k["slug"], "name": k["name"],
            "kabupaten": k["kabupaten"], "kab_code": k["kab_code"],
            "lat": k["lat"], "lon": k["lon"], "centroid": k["centroid"],
            "zone_id": zone_id_of.get(k["id"]),
            **s,
        })

    # --- regency rows: capital reading, plus the spread across its kecamatan --
    kab_rows = []
    for k in KABUPATEN:
        rd = current.get(("kab", k["slug"]))
        if not rd:
            continue
        s = summarise(rd, k["lat"], k["lon"])
        kids = [r for r in kec_rows if r["kab_code"] == k["code"]]
        aqis = [r["aqi"] for r in kids]
        s.update({
            "slug": k["slug"], "name": k["name"], "kind": k["kind"],
            "capital": k["capital"], "code": k["code"],
            "kecamatan_count": len(kids),
            "kecamatan_aqi": {"min": min(aqis) if aqis else None,
                              "max": max(aqis) if aqis else None},
            "zone_id": next((r["zone_id"] for r in kec_rows
                             if r["kab_code"] == k["code"]), None),
            "kecamatan_ids": [r["id"] for r in kids],
        })
        kab_rows.append(s)

    # --- history + forecast: one model per regency AND per air zone ----------
    def train_job(kind: str, key: str, lat: float, lon: float):
        raw = fetch_history(lat, lon)
        hourly = raw.get("hourly", {})
        times = hourly.get("time", [])
        cur = raw.get("current", {})
        anchor = None
        for cand in (cur.get("time"), now_wib.strftime("%Y-%m-%dT%H:00")):
            if cand and cand in times:
                anchor = times.index(cand)
                break
        if anchor is None:
            anchor = max(len(times) - 1, 0)
        fc = train_and_forecast({k: hourly.get(k, []) for k in POLLUTANTS},
                               times, anchor, aqi_basis="average_24h")
        lo = max(0, anchor - 23)
        reported = None
        for row in (kab_rows if kind == "kab" else zones):
            if (row.get("slug") == key) or (row.get("id") == key):
                reported = row["aqi"]
                break
        if reported is not None and hourly.get("pm2_5") and any(
                v is not None for v in hourly.get("pm2_5") or []):
            # whole history on the same averaging basis as the headline, and the
            # last point forced onto the reported value so chart and card agree
            step, roll = rolling_aqi(hourly, times)
            n = len(times)
            roll = roll[:n]
            roll[-1] = reported
            hist = {"time": times[lo:anchor + 1],
                    "pm2_5": (hourly.get("pm2_5") or [])[lo:anchor + 1],
                    "us_aqi": roll[lo:anchor + 1]}
        else:
            hist = {"time": times[lo:anchor + 1],
                    "pm2_5": (hourly.get("pm2_5") or [])[lo:anchor + 1],
                    "us_aqi": (hourly.get("us_aqi") or [])[lo:anchor + 1],
                    "from_model": True}   # a curve from the model, not this source
        if fc.get("ok"):
            fct = times[anchor + 1:anchor + 25]
            fc["times"] = fct
            if reported is not None and fc["aqi"]:
                # hour 1 must continue the reported observation, then the shift
                # decays to nothing by hour 12 (which is also when the 24 h
                # rolling average reaches the predicted level on its own)
                shift = max(-120.0, min(120.0, reported - fc["aqi"][0]))
                fc["aqi"] = [int(round(max(0, min(500, a + shift * max(0.0, 1 - i / 12.0)))))
                             for i, a in enumerate(fc["aqi"])]
                fc["health_score"] = [health_score(a)["score"] for a in fc["aqi"]]
                fc["peak_aqi"] = max(fc["aqi"])
                fc["end_aqi"] = fc["aqi"][-1]
                fc["trend"] = ("improving" if fc["aqi"][-1] < fc["aqi"][0] - 4
                               else "worsening" if fc["aqi"][-1] > fc["aqi"][0] + 4
                               else "steady")
            fc["categories"] = [health_score(a)["category_label"] for a in fc["aqi"]]
        return kind, key, fc, hist

    jobs = [("kab", k["slug"], k["lat"], k["lon"]) for k in KABUPATEN]
    jobs += [("zone", z["id"], z["representative"]["lat"], z["representative"]["lon"])
             for z in zones]

    results = {}
    with futures.ThreadPoolExecutor(max_workers=6) as pool:
        futs = {pool.submit(train_job, *j): (j[0], j[1]) for j in jobs}
        for f in futures.as_completed(futs):
            try:
                kind, key, fc, hist = f.result()
                results[(kind, key)] = (fc, hist)
            except Exception as exc:  # a single failed model must not kill the page
                results[futs[f]] = ({"ok": False, "reason": str(exc)}, None)

    for row in kab_rows:
        fc, hist = results.get(("kab", row["slug"]), ({"ok": False}, None))
        row["forecast"] = fc
        row["history"] = hist or {"time": [], "pm2_5": [], "us_aqi": []}
    for z in zones:
        fc, hist = results.get(("zone", z["id"]), ({"ok": False}, None))
        z["forecast"] = fc
        z["history"] = hist or {"time": [], "pm2_5": [], "us_aqi": []}

    # kecamatan inherit their zone's forecast pointer (kept out of each row to
    # avoid repeating 24 numbers 78 times)
    for r in kec_rows:
        r.pop("forecast", None)

    kab_rows.sort(key=lambda r: -r["aqi"])
    kec_rows.sort(key=lambda r: (-r["aqi"], r["name"]))
    for i, r in enumerate(kab_rows):
        r["rank"] = i + 1

    aqis = [r["aqi"] for r in kec_rows]
    kab_aqis = [r["aqi"] for r in kab_rows]
    worst = max(kec_rows, key=lambda r: r["aqi"]) if kec_rows else None
    best = min(kec_rows, key=lambda r: r["aqi"]) if kec_rows else None
    avg = round(sum(aqis) / len(aqis)) if aqis else 0
    nat = health_score(avg)

    payload = {
        "generated_at": now_wib.strftime("%d %b %Y · %H:%M WIB"),
        "generated_iso": now_wib.isoformat(timespec="seconds"),
        "source": providers.SOURCES[source]["label"],
        "source_id": source,
        "source_kind": providers.SOURCES[source]["kind"],
        "source_resolution": providers.SOURCES[source]["resolution"],
        "source_note": providers.SOURCES[source]["note"],
        "sources_available": {k: {kk: vv for kk, vv in v.items() if kk != "note"}
                              for k, v in providers.SOURCES.items()},
        "fallback_note": fallback_note,
        "stations": {lab[1]: rd["current"].get("station")
                     for lab, rd in current.items()
                     if rd.get("current", {}).get("station")},
        "station_count": len({rd["current"].get("station_id") or rd["current"].get("station")
                              for rd in current.values()
                              if rd.get("current", {}).get("station")}),
        "station_names": sorted({rd["current"].get("station")
                                 for rd in current.values()
                                 if rd.get("current", {}).get("station")}),
        "station_max_km": max((rd["current"].get("station_distance_km") or 0)
                              for rd in current.values()) if current else 0,
        "coverage": {"covered": covered, "points": len(points)},
        "attempted_coverage": {"source": requested_source,
                               "covered": attempted_coverage if fallback_note else covered,
                               "points": len(points)},
        "requested_source": fallback_note and requested_source or source,
        "summary": {
            "region": "Daerah Istimewa Yogyakarta",
            "kabupaten_count": len(kab_rows),
            "kecamatan_count": len(kec_rows),
            "zone_count": len(zones),
            "avg_aqi": avg,
            "avg_aqi_now": round(sum(r["aqi_now"] for r in kec_rows) / len(kec_rows)) if kec_rows else 0,
            "avg_aqi_raw_24h": round(sum(r["aqi_raw_24h"] for r in kec_rows) / len(kec_rows)) if kec_rows else 0,
            "avg_score": nat["score"],
            "category": nat["category"],
            "category_label": nat["category_label"],
            "color": CATEGORY_COLORS[nat["category"]],
            "worst": {"name": worst["name"], "aqi": worst["aqi"],
                      "kabupaten": worst["kabupaten"]} if worst else None,
            "best": {"name": best["name"], "aqi": best["aqi"],
                     "kabupaten": best["kabupaten"]} if best else None,
            "above_good": sum(1 for a in aqis if a > 50),
            "kab_avg_aqi": round(sum(kab_aqis) / len(kab_aqis)) if kab_aqis else 0,
        },
        "kabupaten": kab_rows,
        "kecamatan": kec_rows,
        "zones": zones,
        "errors": [],
    }
    with _lock:
        _cache[cache_key] = (time.time(), payload)
    return payload


# -------------------------------------------------------------------- routes
@app.route("/")
def index():
    resp = app.make_response(render_template("index.html"))
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/api/dashboard")
def api_dashboard():
    force = request.args.get("refresh") in ("1", "true", "yes")
    source = request.args.get("source", DEFAULT_SOURCE)
    api_key = request.args.get("key") or request.headers.get("X-Api-Key")
    try:
        return jsonify(build_payload(force=force, source=source, api_key=api_key))
    except providers.ProviderError as exc:
        return jsonify({"error": "provider failed", "detail": str(exc),
                        "source": source}), 502


@app.route("/api/kecamatan/<kid>")
def api_kecamatan(kid):
    data = build_payload()
    for r in data["kecamatan"]:
        if r["id"] == kid:
            zone = next((z for z in data["zones"] if z["id"] == r["zone_id"]), None)
            return jsonify({**r, "zone": zone})
    return jsonify({"error": "unknown kecamatan"}), 404


# --------------------------------------------------------------- ingest API
# These are the endpoints the ESP32 nodes call. Kept deliberately boring: one
# JSON POST, a token in a header, and a 200 or a 4xx that says what was wrong.
# Bodies are never logged, because a bug in a node's firmware should not fill a
# disk with data.

def _ingest_auth(req):
    node_id = (req.headers.get("X-Node-Id") or "").strip()
    token = (req.headers.get("X-Node-Token") or "").strip()
    if not node_id or not token:
        return None, ("missing X-Node-Id / X-Node-Token headers", 401)
    if not local_store.node_token_ok(node_id, token):
        return None, ("unknown node or bad token", 401)
    return node_id, None


@app.route("/api/ingest", methods=["POST"])
def api_ingest():
    """Accept one reading from one node.

    Expected body (all fields optional except the particulates):
      {"pm1_0":4,"pm2_5":11,"pm10":18,"temp_c":27.4,"rh_pct":64,
       "mq135_raw":412,"uptime_s":98123,"rssi":-67}
    Timestamp is the server's receive time, not the node's -- an ESP32 with no
    RTC has no idea what time it is, and trusting its clock would corrupt the
    hourly history as soon as a node reboots.
    """
    node_id, err = _ingest_auth(request)
    if err:
        return jsonify({"ok": False, "error": err[0]}), err[1]
    body = request.get_json(silent=True) or {}
    try:
        row = local_store.ingest(node_id, body)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 422
    except Exception as exc:
        return jsonify({"ok": False, "error": "store failed: %s" % exc}), 500
    return jsonify({"ok": True, "stored": row, "server_time": time.time()})


@app.route("/api/ingest/batch", methods=["POST"])
def api_ingest_batch():
    """Several readings from one node, for a node that buffered while offline."""
    node_id, err = _ingest_auth(request)
    if err:
        return jsonify({"ok": False, "error": err[0]}), err[1]
    body = request.get_json(silent=True) or {}
    rows = body if isinstance(body, list) else body.get("readings", [])
    if not isinstance(rows, list) or not rows:
        return jsonify({"ok": False, "error": "expected a list of readings"}), 422
    if len(rows) > 500:
        return jsonify({"ok": False, "error": "max 500 readings per batch"}), 413
    stored, failed = 0, []
    for r in rows:
        try:
            local_store.ingest(node_id, r)
            stored += 1
        except ValueError as exc:
            failed.append(str(exc))
    return jsonify({"ok": stored > 0, "stored": stored, "failed": len(failed)})


@app.route("/api/nodes")
def api_nodes():
    """The registered network: where the nodes are and whether they are alive."""
    rows = local_store.latest_per_node()
    return jsonify({
        "nodes": [{k: v for k, v in n.items()} for n in rows],
        "registered": local_store.nodes(),
        "retention_days": local_store.RETENTION_DAYS,
    })


@app.route("/api/nodes/<node_id>/history")
def api_node_history(node_id):
    hours = min(int(request.args.get("hours", 24)), 24 * local_store.RETENTION_DAYS)
    return jsonify(local_store.series(node_id, hours=hours))


@app.route("/api/ingest/selftest")
def api_ingest_selftest():
    """What a node needs to know before it starts sending."""
    ids = [n["node_id"] for n in local_store.nodes()]
    return jsonify({"ok": True, "nodes_registered": len(ids),
                    "node_ids": ids, "retention_days": local_store.RETENTION_DAYS,
                    "live_window_minutes": local_store.LIVE_MINUTES})


@app.route("/healthz")
def healthz():
    return jsonify({"ok": True}), 200


@app.route("/api/health")
def api_health():
    with _lock:
        cached = "dashboard" in _cache
        age = round(time.time() - _cache["dashboard"][0], 1) if cached else None
    return jsonify({"status": "ok", "uptime_s": round(time.time() - STARTED_AT, 1),
                    "cache_warm": cached, "cache_age_s": age,
                    "cache_ttl_s": CACHE_TTL,
                    "kecamatan": len(KECAMATAN)})


@app.route("/api/methodology")
def api_methodology():
    return jsonify({
        "data_source": API_URL,
        "sources": providers.SOURCES,
        "default_source": DEFAULT_SOURCE,
        "levels": {"kabupaten": len(KABUPATEN), "kecamatan": len(KECAMATAN)},
        "resolution_note": (
            "The provider returns model output that repeats in ~0.3 degree blocks "
            "(~9 distinct readings across DIY). Sub-districts sharing a reading are "
            "grouped into an 'air zone' rather than shown as falsely independent."
        ),
        "aqi_standard": "US EPA AQI breakpoints",
        "aqi_basis": ("Concentrations are averaged over the window the EPA "
                      "defines for each pollutant before the breakpoints are "
                      "applied: PM2.5 and PM10 over 24 hours, ozone and CO "
                      "over 8 hours, NO2 and SO2 over 1 hour. A detected "
                      "night-time model spike is then excluded from the PM "
                      "averages (see night_spike_rule). "
                      "Three figures are published per area: 'aqi' (daytime "
                      "average, the headline), 'aqi_now' (latest hour, what "
                      "instant-reading apps show) and 'aqi_raw_24h' (all 24 "
                      "hours including the artefact)."),
        "night_spike_filter": bool(SPIKE_FILTER),
        "night_spike_rule": ("A night spike is detected from the data, not from "
                             "the clock: an elevated run of 4+ hours is excluded "
                             "only when it ends in a collapse of half or more "
                             "within 3 hours after sunrise, and only when most "
                             "of that run is night-time. A genuinely polluted "
                             "night without that collapse is counted normally."),
        "averaging_hours": AVERAGING_HOURS,
        "health_meter": "0-100 inverse-linear rescale of AQI within each EPA band",
        "forecast": "direct multi-horizon ridge regression, h=1..24, refit per "
                    "regency and per air zone on 7 days of hourly history",
    })





def _node_reading(node: dict) -> dict:
    """One node's latest values, in the shape the rest of the app expects."""
    pm25 = node.get("pm2_5_dry")
    pm10 = node.get("pm10_dry")
    cur = {
        "pm2_5": pm25,
        "pm10": pm10,
        "time": dt.datetime.fromtimestamp(node["ts"], WIB).strftime("%Y-%m-%dT%H:%M"),
        "station": node["name"],
        "station_id": "node:" + node["node_id"],
        "station_distance_km": 0.0,
        "local_sources": 1,
        "local_kind": "exact",
        "local_nodes": [{"node_id": node["node_id"], "pm2_5": pm25, "km": 0.0}],
    }
    return {"current": cur}


def build_local_payload(now_wib, readings, labels, nodes) -> dict:
    """Assemble the dashboard payload for the local sensor network.

    Structurally the same as the province payload, but the hierarchy is the
    network's own: FMIPA ring -> UGM ring -> kecamatan ring, and the map is the
    campus. Two deliberate differences from the model sources:

    * every number carries `sources` (how many nodes) and `nearest_km`
      (how far the closest measurement is), so an interpolated cell can never be
      mistaken for a measurement;
    * the forecast is labelled as extrapolation, because extrapolating a 1.6 km2
      network 24 hours ahead is a much weaker claim than a regional model's.
    """
    import local_store as ls

    node_kec = [k for k in KECAMATAN if k["id"] in CAMPUS_KEC_IDS]
    by_label = dict(zip(labels, readings))
    usable = [n for n in nodes if n.get("pm2_5_dry") is not None]
    for n in usable:
        n["pm2_5"] = n["pm2_5_dry"]
        n["pm10"] = n["pm10_dry"]

    # ---- rows for the surrounding kecamatan (interpolated) ----------------
    kec_rows = []
    for k in node_kec:
        rd = by_label.get(("kec", k["id"]))
        if not rd or not rd.get("current"):
            continue
        s = summarise(rd, k["lat"], k["lon"])
        cur = rd["current"]
        kec_rows.append({
            "id": k["id"], "slug": k["slug"], "name": k["name"],
            "kabupaten": k["kabupaten"], "kab_code": k["kab_code"],
            "lat": k["lat"], "lon": k["lon"], "centroid": k["centroid"],
            "zone_id": None,
            "sources": cur.get("local_sources"),
            "nearest_km": cur.get("station_distance_km"),
            "estimated": cur.get("local_kind") != "exact",
            **s,
        })

    # ---- rows for the nodes themselves (real measurements) ---------------
    node_rows = []
    for n in nodes:
        rd = _node_reading(n)
        s = summarise(rd, n["lat"], n["lon"])
        node_rows.append({
            "node_id": n["node_id"], "name": n["name"], "area": n.get("area"),
            "kind": n.get("kind"), "sensors": n.get("sensors", []),
            # the same two labels in Indonesian: names and siting notes are
            # data, so the i18n dictionary cannot reach them
            "name_id": local_nodes.NAMES_ID.get(n["node_id"]),
            "kind_id": local_nodes.KINDS_ID.get(n["node_id"]),
            "lat": n["lat"], "lon": n["lon"],
            "live": bool(n.get("live")), "age_s": n.get("age_s"),
            "ts": dt.datetime.fromtimestamp(n["ts"], WIB).strftime("%d %b %H:%M WIB"),
            "temp_c": n.get("temp_c"), "rh_pct": n.get("rh_pct"),
            "mq135_raw": n.get("mq135_raw"), "mq135_index": n.get("mq135_index"),
            "pm2_5_raw": n.get("pm2_5"), "pm2_5_dry": n.get("pm2_5_dry"),
            "rssi": n.get("rssi"),
            "sources": 1, "nearest_km": 0.0, "estimated": False,
            **s,
        })
        # the focus panel reads averaged_pollutants; a node's current values are
        # its own measurement, not an average, so point them at the same dict
        node_rows[-1]["averaged_pollutants"] = node_rows[-1].get("pollutants") or {}
    node_rows.sort(key=lambda r: -r["aqi"])

    # ---- the three rings act as the "regency" level ----------------------
    ring_rows = []
    for ring, meta in local_nodes.RINGS.items():
        members = [r for r in node_rows if r["area"] == ring]
        if not members:
            continue
        aqis = [r["aqi"] for r in members]
        avg = round(sum(aqis) / len(aqis))
        worst = max(members, key=lambda r: r["aqi"])
        best = min(members, key=lambda r: r["aqi"])
        hs = health_score(avg)
        # spread within a ring is the interesting number at this scale
        spread = max(aqis) - min(aqis)
        ring_rows.append({
            "slug": ring, "name": meta["label"], "kind": ring,
            "capital": meta["note"],
            "code": ring,
            "lat": sum(r["lat"] for r in members) / len(members),
            "lon": sum(r["lon"] for r in members) / len(members),
            "aqi": avg, "health_score": hs["score"],
            # the focus panel reads these for any non-node row
            "score": hs["score"],
            "responsible": None, "responsible_label": "PM2.5",
            "sensitive_safe_minutes": 480,
            "sub_indices": {"pm2_5": avg},
            "guidance": hs.get("guidance"),
            "category": hs["category"], "category_label": hs["category_label"],
            "color": CATEGORY_COLORS[hs["category"]],
            "node_count": len(members),
            "live_count": sum(1 for r in members if r["live"]),
            "aqi_min": min(aqis), "aqi_max": max(aqis), "aqi_spread": spread,
            # same shape the zone list expects, but the spread is across nodes
            "kecamatan_aqi": {"min": min(aqis), "max": max(aqis)},
            "worst_node": worst["name"], "best_node": best["name"],
            "kecamatan_count": 0, "kecamatan_ids": [],
            "node_ids": [r["node_id"] for r in members],
            # the zone panel and its click handler expect these; for a ring the
            # members are nodes and the "kabupaten" is the ring's own kecamatan
            "members": [r["node_id"] for r in members],
            "member_count": len(members),
            "kabupaten": sorted({k for k in CAMPUS_KEC_NAMES}),
            "averaged_pollutants": {"pm2_5": round(sum(
                (r.get("averaged_pollutants") or r.get("pollutants") or {}).get("pm2_5") or 0
                for r in members) / len(members), 1)},
            # the panels read .pollutants for the current-hour bars and
            # .averaged_pollutants for the headline; give the ring both
            "pollutants": {"pm2_5": round(sum(
                (r.get("pollutants") or {}).get("pm2_5") or 0
                for r in members) / len(members), 1)},
            "sources": len(members), "nearest_km": 0.0,
            "history": _local_history(members, app_hours=24),
            "forecast": _local_forecast(members, avg),
        })
    ring_rows.sort(key=lambda r: -r["aqi"])
    for i, r in enumerate(ring_rows):
        r["rank"] = i + 1

    # ---- summary ---------------------------------------------------------
    node_aqis = [r["aqi"] for r in node_rows]
    avg = round(sum(node_aqis) / len(node_aqis)) if node_aqis else 0
    nat = health_score(avg)
    worst = max(node_rows, key=lambda r: r["aqi"]) if node_rows else None
    best = min(node_rows, key=lambda r: r["aqi"]) if node_rows else None
    net = ls.coverage(usable)
    live = sum(1 for n in nodes if n.get("live"))
    stale = [n["node_id"] for n in nodes if not n.get("live")]

    payload = {
        "generated_at": now_wib.strftime("%d %b %Y · %H:%M WIB"),
        "generated_iso": now_wib.isoformat(timespec="seconds"),
        "source": providers.SOURCES["local"]["label"],
        "source_id": "local",
        "source_kind": providers.SOURCES["local"]["kind"],
        "source_resolution": providers.SOURCES["local"]["resolution"],
        "source_note": providers.SOURCES["local"]["note"],
        "sources_available": {k: {kk: vv for kk, vv in v.items() if kk != "note"}
                              for k, v in providers.SOURCES.items()},
        "fallback_note": None,
        "requested_source": "local",
        "station_count": len(node_rows),
        "station_names": [r["name"] for r in node_rows],
        "station_max_km": round(max((r["nearest_km"] or 0) for r in kec_rows), 1)
                          if kec_rows else 0,
        "coverage": {"covered": len(node_rows), "points": len(node_rows)},
        "attempted_coverage": {"source": "local", "covered": len(node_rows),
                               "points": len(node_rows)},
        "network": {
            **net,
            "registered": len(nodes),
            "live": live,
            "stale_nodes": stale,
            "median_gap_km": net.get("median_gap_km"),
            "rings": {k: {"label": v["label"], "note": v["note"],
                          "planned": sum(1 for n in local_nodes.NODES if n[4] == k)}
                      for k, v in local_nodes.RINGS.items()},
        },
        # The campus payload is the geometry itself, not a pointer to it: the
        # browser already fetches /static/data/campus.json for the map, and this
        # block lets the panels describe the same frame (scale, area, attribution)
        # without a second request.
        "campus": {
            "viewBox": CAMPUS["viewBox"],
            "metres_per_unit": CAMPUS.get("metres_per_unit"),
            "ugm_name": CAMPUS["campus"]["name"],
            "ugm_area_km2": CAMPUS["campus"]["area_km2"],
            # the four desa that actually touch the campus fence, with the area
            # of the full administrative polygon (not the visible sliver)
            "desa": [{"name": v["name"], "area_km2": v["area_km2"]}
                     for v in CAMPUS.get("villages", [])],
            "buildings_src": CAMPUS.get("attribution"),
        },
        "summary": {
            "region": "UGM campus & the desa around it",
            "kabupaten_count": len(ring_rows),
            "kecamatan_count": len(kec_rows),
            "zone_count": len(ring_rows),
            "node_count": len(node_rows),
            "avg_aqi": avg,
            "avg_aqi_now": round(sum(r["aqi_now"] for r in node_rows) / len(node_rows))
                           if node_rows else 0,
            "avg_aqi_raw_24h": round(sum(r["aqi_raw_24h"] for r in node_rows) / len(node_rows))
                               if node_rows else 0,
            "avg_score": nat["score"],
            "category": nat["category"],
            "category_label": nat["category_label"],
            "color": CATEGORY_COLORS[nat["category"]],
            # node_id lets the browser print the name in the reader's own
            # language; the name here is the English fallback
            "worst": {"name": worst["name"],
                      "name_id": local_nodes.NAMES_ID.get(worst["node_id"]),
                      "aqi": worst["aqi"],
                      "kabupaten": worst["area"]} if worst else None,
            "best": {"name": best["name"],
                     "name_id": local_nodes.NAMES_ID.get(best["node_id"]),
                     "aqi": best["aqi"],
                     "kabupaten": best["area"]} if best else None,
            "above_good": sum(1 for a in node_aqis if a > 50),
            "kab_avg_aqi": round(sum(r["aqi"] for r in ring_rows) / len(ring_rows))
                           if ring_rows else 0,
            "max_spread": max((r["aqi_spread"] for r in ring_rows), default=0),
        },
        "kabupaten": ring_rows,
        "kecamatan": kec_rows,
        "nodes": node_rows,
        "zones": ring_rows,
        "errors": [],
    }
    return payload


def _local_history(members: list[dict], app_hours: int = 24) -> dict:
    """Ring history: the mean of its nodes' hourly series, where they exist."""
    cut = time.time() - app_hours * 3600
    series = {}
    for m in members:
        s = local_store.series(m["node_id"], hours=app_hours)
        for t, v in zip(s["time"], s["pm2_5"]):
            series.setdefault(t, []).append(v)
    times = sorted(series)
    pm = [round(sum(series[t]) / len(series[t]), 1) for t in times]
    # A node measures this hour, not a 24 h average -- so the series is the
    # per-hour sub-index, and the UI labels it as such.
    aqi = [round(us_aqi({"pm2_5": v})[0]) for v in pm]
    return {"time": times, "pm2_5": pm, "us_aqi": aqi, "origin": "your nodes",
            "basis": "hour"}


def _local_forecast(members: list[dict], avg_aqi: int) -> dict:
    """A deliberately modest forecast: persistence with a diurnal shape.

    With hours-to-days of data and a 1.6 km2 network, a trained model would be
    fitting noise. So this extrapolates the last 24 h of *our own* readings and
    widens the band with lead time, and the UI says it is extrapolation.
    """
    hist = _local_history(members, app_hours=24)
    pm = hist["pm_2_5"] if "pm_2_5" in hist else hist["pm2_5"]
    if len(pm) < 6:
        return {"ok": False, "reason": "not enough history yet (needs ~6 hours)"}
    nxt = []
    for i in range(1, 25):
        # repeat the same hour from yesterday, pulled a third of the way to today's mean
        src = pm[-(24 - (i - 1))] if len(pm) >= 24 else pm[i % len(pm)]
        mean = sum(pm) / len(pm)
        nxt.append(round(src + (mean - src) * 0.35, 1))
    aqi = [round(us_aqi({"pm2_5": v})[0]) for v in nxt]
    band = [max(2.0, v * (0.15 + 0.02 * i)) for i, v in enumerate(nxt)]
    return {
        "ok": True, "method": "persistence",
        "times": hist["time"][-1:], "pm2_5": nxt, "aqi": aqi,
        "lower_pm2_5": [round(max(0, v - b), 1) for v, b in zip(nxt, band)],
        "upper_pm2_5": [round(v + b, 1) for v, b in zip(nxt, band)],
        "health_score": [health_score(a)["score"] for a in aqi],
        "categories": [health_score(a)["category_label"] for a in aqi],
        "peak_aqi": max(aqi), "end_aqi": aqi[-1],
        "trend": ("improving" if aqi[-1] < aqi[0] - 4
                  else "worsening" if aqi[-1] > aqi[0] + 4 else "steady"),
        "caveat": "Extrapolated from your own last 24 h, not a physical model.",
    }


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    try:
        local_store.init()       # create the SQLite schema if it is not there
        build_payload()          # warm the cache so the first visitor is fast
    except Exception as exc:     # a cold-start hiccup must not stop the server
        print(f"! cache warm-up skipped: {exc}")
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
