"""
Build a fully static, publicly hostable version of the dashboard.

Why this works without a backend: the Open-Meteo Air Quality API sends
`access-control-allow-origin: *`, so the browser can call it directly.

The one thing the server did that matters is CACHING. Naively calling the API
from the browser would burn a provider request per visitor. Instead this script
runs at build/deploy time and bakes the *expensive* parts into JSON:

  site/index.html          the dashboard, pointed at local data files
  site/data/geometry.json  district polygons
  site/data/history.json   hourly history + 24h forecast per regency and zone

A tiny bit of client logic (api.js) then only fetches the live "current"
reading about once per CACHE_MINUTES, so page views are essentially free and
the numbers still update. Live reading failures fall back to the baked data, so
the site never renders empty.

Usage:
    python tools/build_static.py                  # -> ./site
    python tools/build_static.py --out /tmp/site
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import app as backend  # noqa: E402  (needs ROOT on the path)

TEMPLATE = os.path.join(ROOT, "templates", "index.html")

# The server renderer talks to /api/...; in the static build we swap the fetch
# layer for a version that reads local JSON and only polls the live endpoint.
API_SHIM = """
/* ---------- static-build data layer ----------
   Replaces the Flask endpoints with static files plus a direct, throttled call
   to the provider (which sends CORS `*`). One live fetch per CACHE_MINUTES per
   visitor browser; everything else comes from the baked JSON.
   Every internal identifier is SB_-prefixed so it cannot collide with the
   dashboard script that follows.                                            */
const SB_STATIC = 'data/';
const SB_PROVIDER = 'https://air-quality-api.open-meteo.com/v1/air-quality';
const SB_CACHE_MINUTES = 10;
/* EPA AQI is defined on an averaging window, not on one instant. */
const SB_WINDOW = 24;
const SB_AVG_HOURS = {pm2_5:24, pm10:24, ozone:8, nitrogen_dioxide:1, sulphur_dioxide:1, carbon_monoxide:8};
/* The CAMS night-time boundary-layer artefact (see detect_night_spike in
   health.py). The spike is identified from the data -- an elevated run that
   collapses after sunrise -- rather than from a fixed clock window, so a
   genuinely polluted night without that collapse is counted normally. */
const SB_SPIKE_FILTER = true;
const SB_SPIKE = {minRatio:1.4, elevated:1.25, cliff:0.5, cliffH:3,
                  maxShare:0.65, minRun:4, nightShare:0.7};
const SB_NIGHT = h => h >= 19 || h < 10;
const SB_LOOKAHEAD = 6;
const SB_KEYS = ['pm2_5','pm10','nitrogen_dioxide','sulphur_dioxide','carbon_monoxide','ozone'];
const SB_STORE = 'nafas-diy-live-v1';

const SB_GAS = {ozone:24.45/48.0, nitrogen_dioxide:24.45/46.0055, sulphur_dioxide:24.45/64.066};
const SB_CO_FACTOR = 24.45/28.010/1000;
const SB_LABELS = {pm2_5:'PM2.5', pm10:'PM10', ozone:'Ozone (\u2083)',
  nitrogen_dioxide:'Nitrogen dioxide (NO\u2082)', sulphur_dioxide:'Sulphur dioxide (SO\u2082)',
  carbon_monoxide:'Carbon monoxide (CO)'};
const SB_COLORS = {good:'#22c55e', moderate:'#eab308', unhealthy_sensitive:'#f97316',
  unhealthy:'#ef4444', very_unhealthy:'#a855f7', hazardous:'#b91c1c'};
const SB_BP = {
  pm2_5:[[0,12,0,50],[12.1,35.4,51,100],[35.5,55.4,101,150],[55.5,150.4,151,200],[150.5,250.4,201,300],[250.5,500.4,301,500]],
  pm10:[[0,54,0,50],[55,154,51,100],[155,254,101,150],[255,354,151,200],[355,424,201,300],[425,604,301,500]],
  ozone:[[0,54,0,50],[55,70,51,100],[71,85,101,150],[86,105,151,200],[106,200,201,300]],
  nitrogen_dioxide:[[0,53,0,50],[54,100,51,100],[101,360,101,150],[361,649,151,200],[650,1249,201,300],[1250,2049,301,500]],
  sulphur_dioxide:[[0,35,0,50],[36,75,51,100],[76,185,101,150],[186,304,151,200],[305,604,201,300],[605,1004,301,500]],
  carbon_monoxide:[[0,4.4,0,50],[4.5,9.4,51,100],[9.5,12.4,101,150],[12.5,15.4,151,200],[15.5,30.4,201,300],[30.5,50.4,301,500]]
};
const SB_BANDS = [[50,'good','Good',88,100],[100,'moderate','Moderate',68,87],
  [150,'unhealthy_sensitive','Unhealthy for sensitive groups',48,67],
  [200,'unhealthy','Unhealthy',28,47],[300,'very_unhealthy','Very unhealthy',8,27],
  [500,'hazardous','Hazardous',0,7]];
