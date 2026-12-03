# Prototype plan — 18-node air-quality network at UGM

This is the build sheet for putting your own sensors on the dashboard: what to
buy, how to wire it, where to put it, how it reaches the server, and what the
numbers will and will not mean.

Nothing here needs to be done in order except §1 → §3 (you need a server before a
node can post to it). §4 and §5 can run in parallel.

---

## 0. What you are building

```
   FMIPA ring (5)          UGM ring (8)            kecamatan ring (5)
   30-80 m apart           300-900 m apart         1-9 km apart
        │                       │                        │
        └───────────── WiFi ────┴────────────────────────┘
                                │
                    POST /api/ingest   (JSON, 2 min)
                                ▼
                    ┌───────────────────────┐
                    │ Oracle VPS            │
                    │  Flask + gunicorn     │
                    │  SQLite (30 days)     │
                    │  IDW interpolation    │
                    └───────────────────────┘
                                │
                        https://your-host/
```

20 nodes, three rings, one map. The rings exist because they answer different
questions: 5 nodes in FMIPA show a *gradient* across one faculty, 10 nodes across
UGM show the *campus* pattern, and 5 nodes in the surrounding desa (Sinduadi,
Catur Tunggal, Terban, Karangwaru) show how the campus compares with the streets
around it. The map itself is building-level: OpenStreetMap footprints, roads, the
UGM outline, and dashed lines between villages only.

### The 20 nodes, in the current plan

| Ring | Count | Where | Spacing |
|---|---|---|---|
| FMIPA UGM | 5 | Gedung Fisika rooftop, Gedung Kuliah S1 ground, Masjid Baitul Ilmi, Jalan Teknika Utara kerbside, north open ground | 60–200 m |
| Across UGM | 10 | one per faculty: Teknik, Kedokteran, Filsafat, Geografi, Biologi, Teknologi Pertanian, Peternakan, Kedokteran Hewan, Hukum, FEB/Fisipol | 0.14 km median |
| Surrounding desa | 5 | Sinduadi ×2, Catur Tunggal, Terban, Karangwaru | 1.1 km median |

Bener and Kotabaru are also neighbouring desa at kecamatan scale, but their
land never comes within 400 m of the campus fence, so they get no node.

The 5 FMIPA nodes are 60–200 m apart, which is 25–90 px at whole-campus scale:
their labels overlap until you zoom. Scroll to zoom and drag to pan — the map
keeps each dot on its own building rather than nudging dots apart for legibility.

`python3 tools/seed_nodes.py` prints one token per node **once**. Only the hash
is stored; the plaintext token goes into that node's firmware. A copy of the
current set is in `data/node_tokens.json` (development only — do not commit).

---

## 1. Shopping list

| Item | Qty | Notes | Est. cost (IDR) |
|---|---|---|---|
| ESP32 DevKit v1 (30-pin) | 20 + 2 spare | 2 spares: you will kill one | 60k each |
| PMS5003 (with cable) | 20 | the only real particulate sensor here | 320k each |
| MQ-135 module | 20 | gas proxy only — see §6 | 25k each |
| DHT11 module | 20 | temp + humidity | 15k each |
| 5 V / 1 A adapter + USB cable | 18 | **do not use a 500 mA charger** | 35k each |
| Enclosure, IP54, ~120×80×55 mm | 18 | needs a vent for the PMS fan | 45k each |
| 10 kΩ resistor | 18 | DHT pull-up | negligible |
| Cable, headers, zip ties | — | | ~200k total |

Rough total: **≈ 9–10 million IDR**. The PMS5003 dominates; if the budget is
tight, buy 6 first (one full FMIPA ring plus one in each other ring) and prove
the pipeline before buying the rest.

**What you should not buy.** A "CCS811" or "SGP30" VOC sensor is sometimes
suggested as a cheap alternative to the MQ-135. Both report an "eCO2"/"TVOC"
number derived from a proprietary algorithm and neither is a measurement of any
specific gas. They are not better than the MQ-135, just differently opaque.
A BME280 (temp/RH/pressure) *is* worth it as a DHT11 replacement — the DHT11 is
±2 °C / ±5 % RH, which is coarse enough to matter visually next to the humidity
correction.

---

## 2. Wiring (per node)

```
        ┌──────────── ESP32 DevKit ────────────┐
   5V ──┤ VIN                            GPIO16├── PMS5003 TX
  GND ──┤ GND                            GPIO17├── PMS5003 RX
        │                                GPIO34├── MQ-135 AO
        │                             GPIO4 ────┤── DHT11 DATA (+10k to 3V3)
   3V3 ─┤ 3V3                                    │
        └────────────────────────────────────────┘
```

Three wiring mistakes account for almost every dead node:

1. **PMS5003 on 3.3 V.** It browns out and the fan stalls. It needs 5 V.
2. **MQ-135 on an ADC2 pin** (GPIO 0/2/4/5/12-15/25-27). ADC2 is unavailable
   while WiFi is on, so you get either 0 or noise. GPIO 34/35/36/39 are the
   safe input-only ADC1 pins.
