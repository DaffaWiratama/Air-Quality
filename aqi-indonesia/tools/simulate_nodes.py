"""
Replay a plausible 24 hours of readings into the local store.

This exists so the local source can be developed and demonstrated before any
hardware is soldered, and so the ingestion path is exercised the way real nodes
will exercise it. It is *not* a physics model: it makes a traffic morning peak, a
quieter afternoon, an evening peak, and a clean-air night, then gives each node its
own offset according to what it sits on (a kerbside node runs dirtier than a
rooftop or an open field). The point is a believable gradient, not a prediction.

    python3 tools/simulate_nodes.py              # 24 h, 5-minute steps
    python3 tools/simulate_nodes.py --hours 6 --live
    python3 tools/simulate_nodes.py --clear

Afterwards the dashboard's "Local sensor network" source has something to show.
"""
from __future__ import annotations

import argparse
import math
import os
import random
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import local_nodes  # noqa: E402
import local_store  # noqa: E402

# how much dirtier this placement runs than the campus baseline
PLACEMENT = {
    "rooftop": 0.80, "ground": 1.00, "sheltered": 1.05, "kerbside": 1.55,
    "open": 0.72, "east-edge": 1.20,
}


def placement_of(kind: str) -> str:
    k = kind.lower()
    for key in ("kerbside", "rooftop", "sheltered", "open", "ground", "east"):
        if key in k:
            return "east-edge" if key == "east" else key
    return "ground"


def diurnal(hour: float) -> float:
    """Two rush-hour humps and a clean night, in local hours."""
    morning = math.exp(-((hour - 7.0) ** 2) / (2 * 1.7 ** 2))
    evening = math.exp(-((hour - 18.5) ** 2) / (2 * 2.1 ** 2))
    afternoon = 0.35 * math.exp(-((hour - 13.5) ** 2) / (2 * 3.0 ** 2))
    night = -0.30 * math.exp(-((hour - 3.0) ** 2) / (2 * 2.4 ** 2))
    return 1.0 + 1.25 * morning + 1.05 * evening + afternoon + night


def reading_for(node, hour, rng):
    kind = node[5]
    place = placement_of(kind)
    base = 11.0 * PLACEMENT[place]
    pm25 = max(1.0, base * diurnal(hour) * (1.0 + rng.gauss(0, 0.09)))
    pm10 = pm25 * rng.uniform(1.55, 1.95)
    # RH is high overnight in Yogya and drops through the day
    rh = 78 - 22 * math.sin(math.pi * min(1, max(0, (hour - 6) / 12))) + rng.gauss(0, 2)
    temp = 24.5 + 6.0 * math.sin(math.pi * min(1, max(0, (hour - 6) / 12))) + rng.gauss(0, 0.4)
    # MQ-135: baseline 250 in clean air, rises with whatever the particulates do
    mq = 250 * (0.75 + 0.55 * (pm25 / max(base, 1))) + rng.gauss(0, 8)
    return {
        "pm1_0": round(pm25 * 0.62, 1),
        "pm2_5": round(pm25, 1),
        "pm10": round(pm10, 1),
        "temp_c": round(temp, 1),
        "rh_pct": round(min(96, max(35, rh)), 0),
        "mq135_raw": round(min(4000, max(5, mq)), 0),
        "uptime_s": 1000 + int(hour * 3600),
        "rssi": rng.randint(-78, -52),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=24)
    ap.add_argument("--step", type=int, default=5, help="minutes between readings")
    ap.add_argument("--clear", action="store_true", help="delete existing readings")
    ap.add_argument("--live", action="store_true",
                    help="only the last 30 minutes, i.e. an immediate live network")
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--nodes", default="", help="comma list of node ids to simulate")
    args = ap.parse_args()

    local_store.init()
    local_nodes.seed_local_store()

    if args.clear:
        import sqlite3
        with sqlite3.connect(local_store.DB_PATH) as c:
            c.execute("DELETE FROM readings")
        print("cleared all readings")
        return

    wanted = {n.strip() for n in args.nodes.split(",") if n.strip()}
    nodes = [n for n in local_nodes.NODES if not wanted or n[0] in wanted]
    if args.live:
        args.hours = 0.5

    now = time.time()
    steps = int(args.hours * 60 / args.step)
    written = 0
    for n in nodes:
        node_id, name, lat, lon, ring, kind = n[:6]
        # each node gets a stable character: a slightly different baseline
        rng = random.Random(hash(node_id) & 0xFFFFFFFF)
        offset = rng.uniform(-0.12, 0.12)
        for i in range(steps, -1, -1):
            ts = now - i * args.step * 60
            hour = ((ts + 7 * 3600) % 86400) / 3600.0     # UTC -> WIB hour
            r = reading_for(n, hour, rng)
            r["pm2_5"] = round(max(0.5, r["pm2_5"] * (1 + offset)), 1)
            r["pm10"] = round(max(0.5, r["pm10"] * (1 + offset)), 1)
            local_store.ingest(node_id, r, receive_ts=ts)
            written += 1
    local_store.prune()
    if not args.quiet:
        print(f"wrote {written} readings for {len(nodes)} nodes "
              f"over {args.hours:g} h at {args.step} min steps")
        latest = local_store.latest_per_node()
        for n in latest[:5]:
            print(f"  {n['node_id']:<10} PM2.5 {n['pm2_5']:>5.1f} (dry {n['pm2_5_dry']:>5.1f}) "
                  f"RH {n['rh_pct']:>3.0f}%  MQ idx {n['mq135_index']}")
        print(f"  ... {len(latest)} nodes reporting")


if __name__ == "__main__":
    main()