const SB_GUIDE = {
  good:{headline:'Air is clean \u2014 good day to be outside.',general:'Air quality poses little or no risk. Enjoy normal outdoor activity.',sensitive:'No precautions needed for children, the elderly, or people with asthma.',actions:['Open windows to ventilate','Outdoor exercise is fine','Masks not needed']},
  moderate:{headline:'Acceptable air, but a sensitive few may notice it.',general:'Unusually sensitive people should consider reducing prolonged or heavy exertion outdoors.',sensitive:'Asthma or heart-condition sufferers: keep reliever inhaler handy on long walks.',actions:['Sensitive groups: shorten intense outdoor exercise','Ventilate in the early morning when air is cleanest','Watch for cough or eye irritation']},
  unhealthy_sensitive:{headline:'Sensitive groups should cut back on outdoor exertion.',general:'Children, the elderly and people with heart or lung disease should limit prolonged outdoor exertion.',sensitive:'Move exercise indoors or to a low-traffic park; keep windows closed during rush hour.',actions:['Use an N95/KN95 mask if you must be outdoors for long','Skip outdoor cardio, prefer indoor workouts','Run a HEPA purifier if you have one']},
  unhealthy:{headline:'Everyone may feel effects \u2014 reduce outdoor time.',general:'Everyone should limit prolonged outdoor exertion; sensitive groups should avoid it.',sensitive:'Stay indoors with filtered air; keep medication accessible and avoid rush-hour streets.',actions:['Wear a fitted N95 outdoors','Close windows and doors, seal gaps','Avoid burning waste or mosquito coils indoors']},
  very_unhealthy:{headline:'Health alert \u2014 avoid outdoor activity.',general:'Everyone should avoid prolonged or heavy outdoor exertion.',sensitive:'Remain indoors in a filtered room; seek medical advice if you feel breathless.',actions:['Stay indoors, ideally in one filtered room','Run air purifier on high','N95 mandatory for any outdoor trip']},
  hazardous:{headline:'Emergency conditions \u2014 stay inside.',general:'Everyone should avoid all outdoor physical activity.',sensitive:'High risk of serious health effects. Follow local emergency guidance.',actions:['Do not go outdoors unless essential','Seal windows, run purifier continuously','Seek medical help for chest pain or severe breathlessness']}
};

function sbCurrent(rd){ return (rd && rd.current) ? rd.current : (rd || {}); }

function sbPiecewise(c, table){
  if(c == null) return 0;
  c = Math.max(0, c);
  for(const bp of table){
    const lo = bp[0], hi = bp[1], al = bp[2], ah = bp[3];
    if(c <= hi){ const span = (hi === lo) ? 1 : (hi - lo); return al + (ah - al) * (c - lo) / span; }
  }
  return 500;
}

function sbMean(arr){ return arr.length ? arr.reduce((s, v) => s + v, 0) / arr.length : null; }

function sbMedian(xs){
  if(!xs.length) return 0;
  const a = [...xs].sort((x, y) => x - y);
  return a[Math.floor(a.length / 2)];
}

function sbDetectSpike(values, times){
  const pairs = [];
  for(let i = 0; i < values.length; i++){
    const v = values[i], t = times[i];
    if(v != null && t && t.length > 13) pairs.push([i, v]);
  }
  if(pairs.length < 12) return [];
  const val = {}, idxs = [];
  pairs.forEach(([i, v]) => { val[i] = v; idxs.push(i); });
  const base = sbMedian(pairs.map(p => p[1]));
  if(base <= 0) return [];
  const floor = base * SB_SPIKE.elevated;

  const cand = [];
  idxs.forEach(i => {
    if(val[i] < floor) return;
    const tail = [];
    for(let j = i + 1; j <= i + SB_SPIKE.cliffH; j++) if(j in val) tail.push(val[j]);
    if(tail.length && Math.min(...tail) <= val[i] * (1 - SB_SPIKE.cliff)) cand.push(i);
  });
  if(!cand.length) return [];
  const peak = cand.reduce((a, b) => (val[b] > val[a] ? b : a));
  if(val[peak] < base * SB_SPIKE.minRatio) return [];

  let lo = peak;
  while((lo - 1) in val && val[lo - 1] >= floor) lo--;
  const run = idxs.filter(i => i >= lo && i <= peak);

  const head = [];
  let cur = idxs[0];
  while((cur + 1) in val && val[cur + 1] < val[cur] * (1 - SB_SPIKE.cliff)){
    head.push(cur); cur++;
  }
  let dropped = [...new Set([...run, ...head])].sort((a, b) => a - b);
  if(run.length < SB_SPIKE.minRun || dropped.length > pairs.length * SB_SPIKE.maxShare) return [];
  const night = dropped.filter(i => {
    const h = parseInt(times[i].slice(11, 13), 10);
    return SB_NIGHT(h);
  }).length;
  if(night < dropped.length * SB_SPIKE.nightShare) return [];
  return dropped;
}