3. **A weak power supply.** WiFi transmit draws ~240 mA spikes; with the MQ-135
   heater (150 mA) and the PMS fan, a 500 mA charger resets the board. This looks
   like a software crash and is not.

Full pin table and the sketch are in `firmware/nafas_node/README.md`.

---

## 3. Server on Oracle Cloud free tier

The Always Free tier gives an Ampere A1 ARM instance (up to 4 cores / 24 GB) that
is far more than this needs. One small instance runs it comfortably.

### 3.1 Create the instance

1. Oracle Cloud → Compute → Instances → **Create instance**.
2. Image: **Ubuntu 22.04** (ARM shape) — the packages below all exist on arm64.
3. Shape: **VM.Standard.A1.Flex**, 1 OCPU / 6 GB is plenty.
4. **Save the SSH private key** it offers you. There is no password login.
5. Networking → your VCN → Security List → add ingress rules:

   | Source | Protocol | Port | Why |
   |---|---|---|---|
   | 0.0.0.0/0 | TCP | 80 | HTTP (redirects to HTTPS) |
   | 0.0.0.0/0 | TCP | 443 | HTTPS for browsers |
   | 0.0.0.0/0 | TCP | 8000 | **only while testing** — close it after |

   Also open 8000 in the instance firewall, which is separate:
   ```bash
   sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 8000 -j ACCEPT
   sudo netfilter-persistent save
   ```

### 3.2 Install

```bash
sudo apt update && sudo apt install -y python3-venv python3-pip nginx git \
                                     certbot python3-certbot-nginx sqlite3

git clone <your-repo> nafas && cd nafas/aqi-indonesia
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt

# register the 20 nodes -- this prints their tokens ONCE
python3 tools/seed_nodes.py | tee ~/node-tokens.txt
chmod 600 ~/node-tokens.txt

# a real secret, and a database outside the repo directory
export NAFAS_DB=/var/lib/nafas/nafas.db
sudo mkdir -p /var/lib/nafas && sudo chown $USER /var/lib/nafas
```

### 3.3 Run it under systemd

`/etc/systemd/system/nafas.service`:

```ini
[Unit]
Description=Nafas air-quality dashboard
After=network.target

[Service]
User=ubuntu
WorkingDirectory=/home/ubuntu/nafas/aqi-indonesia
Environment=NAFAS_DB=/var/lib/nafas/nafas.db
Environment=AQI_SOURCE=local
ExecStart=/home/ubuntu/nafas/aqi-indonesia/.venv/bin/gunicorn \
          -w 2 -b 127.0.0.1:8000 --timeout 120 app:app
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now nafas
curl -s localhost:8000/api/ingest/selftest     # should list 20 node ids
```

### 3.4 Put HTTPS in front

```bash
sudo tee /etc/nginx/sites-available/nafas >/dev/null <<'EOF'
server {
    listen 80;
    server_name your-domain.example;
    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
EOF
sudo ln -s /etc/nginx/sites-available/nafas /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d your-domain.example
```

Point a DNS A record at the instance's public IP first. After certbot succeeds,
**close port 8000 in the Oracle security list** — nothing should reach the app
except through nginx.

### 3.5 Nightly prune

The 30-day retention is enforced by a function, not a schedule:

```bash
echo '0 4 * * * cd /home/ubuntu/nafas/aqi-indonesia && \
  .venv/bin/python -c "import local_store; print(local_store.prune())" \
  >> /var/log/nafas-prune.log 2>&1' | crontab -
```

### 3.6 First test, before any hardware exists

```bash
# 1. does the endpoint accept a reading?
TOKEN=$(grep fmipa-01 ~/node-tokens.txt | awk '{print $2}')
curl -sX POST http://localhost:8000/api/ingest \
  -H 'Content-Type: application/json' \
  -H "X-Node-Id: fmipa-01" -H "X-Node-Token: $TOKEN" \
  -d '{"pm2_5":12.4,"pm10":19.8,"temp_c":27.6,"rh_pct":64,"mq135_raw":298}'
# expect {"ok":true,...}

# 2. does the dashboard see it?
curl -s 'http://localhost:8000/api/dashboard?source=local&refresh=1' | \
  python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["network"])'

# 3. want 24 h of fake history to look at the chart?
python3 tools/simulate_nodes.py --hours 24 --step 5
```

---

## 4. Where the nodes go

Coordinates are in `local_nodes.py` and are already in the database. They are
deployment *targets* from OpenStreetMap building outlines, not survey points —
set the real position from a phone GPS on the roof and update the row:

```bash
sqlite3 /var/lib/nafas/nafas.db \
  "UPDATE nodes SET lat=-7.76704, lon=110.37563 WHERE node_id='fmipa-01';"
```

### FMIPA ring (5, 30–80 m apart)

