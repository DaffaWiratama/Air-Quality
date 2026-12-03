"""
Build the detailed UGM map: building footprints, roads, and the village
boundaries that surround the campus.

This replaces the earlier campus map, which was wrong in kind: it drew the five
*kecamatan* as coloured polygons, so the "campus" view was a district map with
18 dots on it. At campus scale the meaningful shapes are buildings, paths and the
desa boundary -- a kecamatan is 30 km2 and off the edge of the frame.

Design decisions that matter
  * Buildings are one grey mass with no per-faculty dividers, because the user
    asked for exactly that: UGM is one place, not five coloured districts.
  * The village boundaries ARE drawn, because "which desa is this node in" is a
    real question when five nodes sit outside the campus wall.
  * Roads are drawn because they are why the air differs -- Kaliurang on the
    west, the arterial on the east.

Coordinate space: UGM's campus polygon is fitted into a 1000 x 742 box (a 1.62
km2 campus, so roughly 25 m per unit), then every other feature is projected
with the same affine. Villages are clipped to a margin around the campus so the
frame stays tight.
"""
from __future__ import annotations

import json
import math
import os

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
OUT = os.path.join(ROOT, "static", "data", "campus.json")

BOUNDARY = os.path.join(ROOT, "data", "ugm_boundary.json")
OSM_BUILDINGS = "/tmp/ugm_osm.json"
OSM_VILLAGES = "/tmp/ugm_villages.json"

VB_W = 1000.0
PAD_UNITS = 128.0         # breathing room between campus and frame (~320 m:
                          # enough to hold the village-ring nodes, not a district map)
MARGIN_UNITS = 110.0      # how far past the frame villages/buildings are kept
                          # (~240 m: a little context, not a district map)

# the six desa that touch the campus. Names are what OSM calls them.
VILLAGE_NAMES = ["Sinduadi", "Terban", "Catur Tunggal", "Karangwaru",
                 "Kotabaru", "Bener"]


# ------------------------------------------------------------- simplification
def rdp(points, eps):
    """Ramer-Douglas-Peucker, in whatever units `points` are already in."""
    if len(points) < 3:
        return points

    def dist(p, a, b):
        ax, ay = a
        bx, by = b
        px, py = p
        dx, dy = bx - ax, by - ay
        if dx == 0 and dy == 0:
            return math.hypot(px - ax, py - ay)
        t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
        return math.hypot(px - (ax + t * dx), py - (ay + t * dy))

    dmax, idx = 0.0, 0
    for i in range(1, len(points) - 1):
        d = dist(points[i], points[0], points[-1])
        if d > dmax:
            dmax, idx = d, i
    if dmax > eps:
        left = rdp(points[:idx + 1], eps)
        right = rdp(points[idx:], eps)
        return left[:-1] + right
    return [points[0], points[-1]]


def close_ring(pts):
    """Return the ring CLOSED (first point repeated).

    The earlier version stripped the repeated vertex, which left every village
    outline as an open polyline: the dashed boundary never met itself and
    point-in-polygon tests against it all came back false.
    """
    if len(pts) < 3:
        return list(pts)
    if pts[0] != pts[-1]:
        pts = list(pts) + [pts[0]]
    return list(pts)


def path_of(pts, nd=1):
    if len(pts) < 3:
        return ""
    return "M" + "L".join(f"{round(x, nd)} {round(y, nd)}" for x, y in pts) + "Z"


def line_of(pts, nd=1):
    if len(pts) < 2:
        return ""
    return "M" + "L".join(f"{round(x, nd)} {round(y, nd)}" for x, y in pts)


# ---------------------------------------------------------------- geometry ops
def clip_poly(poly, box):
    """Sutherland-Hodgman clip of a convex-ish ring against an axis-aligned box."""
    x0, y0, x1, y1 = box

    def clip_edge(pts, inside, intersect):
        out = []
        for i in range(len(pts)):
            cur, prev = pts[i], pts[i - 1]
            if inside(cur):
                if not inside(prev):
                    out.append(intersect(prev, cur))
                out.append(cur)
            elif inside(prev):
                out.append(intersect(prev, cur))
        return out

    def mk(axis, bound, keep_gt):
        def inside(p):
            return p[axis] >= bound if keep_gt else p[axis] <= bound

        def intersect(a, b):
            t = (bound - a[axis]) / (b[axis] - a[axis]) if b[axis] != a[axis] else 0
            if axis == 0:
                return (bound, a[1] + t * (b[1] - a[1]))
            return (a[0] + t * (b[0] - a[0]), bound)
        return inside, intersect

    pts = list(poly)
    for axis, bound, keep_gt in ((0, x0, True), (0, x1, False),
                                 (1, y0, True), (1, y1, False)):
        if not pts:
            break
        inside, inter = mk(axis, bound, keep_gt)
        pts = clip_edge(pts, inside, inter)
    return pts