function sbBasis(hourly, nowStamp){
  const standard = {}, raw_24h = {}, latest = {};
  const times = (hourly && hourly.time) || [];
  let dropped = 0;
  // "now" is the provider's own current stamp when we have it; the hours after
  // it exist only so the post-sunrise collapse can be detected
  const found = nowStamp ? times.indexOf(nowStamp) : -1;
  const nowIdx = found >= 0 ? found : times.length - 1 - SB_LOOKAHEAD;
  SB_KEYS.forEach(k => {
    const vals = ((hourly && hourly[k]) || []);
    const pairs = [];
    for(let i = 0; i < vals.length; i++){
      if(vals[i] != null) pairs.push([times[i] || '', vals[i]]);
    }
    if(!pairs.length){ standard[k] = raw_24h[k] = latest[k] = null; return; }
    const span = SB_AVG_HOURS[k] || 1;
    const cut = nowIdx >= 0 ? Math.min(pairs.length, nowIdx + 1) : pairs.length;
    const past = pairs.slice(0, cut);
    const win = (past.length ? past : pairs).slice(-span);
    raw_24h[k] = sbMean(win.map(p => p[1]));
    latest[k] = (past.length ? past : pairs)[(past.length ? past : pairs).length - 1][1];
    let chosen = win;
    if(SB_SPIKE_FILTER && (k === 'pm2_5' || k === 'pm10')){
      const lo = Math.max(0, cut - span);
      const hi = Math.min(pairs.length, cut + SB_LOOKAHEAD);
      const shape = pairs.slice(lo, hi);
      if(shape.length >= 12){
        const bad = sbDetectSpike(shape.map(p => p[1]), shape.map(p => p[0]));
        const offset = shape.length - win.length;
        const hit = bad.filter(i => i >= offset);
        const kept = [];
        for(let i = offset; i < shape.length; i++) if(!bad.includes(i)) kept.push(shape[i]);
        if(hit.length && kept.length >= 4){
          chosen = kept;
          dropped = Math.max(dropped, hit.length);
        }
      }
    }
    standard[k] = sbMean(chosen.map(p => p[1]));
  });
  return {standard, raw_24h, latest, dropped};
}

function sbSubIndices(p){
  const si = {};
  if(p.pm2_5 != null) si.pm2_5 = sbPiecewise(p.pm2_5, SB_BP.pm2_5);
  if(p.pm10 != null) si.pm10 = sbPiecewise(p.pm10, SB_BP.pm10);
  if(p.ozone != null) si.ozone = sbPiecewise(p.ozone * SB_GAS.ozone, SB_BP.ozone);
  if(p.nitrogen_dioxide != null) si.nitrogen_dioxide = sbPiecewise(p.nitrogen_dioxide * SB_GAS.nitrogen_dioxide, SB_BP.nitrogen_dioxide);
  if(p.sulphur_dioxide != null) si.sulphur_dioxide = sbPiecewise(p.sulphur_dioxide * SB_GAS.sulphur_dioxide, SB_BP.sulphur_dioxide);
  if(p.carbon_monoxide != null) si.carbon_monoxide = sbPiecewise(p.carbon_monoxide * SB_CO_FACTOR, SB_BP.carbon_monoxide);
  Object.keys(si).forEach(k => { si[k] = Math.round(si[k] * 10) / 10; });
  return si;
}

function sbHealthScore(aqi){
  aqi = Math.max(0, Math.min(500, aqi));
  let lower = 0;
  for(const band of SB_BANDS){
    const upper = band[0], key = band[1], label = band[2], lo = band[3], hi = band[4];
    if(aqi <= upper){
      const span = (upper === lower) ? 1 : (upper - lower);
      return {score: Math.round((hi - (hi - lo) * (aqi - lower) / span) * 10) / 10,
              category: key, category_label: label};
    }
    lower = upper;
  }
  return {score: 0, category: 'hazardous', category_label: 'Hazardous'};
}

function sbWorst(p){
  const si = sbSubIndices(p);
  let driver = 'pm2_5', worst = -1;
  Object.keys(si).forEach(k => { if(si[k] > worst){ worst = si[k]; driver = k; } });
  return {aqi: Math.max(0, worst), driver: driver, si: si};
}

function sbAssess(rd){
  const c = sbCurrent(rd);
  const hourly = {};
  SB_KEYS.forEach(k => { hourly[k] = (c[k] == null) ? null : c[k]; });
  const basis = (rd && rd.basis) ? rd.basis : sbBasis(rd && rd.hourly, c.time);
  const p = SB_KEYS.every(k => basis.standard[k] == null) ? hourly : basis.standard;
  const raw = SB_KEYS.every(k => basis.raw_24h[k] == null) ? hourly : basis.raw_24h;
  const judged = sbWorst(p);
  const instant = sbWorst(hourly);
  const aqi = Math.round(judged.aqi);
  const hs = sbHealthScore(aqi);
  const pm = p.pm2_5 || 0;
  const safe = pm <= 15 ? 480 : Math.max(0, Math.round(480 * Math.pow(15 / pm, 0.85)));
  return {
    aqi: aqi, aqi_now: Math.round(instant.aqi),
    aqi_raw_24h: Math.round(sbWorst(raw).aqi),
    dropped_night_hours: basis.dropped,
    aqi_basis: 'daytime 24-hour average (US EPA)',
    averaging_hours: SB_AVG_HOURS,
    score: hs.score, category: hs.category, category_label: hs.category_label,
    color: SB_COLORS[hs.category],
    responsible_pollutant: judged.driver, responsible_label: SB_LABELS[judged.driver],
    sub_indices: judged.si, guidance: SB_GUIDE[hs.category], sensitive_safe_minutes: Math.min(safe, 480),
    pollutants: hourly, averaged_pollutants: p, raw_24h_pollutants: raw,
    uv_index: c.uv_index, reading_time: c.time
  };
}

