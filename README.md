# CRM Lead Dashboard — Vercel deployment

This is the **Vercel-specific copy** of the CRM Lead Dashboard. It's
identical to the main project (`../Dashboards`, deployed to Render) except
for its deployment config and one mandatory extra setup step: **Upstash
Redis**. Read the next section before deploying — skipping it reproduces a
bug that happened in practice on an earlier deploy.

A server-rendered lead dashboard for a CRM, built entirely in Flask. **No
JavaScript** — every filter, sort, page and chart is plain HTML/CSS driven by
query-string links and forms, rendered by Jinja on the server.

## Why Upstash Redis is required here

The CRM's `/v2/lead/list` endpoint is **read-only** (this app never creates,
updates, or deletes anything in the CRM) and is aggressively rate limited:
`perPage` is capped at 100, and the API allows roughly **one request every 5
minutes** before returning `401 API access limit reached`. So leads are
fetched **one page at a time** and cached — every filter, sort, search and
page view is served from that cache with **zero CRM calls**; the CRM is
only ever contacted when you click **Refresh** or **Load next 100**.

Vercel runs Flask as **stateless serverless functions**: any request can
land on a fresh, memory-less instance with a **read-only filesystem**. A
plain local cache file can't survive between requests there, so each fresh
instance would otherwise silently re-fetch page 1 from scratch and exhaust
the CRM's 5-minute quota almost immediately — this happened for real on an
earlier deploy, where the dashboard dropped to **"0 records."**

The fix: `app.py` persists the cache to **Upstash Redis** (a free,
REST-reachable Redis) whenever `UPSTASH_REDIS_REST_URL` /
`UPSTASH_REDIS_REST_TOKEN` are set, so every serverless instance reads and
writes the same durable cache instead of each one starting from zero. On
this deployment, **those two env vars are not optional** — without them
you will hit the same "0 records" failure again.

## Features

- Two-way sidebar filtering (Stage, Industry, Source, Owner, Company Type,
  Record Type, City, State, Country) — each dropdown's counts update to
  reflect every *other* active filter, and multi-select is OR within a
  field, AND across fields.
- Global search, date-range presets, sortable/paginated results table.
- KPI tiles, a stage-breakdown donut, a monthly enquiry trend, and six
  category bar charts — every chart bar and legend entry is itself a filter
  link.
- Colors use a validated categorical palette: each chart card gets one
  fixed, distinct hue rather than a rainbow of per-bar colors, so the
  encoding stays honest and colorblind-safe.

## Setup

```bash
python -m venv venv
venv\Scripts\activate          # Windows
# source venv/bin/activate     # macOS/Linux

pip install -r requirements.txt

copy .env.example .env         # Windows
# cp .env.example .env         # macOS/Linux
# then edit .env: set CRM_API_TOKEN, UPSTASH_REDIS_REST_URL, UPSTASH_REDIS_REST_TOKEN
```

Locally you can leave the Upstash vars blank — the app falls back to a
local JSON file for local dev — but fill them in before deploying to
Vercel, per the section above.

## Deploying to Vercel

1. Create a free Redis database at [upstash.com](https://upstash.com).
2. On that database's page, copy the **REST API** URL and token (not the
   plain `redis://` connection string — the REST ones, which look like
   `https://xxxx.upstash.io` plus a long token).
3. Push this folder to its own GitHub repo (or import it directly with the
   Vercel CLI).
4. In your Vercel project → **Settings → Environment Variables**, add:
   - `CRM_API_TOKEN` — your real CRM token
   - `UPSTASH_REDIS_REST_URL`
   - `UPSTASH_REDIS_REST_TOKEN`
5. Deploy. `vercel.json` already routes everything to `app.py` via
   `@vercel/python`. The first request reads one page from the CRM and
   writes it to Redis; every later request, on any instance, reads Redis
   first and only calls the CRM again when you click Refresh / Load next
   100.

## Run locally

```bash
python app.py
```

Visit `http://127.0.0.1:5000`.

## Project layout

```
app.py              Flask app: CRM fetch/cache, filtering, aggregation, routes
templates/
  dashboard.html     The entire UI (Jinja, no JS)
static/
  style.css          All styling, including generated bar-width/color utility classes
requirements.txt
vercel.json          Vercel build/routing config (@vercel/python)
.env.example         Template for CRM_API_TOKEN + required Upstash Redis vars
leads_cache.json      Local-dev-only cache (gitignored, created on first run;
                       unused once Upstash env vars are set)
```

## Routes

| Route | Behavior |
|---|---|
| `GET /` | Dashboard. Query params: `q`, `period`, per-field filters (`industry`, `source`, `owner`, `city`, `state`, `country`, `progress`, `company_type`, `customer`), `sort`, `dir`, `ps`, `page`. |
| `GET /refresh` | Re-reads the newest CRM page and merges it into the cache, then redirects back. |
| `GET /load-more` | Reads the next older CRM page and merges it into the cache, then redirects back. |

## Notes

- `leads_cache.json` holds real lead data (names, phone numbers, emails,
  addresses) read from the CRM — it's gitignored and should never be
  committed.
- `.env` holds real secrets (CRM token, Upstash credentials) — gitignored
  as well. Use `.env.example` as the template.
- This folder has no git history of its own yet — it was copied fresh from
  `../Dashboards`. Run `git init` here (or push to a new repo) whenever
  you're ready.