def rings_of_geometry(geometry):
    """OSM `out geom` gives a flat list of points per way; treat it as one ring."""
    if not geometry:
        return []
    pts = [(p["lon"], p["lat"]) for p in geometry]
    return [close_ring(pts)] if len(pts) >= 3 else []


def relation_rings(rel):
    """Stitch a multipolygon relation's outer ways into closed rings."""
    outers, inners = [], []
    for m in rel.get("members", []):
        if m.get("type") != "way" or "geometry" not in m:
            continue
        pts = [(p["lon"], p["lat"]) for p in m["geometry"]]
        if len(pts) < 2:
            continue
        (outers if m.get("role") != "inner" else inners).append(pts)

    def stitch(ways):
        ways = [list(w) for w in ways]
        rings, used = [], set()
        for i, w in enumerate(ways):
            if i in used:
                continue
            used.add(i)
            ring = list(w)
            changed = True
            while changed and ring[0] != ring[-1]:
                changed = False
                for j, other in enumerate(ways):
                    if j in used:
                        continue
                    if other[0] == ring[-1]:
                        ring += other[1:]; used.add(j); changed = True
                    elif other[-1] == ring[-1]:
                        ring += list(reversed(other))[1:]; used.add(j); changed = True
                    elif other[-1] == ring[0]:
                        ring = other[:-1] + ring; used.add(j); changed = True
                    elif other[0] == ring[0]:
                        ring = list(reversed(other))[:-1] + ring; used.add(j); changed = True
            if len(ring) >= 4:
                rings.append(close_ring(ring))
        return rings

    return stitch(outers), stitch(inners)


def area_km2(ring):
    if len(ring) < 3:
        return 0.0
    lat0 = sum(p[1] for p in ring) / len(ring)
    kx = 111.32 * math.cos(math.radians(lat0))
    ky = 110.57
    pts = [((p[0] - ring[0][0]) * kx, (p[1] - ring[0][1]) * ky) for p in ring]
    a = 0.0
    for i in range(len(pts)):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % len(pts)]
        a += x1 * y2 - x2 * y1
    return abs(a) / 2.0


