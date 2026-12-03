"""
Build the map geometry for the DIY dashboard — both admin levels.

Sources
  ADM2 (kabupaten/kota): geoBoundaries gbOpen IDN ADM2, CC BY 3.0 IGO
                          (derived from BPS / OCHA Indonesia)
  ADM3 (kecamatan):      yusufsyaifudin/wilayah-indonesia, BPS code hierarchy
                          78 sub-district polygons for province 34 (DIY)

Output: static/data/diy.json
  { viewBox, proj, kabupaten:[...], kecamatan:[...], context, source }

Both levels are projected into the same pixel space so they can be toggled
without the shapes shifting.

Geometry note: rings are CLOSED (first point == last point). Simplifying a
closed ring naively collapses it to two identical points and renders nothing --
that bug blanked the first version of this dashboard -- so the duplicate
endpoint is dropped and the ring is simplified as an open polyline anchored on
its farthest vertex, then re-closed.
"""
from __future__ import annotations

import glob
import json
import math
import os

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
ADM2_SRC = "/tmp/adm2.geojson"
ADM3_GLOB = "/tmp/kec/*.geojson"
DISTRICT_META = "/tmp/diy_kec.json"          # id -> name, lat, lon
OUT = os.path.join(ROOT, "static", "data", "diy.json")

MINLON, MAXLON = 110.00, 110.845
MINLAT, MAXLAT = -8.215, -7.545
W = 1000
PAD = 18

KAB = {  # BPS regency code -> (slug, display name)
    "3401": ("kulon-progo", "Kulon Progo"),
    "3402": ("bantul", "Bantul"),
    "3403": ("gunung-kidul", "Gunung Kidul"),
    "3404": ("sleman", "Sleman"),
    "3471": ("yogyakarta", "Kota Yogyakarta"),
}
ADM2_TO_KAB = {
    "Kulon Progo": "3401", "Bantul": "3402", "Gunung Kidul": "3403",
    "Sleman": "3404", "Kota Yogyakarta": "3471",
}
CONTEXT = {"Klaten", "Magelang"}

_LAT0 = math.radians((MINLAT + MAXLAT) / 2)
H = round(W * ((MAXLAT - MINLAT) / ((MAXLON - MINLON) * math.cos(_LAT0))))


# --------------------------------------------------------------- projection
def _raw(lon, lat):
    return (lon - MINLON) * math.cos(_LAT0), MAXLAT - lat


_cx = [_raw(MINLON, MINLAT), _raw(MAXLON, MAXLAT),
       _raw(MINLON, MAXLAT), _raw(MAXLON, MINLAT)]
_xs = [c[0] for c in _cx]
_ys = [c[1] for c in _cx]
SCALE = min((W - 2 * PAD) / (max(_xs) - min(_xs)), (H - 2 * PAD) / (max(_ys) - min(_ys)))
OX = PAD + ((W - 2 * PAD) - (max(_xs) - min(_xs)) * SCALE) / 2 - min(_xs) * SCALE
OY = PAD + ((H - 2 * PAD) - (max(_ys) - min(_ys)) * SCALE) / 2 - min(_ys) * SCALE


def to_px(lon, lat):
    x, y = _raw(lon, lat)
    return x * SCALE + OX, y * SCALE + OY


# ------------------------------------------------------------ simplification
def rings_of(geom):
    out = []
    if not geom:
        return out
    if geom["type"] == "Polygon":
        for r in geom["coordinates"]:
            out.append([(c[0], c[1]) for c in r])
    elif geom["type"] == "MultiPolygon":
        for poly in geom["coordinates"]:
            for r in poly:
                out.append([(c[0], c[1]) for c in r])
    return out


def rdp_open(pts, eps):
    if len(pts) < 3:
        return pts[:]
    x1, y1 = pts[0]
    x2, y2 = pts[-1]
    dx, dy = x2 - x1, y2 - y1
    norm = math.hypot(dx, dy)
    dmax, idx = -1.0, 0
    for i in range(1, len(pts) - 1):
        px, py = pts[i]
        d = (math.hypot(px - x1, py - y1) if norm < 1e-12
             else abs(dy * px - dx * py + x2 * y1 - y2 * x1) / norm)
        if d > dmax:
            dmax, idx = d, i
    if dmax > eps:
        return rdp_open(pts[: idx + 1], eps)[:-1] + rdp_open(pts[idx:], eps)
    return [pts[0], pts[-1]]


def simplify_ring(ring, eps):
    pts = ring[:]
    if len(pts) > 1 and pts[0] == pts[-1]:
        pts = pts[:-1]
    if len(pts) < 3:
        return []
    far = max(range(len(pts)), key=lambda i: math.hypot(pts[i][0] - pts[0][0],
                                                        pts[i][1] - pts[0][1]))
    a = rdp_open(pts[: far + 1], eps)
    b = rdp_open(pts[far:] + [pts[0]], eps)
    out = a[:-1] + b[:-1]
    return out if len(out) >= 3 else []


def area(ring):
    s = 0.0
    for i in range(len(ring)):
        x1, y1 = ring[i]
        x2, y2 = ring[(i + 1) % len(ring)]
        s += x1 * y2 - x2 * y1
    return abs(s) / 2