/* A, B ... Z, AA, AB -- a finer source grid can exceed 26 zones */
function sbZoneLetter(i){
  let name = '', n = i + 1;
  while(n > 0){ const rem = (n - 1) % 26; name = String.fromCharCode(65 + rem) + name; n = Math.floor((n - 1) / 26); }
  return name;
}

function sbSignature(rd){
  const avg = sbBasis(rd && rd.hourly, sbCurrent(rd).time).standard;
  const c = sbCurrent(rd);
  return ['pm2_5','pm10','ozone','nitrogen_dioxide','sulphur_dioxide']
    .map(k => {
      const v = (avg[k] == null) ? c[k] : avg[k];
      return (v == null) ? null : Math.round(v * 10) / 10;
    }).join('|');
}

async function _fetchJson(path){
  const r = await fetch(path, {cache: 'no-store'});
  if(!r.ok) throw new Error(path + ' -> ' + r.status);
  return r.json();
}

function sbLoadCache(){
  try{
    const raw = localStorage.getItem(SB_STORE);
    if(!raw) return null;
    const obj = JSON.parse(raw);
    if(Date.now() - obj.t > SB_CACHE_MINUTES * 60 * 1000) return null;
    return obj;
  }catch(e){ return null; }
}
function sbSaveCache(obj){
  try{ localStorage.setItem(SB_STORE, JSON.stringify(obj)); }catch(e){}
}

async function sbFetchLive(points){
  const out = [];
  for(let i = 0; i < points.length; i += 60){
    const chunk = points.slice(i, i + 60);
    const url = SB_PROVIDER
      + '?latitude=' + chunk.map(p => p[0].toFixed(5)).join(',')
      + '&longitude=' + chunk.map(p => p[1].toFixed(5)).join(',')
      + '&current=' + SB_KEYS.join(',') + ',us_aqi,uv_index'
      + '&hourly=' + SB_KEYS.join(',')
      + '&past_hours=' + SB_WINDOW + '&forecast_hours=' + SB_LOOKAHEAD
      + '&timezone=Asia%2FJakarta';
    const r = await fetch(url, {cache: 'no-store'});
    if(!r.ok) throw new Error('provider ' + r.status);
    const d = await r.json();
    out.push(...(Array.isArray(d) ? d : [d]));
  }
  return out;
}