# ---------------------------------------------------------------------- build
def main():
    bnd = json.load(open(BOUNDARY))
    campus = [(lon, lat) for lon, lat in bnd["ring"]]

    lon0 = min(p[0] for p in campus)
    lon1 = max(p[0] for p in campus)
    lat0 = min(p[1] for p in campus)
    lat1 = max(p[1] for p in campus)

    coslat = math.cos(math.radians((lat0 + lat1) / 2))
    # UGM's true aspect ratio, so buildings are not stretched
    span_x = (lon1 - lon0) * coslat
    span_y = (lat1 - lat0)
    k = (VB_W - 2 * PAD_UNITS) / span_x
    VB_H = round(span_y * k + 2 * PAD_UNITS, 1)

    def to_units(lon, lat):
        x = (lon - lon0) * coslat * k + PAD_UNITS
        y = (lat1 - lat) * k + PAD_UNITS
        return x, y

    campus_u = [to_units(lon, lat) for lon, lat in campus]
    frame = (0.0, 0.0, VB_W, VB_H)
    keep = (-MARGIN_UNITS, -MARGIN_UNITS, VB_W + MARGIN_UNITS, VB_H + MARGIN_UNITS)

    # ---- buildings ------------------------------------------------------
    osm = json.load(open(OSM_BUILDINGS))
    buildings, roads = [], []
    n_inside = 0
    for e in osm["elements"]:
        tags = e.get("tags", {})
        if "geometry" not in e:
            continue
        if "building" in tags:
            ring = rings_of_geometry(e["geometry"])
            if not ring:
                continue
            ring_u = [to_units(lon, lat) for lon, lat in ring[0]]
            clipped = clip_poly(ring_u, keep)
            if len(clipped) < 3:
                continue
            a = area_km2([(lon0 + (x / k) / coslat, lat1 - (y / k))
                          for x, y in clipped])
            if a < 0.00025:            # under ~250 m2: a shed, a wall, noise
                continue
            simped = rdp(clipped, 0.35)
            if len(simped) < 3:
                continue
            buildings.append(path_of(simped))
            n_inside += 1
        elif "highway" in tags:
            if tags.get("highway") in ("footway", "path", "steps", "cycleway"):
                continue
            pts = [to_units(p["lon"], p["lat"]) for p in e["geometry"]]
            if len(pts) < 2:
                continue
            if not any(keep[0] <= x <= keep[2] and keep[1] <= y <= keep[3]
                       for x, y in pts):
                continue
            simped = rdp(pts, 0.5)
            cls = tags.get("highway")
            major = cls in ("primary", "secondary", "tertiary")
            roads.append({"d": line_of(simped), "major": major})

    # ---- villages -------------------------------------------------------
    vil_json = json.load(open(OSM_VILLAGES))
    villages = []
    for rel in vil_json["elements"]:
        name = rel["tags"].get("name")
        if name not in VILLAGE_NAMES:
            continue
        outers, inners = relation_rings(rel)
        rendered, all_clipped = [], []
        for ring in outers:
            ring_u = [to_units(lon, lat) for lon, lat in ring]
            clipped = clip_poly(ring_u, keep)
            if len(clipped) < 3:
                continue
            all_clipped.extend(clipped)
            simped = rdp(clipped, 0.8)
            if len(simped) >= 3:
                rendered.append(path_of(simped))
        if not rendered:
            continue
        full_km2 = sum(area_km2(r) for r in outers)
        # label the visible part, not the true centroid: Sinduadi's centre is
        # 2 km north-west of here and its label would fall outside the frame
        # all_clipped is already in frame units, so average it directly --
        # running it through to_units() again fed unit-space into a lon/lat
        # projection and produced labels in the millions
        cx = sum(p[0] for p in all_clipped) / len(all_clipped)
        cy = sum(p[1] for p in all_clipped) / len(all_clipped)
        villages.append({
            "name": name,
            "paths": rendered,
            "area_km2": round(full_km2, 2),
            # keep the label inside the frame even when most of the desa is
            # off-screen (Karangwaru is 78% west of the frame edge)
            "label": [round(min(max(cx, 46.0), VB_W - 46.0), 1),
                      round(min(max(cy, 30.0), VB_H - 30.0), 1)],
            # where the label is only a guess, say so; the renderer uses
            # label_visible to decide whether to print it at all
            "label_visible": 24 <= cx <= VB_W - 24 and 18 <= cy <= VB_H - 18,
        })

    out = {
        "kind": "ugm-campus",
        "viewBox": [VB_W, VB_H],
        # 1 degree of latitude = 111,320 m, and the projection is isotropic,
        # so metres per unit is 111320 / (units per degree)
        "metres_per_unit": round(111320.0 / k, 2),
        "campus": {
            "name": "Universitas Gadjah Mada",
            "path": path_of(rdp(campus_u, 0.4)),
            "area_km2": 1.62,
            "source": bnd["source"],
        },
        "buildings": "".join(buildings),
        "road_major": "".join(r["d"] for r in roads if r["major"]),
        "road_minor": "".join(r["d"] for r in roads if not r["major"]),
        "villages": villages,
        "bounds": {
            "lon0": lon0, "lon1": lon1, "lat0": lat0, "lat1": lat1,
            "coslat": coslat, "k": k, "pad": PAD_UNITS,
        },
        "attribution": "Map data © OpenStreetMap contributors (ODbL)",
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump(out, open(OUT, "w"), separators=(",", ":"))
    print(f"{OUT}")
    print(f"  viewBox {VB_W} x {VB_H} · {out['metres_per_unit']} m per unit")
    print(f"  buildings {n_inside} · roads {len(roads)} "
          f"({sum(1 for r in roads if r['major'])} major)")
    print(f"  villages {len(villages)}: " +
          ", ".join(f"{v['name']} {v['area_km2']} km2" for v in villages))
    print(f"  size {os.path.getsize(OUT) / 1024:.1f} KB")


if __name__ == "__main__":
    main()