def centroid(rings_px):
    best, best_a = None, -1.0
    for r in rings_px:
        a = area(r)
        if a > best_a:
            best_a, best = a, r
    if not best:
        return (W / 2, H / 2)
    cx = cy = a2 = 0.0
    for i in range(len(best)):
        x1, y1 = best[i]
        x2, y2 = best[(i + 1) % len(best)]
        cr = x1 * y2 - x2 * y1
        a2 += cr
        cx += (x1 + x2) * cr
        cy += (y1 + y2) * cr
    if abs(a2) < 1e-9:
        return (sum(p[0] for p in best) / len(best), sum(p[1] for p in best) / len(best))
    return (cx / (3 * a2), cy / (3 * a2))


def build_path(rings_px, eps, min_area):
    parts = []
    for ring in rings_px:
        simp = simplify_ring(ring, eps)
        if len(simp) < 3 or area(simp) < min_area:
            continue
        parts.append("M" + "L".join(f"{x:.1f} {y:.1f}" for x, y in simp) + "Z")
    return "".join(parts)


def main():
    meta = {m["id"]: m for m in json.load(open(DISTRICT_META))}

    # ---------------- kabupaten / kota (ADM2) ----------------
    kabupaten, context_parts = [], []
    for feat in json.load(open(ADM2_SRC))["features"]:
        name = feat["properties"]["shapeName"]
        rs = rings_of(feat["geometry"])
        if not rs:
            continue
        b = [min(p[0] for r in rs for p in r), min(p[1] for r in rs for p in r),
             max(p[0] for r in rs for p in r), max(p[1] for r in rs for p in r)]
        if not (b[2] > MINLON and b[0] < MAXLON and b[3] > MINLAT and b[1] < MAXLAT):
            continue
        px = [[to_px(lon, lat) for lon, lat in r] for r in rs]
        if name in ADM2_TO_KAB:
            code = ADM2_TO_KAB[name]
            slug, label = KAB[code]
            path = build_path(px, eps=0.5, min_area=2.0)
            if not path:
                continue
            c = centroid(px)
            kabupaten.append({"code": code, "slug": slug, "name": label, "path": path,
                              "centroid": [round(c[0], 1), round(c[1], 1)]})
        elif name in CONTEXT:
            p = build_path(px, eps=1.0, min_area=6.0)
            if p:
                context_parts.append(p)

    # ---------------- kecamatan (ADM3) ----------------
    kecamatan = []
    for path in sorted(glob.glob(ADM3_GLOB)):
        fid = os.path.basename(path).split(".")[0]
        if fid not in meta:
            continue
        gj = json.load(open(path))
        feats = gj["features"] if gj.get("type") == "FeatureCollection" else [gj]
        rs_all = []
        for ft in feats:
            rs_all.extend(rings_of(ft["geometry"]))
        if not rs_all:
            continue
        px = [[to_px(lon, lat) for lon, lat in r] for r in rs_all]
        p = build_path(px, eps=0.38, min_area=0.55)
        if not p:
            continue
        c = centroid(px)
        m = meta[fid]
        kab_code = fid[:4]
        kecamatan.append({
            "id": fid,
            "slug": fid,
            "name": m["name"].title().replace("Dan ", "dan "),
            "kabupaten": KAB[kab_code][1],
            "kab_code": kab_code,
            "lat": round(m["latitude"], 5),
            "lon": round(m["longitude"], 5),
            "path": p,
            "centroid": [round(c[0], 1), round(c[1], 1)],
        })

    kinds = {}
    for k in kecamatan:
        kinds[k["kabupaten"]] = kinds.get(k["kabupaten"], 0) + 1
    print(f"kabupaten: {len(kabupaten)} | kecamatan: {len(kecamatan)}  {kinds}")
    print(f"context chars: {len(''.join(context_parts))} "
          f"| kec path KB: {sum(len(k['path']) for k in kecamatan)/1024:.0f}")

    # crop the visible canvas to the DIY outline (context regencies may bleed out
    # of frame, which is fine - they are only there for orientation)
    import re as _re
    xs, ys = [], []
    for d in kabupaten:
        for mx, my in _re.findall(r"(-?\d+\.?\d*) (-?\d+\.?\d*)", d["path"]):
            xs.append(float(mx)); ys.append(float(my))
    pad = 12
    focus = [max(0, min(xs) - pad), max(0, min(ys) - pad),
             min(W, max(xs) + pad), min(H, max(ys) + pad)]

    payload = {
        "viewBox": [W, H],
        "focusBox": [round(v, 1) for v in focus],
        "proj": {"minlon": MINLON, "maxlat": MAXLAT, "scale": SCALE,
                 "ox": OX, "oy": OY, "lat0": _LAT0},
        "kabupaten": kabupaten,
        "kecamatan": kecamatan,
        "context": "".join(context_parts),
        "source": ("Kabupaten: geoBoundaries/BPS · Kecamatan: wilayah-indonesia "
                   "(BPS code hierarchy)"),
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump(payload, open(OUT, "w"), separators=(",", ":"))
    print("total JSON KB:", round(os.path.getsize(OUT) / 1024))
    for d in kabupaten + kecamatan[:2]:
        assert 0 < d["centroid"][0] < W and 0 < d["centroid"][1] < H


if __name__ == "__main__":
    main()
