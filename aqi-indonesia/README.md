# Nafas DIY — Air Quality & Health Meter

Live air quality for **all 78 kecamatan (sub-districts) of Daerah Istimewa
Yogyakarta**, with a health meter (0–100) and a 24-hour forecast.

Built on the free [Open-Meteo Air Quality API](https://open-meteo.com/en/docs/air-quality-api)
(CAMS-based) — **no API key needed**.

![dashboard](docs/preview.png)

---

## Run it

```bash
cd aqi-indonesia
pip install -r requirements.txt
python app.py            # http://localhost:8000
```

**Want it public?** See **[DEPLOY.md](DEPLOY.md)**. Two targets ship from this
source: the Flask app (gunicorn/Docker/Render) or a fully static build
(`python tools/build_static.py` → `site/`, host free on Netlify/Vercel/Cloudflare/GitHub Pages).

The server warms its cache on boot, so the first paint is instant. A full
refresh costs one batched reading request plus ~10 short history requests and
takes 3–7 s.

## What's on the dashboard

| Section | What it shows |
|---|---|
| **Hero** | Region header, live clock, EN/ID switch, manual refresh, and a **search box with a live dropdown** (grouped kecamatan + kabupaten results, match highlighting, keyboard ↑/↓/Enter/Esc, click-to-select) |
| **Air quality map** | Real polygons for **78 kecamatan** and **5 kabupaten/kota** (toggleable), filled by AQI, hover tooltip, click to inspect |
| **Health meter** | Segmented-ring score, AQI, main pollutant driver, air zone, outdoor-exposure limit, plain-language guidance for the public *and* sensitive groups, plus a per-pollutant breakdown |
| **KPI row** | Provincial average AQI, average health score, cleanest and most polluted kecamatan |
| **Trend & forecast** | 24 h observed + 24 h predicted for AQI / PM2.5 / health score, with an 80% interval band |
| **Next 16 hours** | 2-hour forecast tiles plus a 24-bar hourly outlook |
| **Kabupaten table** | 5 regencies ranked by AQI, with the AQI spread across their kecamatan |
| **Kecamatan table** | All 78 sub-districts, searchable, ranked by AQI |
| **Air zones** | Groups of kecamatan that share one provider reading (see below) |

## Data resolution — the honest part

The provider accepts any coordinate, but its model output **repeats in ~0.3°
blocks**: a fine lattice over DIY returns only **9 distinct PM2.5 values**. So
"78 different air qualities" would be fiction.

Instead, every kecamatan is assigned to an **air zone** — a group of
sub-districts currently returning the same concentrations. PM2.5, PM10, O₃, NO₂
and SO₂ define the zone; CO is excluded because it varies at a scale that never
drives the AQI here (~0.3 ppm) but would fragment the province into 30+
micro-zones. At the time of writing that yields **5 zones** for 78 kecamatan.

The map draws the fine boundary; the numbers admit their true scale. The
`Air zones` card lists every zone with its member count.

## Data sources

Three providers, deliberately different in kind — the disagreement that started
this work was not a bug in one of them but a real difference between a model and
a measurement:

| Source | Kind | Key | Resolution | Notes |
| --- | --- | --- | --- | --- |
| **Open-Meteo (CAMS)** | global model | none | ~45 km, full hourly series | Only source with the history the forecast needs, and a value at every coordinate. Its night-time particulate output over Java is unreliable (see below). |
| **AQICN / WAQI** | ground stations | token | station, city-scale | Real measurements where a station exists, nothing where one does not. Each reading reports the nearest station and its distance. |
| **OpenWeather** | regional model | API key | ~10–25 km, current hour only | Finer grid than CAMS, but no history, so the trend chart stays on the model. |

Pick a source from the **database icon** in the hero. The choice and any key are
stored in that browser only (`localStorage`), never on the server.

- With the Flask backend the key is passed **per request** and never cached or logged.
- The **static build** calls the provider **directly from the browser** — both
  AQICN and OpenWeather send `Access-Control-Allow-Origin: *`, so a visitor's own
  key works with no server at all.
- A source that fails (bad key, no station, provider down) never blanks the page:
  the payload falls back to Open-Meteo and says so, and the panel shows the reason.

AQICN reports trace gases as a *sub-index* rather than a concentration, so
`providers.py` inverts the EPA curve and converts ppb/ppm back to µg/m³ before
anything else runs — every source reaches the AQI maths in the same units.

### What station coverage actually looks like

There is **one** reporting station for the whole of DIY (`Sleman, Indonesia`).
Every point within ~55 km resolves to it, so an AQICN view of Yogyakarta is one
city-wide reading, not 78 sub-district readings. The app says so in the source
panel rather than presenting 77 identical rows as if they were independent, and
reports `station_count`, `station_names` and `station_max_km` in the payload.

### The local sensor network (your own nodes)

A fourth source, `local`, is not a web API: it reads measurements pushed by ESP32
nodes that you deploy. See **`docs/PROTOTYPE.md`** for the hardware plan and
**`firmware/nafas_node/`** for the sketch.

```
POST /api/ingest          one reading, token in X-Node-Id / X-Node-Token
POST /api/ingest/batch    up to 500 buffered readings
GET  /api/nodes           the network's state
GET  /api/nodes/<id>/history
GET  /api/ingest/selftest what a node needs before it starts sending
```

Modules and what they own:

| File | Responsibility |
|---|---|
| `local_store.py` | SQLite schema, ingest validation, humidity correction, IDW |
| `local_nodes.py` | the 20 planned positions (5 FMIPA, 10 UGM, 5 desa) and why each one is there |
| `tools/seed_nodes.py` | registers nodes, prints tokens once (stored hashed) |
| `tools/simulate_nodes.py` | replays believable data so the UI can be built first |
| `tools/build_campus.py` | the campus geometry: OSM building footprints, roads, UGM outline, desa boundaries |

Three decisions worth knowing:

* **The local source claims a campus, not DIY.** 20 nodes in a 1.6 km² campus and
  four villages cannot speak for Gunung Kidul; the map zooms to the buildings
  instead of pretending. The campus view draws real OSM footprints and roads,
  with dashed lines only between villages — never between faculties, because UGM
  is one continuous campus.
* **IDW between nodes is an interpolation and is reported as one.** Every cell
  carries `sources` (how many nodes) and `nearest_km`. Past 1.5 km it becomes
  "nearest node" rather than an invented gradient.
* **The MQ-135 never enters the AQI.** It is one resistance responding to many
  gases at once; it is stored and shown as `raw / clean-air baseline`, nothing more.
  PM2.5 from the PMS5003 is the measured quantity, de-humidified with the DHT11
  reading because laser scattering over-reads in damp air.

### Sources with no hourly history

OpenWeather reports the current hour only, and its finer grid yields far more
distinct zones than the baked static data contains. Both cases produced a
`hist.us_aqi is undefined` crash in the chart, so:

- the chart normalises any history object through `safeHist()` instead of
  trusting its shape, and shows an explanation when there is nothing to draw;
- the static placeholder carries the same keys as a real history;
- zone names grow past `Z` correctly (`A … Z, AA … BZ`) — 26 letters were not
  enough for a 78-zone grid.

### Cost of a source switch

Station APIs have no bulk endpoint. One request per point would be 83 requests
(~30 s), which reads as a failure, so points are collapsed onto a 0.1° grid first
(83 → 29 cells) and the cells are fetched 8 at a time. A coverage guard refuses
to render a source that answers for fewer than 3 points: it falls back to
Open-Meteo and says which source was refused and why, instead of showing a blank
dashboard. Cold starts retry on HTTP 429 and never crash the process.

## How the health meter is computed

0. **Averaging first** — the EPA breakpoints are not defined on one instant, so
   each pollutant is averaged over the window the EPA specifies before anything
   else happens: **PM2.5 and PM10 → 24 h, ozone and CO → 8 h, NO₂ and SO₂ → 1 h**
   (`AVERAGING_HOURS` in `health.py`).
0b. **Then drop a modelled night spike — only if one is detected.** Rather than
   hardcoding a clock window (which was an assumption, not evidence),
   `detect_night_spike()` in `health.py` looks for the artefact's actual shape:
   an elevated run of 4+ hours that ends in a **collapse of half or more within
   3 hours after sunrise**, with most of that run at night. A genuinely polluted
   night that decays slowly is left untouched, and a clean day is never modified.
   Because the collapse happens after sunrise, each point is fetched with a
   6-hour lookahead (`LOOKAHEAD_HOURS`); those future hours are used for shape
   detection only and are never averaged into a reported value.
   **Nothing is hidden:** every area carries three figures, and the detail card
   shows all of them — `aqi` (headline, spike excluded), `aqi_now` (this hour)
   and `aqi_raw_24h` (all 24 hours, artefact included), plus
   `dropped_night_hours`.
1. **Sub-indices** — each pollutant gets a US EPA AQI sub-index (gases converted
   µg/m³ → ppb/ppm first: `ppb = µg/m³ × 24.45 / MW`).
2. **Overall AQI** = the worst sub-index; that pollutant is the reported driver.
3. **Health score** = AQI rescaled to 0–100 inverse-linearly within its EPA band
   (Good 88–100, Moderate 68–87, Sensitive 48–67, Unhealthy 28–47,
   Very unhealthy 8–27, Hazardous 0–7).
4. **Guidance** = headline + general line + sensitive-group line + 3 actions.
5. **Outdoor limit** for sensitive groups derived from the WHO 24 h PM2.5
   guideline, scaled by `(15 / PM2.5)^0.85`, capped at 8 h.

## How the forecast works

`model.py` fits **24 ridge regressions**, one per lead time h = 1…24 (direct
multi-horizon, so errors don't compound), refit on every refresh against 7 days
of hourly history. Features: PM2.5 lags (1, 2, 3, 6, 12, 24 h), 6 h and 24 h
rolling means, one-hour lags of PM10/NO₂/O₃/CO/SO₂, sin/cos hour-of-day, trend.

Post-processing matters more than the model here:

- blend with the 7-day **diurnal climatology**, weight ramping in by lead time
  (hour 1 stays continuous with the current reading)
- 3-point smoothing to remove single-hour spikes
- **physical floor/ceiling** anchored on the last 24 h of observation
- small anchor-bias correction that decays to zero by hour 12

Models are trained **per regency and per air zone**, so the forecast shown for a
kecamatan comes from its zone. In-sample R² on the 6 h horizon typically lands
at **0.58–0.75** here.

## Language (English / Bahasa Indonesia)

A globe toggle in the hero switches the whole UI — navigation, cards, category
names, forecast labels, tooltips, guidance text and the advice chips. On phones
it becomes a floating pill above the bottom bar so it stays reachable.

- **Automatic first choice:** uses the saved preference, otherwise the browser
  locale (`id-*` → Indonesian).
- **Persisted** in `localStorage`, no reload needed, no refetch — the Indonesian
  guidance text ships with the page.
- **Written for learners:** Indonesian uses everyday wording and short
  sentences ("Pakai masker N95 yang rapat di luar"), not literal translations of
  jargon. Category names are plain too: *Baik / Sedang / Tidak sehat bagi
  kelompok rentan / Tidak sehat / Sangat tidak sehat / Berbahaya*.
- Both dictionaries carry all **110 keys**, kept at parity by a build-time check;
  a missing key falls back to English rather than showing a raw key.

| English | Indonesia |
|---|---|
| Everyone may feel effects — reduce outdoor time. | Semua orang bisa terdampak — kurangi waktu di luar. |
| Sensitive groups should cut back on outdoor exertion. | Kelompok rentan sebaiknya mengurangi kegiatan di luar. |
| Turn on an air purifier if you have one. | Nyalakan penyaring udara bila punya. |

## Design

Modern-minimalist, rebuilt from the supplied reference boards: `Inter` throughout,
light neutral canvas (`#eff2ef`), white rounded cards (22 px), soft layered
shadows, deep-green hero (`#0b5d2e`) → `#128a48`, mint accent (`#c6ebd6`),
bright green (`#06d681`), amber (`#ffb43c`) and teal (`#075b67`). Pill
navigation, segmented toggles, big tabular numbers, no hard borders.

AQI colours are used as *mixes* into white on the map (62 % category colour) with
white district strokes, so the shapes stay legible while severity reads at a
glance.

## API endpoints

| Endpoint | Purpose |
|---|---|
| `GET /` | Dashboard UI |
| `GET /api/dashboard[?refresh=1]` | Everything: kecamatan, kabupaten, zones, forecasts, summary |
| `GET /api/kecamatan/<bps_id>` | One sub-district plus its zone |
| `GET /api/methodology` | Machine-readable scoring / model / resolution notes |
| `GET /api/health` | Uptime and cache freshness |

Readings are cached server-side for **10 min**; the browser re-polls every 5 min.

## Files

```
app.py                  Flask app, batched API client, zone grouping, routes
health.py               AQI sub-indices, health score, guidance text, colours
model.py                24-horizon ridge forecaster + post-processing
templates/index.html    Dashboard UI (vanilla JS, no build step)
static/data/diy.json    Kabupaten + kecamatan polygons (generated)
tools/build_geom.py     Regenerates diy.json
```

### Regenerating the map geometry

```bash
# kabupaten/kota — geoBoundaries gbOpen IDN ADM2
curl -sL -o /tmp/adm2.geojson \
  https://github.com/wmgeolab/geoBoundaries/raw/9469f09/releaseData/gbOpen/IDN/ADM2/geoBoundaries-IDN-ADM2.geojson

# kecamatan — BPS-coded sub-district polygons + metadata
curl -sL -o /tmp/districts.json \
  https://raw.githubusercontent.com/yusufsyaifudin/wilayah-indonesia/master/data/list_of_area/districts.json
# then fetch one geojson per DIY id into /tmp/kec/

python tools/build_geom.py
```

Sources: geoBoundaries (CC BY 3.0 IGO, derived from BPS/OCHA) for regencies;
`yusufsyaifudin/wilayah-indonesia` (BPS code hierarchy) for sub-districts.

## Limitations

- Pollutant values are **modelled** at ~11 km, not measured by ground sensors —
  city-scale, not street-level, and effectively coarser than that (see above).
- The AQI is the **US EPA** scale, not Indonesia's ISPU. Apps using ISPU, hourly
  values or a different averaging window will not match by design.
- The headline is a **day-level** figure with a detected spike removed, so it is
  not a statement about the minute you look at it. When the two disagree sharply
  (Bantul read 56 by day and 190 in the 06:00 model spike), trust the pattern in
  the trend chart over any single number.
- **Chart times are local WIB (UTC+7), and every axis tick says so.** The
  provider's own hourly stamps are exchangeable between UTC and WIB, and reading
  a bare "06:00" as local is how a 13:00 afternoon value gets mistaken for dawn —
  the axis now labels the zone and a caption states whether the plotted line is
  the per-hour series or the headline basis.
- CAMS is a **global ~45 km model**, not a ground sensor: it cannot see a
  particular road, and its night-time particulate output over Java is unreliable
  in the specific way described above.
- Indicators are informational, **not medical advice**.