function sbAssemble(baked, readings){
  const zonesRaw = new Map();
  baked.kecamatan.forEach(k => {
    const rd = readings['kec:' + k.id];
    const sig = sbSignature(rd);
    if(!zonesRaw.has(sig)){
      zonesRaw.set(sig, {members: [], kabupaten: new Set(), lat: k.lat, lon: k.lon, reading: rd});
    }
    const z = zonesRaw.get(sig);
    z.members.push(k.id);
    z.kabupaten.add(k.kabupaten);
  });

  const ordered = [...zonesRaw.values()]
    .sort((a, b) => (sbCurrent(b.reading).pm2_5 || 0) - (sbCurrent(a.reading).pm2_5 || 0));

  const zones = ordered.map((z, i) => {
    const id = 'z' + (i + 1);
    return {
      id: id,
      label: 'Air zone ' + sbZoneLetter(i),
      members: z.members,
      member_count: z.members.length,
      kabupaten: [...z.kabupaten].sort(),
      representative: {lat: z.lat, lon: z.lon},
      ...sbAssess(z.reading),
      forecast: baked.forecast['zone:' + id] || baked.forecast_placeholder,
      history: baked.history['zone:' + id] || baked.history_placeholder
    };
  });

  const zoneOf = {};
  zones.forEach(z => z.members.forEach(m => { zoneOf[m] = z.id; }));

  const kecamatan = baked.kecamatan.map(k => ({
    id: k.id, slug: k.slug, name: k.name, kabupaten: k.kabupaten,
    kab_code: k.kab_code, lat: k.lat, lon: k.lon, centroid: k.centroid,
    zone_id: zoneOf[k.id],
    ...sbAssess(readings['kec:' + k.id])
  }));

  const kabupaten = baked.kabupaten.map(k => {
    const kids = kecamatan.filter(x => x.kab_code === k.code);
    const aqis = kids.map(x => x.aqi);
    return {
      slug: k.slug, name: k.name, kind: k.kind, capital: k.capital, code: k.code,
      ...sbAssess(readings['kab:' + k.slug]),
      kecamatan_count: kids.length,
      kecamatan_aqi: {
        min: aqis.length ? Math.min(...aqis) : null,
        max: aqis.length ? Math.max(...aqis) : null
      },
      zone_id: kids.length ? kids[0].zone_id : null,
      kecamatan_ids: kids.map(x => x.id),
      forecast: baked.forecast['kab:' + k.slug] || baked.forecast_placeholder,
      history: baked.history['kab:' + k.slug] || baked.history_placeholder
    };
  }).sort((a, b) => b.aqi - a.aqi).map((r, i) => ({...r, rank: i + 1}));

  const kecSorted = [...kecamatan].sort((a, b) => (b.aqi - a.aqi) || a.name.localeCompare(b.name));
  const aqis = kecamatan.map(x => x.aqi);
  const avg = aqis.length ? Math.round(aqis.reduce((s, v) => s + v, 0) / aqis.length) : 0;
  const nat = sbHealthScore(avg);
  const worst = kecSorted[0], best = kecSorted[kecSorted.length - 1];
  const stamp = new Date().toLocaleString('en-GB', {day:'2-digit', month:'short', year:'numeric',
    hour:'2-digit', minute:'2-digit', timeZone:'Asia/Jakarta'});

  return {
    generated_at: stamp.replace(',', ' \u00b7') + ' WIB',
    generated_iso: new Date().toISOString(),
    source: baked.source,
    summary: {
      region: 'Daerah Istimewa Yogyakarta',
      kabupaten_count: kabupaten.length,
      kecamatan_count: kecamatan.length,
      zone_count: zones.length,
      avg_aqi: avg,
      avg_aqi_now: Math.round(kecamatan.reduce((s, x) => s + (x.aqi_now || 0), 0) / (kecamatan.length || 1)),
      avg_aqi_raw_24h: Math.round(kecamatan.reduce((s, x) => s + (x.aqi_raw_24h || 0), 0) / (kecamatan.length || 1)),
      avg_score: nat.score,
      category: nat.category,
      category_label: nat.category_label,
      color: SB_COLORS[nat.category],
      worst: worst ? {name: worst.name, aqi: worst.aqi, kabupaten: worst.kabupaten} : null,
      best: best ? {name: best.name, aqi: best.aqi, kabupaten: best.kabupaten} : null,
      above_good: aqis.filter(a => a > 50).length,
      kab_avg_aqi: kabupaten.length
        ? Math.round(kabupaten.reduce((s, r) => s + r.aqi, 0) / kabupaten.length) : 0
    },
    kabupaten: kabupaten,
    kecamatan: kecSorted,
    zones: zones,
    errors: []
  };
}

/* Called by the page when a source is chosen. In the static build there is no
   server, so the provider is called directly from the browser -- both AQICN and
   OpenWeather send Access-Control-Allow-Origin, so a user's own key works here
   without ever touching a server. */
async function buildDashboardPayloadForSource(source, key, force){
  const baked = await _fetchJson(SB_STATIC + 'history.json');
  /* The local network has no meaning without the Flask backend: the nodes POST
     to /api/ingest and nothing here can receive them. Fail loudly and point at
     the live deployment rather than showing an empty campus map. */
  if(source === 'local'){
    const e = new Error('The local sensor source needs the Flask backend '
      + '(it reads the node database and receives /api/ingest). Use the '
      + 'server deployment for this source.');
    e.code = 'NO_BACKEND';
    throw e;
  }
  let readings = null;
  const storeKey = 'nafas-static-src-v1';
  if(!force){
    try{
      const raw = localStorage.getItem(storeKey);
      if(raw){
        const o = JSON.parse(raw);
        if(o.source === source && Date.now() - o.t < SB_CACHE_MINUTES * 60 * 1000){
          readings = o.readings;
        }
      }
    }catch(e){}
  }
  if(!readings){
    try{
      if(source === 'aqicn') readings = await sbFetchAqicn(baked.points, key);
      else if(source === 'openweather') readings = await sbFetchOpenWeather(baked.points, key);
      else readings = await sbFetchLive(baked.points);
      try{ localStorage.setItem(storeKey, JSON.stringify({t: Date.now(), source: source, readings: readings})); }catch(e){}
    }catch(e){
      console.warn('source ' + source + ' failed, using baked snapshot:', e.message);
      if(source !== 'open-meteo'){
        // never blank the page: fall back to the baked model snapshot
        const payload = sbAssemble(baked, Object.fromEntries(
          baked.keymap.map((k, i) => [k, baked.baked_readings[i]])));
        payload.fallback_note = source + ' failed (' + e.message + '); showing baked Open-Meteo instead';
        payload.source_id = 'open-meteo';
        return payload;
      }
      readings = baked.baked_readings;
    }
  }
  const keyed = {};
  baked.keymap.forEach((key2, i) => { keyed[key2] = readings[i]; });
  const covered = readings.filter(r => r && r.current &&
    SB_KEYS.some(k => r.current[k] != null)).length;
  if(source !== 'open-meteo' && covered < 3){
    const fb = Object.fromEntries(baked.keymap.map((k, i) => [k, baked.baked_readings[i]]));
    const payload = sbAssemble(baked, fb);
    payload.fallback_note = source + ' covered only ' + covered + ' of ' + baked.points.length
      + ' locations; showing Open-Meteo instead';
    payload.source_id = 'open-meteo';
    payload.requested_source = source;
    payload.attempted_coverage = {source: source, covered: covered, points: baked.points.length};
    return payload;
  }
  const payload = sbAssemble(baked, keyed);
  payload.source_id = source;
  payload.requested_source = source;
  payload.coverage = {covered: covered, points: baked.points.length};
  const stNames = [...new Set(readings.map(r => r && r.current && r.current.station).filter(Boolean))];
  const stIds = new Set(readings.map(r => r && r.current && r.current.station_id).filter(v => v != null));
  payload.station_names = stNames;
  payload.station_count = stIds.size || stNames.length;
  payload.station_max_km = Math.max(0, ...readings.map(r => (r && r.current && r.current.station_distance_km) || 0));
  payload.source_kind = source === 'aqicn' ? 'station' : 'model';
  payload.source = source === 'aqicn' ? 'AQICN / World Air Quality Index'
                   : source === 'openweather' ? 'OpenWeather Air Pollution'
                   : 'Open-Meteo (CAMS model)';
  payload.fallback_note = null;
  return payload;
}

