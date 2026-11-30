# Apple Health MCP

A self-hosted pipeline that pushes Apple Health data from your iPhone to a VPS
and serves it to [Claude](https://claude.ai) (or any MCP client) over a remote
[Model Context Protocol](https://modelcontextprotocol.io/) server.

```
iPhone (Health Auto Export, Premium)
        │  HTTPS POST · "Since Last Sync"
        │  metrics → CSV          workouts → JSON
        ▼                         ▼
https://health.example.com/ingest  ·  /ingest/workouts      (FastAPI)
        │  writes /opt/health/data/health_*.csv · workouts_*.json
        ▼
https://mcp.example.com/mcp/<TOKEN>        (FastMCP, Streamable HTTP)
        │
        ▼
Claude (web · Desktop · iOS)
```

Once deployed, Claude can answer questions like *"how did my HRV trend last
week?"* or *"summarize my sleep over the past 14 days"* against your real
Apple Health data — without uploading anything to a third-party service.

---

## Features

Seventeen MCP tools — five return compact JSON daily records, one returns
workout sessions with heart-rate zones, three read your Hevy strength log, two
read/write a persisted daily HEALTH REPORT, and six raw tools remain as the
escape hatch.

**Structured (one record per day per domain, JSON):**

| Tool | Description | Default window |
| --- | --- | --- |
| `get_daily_sleep` | Sleep stages + wrist temperature, one record per night. | 14 days |
| `get_daily_fitness` | Steps, distance, energy, exercise/stand time, flights, walking speed, walking HR, VO2 max — aggregated per day. | 14 days |
| `get_daily_vitals` | Heart-rate min/max/avg, resting HR, HRV, respiratory rate, blood-oxygen — aggregated per day — plus an overnight CGM glucose profile (mean/min/max, % time in 3.9–7.8 mmol/L, sample count over 22:00–08:00, keyed to the wake date). | 14 days |
| `get_daily_nutrition` | Food-log totals per day (dietary energy, carbs, protein, fat, fiber, sugar, caffeine, water, alcohol) plus meal timing (`meals_logged`, `first_meal_time`, `last_meal_time`, `last_meal_kj`) so a late meal can be paired with the following night's glucose profile. Days with no log are omitted. | 14 days |
| `get_baselines` | p10/p50/p90 + yesterday + 7d-vs-30d trend for every headline metric. | 30 days |

**Workout sessions — Apple Health (optional, needs the Workouts automation in step 5b):**

| Tool | Description | Default window |
| --- | --- | --- |
| `get_workouts` | One record per session (run, ride, walk, strength…): type, start/end, duration, active kcal, distance, avg/max HR, and minutes + % in HR zones computed from the per-minute HR samples, with `zone2_min` called out, plus `source` and `history_start` (oldest stored session — older sessions need a backfill, see step 5b). Zones are % of `MAX_HR` (default 186): Z1 50–60 %, **Z2 60–70 %**, Z3 70–80 %, Z4 80–90 %, Z5 ≥ 90 %; the response lists each zone's bpm range. `days=1` = today. | 14 calendar days |

**Strength training — Hevy (optional, read-only):**

Live calls to the [Hevy public API](https://api.hevyapp.com/docs) when
`HEVY_API_KEY` is set. The client only issues `GET` requests: nothing can be
created, edited or deleted in your Hevy account. Exercise templates (used to
map each exercise to its primary muscle group) are cached for 24 h, workout
lists for 2 min. Hevy reports times in UTC; they are shown in your local
zone, which follows your phone automatically (see `LOCAL_TZ` below).

| Tool | Description | Default window |
| --- | --- | --- |
| `get_hevy_workouts` | Every workout in full: date, title, start/end, duration, working sets, tonnage, and each exercise with primary muscle group, equipment and every set (`set_type` warmup/normal/failure/dropset, `weight_kg`, `reps`, `rpe`, `duration_s`, `distance_m`). If your Hevy unit is lbs, sets also carry `weight_lb` and tonnage `tonnage_lb`. `days=1` = today. | 7 calendar days |
| `get_hevy_volume` | Working sets (warm-ups and cardio excluded) per primary muscle group per ISO week, total tonnage, cardio minutes, and set-count change vs the previous week. | 4 ISO weeks |
| `get_hevy_prs` | Best estimated 1RM (Epley, working sets of 1–12 reps) per exercise, heaviest first, with the date and set that produced it, and change vs the preceding period of equal length. | 12 weeks |

**Daily HEALTH REPORT (read/write):**

| Tool | Description |
| --- | --- |
| `save_health_report` | Persist a markdown report at `<REPORTS_DIR>/<YYYY-MM-DD>.md`. Used by the scheduled report-generation routine. |
| `get_health_report` | Read a report by date, or — with no `date` arg — the most recent report within `max_age_days`. The Fitness Coach Agent uses this to fetch each morning's briefing. |

See [`routines/README.md`](routines/README.md) for how to set up the
scheduled remote agent that calls `save_health_report` every morning.

**Raw / escape hatch:**

| Tool | Description | Default window |
| --- | --- | --- |
| `list_metrics` | Lists every health metric with at least one data point. | n/a |
| `get_latest` | Most recent non-empty snapshot across all metrics. | n/a |
| `get_metric` | Time series for a single metric. | 30 days |
| `get_summary` | avg/min/max/last for the headline metrics. | 7 days |
| `get_sleep` | Raw sleep + wrist-temp rows. | 14 days |
| `get_fitness` | Raw fitness + HR rows. | 14 days |

The CSV exports are daily aggregates with 100+ columns, so any of those
columns can be queried via `get_metric` even if no dedicated tool wraps them.

---

## Repository layout

```
apple-health-mcp/
├── ingest/main.py             FastAPI ingest service (port 8001)
├── mcp/server.py              FastMCP MCP server     (port 8002)
├── mcp/hevy.py                Read-only Hevy API client + volume / e1RM math
├── mcp/hae_workouts.py        Workout-session loader + HR-zone math
├── requirements.txt           Pinned Python dependencies
├── .env.example               Template for the shared secret + data + reports paths
├── deploy/
│   ├── nginx/
│   │   ├── ingest.example.conf   Reverse-proxy template for /ingest
│   │   └── mcp.example.conf      Reverse-proxy template for /mcp/<token>
│   └── supervisor/
│       ├── health-ingest.conf    process supervisor unit
│       └── health-mcp.conf       process supervisor unit
├── routines/
│   ├── health-report.prompt.md   Prompt source for the daily-report routine
│   └── README.md                 How to schedule the routine via /schedule
└── tests/
    ├── test_loader.py
    ├── test_smart_tools.py
    ├── test_report_tools.py
    ├── test_hevy.py           (Hevy API mocked with fixture JSON)
    ├── test_workouts.py       (HAE Workouts JSON fixtures, zone math)
    └── test_ingest.py
```

Both Python services share a single virtualenv in production; the file layout
on disk just mirrors the directories above.

---

## Prerequisites

- A VPS with a public IP, root or sudo access, Python 3.12+ available.
- A domain with two A records: one for the ingest endpoint, one for the MCP
  endpoint (e.g. `health.example.com`, `mcp.example.com`).
- TLS certificates for both subdomains (Let's Encrypt via `certbot` or your
  control panel works fine).
- An iPhone running the **[Health Auto Export][hae]** app, **Premium** tier
  (Premium is required for unattended REST API uploads).
- A [Claude](https://claude.ai) account on a plan that supports custom
  connectors (paid plans).

[hae]: https://apps.apple.com/app/id1115567069

---

## Quick start

The reference deployment uses Ubuntu 22.04 with [aaPanel] for Nginx + Supervisor.
Adapt freely if you prefer plain `systemd` and hand-rolled Nginx.

[aaPanel]: https://www.aapanel.com/

### 1. Lay out files on the VPS

```bash
sudo mkdir -p /opt/health/{data,ingest,mcp,reports}
sudo chown -R www:www /opt/health   # match the user your supervisor unit runs as

# Copy the source files
sudo cp ingest/main.py  /opt/health/ingest/main.py
sudo cp mcp/server.py mcp/hevy.py mcp/hae_workouts.py /opt/health/mcp/

# Create the shared .env (chmod 600 — it holds the bearer token)
sudo cp .env.example /opt/health/.env
sudo chmod 600 /opt/health/.env
sudo chown www:www  /opt/health/.env
```

Edit `/opt/health/.env` and put in a real token:

```bash
# Generate a 64-char hex token
openssl rand -hex 32
```

### 2. Create the shared virtualenv

```bash
sudo -u www python3.12 -m venv /opt/health/ingest/venv
sudo -u www /opt/health/ingest/venv/bin/pip install -r requirements.txt

# Both services share one venv
sudo ln -s /opt/health/ingest/venv /opt/health/mcp/venv
```

### 3. Configure Supervisor

Copy the unit files and reload:

```bash
sudo cp deploy/supervisor/health-ingest.conf /etc/supervisor/conf.d/
sudo cp deploy/supervisor/health-mcp.conf    /etc/supervisor/conf.d/
sudo supervisorctl reread
sudo supervisorctl update
sudo supervisorctl status
```

> **aaPanel users:** the bundled Supervisor binary lives at
> `/www/server/panel/pyenv/bin/supervisorctl` rather than the system path.

Both processes should be in `RUNNING` state and the logs under
`/opt/health/{ingest,mcp}/{access,error}.log` should be quiet.

### 4. Configure Nginx

Copy the templates, replace `example.com` with your actual hostnames, point
`ssl_certificate*` at your real cert files, then reload Nginx:

```bash
sudo cp deploy/nginx/ingest.example.conf /etc/nginx/sites-enabled/health.example.com.conf
sudo cp deploy/nginx/mcp.example.conf    /etc/nginx/sites-enabled/mcp.example.com.conf
# ...edit the two files...
sudo nginx -t && sudo nginx -s reload
```

> **HTTP/2 caveat:** keep the MCP server block on HTTP/1.1. The Streamable-HTTP
> handshake in `mcp` 1.27 returns *421 Misdirected Request* on some HTTP/2
> paths; running the MCP listener as plain `listen 443 ssl` (no `http2`) on
> its own subdomain is the simplest fix. The ingest listener can use HTTP/2
> normally.

Smoke-test:

```bash
curl https://health.example.com/health
# {"status":"ok"}

curl -X POST "https://mcp.example.com/mcp/$TOKEN" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","method":"tools/list","id":1}'
```

The second call should return a JSON list of all the tools.

### 5. iPhone — Health Auto Export

Open the app, go to **Automations**, and add a REST API automation:

| Field | Value |
| --- | --- |
| URL | `https://health.example.com/ingest` |
| HTTP method | `POST` |
| Authorization header | `Bearer <your token>` |
| Format | `CSV` |
| Date range | `Since Last Sync` |
| Sync cadence | `1 day` |
| Health metrics | `All Selected` |
| Summarize Data | `ON` |

Tap **Run Now** once to push your historical data. The first run can be a few
MB and may take a few seconds.

### 5b. iPhone — Workouts automation (optional, for `get_workouts`)

Workouts are a separate data type in Health Auto Export, so they need a second
REST API automation (**Automations → + → REST API**):

| Field | Value |
| --- | --- |
| URL | `https://health.example.com/ingest/workouts` |
| HTTP method | `POST` |
| Headers | `Authorization: Bearer <your token>` |
| Data Type | `Workouts` (all workout types selected) |
| Export Format | `JSON` |
| Export Version | `Version 2` |
| Include Workout Metrics | `ON`, Time Grouping `Minutes` |
| Include Route Data | `OFF` (routes are discarded anyway) |
| Date range | `Since Last Sync` |
| Sync cadence | as often as you like, e.g. every hour — a run then shows up within the hour |

Tap **Run Now**, then `ls /opt/health/data/workouts_*.json` on the server
should show a file. "Since Last Sync" only sends recent sessions; to load
older history, use the app's **Export Existing Data → Manual Upload** with this
automation and a start date (sessions are deduplicated, so overlaps are fine). Exports may overlap; sessions are deduplicated by workout
id. If the automation was accidentally pointed at `/ingest`, Workouts JSON is
recognised there too and stored the same way.

Set your maximum heart rate in `/opt/health/.env` (`MAX_HR=186` is the
default) and restart `health-mcp`. Max HR is the highest rate your heart
reaches at an all-out effort, and every zone is a percentage of it, so a
value that is too low pushes easy work into higher zones. The best source is
the highest *sustained* reading in your own data (several minutes at that
level, not a one-off spike); `220 − age` is only a rough population average.

### 6. Claude — add the connector

In Claude (web or iOS): **Settings → Connectors → Add custom connector**

| Field | Value |
| --- | --- |
| Name | `Apple Health MCP` |
| URL | `https://mcp.example.com/mcp/<your token>` |
| Authentication | None *(token is in the URL path)* |
| Transport | Streamable HTTP |

The connector should resolve and list all the tools.

### 7. Optional — Hevy strength training

1. In Hevy (Pro required) open **Settings → Developer** and create an API key.
2. Add it to `/opt/health/.env` (never commit it):

   ```bash
   HEVY_API_KEY=<your key>
   ```

   Timezone: with `LOCAL_TZ` unset, "today" and week boundaries follow the
   UTC offset of your most recent Apple Health workout, so they move with you
   when you travel (needs the Workouts automation from step 5b; otherwise the
   server's timezone is used). Set `LOCAL_TZ=<IANA zone>` only to pin one
   zone permanently.

3. Restart the MCP service: `sudo supervisorctl restart health-mcp`.

`list_metrics` then lists the three `get_hevy_*` tools under *Other sources*.
The key is only ever sent in the `api-key` header to `api.hevyapp.com`; it is
not logged and never appears in tool output or error messages.

---

## How the bits fit together

### Why a multipart envelope strip?

Health Auto Export sends CSV uploads as `multipart/form-data` with one part,
not as a raw body. The ingest service detects the `--Boundary…` prefix, slices
out the inner CSV, and writes only that to disk. See `ingest/main.py`.

### Why is the MCP server tolerant of multipart leftovers?

Older deployments that didn't strip the envelope produced CSV files starting
with `--Boundary…`. `mcp/server.py` defends against that case so historical
files keep working alongside newly cleaned ones. See `_read_csv_tolerant`.

### Why is the bearer token in the URL?

Claude's connector UI does not currently let you set custom HTTP headers, so
the only place to put a shared secret is the URL path. The MCP server reads
`HEALTH_TOKEN` and mounts the streamable endpoint at `/mcp/<TOKEN>`. Treat
that URL exactly like a password — anyone who has it can read your health
data. Rotate it by updating `/opt/health/.env`, restarting `health-mcp`, and
updating the URL in both Health Auto Export and the Claude connector.

---

## Troubleshooting

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| `401 Unauthorized` from `/ingest` | Header not `Bearer <token>` exactly. | Re-check the iPhone automation's Authorization header. |
| `421 Misdirected Request` from MCP | HTTP/2 enabled on the MCP vhost. | Remove `http2` from `listen 443 ssl` for the MCP server block. |
| `Missing column ... 'Date/Time'` | A CSV is wrapped in a multipart envelope. | Already handled by `_read_csv_tolerant`; if you see it, check the file is actually CSV-shaped. |
| Tools return *"No health data available yet."* | No CSVs in `DATA_DIR`. | Confirm Health Auto Export has run successfully. |
| `get_workouts` returns no sessions | No `workouts_*.json` in `DATA_DIR`. | Set up the Workouts automation (step 5b) and tap **Run Now**. |
| `zone2_min` is `null` for a session | The export had no `heartRateData` for it (e.g. logged without a watch). | Nothing to fix; avg/max HR still come from the session summary when present. |
| Connector shows zero tools | Server unreachable, wrong path, or DNS-rebinding rejection. | Check `error.log`; confirm `mcp.settings.transport_security.enable_dns_rebinding_protection = False`. |

Useful commands:

```bash
sudo supervisorctl status
sudo tail -50 /opt/health/mcp/error.log
sudo tail -50 /opt/health/ingest/error.log
ls -lh /opt/health/data/
```

---

## Roadmap

Things on the wishlist (PRs welcome):

- **Loader cache** so `load_all_csv` does not re-read every file on every tool
  call. Cache key on the directory's modification time.
- **Storage rollup** — append each ingested CSV into a single Parquet (or
  DuckDB) file and dedupe by `Date/Time` at write time.
- **More tools** — trends/regressions, period-over-period comparisons,
  anomaly detection, recovery score.
- **Health check** on the MCP server (`GET /healthz`) plus a freshness alert
  when no CSV has arrived in 48 hours.
- **Structured logging** for both services with a request id.

---

## Security notes

- `/opt/health/.env` is the only place the live token should ever appear; keep
  it `chmod 600` and owned by the service user.
- The bearer token doubles as the URL secret on the MCP side. Rotating it is a
  single-step operation: update the env file, restart `health-mcp`, update the
  iPhone automation and Claude connector.
- The ingest endpoint accepts HTTPS posts from anywhere; consider rate-limiting
  it (e.g. with `limit_req` in Nginx) if you expose the URL widely.
- This software does not implement consent management, audit logging, or HIPAA
  controls. Self-host responsibly; do not run it for anyone but yourself
  without first reading the `LICENSE` file.

---

## License

MIT — see [`LICENSE`](LICENSE).
