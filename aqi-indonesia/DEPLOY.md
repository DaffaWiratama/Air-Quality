# Publishing Nafas DIY to the public

The dashboard now runs in **two build targets** from the same source:

| Target | Data freshness | Hosting | Cost |
|---|---|---|---|
| **Full app** (Flask + gunicorn) | live, cached 10 min server-side | any Python host / VPS / Docker | free tier available |
| **Static site** (`site/`) | live, re-fetched in the browser every 10 min | any static host / CDN | free |

Both look and behave the same. Pick based on whether you want a backend.

---

## Option A — Static site (recommended to start)

`python tools/build_static.py` writes a self-contained `site/` folder (~840 KB,
including the building-level campus map).
No Python, no server, no database, no secrets.

```bash
python tools/build_static.py        # -> site/
```

### What the static build cannot do

The **local sensor network** source needs the Flask backend: nodes POST readings
to `/api/ingest`, and the dashboard reads them back from SQLite. A static host
has no process to receive an HTTP POST, so that source is not offered in `site/`
— the picker shows only Open-Meteo, AQICN and OpenWeather. Everything else
(campus map geometry included) ships fine.

If you want the sensors visible to the public, deploy the Flask app as well
(Option B below) and keep the static build as the public, always-up mirror.

### Why this works without a backend
Open-Meteo's air quality API sends `access-control-allow-origin: *`, so the
browser can call it directly. The one thing a server was genuinely doing was
**caching** — so the expensive parts (7 days of hourly history and the 24-hour
forecast, per regency and per air zone) are baked into JSON at build time, and
only the small "current reading" call happens in the browser, throttled to once
per 10 minutes per visitor and stored in `localStorage`.

Measured in testing:

| Visit | Provider calls |
|---|---|
| First visit (cold) | 2 (batched) |
| Repeat visit within 10 min | **0** |
| Clicking Refresh | 2 (by design) |
| Provider down / offline | 0 — falls back to the baked snapshot, page still renders |

### Deploy it (pick one)

**Netlify** — two ways, both give `https://<name>.netlify.app`:

*Drag and drop (fastest, no build on their side):*
`python tools/build_static.py` locally, then drag the **`site/` folder** onto
<https://app.netlify.com/drop>. Note this uploads `site/` itself as the root,
which is exactly what you want — do not drag the repository root.

*Git-connected (rebuilds the baked history on every push):* `netlify.toml` is
already in the repo. Connect the repo, and Netlify runs
`pip install -r requirements.txt && python tools/build_static.py` and publishes
`site/`. Set the Python version there if it complains (the toml pins 3.12).

**Vercel**
```bash
npm i -g vercel
cd site && vercel --prod
```

**Cloudflare Pages** — dashboard → Pages → Upload assets → drop `site/`.

**GitHub Pages**
```bash
cd site
git init && git add -A && git commit -m "Nafas DIY"
git branch -M main
git remote add origin https://github.com/<you>/nafas-diy.git
git push -u origin main
# then: repo Settings -> Pages -> Source: main / root
```
`.nojekyll` is already included so the `data/` folder is served as-is.

**Firebase Hosting**
```bash
npm i -g firebase-tools && firebase login
firebase init hosting      # public dir: site
firebase deploy
```

### Keeping the data fresh
The page pulls live readings itself, so it never goes stale on its own. Two
optional extras:

- **Scheduled rebuild** (Netlify/Vercel/Cloudflare all support cron deploys) to
  refresh the baked forecast JSON, e.g. every 6 hours. Without it, the
  *forecast* is as old as the last build — current readings are still live.
- The baked snapshot is the offline fallback, so a stale build degrades
  gracefully rather than breaking.

---

## Option B — Full app (Flask + gunicorn)

Everything is already set up in the repo:

```
Procfile        web: gunicorn --bind 0.0.0.0:$PORT --workers 2 --threads 4 --timeout 120 app:app
render.yaml     one-click Render blueprint (free plan, health check at /healthz)
Dockerfile      production image, warms the cache at build time
requirements.txt
```

### Render (free tier, easiest)
1. Push this folder to GitHub.
2. Render → **New → Blueprint** → pick the repo (it reads `render.yaml`).
3. Deploy. You get `https://nafas-diy.onrender.com`.

> Free Render instances sleep after inactivity, so the first request after a nap
> takes ~30 s to wake. The cache warms on boot.

### Railway / Fly.io / Heroku
```bash
# Railway
npm i -g @railway/cli && railway login && railway up

# Fly.io
fly launch --dockerfile Dockerfile
fly deploy

# Heroku
heroku create nafas-diy && git push heroku main
```

### Your own VPS (nginx + systemd)
```bash
# on the server
git clone <your-repo> /srv/nafas && cd /srv/nafas
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

sudo tee /etc/systemd/system/nafas.service <<'EOF'
[Unit]
Description=Nafas DIY
After=network.target

[Service]
WorkingDirectory=/srv/nafas
Environment=PORT=8000
ExecStart=/srv/nafas/.venv/bin/gunicorn --bind 127.0.0.1:8000 \
  --workers 2 --threads 4 --timeout 120 app:app
Restart=always

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl enable --now nafas
```

nginx + free TLS:
```nginx
server {
  server_name nafas.example.com;

  location / {
    proxy_pass http://127.0.0.1:8000;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
  }
  location /static/ {
    alias /srv/nafas/static/;
    expires 7d;
  }
  location /api/ {
    proxy_pass http://127.0.0.1:8000;
    add_header Cache-Control "public, max-age=60";
  }
}
```
```bash
sudo certbot --nginx -d nafas.example.com
```

### Docker anywhere
```bash
docker build -t nafas-diy .
docker run -p 8000:8000 nafas-diy
```

---

## Which should you choose?

**Static** if you want it public today, free, and with nothing to maintain. It
handles traffic spikes trivially because it's just files on a CDN.

**Full app** if you plan to add anything that needs a secret or a database —
e.g. ground-sensor API keys, user accounts, email alerts when AQI crosses a
threshold, or your own higher-resolution data source. The provider key would
have to stay server-side, which a static site cannot do.

---

## Before you share the link

- **Attribution.** Open-Meteo data is CC-BY 4.0 and boundaries are CC BY 3.0 IGO
  (geoBoundaries/BPS). Both are credited in the footer and README — keep them.
- **Add the disclaimer.** The health meter is informational, not medical advice.
  It's already in the sidebar footer; keep it if you re-theme.
- **Rate limits.** Open-Meteo's free tier is for non-commercial use and asks for
  reasonable volume (roughly <10k requests/day). The 10-minute client cache keeps
  a typical audience far below that. If you expect heavy traffic or commercial
  use, get a paid plan — it also unlocks a higher-resolution forecast.
- **Custom domain.** All the hosts above let you attach one for free; add the
  DNS records they show you and enable their automatic HTTPS.
- **Honest framing.** The resolution card ("~0.3° blocks, 5 air zones for 78
  kecamatan") is there on purpose. Leaving it in is what makes the dashboard
  trustworthy rather than misleading.