const SB_WAQI_GAS = {
  o3:{pol:'ozone', table:[[0,0],[50,54],[100,70],[150,85],[200,105],[300,200]]},
  no2:{pol:'nitrogen_dioxide', table:[[0,0],[50,53],[100,100],[150,360],[200,649],[300,1249],[500,2049]]},
  so2:{pol:'sulphur_dioxide', table:[[0,0],[50,35],[100,75],[150,185],[200,304],[300,604],[500,1004]]},
  co:{pol:'carbon_monoxide', table:[[0,0],[50,4.4],[100,9.4],[150,12.4],[200,15.4],[300,30.4],[500,50.4]]}
};
const SB_PPB = {ozone:24.45/48, nitrogen_dioxide:24.45/46.0055, sulphur_dioxide:24.45/64.066};
function sbInvert(table, v){
  if(v == null) return null;
  v = Math.max(0, v);
  for(let i = 1; i < table.length; i++){
    const lo = table[i-1], hi = table[i];
    if(v <= hi[0]) return lo[1] + (hi[1]-lo[1]) * (v-lo[0]) / ((hi[0]-lo[0]) || 1);
  }
  return table[table.length-1][1];
}
function sbWaqiToUg(k, v){
  if(k === 'pm25' || k === 'pm10'){
    const t = k === 'pm25'
      ? [[0,0],[50,12],[100,35.4],[150,55.4],[200,150.4],[300,250.4],[500,500.4]]
      : [[0,0],[50,54],[100,154],[150,254],[200,354],[300,424],[500,604]];
    return {pol: k === 'pm25' ? 'pm2_5' : 'pm10', ug: sbInvert(t, v)};
  }
  const g = SB_WAQI_GAS[k];
  if(!g) return null;
  const raw = sbInvert(g.table, v);
  if(raw == null) return null;
  if(g.pol === 'carbon_monoxide') return {pol:g.pol, ug: raw*1000*28.010/24.45};
  return {pol:g.pol, ug: raw / SB_PPB[g.pol]};
}
function sbKm(a,b,c,d){
  const R=6371, r=Math.PI/180, dLat=(c-a)*r, dLon=(d-b)*r;
  const h=Math.sin(dLat/2)**2 + Math.cos(a*r)*Math.cos(c*r)*Math.sin(dLon/2)**2;
  return Math.round(2*R*Math.asin(Math.sqrt(h))*10)/10;
}
/* Station APIs have no bulk endpoint: collapse points onto a grid and fetch the
   cells concurrently, or DIY costs 83 requests (~30 s) and looks like a failure. */
const SB_GRID = 0.1;
function sbDedupe(points){
  const cell = {}, unique = [], map = [];
  points.forEach(pt => {
    const k = Math.round(pt[0]/SB_GRID) + ':' + Math.round(pt[1]/SB_GRID);
    if(!(k in cell)){ cell[k] = unique.length; unique.push(pt); }
    map.push(cell[k]);
  });
  return {unique: unique, map: map};
}
async function sbPool(items, workers, fn){
  const out = new Array(items.length), errs = [];
  let next = 0;
  async function run(){
    while(true){
      const i = next++;
      if(i >= items.length) return;
      try{ out[i] = await fn(items[i], i); }
      catch(e){ errs.push(e.message || String(e)); }
    }
  }
  await Promise.all(Array.from({length: Math.min(workers, items.length)}, run));
  if(errs.length === items.length) throw new Error(errs[0]);
  return out;
}

