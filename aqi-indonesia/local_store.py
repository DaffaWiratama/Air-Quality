"""
Local sensor nodes: registration, ingestion, and interpolation.

The local source is different in kind from the network providers. AQICN and
OpenWeather answer a question about a coordinate; a node answers a question about
*itself*. So this module does the opposite of a provider: it collects point
measurements and then has to invent a value everywhere else.

That invention is done with inverse-distance weighting (IDW), and it is reported
honestly. A number produced by IDW is a guess about the space between sensors,
so every cell carries the distance to the sensor that produced it and the UI says
so. Near a node it is close to a measurement; far from any node it is nearly the
mean of the network and should be read that way.

Storage is SQLite (stdlib, one file, no service to run on a small VPS). The
schema is append-only for readings so the 30-day retention is a single DELETE.

Sensor note: a PMS5003 measures PM1.0/PM2.5/PM10 by laser scattering and is the
only sensor here that reports a real particulate concentration. An MQ-135
reports one analogue resistance that responds to CO2, NH3, NOx, benzene and
smoke *together* -- it cannot separate them, and on a real board it needs a
burn-in and a clean-air calibration. It is therefore stored as a relative index
(raw / clean-air baseline), never as a ug/m3 concentration, and it is never fed
into the AQI arithmetic. DHT11 supplies temperature and relative humidity, which
matter because laser scattering counts shift with humidity: the firmware and the
server both apply the standard dry-air correction instead of ignoring it.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import secrets
import sqlite3
import threading
import time

WIB = dt.timezone(dt.timedelta(hours=7))

DB_PATH = os.environ.get("NAFAS_DB", os.path.join(os.path.dirname(__file__), "data", "nafas.db"))
RETENTION_DAYS = int(os.environ.get("NAFAS_RETENTION_DAYS", "30"))

# A node is "live" if it reported within this window. Two missed 2-minute sends.
LIVE_MINUTES = 10
# Beyond this, a reading is too old to be called a current measurement.
STALE_HOURS = 3

_DB_LOCK = threading.Lock()
_init_done = False


# --------------------------------------------------------------------- schema
SCHEMA = """
CREATE TABLE IF NOT EXISTS nodes (
    node_id     TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    lat         REAL NOT NULL,
    lon         REAL NOT NULL,
    area        TEXT,               -- 'mipa' | 'ugm' | 'kecamatan'
    kind        TEXT,               -- where exactly it sits, free text
    sensors     TEXT,               -- json list, e.g. ["pms5003","mq135","dht11"]
    token_hash  TEXT NOT NULL,      -- sha256 of the node token, never the token
    baseline_mq REAL,               -- clean-air ADC value, for the relative index
    notes       TEXT,
    created_at  REAL NOT NULL,
    last_seen   REAL
);
CREATE TABLE IF NOT EXISTS readings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id     TEXT NOT NULL,
    ts          REAL NOT NULL,      -- unix seconds, server receive time
    pm1_0       REAL, pm2_5 REAL, pm10 REAL,
    temp_c      REAL, rh_pct REAL,
    mq135_raw   REAL, mq135_index REAL,
    uptime_s    INTEGER, rssi INTEGER,
    FOREIGN KEY (node_id) REFERENCES nodes(node_id)
);
CREATE INDEX IF NOT EXISTS idx_readings_node_ts ON readings(node_id, ts);
CREATE INDEX IF NOT EXISTS idx_readings_ts ON readings(ts);
"""


def _conn() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    c = sqlite3.connect(DB_PATH, timeout=10)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")     # readers never block the ingester
    c.execute("PRAGMA synchronous=NORMAL")
    return c


def init() -> None:
    global _init_done
    if _init_done:
        return
    with _DB_LOCK, _conn() as c:
        c.executescript(SCHEMA)
    _init_done = True


# ------------------------------------------------------------------ humidity
def dryness_corrected(pm: float | None, rh: float | None) -> float | None:
    """De-humidify a scattering measurement.

    Laser-scatter sensors over-read as humidity rises because particles take up
    water and scatter more light. The standard correction (used by the PurpleAir
    and AirGradient firmware) for RH above ~50 % is

        PM_dry = PM_measured / (1 + 0.25 * (RH/100)^2 / (1 - RH/100))

    Below 50 % the effect is small enough to leave alone. This is applied once,
    at read time, so the stored value stays the raw instrument output.
    """
    if pm is None:
        return None
    if rh is None or rh <= 50:
        return float(pm)
    # clamp rather than skip: the correction grows without bound as RH -> 100 %,
    # and skipping it at 96 % would let the wettest readings through untouched,
    # which is exactly when the over-read is worst.
    r = min(rh, 95.0) / 100.0
    return float(pm) / (1.0 + 0.25 * r * r / (1.0 - r))


def mq_index(raw: float | None, baseline: float | None) -> float | None:
    """MQ-135 as a relative index, not a concentration.

    raw/baseline = 1.0 means "the air this board was calibrated in". Higher means
    something is present. Deliberately unitless: the sensor cannot tell you which
    gas, so claiming ug/m3 would be a fabrication.
    """
    if raw is None or not baseline:
        return None
    return round(raw / baseline, 3)


# ------------------------------------------------------------------- nodes
def add_node(node_id: str, name: str, lat: float, lon: float, *, area: str = "",
             kind: str = "", sensors: list[str] | None = None,
             baseline_mq: float | None = None, notes: str = "") -> str:
    """Register a node and return its token (shown once, stored hashed)."""
    init()
    token = secrets.token_urlsafe(24)
    with _DB_LOCK, _conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO nodes (node_id, name, lat, lon, area, kind,"
            " sensors, token_hash, baseline_mq, notes, created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (node_id, name, lat, lon, area, kind, json.dumps(sensors or []),
             _hash(token), baseline_mq, notes, time.time()))
    return token


def _hash(token: str) -> str:
    import hashlib
    return hashlib.sha256(token.encode()).hexdigest()


def node_token_ok(node_id: str, token: str) -> bool:
    init()
    with _conn() as c:
        row = c.execute("SELECT token_hash FROM nodes WHERE node_id=?", (node_id,)).fetchone()
    return bool(row) and secrets.compare_digest(row["token_hash"], _hash(token or ""))


def nodes() -> list[dict]:
    init()
    with _conn() as c:
        rows = c.execute("SELECT * FROM nodes ORDER BY area, name").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["sensors"] = json.loads(d.get("sensors") or "[]")
        d.pop("token_hash", None)          # never leaves the server
        out.append(d)
    return out


def remove_node(node_id: str) -> bool:
    init()
    with _DB_LOCK, _conn() as c:
        c.execute("DELETE FROM readings WHERE node_id=?", (node_id,))
        cur = c.execute("DELETE FROM nodes WHERE node_id=?", (node_id,))
    return cur.rowcount > 0


# ---------------------------------------------------------------- ingestion
_POLLUTANT_KEYS = ("pm1_0", "pm2_5", "pm10", "temp_c", "rh_pct",
                   "mq135_raw", "uptime_s", "rssi")


def ingest(node_id: str, payload: dict, *, receive_ts: float | None = None) -> dict:
    """Store one reading. Values are validated, not trusted.

    Out-of-range values are dropped rather than stored: a PMS5003 that reports
    65535 on a disconnected UART, or a DHT11 that reports 0 % RH on a failed
    read, would otherwise poison the network average and the chart.
    """
    init()
    ts = receive_ts or time.time()
    row = {k: payload.get(k) for k in _POLLUTANT_KEYS}

    def clamp(key, lo, hi):
        v = row.get(key)
        if v is None:
            return None
        try:
            v = float(v)
        except (TypeError, ValueError):
            return None
        return v if lo <= v <= hi else None

    row["pm1_0"] = clamp("pm1_0", 0, 1000)
    row["pm2_5"] = clamp("pm2_5", 0, 1000)      # 1000 ug/m3 is beyond hazardous
    row["pm10"] = clamp("pm10", 0, 1500)
    row["temp_c"] = clamp("temp_c", -10, 60)
    row["rh_pct"] = clamp("rh_pct", 1, 99)      # 0 % is a failed DHT read
    row["mq135_raw"] = clamp("mq135_raw", 1, 4095)
    row["uptime_s"] = clamp("uptime_s", 0, 10 ** 9)
    row["rssi"] = clamp("rssi", -120, 0)

    if all(row[k] is None for k in ("pm2_5", "pm10", "mq135_raw")):
        raise ValueError("no usable measurement in payload")

    with _conn() as c:
        base = c.execute("SELECT baseline_mq FROM nodes WHERE node_id=?",
                         (node_id,)).fetchone()
        idx = mq_index(row["mq135_raw"], base["baseline_mq"] if base else None)
        c.execute(
            "INSERT INTO readings (node_id, ts, pm1_0, pm2_5, pm10, temp_c, rh_pct,"
            " mq135_raw, mq135_index, uptime_s, rssi) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (node_id, ts, row["pm1_0"], row["pm2_5"], row["pm10"], row["temp_c"],
             row["rh_pct"], row["mq135_raw"], idx, row["uptime_s"], row["rssi"]))
        c.execute("UPDATE nodes SET last_seen=? WHERE node_id=?", (ts, node_id))
    row["mq135_index"] = idx
    return row


def prune() -> int:
    """Drop readings older than the retention window."""
    init()
    cutoff = time.time() - RETENTION_DAYS * 86400
    with _DB_LOCK, _conn() as c:
        cur = c.execute("DELETE FROM readings WHERE ts < ?", (cutoff,))
    return cur.rowcount


# --------------------------------------------------------------- aggregation
def latest_per_node(max_age_s: float = STALE_HOURS * 3600) -> list[dict]:
    """Most recent reading for each node that has reported recently enough."""
    init()
    cutoff = time.time() - max_age_s
    with _conn() as c:
        rows = c.execute("""
            SELECT n.node_id, n.name, n.lat, n.lon, n.area, n.kind, n.sensors,
                   r.ts, r.pm1_0, r.pm2_5, r.pm10, r.temp_c, r.rh_pct,
                   r.mq135_raw, r.mq135_index, r.rssi
            FROM nodes n
            JOIN readings r ON r.id = (
                SELECT id FROM readings WHERE node_id = n.node_id AND ts >= ?
                ORDER BY ts DESC LIMIT 1)
            ORDER BY n.area, n.name
        """, (cutoff,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["sensors"] = json.loads(d.get("sensors") or "[]")
        # stored value is what the instrument said; the corrected value is what
        # the map and the AQI use
        d["pm2_5_dry"] = dryness_corrected(d["pm2_5"], d["rh_pct"])
        d["pm10_dry"] = dryness_corrected(d["pm10"], d["rh_pct"])
        d["age_s"] = round(time.time() - d["ts"])
        d["live"] = d["age_s"] <= LIVE_MINUTES * 60
        out.append(d)
    return out


def series(node_id: str, hours: int = 24) -> dict:
    """Hourly means for one node -- what the trend chart draws."""
    init()
    cutoff = time.time() - hours * 3600
    with _conn() as c:
        rows = c.execute(
            "SELECT ts, pm2_5, pm10, rh_pct FROM readings"
            " WHERE node_id=? AND ts>=? ORDER BY ts", (node_id, cutoff)).fetchall()
    buckets: dict[int, list] = {}
    for r in rows:
        hour = int(r["ts"] // 3600 * 3600)
        b = buckets.setdefault(hour, [])
        if r["pm2_5"] is not None:
            b.append((r["pm2_5"], r["rh_pct"]))
    times, pm25, pm10 = [], [], []
    for hour in sorted(buckets):
        vals = buckets[hour]
        if not vals:
            continue
        corrected = [dryness_corrected(p, rh) for p, rh in vals]
        corrected = [v for v in corrected if v is not None]
        if not corrected:
            continue
        times.append(dt.datetime.fromtimestamp(hour, WIB).strftime("%Y-%m-%dT%H:%M"))
        pm25.append(round(sum(corrected) / len(corrected), 1))
    return {"time": times, "pm2_5": pm25, "pm10": pm10}


# ------------------------------------------------------------------- IDW
def haversine_km(lat1, lon1, lat2, lon2) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def idw(lat: float, lon: float, points: list[dict], field: str = "pm2_5",
        power: float = 2.0, max_km: float = 6.0) -> dict | None:
    """Inverse-distance-weighted estimate at one coordinate.

    Returns the estimate *and* the provenance the UI needs: how many nodes
    contributed, how far the nearest one is, and whether the answer is an
    interpolation or effectively an extrapolation. With one node in range this
    degenerates to that node's value, which is honest but not spatial.
    """
    usable = [p for p in points if p.get(field) is not None]
    if not usable:
        return None
    dists = [(haversine_km(lat, lon, p["lat"], p["lon"]), p) for p in usable]
    dists.sort(key=lambda x: x[0])
    near = [(d, p) for d, p in dists if d <= max_km]
    if not near:
        # nothing in range: clamp to the nearest node and say it is far
        d, p = dists[0]
        return {"estimate": p[field], "nearest_km": round(d, 2), "sources": 1,
                "kind": "nearest", "values": [(p["node_id"], p[field], round(d, 2))]}
    if len(near) == 1:
        d, p = near[0]
        return {"estimate": p[field], "nearest_km": round(d, 2), "sources": 1,
                "kind": "nearest", "values": [(p["node_id"], p[field], round(d, 2))]}
    num = den = 0.0
    for d, p in near:
        if d < 1e-6:
            return {"estimate": p[field], "nearest_km": 0.0, "sources": 1,
                    "kind": "exact", "values": [(p["node_id"], p[field], 0.0)]}
        w = 1.0 / (d ** power)
        num += w * p[field]
        den += w
    return {"estimate": round(num / den, 2), "nearest_km": round(near[0][0], 2),
            "sources": len(near), "kind": "idw",
            "values": [(p["node_id"], p[field], round(d, 2)) for d, p in near[:4]]}


def coverage(points: list[dict], field: str = "pm2_5", max_km: float = 6.0) -> dict:
    """Summary of how much of an area the network actually constrains."""
    usable = [p for p in points if p.get(field) is not None]
    return {
        "nodes": len(usable),
        "live": sum(1 for p in usable if p.get("live")),
        "radius_km": max_km,
        "median_gap_km": _median_gap(usable),
    }


def _median_gap(points: list[dict]) -> float | None:
    """Median nearest-neighbour distance -- how dense the network is."""
    if len(points) < 2:
        return None
    gaps = []
    for i, p in enumerate(points):
        others = [haversine_km(p["lat"], p["lon"], q["lat"], q["lon"])
                  for j, q in enumerate(points) if j != i]
        gaps.append(min(others))
    gaps.sort()
    mid = len(gaps) // 2
    return round(gaps[mid] if len(gaps) % 2 else (gaps[mid - 1] + gaps[mid]) / 2, 2)