| Node | Position | What it is for |
|---|---|---|
| fmipa-01 | Gedung Fisika **rooftop** | background reference, above the road dust |
| fmipa-02 | Gedung Kuliah S1, **ground 1.5 m** | the air students breathe; partner to 01 |
| fmipa-03 | Masjid Baitul Ilmi veranda | sheltered, survives rain, mid-faculty |
| fmipa-04 | **Jalan Kaliurang gate, kerbside** | the traffic signal — this one is meant to be worse |
| fmipa-05 | north open field | the clean end of the gradient |

The interesting number this ring produces is **fmipa-04 − fmipa-01**. That
difference, from your own instruments 80 m apart, is the whole argument for
having built it. It is also the number to sanity-check first: if the gap is 0,
something is wrong (both sensors in the same box, or the gate node is not where
you think).

### UGM ring (8, 300–900 m apart)

Perpustakaan Pusat (roof), Fakultas Hukum, Kantor Pusat/Balairung (roof),
Boulevard kerbside, Fakultas Teknik, FK/RSUP (generators + ambulances),
sports facilities (open field), eastern edge at Jalan Timoho.

Boulevard and FK/RSUP are the expected hotspots; the library roof and the sports
field are the expected clean pair. If they are not, check the calibration before
the physics.

### Kecamatan ring (5, 1–9 km)

Depok (Kaliurang km 5, commercial strip), Gondokusuman (Cik Di Tiro, dense city
traffic), Jetis (Godean arterial), Tegalrejo (Kyai Mojo, far west), Ngaglik
(Kaliurang km 9, rural-adjacent control).

Ngaglik is 9 km out and is deliberately the edge of what the interpolation can
claim. On the map it will be marked as a "nearest" reading, not an interpolated
one, because at that distance the honest answer is "this is the Ngaglik node".

### Mounting rules

* **2.5 m** for ground nodes, above head height, away from walls that trap air.
* The PMS5003 inlet must be **horizontal and sheltered from rain** but open to
  air. A fully sealed box reads the air inside the box.
* Keep the MQ-135 away from the ESP32's regulator — the heater warms it and the
  board warms the sensor.
* Face the intake away from direct afternoon sun; solar heating of the enclosure
  shows up as a false afternoon peak.
* Secure the cable gland: water enters at the cable, not the lid.

---

## 5. Bring-up order (do not skip to the end)

1. **One node on the bench.** Flash it, watch the serial log, confirm
   `[post] 200`. This proves wiring + network + token together.
2. **Run that node outdoors for 48 h.** This is the MQ-135 burn-in. During this
   time PM2.5 is already valid; the gas channel is not. Note the settled
   `mq135_raw` in clean air and update the baseline:
   `UPDATE nodes SET baseline_mq=<value> WHERE node_id='fmipa-01';`
3. **Deploy the FMIPA ring.** Five nodes, one building at a time, checking each
   appears on the map as `live`.
4. **Compare the three metrics you can trust**: PM2.5, temp, RH. If two nodes
   side by side differ by more than ~20 %, suspect the enclosure, not the city.
5. **Expand to UGM, then kecamatan.** By then the pipeline is boring, which is
   what you want.

---

## 6. What the numbers mean (and what they do not)

| Channel | Real measurement? | Use it for |
|---|---|---|
| PMS5003 PM1.0/2.5/10 | yes, laser scattering | the AQI, the map, the gradients |
| DHT11 temp/RH | yes, ±2 °C / ±5 % | the humidity correction, comfort context |
| MQ-135 raw | no — one resistance, many gases | a *relative* "something changed" signal only |

**The MQ-135 never enters the AQI.** The server converts it to
`raw / clean_air_baseline` and stops there. Presenting it as CO₂ ppm or as µg/m³
of anything would be inventing a number the sensor cannot deliver.

**PM2.5 from a PMS5003 is not a reference measurement.** Laser scattering counts
particles and converts by an assumed density; it reads high in humid air (the
server de-humidifies using the DHT11 reading), and it is not the same physical
quantity a regulatory beta-attenuation monitor reports. Compare your nodes to
*each other* and to their own history. When you put your network next to
Open-Meteo or AQICN, expect differences of a factor of 2–3 and do not treat that
as a fault in your hardware — the province-scale model and a 1.6 km² sensor
network are simply not measuring the same thing.

**A map cell between nodes is an interpolation.** The app reports, for every
kecamatan row, how many nodes produced it and how far the nearest one is. Beyond
1.5 km a cell is drawn from the nearest single node and labelled that way. This
is why the map zoomed from the province to the campus: at province scale, 18
nodes in a 12 km box would be one pixel pretending to be DIY.

---

## 7. Cost and effort, honestly

| Stage | Calendar time | Active work |
|---|---|---|
| Server up, one node posting | 1 weekend | ~4 h |
| All 20 nodes built + flashed | 2 weekends | ~18 h of soldering |
| MQ-135 burn-in | 2 days (unattended) | 0 |
| Deployment on roofs (needs permission) | 1–3 weeks | depends on FMIPA/UGM |
| Useful data set | 30 days after deployment | 0 |

The calendar time is dominated by **permissions**, not hardware. Start the
roof-access conversation before you order the second batch of sensors.