async function sbFetchAqicn(points, token){
  if(!token) throw new Error('AQICN token is required');
  const {unique, map} = sbDedupe(points);
  const cells = await sbPool(unique, 8, async pt => {
    const r = await fetch('https://api.waqi.info/feed/geo:' + pt[0] + ';' + pt[1]
      + '/?token=' + encodeURIComponent(token));
    const d = await r.json();
    if(d.status !== 'ok') throw new Error(typeof d.data === 'string' ? d.data : 'AQICN error');
    const dd = d.data, iaqi = dd.iaqi || {}, geo = (dd.city || {}).geo || [null, null];
    const dist = geo[0] == null ? null : sbKm(pt[0], pt[1], geo[0], geo[1]);
    if(dist != null && dist > 60) return {current:{}};
    const pol = {};
    Object.keys(iaqi).forEach(key => {
      const one = sbWaqiToUg(key, iaqi[key] && iaqi[key].v);
      if(one && one.ug != null) pol[one.pol] = Math.round(one.ug*10)/10;
    });
    const t = dd.time || {};
    return {current: Object.assign(pol, {
      time: t.iso || t.s || null,
      station: (dd.city || {}).name || null,
      station_id: dd.idx != null ? dd.idx : null,
      station_distance_km: dist
    })};
  });
  return map.map(i => cells[i] || {current:{}});
}
async function sbFetchOpenWeather(points, appid){
  if(!appid) throw new Error('OpenWeather key is required');
  const {unique, map} = sbDedupe(points);
  const cells = await sbPool(unique, 8, async pt => {
    const r = await fetch('https://api.openweathermap.org/data/2.5/air_pollution?lat='
      + pt[0].toFixed(5) + '&lon=' + pt[1].toFixed(5) + '&appid=' + encodeURIComponent(appid));
    const d = await r.json();
    if(!d.list || !d.list.length) throw new Error(d.message || 'OpenWeather error');
    const it = d.list[0], c = it.components || {};
    const stamp = it.dt ? new Date(it.dt*1000).toLocaleString('sv-SE', {timeZone:'Asia/Jakarta'})
      .replace(' ', 'T').slice(0, 16) : null;
    return {current:{pm2_5:c.pm2_5, pm10:c.pm10, nitrogen_dioxide:c.no2,
      sulphur_dioxide:c.so2, carbon_monoxide:c.co, ozone:c.o3, time:stamp}};
  });
  return map.map(i => cells[i] || {current:{}});
}

async function buildDashboardPayload(force){
  const baked = await _fetchJson(SB_STATIC + 'history.json');
  let readings = null;
  if(!force){
    const cached = sbLoadCache();
    if(cached) readings = cached.readings;
  }
  if(!readings){
    try{
      readings = await sbFetchLive(baked.points);
      sbSaveCache({t: Date.now(), readings: readings});
    }catch(e){
      console.warn('Live fetch failed, using baked snapshot:', e.message);
      readings = baked.baked_readings;
    }
  }
  const keyed = {};
  baked.keymap.forEach((key, i) => { keyed[key] = readings[i]; });
  return sbAssemble(baked, keyed);
}
"""


def build(out_dir: str) -> None:
    print("· building live payload (this also warms the backend cache)")
    payload = backend.build_payload(force=True)

    os.makedirs(out_dir, exist_ok=True)
    os.makedirs(os.path.join(out_dir, "data"), exist_ok=True)

    # ---- geometry ----
    with open(os.path.join(ROOT, "static", "data", "diy.json")) as fh:
        geometry = json.load(fh)
    with open(os.path.join(out_dir, "data", "geometry.json"), "w") as fh:
        json.dump(geometry, fh, separators=(",", ":"))

    # ---- campus geometry (building-level UGM map) ----
    # Shipped even though the local sensor source cannot run without the Flask
    # backend: the file is what the map reads when the dashboard is served by
    # the server, and leaving it out made every static deployment log a 404.
    campus_src = os.path.join(ROOT, "static", "data", "campus.json")
    if os.path.exists(campus_src):
        with open(campus_src) as fh:
            campus = json.load(fh)
        with open(os.path.join(out_dir, "data", "campus.json"), "w") as fh:
            json.dump(campus, fh, separators=(",", ":"))

    # ---- history / forecast bundle + the point list for live polling ----
    points, keymap = [], []
    for k in backend.KECAMATAN:
        points.append([k["lat"], k["lon"]]); keymap.append(f"kec:{k['id']}")
    for k in backend.KABUPATEN:
        points.append([k["lat"], k["lon"]]); keymap.append(f"kab:{k['slug']}")

    baked_readings = []
    for key in keymap:
        if key.startswith("kec:"):
            row = next(r for r in payload["kecamatan"]
                       if r["id"] == key.split(":", 1)[1])
        else:
            row = next(r for r in payload["kabupaten"]
                       if r["slug"] == key.split(":", 1)[1])
        baked_readings.append({"current": {**row["pollutants"], "us_aqi": row["aqi"],
                                          "uv_index": row.get("uv_index"),
                                          "time": row.get("reading_time")},
                               # precomputed bases: the fallback path must not
                               # fall back to judging a single hour
                               "basis": {"standard": row["averaged_pollutants"],
                                         "raw_24h": row["raw_24h_pollutants"],
                                         "latest": row["pollutants"],
                                         "dropped": row["dropped_night_hours"]}})

    history, forecast = {}, {}
    for z in payload["zones"]:
        history[f"zone:{z['id']}"] = z["history"]
        forecast[f"zone:{z['id']}"] = z["forecast"]
    for k in payload["kabupaten"]:
        history[f"kab:{k['slug']}"] = k["history"]
        forecast[f"kab:{k['slug']}"] = k["forecast"]

    bundle = {
        "generated_at": payload["generated_at"],
        "source": payload["source"],
        "points": points,
        "keymap": keymap,
        "baked_readings": baked_readings,
        "history": history,
        "forecast": forecast,
        "forecast_placeholder": {"ok": False, "reason": "no baked forecast"},
        "history_placeholder": {"time": [], "us_aqi": [], "pm2_5": []},
        "kabupaten": [{k: r[k] for k in ("slug", "name", "kind", "capital", "code")}
                      for r in payload["kabupaten"]],
        "kecamatan": [{k: r[k] for k in ("id", "slug", "name", "kabupaten",
                                         "kab_code", "lat", "lon", "centroid")}
                      for r in payload["kecamatan"]],
    }
    with open(os.path.join(out_dir, "data", "history.json"), "w") as fh:
        json.dump(bundle, fh, separators=(",", ":"))

    # ---- index.html with the shim injected ----
    with open(TEMPLATE, encoding="utf-8") as fh:
        html = fh.read()

    # strip the Google Fonts tags (offline-friendly; system fonts take over)
    html = re.sub(r'\s*<link[^>]*fonts\.(googleapis|gstatic)\.com[^>]*>', "", html)

    # the app's load() now asks a single seam for data, so the static build only
    # has to provide that seam: no server, so the provider is called directly
    prefix = ("  if(window._staticFetch){\n"
              "    return window._staticFetch(source, srcKey(source), force);\n"
              "  }")
    if prefix in html:
        print("  (seam already present)")
    html = html.replace("  const r = await fetch('/static/data/diy.json');\n  if(!r.ok) throw new Error('geometry '+r.status);\n  S.geo = await r.json();",
                        "  S.geo = await window._fetchJson('data/geometry.json');")

    # the campus geometry ships as data/campus.json, not /static/data/campus.json
    html = html.replace("await fetch('/static/data/campus.json')",
                        "await fetch('data/campus.json')")
    # no server here, so the local-sensor entry in the source picker can only
    # fail. Do not offer it at all; the error path stays as a second guard.
    html = html.replace("""  'local': {needsKey:false, kind:'node',""",
                        """  '_local_offline': {needsKey:false, kind:'node',""")
    # and hide it from the picker: an underscored id is build-time scaffolding,
    # not a source a visitor can choose
    html = html.replace("host.innerHTML = Object.keys(SOURCES).map(id=>{",
                        "host.innerHTML = Object.keys(SOURCES).filter(id=>id[0] !== '_').map(id=>{")

    # the shim declares helpers that collide with the app's own (BANDS, CAT,
    # GUIDE...), so it runs inside its own scope and exports two functions
    # the shim namespaces all of its own identifiers with SB_, so it can be
    # injected as-is; only two entry points are exported to the page
    shim_body = ("(function(){\n" + API_SHIM +
                 "\nwindow.buildDashboardPayload = buildDashboardPayload;"
                 "\nwindow._staticFetch = buildDashboardPayloadForSource;"
                 "\nwindow._fetchJson = _fetchJson;"
                 "\n})();")
    static_flag = "<script>window._staticSource = true;</script>\n"
    shim_tag = static_flag + "<script>\n" + shim_body + "\n</script>\n<script>"
    html = html.replace("<script>\n/* ============================ palette & utils ============================ */",
                        shim_tag + "\n/* ============================ palette & utils ============================ */")

    # a visible note that this is the static edition
    html = html.replace('<div class="side-meta">Open-Meteo Air Quality API<br>US EPA AQI · informational only</div>',
                        '<div class="side-meta">Open-Meteo · AQICN · OpenWeather<br>US EPA AQI · informational only</div>')

    with open(os.path.join(out_dir, "index.html"), "w", encoding="utf-8") as fh:
        fh.write(html)

    # ---- static host niceties ----
    with open(os.path.join(out_dir, "404.html"), "w", encoding="utf-8") as fh:
        fh.write(html)
    with open(os.path.join(out_dir, ".nojekyll"), "w") as fh:
        fh.write("")
    with open(os.path.join(out_dir, "robots.txt"), "w") as fh:
        fh.write("User-agent: *\nAllow: /\n")

    total = sum(os.path.getsize(os.path.join(dp, f))
                for dp, _, fs in os.walk(out_dir) for f in fs)
    print(f"✓ static site written to {out_dir}")
    print(f"  index.html      {os.path.getsize(os.path.join(out_dir,'index.html'))/1024:.0f} KB")
    print(f"  data/history    {os.path.getsize(os.path.join(out_dir,'data','history.json'))/1024:.0f} KB")
    print(f"  data/geometry   {os.path.getsize(os.path.join(out_dir,'data','geometry.json'))/1024:.0f} KB")
    print(f"  total           {total/1024:.0f} KB")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(ROOT, "site"))
    args = ap.parse_args()
    build(args.out)
