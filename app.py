"""
CRM Lead Dashboard — 100% server-rendered Flask (no JavaScript).

Read-only: the app only calls the CRM list endpoint to READ leads.
It never creates, updates or deletes anything in the CRM.

The CRM API is aggressively rate limited ("API access limit reached, try after
5 minute"), so leads are fetched once and cached. Every filter click is
served from that cache; only the explicit Refresh / Load next 100 buttons
re-contact the CRM.

The cache is persisted to Upstash Redis when UPSTASH_REDIS_REST_URL /
UPSTASH_REDIS_REST_TOKEN are set (required on Vercel and any other
serverless host, where each request can land on a fresh, memory-less
instance with a read-only filesystem), and falls back to a local JSON file
otherwise (fine for local dev / any host that runs one persistent process).
"""

import json
import os
import time
from datetime import datetime, timedelta
from urllib.parse import urlencode

import requests
from dotenv import load_dotenv
from flask import Flask, redirect, render_template, request, url_for

load_dotenv()

app = Flask(__name__)


@app.context_processor
def inject_asset_version():
    """Bust the browser's static-file cache whenever style.css changes on disk."""
    css_path = os.path.join(app.static_folder, "style.css")
    try:
        version = int(os.path.getmtime(css_path))
    except OSError:
        version = 0
    return {"asset_version": version}

# ---------------------------------------------------------------- CRM config
API_URL = "https://api.sales.orggencrm.com/v2/lead/list"
API_TOKEN = os.getenv("CRM_API_TOKEN")

# The CRM caps perPage at 100 and allows roughly one request every 5 minutes,
# so each refresh reads exactly one page and merges it into the cache.
PER_PAGE = 100
CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "leads_cache.json")

# ---------------------------------------------------------- persistent store
# On Vercel every request can land on a fresh, memory-less serverless
# instance with a read-only filesystem, so a local JSON file can't survive
# between requests there. Upstash Redis (a free, REST-reachable Redis) gives
# every instance the same shared, durable cache. Locally (no Upstash env
# vars set) we fall back to the plain JSON file — no Redis needed for dev.
UPSTASH_URL = os.getenv("UPSTASH_REDIS_REST_URL")
UPSTASH_TOKEN = os.getenv("UPSTASH_REDIS_REST_TOKEN")
USE_REDIS = bool(UPSTASH_URL and UPSTASH_TOKEN)
REDIS_CACHE_KEY = "crm_leads_cache"

print("Token loaded:", API_TOKEN is not None)
print("Cache store:", "Upstash Redis" if USE_REDIS else "local JSON file")


# ------------------------------------------------------------- API + caching
_CACHE = {"raw": None, "fetched_at": None, "error": None,
          "last_page": 0, "complete": False}


def _headers():
    return {
        "Authorization": f"Bearer {API_TOKEN}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def fetch_page(page):
    """Read ONE page of leads from the CRM. Returns (rows, error_message)."""
    payload = {
        "page": page,
        "perPage": PER_PAGE,
        "sorting": {"field": "enquiry_date", "order": -1},
    }
    try:
        resp = requests.post(API_URL, headers=_headers(), json=payload, timeout=90)
    except requests.RequestException as exc:
        return [], f"Network error while contacting CRM: {exc}"

    try:
        body = resp.json()
    except ValueError:
        return [], f"CRM returned a non-JSON response (HTTP {resp.status_code})."

    if isinstance(body, dict):                     # {"message": "..."} envelope
        return [], body.get("message") or f"CRM returned HTTP {resp.status_code}."
    if resp.status_code != 200:
        return [], f"CRM returned HTTP {resp.status_code}."

    return body, None


def merge_rows(existing, incoming):
    """Add newly read leads to the cache, refreshing any we already held."""
    by_id, order = {}, []
    for row in existing + incoming:
        key = row.get("id")
        if key is None:
            continue
        if key not in by_id:
            order.append(key)
        by_id[key] = row                           # later read wins
    return [by_id[k] for k in order]


def _cache_blob():
    return {
        "fetched_at": _CACHE["fetched_at"],
        "last_page": _CACHE["last_page"],
        "complete": _CACHE["complete"],
        "raw": _CACHE["raw"],
    }


def _save_to_redis(blob):
    try:
        resp = requests.post(
            f"{UPSTASH_URL}/set/{REDIS_CACHE_KEY}",
            headers={"Authorization": f"Bearer {UPSTASH_TOKEN}"},
            data=json.dumps(blob, ensure_ascii=False).encode("utf-8"),
            timeout=20,
        )
        if resp.status_code != 200:
            print("Could not write cache to Redis:", resp.status_code, resp.text[:200])
    except requests.RequestException as exc:
        print("Could not write cache to Redis:", exc)


def _load_from_redis():
    try:
        resp = requests.get(
            f"{UPSTASH_URL}/get/{REDIS_CACHE_KEY}",
            headers={"Authorization": f"Bearer {UPSTASH_TOKEN}"},
            timeout=20,
        )
        resp.raise_for_status()
        result = resp.json().get("result")
        if not result:
            return None
        return json.loads(result)
    except (requests.RequestException, ValueError) as exc:
        print("Could not read cache from Redis:", exc)
        return None


def _save_to_file(blob):
    try:
        with open(CACHE_FILE, "w", encoding="utf-8") as fh:
            json.dump(blob, fh, ensure_ascii=False)
    except OSError as exc:
        print("Could not write cache file:", exc)


def _load_from_file():
    if not os.path.exists(CACHE_FILE):
        return None
    try:
        with open(CACHE_FILE, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError) as exc:
        print("Could not read cache file:", exc)
        return None


def save_cache():
    """Persist the current cache so every future request (any instance) sees it."""
    blob = _cache_blob()
    _save_to_redis(blob) if USE_REDIS else _save_to_file(blob)


def load_cache():
    """Load a previously persisted cache into memory. Returns True if it had leads."""
    blob = _load_from_redis() if USE_REDIS else _load_from_file()
    if not blob:
        return False
    _CACHE["raw"] = blob.get("raw") or []
    _CACHE["fetched_at"] = blob.get("fetched_at")
    _CACHE["last_page"] = blob.get("last_page") or 0
    _CACHE["complete"] = blob.get("complete") or False
    return bool(_CACHE["raw"])


def read_page_into_cache(page):
    """Pull one page from the CRM and merge it into the cache."""
    rows, error = fetch_page(page)
    _CACHE["error"] = error
    if rows:
        _CACHE["raw"] = merge_rows(_CACHE["raw"] or [], rows)
        _CACHE["fetched_at"] = time.time()
        _CACHE["last_page"] = max(_CACHE["last_page"], page)
        _CACHE["complete"] = len(rows) < PER_PAGE
        save_cache()
    return rows, error


def get_raw_leads(force=False):
    """Cached leads. Only contacts the CRM when the cache is empty or forced."""
    if _CACHE["raw"] is None:
        load_cache()

    if force or not _CACHE["raw"]:
        read_page_into_cache(1 if force else max(1, _CACHE["last_page"] or 1))

    return _CACHE["raw"] or []


# ------------------------------------------------------------- normalisation
def label_of(value):
    """CRM returns many fields as {"id": .., "label": ..}."""
    if isinstance(value, dict):
        text = value.get("label")
    else:
        text = value
    if text is None:
        return None
    text = " ".join(str(text).split())
    return text or None


def parse_dt(value):
    if not value:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(str(value)[:19], fmt)
        except ValueError:
            continue
    return None


def full_name(lead):
    parts = [lead.get("firstname"), lead.get("middlename"), lead.get("lastname")]
    name = " ".join(" ".join(str(p).split()) for p in parts if p)
    return name or None


def normalise(lead):
    address = (lead.get("address") or [{}])[0] or {}

    owners = []
    for person in lead.get("responsible_person") or []:
        name = label_of(person)
        if name and name not in owners:
            owners.append(name)

    emails = [e for e in (lead.get("email") or []) if e]
    phones = []
    for ph in lead.get("phone") or []:
        if isinstance(ph, dict) and ph.get("phone"):
            phones.append(f"{ph.get('code') or ''} {ph['phone']}".strip())
        elif ph:
            phones.append(str(ph))

    products = [p for p in (label_of(x) for x in lead.get("interested_product") or []) if p]

    enquiry = parse_dt(lead.get("enquiry_date"))
    row = {
        "id": lead.get("id"),
        "name": full_name(lead) or "—",
        "company": label_of(lead.get("company_name")),
        "progress": label_of(lead.get("progress")) or "Not set",
        "industry": label_of(lead.get("industry")) or "Not set",
        "source": label_of(lead.get("source")) or "Not set",
        "company_type": label_of(lead.get("custom_3")) or "Not set",
        "lead_state": label_of(lead.get("lead_state")) or "Not set",
        "owners": owners or ["Unassigned"],
        "city": label_of(address.get("city")) or "Not set",
        "state": label_of(address.get("state")) or "Not set",
        "country": label_of(address.get("country")) or "Foreign",
        "street": address.get("street") or "",
        "pincode": address.get("pincode") or address.get("zip") or "",
        "email": emails[0] if emails else "",
        "phone": phones[0] if phones else "",
        "site": (lead.get("site") or [""])[0],
        "products": products,
        "customer": "Customer" if lead.get("customer") else "Lead",
        "lead_score": lead.get("lead_score") or 0,
        "enquiry_date": enquiry,
        "created_date": parse_dt(lead.get("created_date")),
        "last_call_date": parse_dt(lead.get("last_call_date")),
        "next_call_date": parse_dt(lead.get("next_call_date")),
        "next_meeting_date": parse_dt(lead.get("next_meeting_date")),
        "last_call_comment": lead.get("last_call_comment") or "",
        "description": lead.get("description") or "",
    }
    row["owner_label"] = ", ".join(row["owners"])
    row["month"] = enquiry.strftime("%b %Y") if enquiry else "Unknown"
    row["month_key"] = enquiry.strftime("%Y-%m") if enquiry else "0000-00"
    row["_search"] = " ".join(
        str(x).lower()
        for x in (row["name"], row["company"], row["email"], row["phone"],
                  row["city"], row["state"], row["source"], row["industry"],
                  row["owner_label"], row["id"], row["street"])
        if x
    )
    return row


def get_rows(force=False):
    return [normalise(lead) for lead in get_raw_leads(force=force)]


# ------------------------------------------------------------------ filters
# (query key, sidebar label, row attribute, searchable dropdown)
FILTERS = [
    ("progress",     "Stage",        "progress",     False),
    ("industry",     "Industry",     "industry",     True),
    ("source",       "Source",       "source",       True),
    ("owner",        "Owner",        "owners",       True),
    ("company_type", "Company Type", "company_type", False),
    ("customer",     "Record Type",  "customer",     False),
    ("city",         "City",         "city",         True),
    ("state",        "State",        "state",        True),
    ("country",      "Country",      "country",      False),
]
FIELD_ATTR = {key: attr for key, _, attr, _ in FILTERS}
MULTI_VALUE = {"owner"}          # a lead can have several owners

PERIODS = [
    ("all", "All time"),
    ("today", "Today"),
    ("7d", "Last 7 days"),
    ("30d", "Last 30 days"),
    ("mtd", "This month"),
]

SORTABLE = {
    "id": "id", "name": "name", "enquiry": "enquiry_date", "progress": "progress",
    "industry": "industry", "source": "source", "owner": "owner_label",
    "city": "city", "state": "state", "score": "lead_score",
    "meeting": "next_meeting_date", "type": "customer",
}


def row_values(row, key):
    """Every value of a row for a filter field (owners can hold several)."""
    attr = FIELD_ATTR[key]
    if key in MULTI_VALUE:
        return [v for v in row[attr] if v]
    value = row[attr]
    return [value] if value else []


def in_period(row, period):
    if period == "all" or not period:
        return True
    when = row["enquiry_date"] or row["created_date"]
    if not when:
        return False
    now = datetime.now()
    if period == "today":
        return when.date() == now.date()
    if period == "7d":
        return when >= now - timedelta(days=7)
    if period == "30d":
        return when >= now - timedelta(days=30)
    if period == "mtd":
        return when.year == now.year and when.month == now.month
    return True


def matches(row, selections, query, period, skip=None):
    """A row passes when it satisfies every active filter except `skip`.

    Skipping one field is what makes the filtering two-way: the option counts
    shown inside a dropdown are calculated with that field's own selection
    ignored, so the numbers describe what would happen if you picked them.
    """
    if query and query not in row["_search"]:
        return False
    if not in_period(row, period):
        return False
    for key, _, _, _ in FILTERS:
        if key == skip:
            continue
        chosen = selections.get(key)
        if not chosen:
            continue
        if not any(v in chosen for v in row_values(row, key)):
            return False
    return True


def counts_for(rows, key, selections, query, period):
    """value -> number of records available if that value were selected."""
    counts = {}
    for row in rows:
        if not matches(row, selections, query, period, skip=key):
            continue
        for value in row_values(row, key):
            counts[value] = counts.get(value, 0) + 1
    return counts


# ------------------------------------------------------------ url building
def build_url(base_args, **changes):
    args = {k: list(v) for k, v in base_args.items()}
    for key, value in changes.items():
        if value is None:
            args.pop(key, None)
        elif isinstance(value, (list, tuple)):
            if value:
                args[key] = list(value)
            else:
                args.pop(key, None)
        else:
            args[key] = [str(value)]
    pairs = [(k, v) for k, values in args.items() for v in values]
    query = urlencode(pairs)
    return f"{url_for('dashboard')}?{query}" if query else url_for("dashboard")


def toggle_url(base_args, key, value, open_key=None):
    current = list(base_args.get(key, []))
    if value in current:
        current.remove(value)
    else:
        current.append(value)
    return build_url(base_args, **{key: current, "open": open_key, "page": None})


# --------------------------------------------------------------- aggregation
def group_by(rows, key, limit=None, sort_by_count=True):
    buckets = {}
    for row in rows:
        for value in row_values(row, key) if key in FIELD_ATTR else [row[key]]:
            if not value:
                continue
            buckets[value] = buckets.get(value, 0) + 1
    items = [{"label": label, "count": count} for label, count in buckets.items()]
    if sort_by_count:
        items.sort(key=lambda d: (-d["count"], d["label"].lower()))
    else:
        items.sort(key=lambda d: d["label"])
    if limit:
        items = items[:limit]
    top = max([i["count"] for i in items], default=0)
    for item in items:
        # width is a 0-100 CSS class, so the template needs no inline styles
        item["w"] = int(round(item["count"] / top * 100)) if top else 0
    return items


def month_series(rows, limit=12):
    buckets = {}
    for row in rows:
        buckets.setdefault(row["month_key"], {"label": row["month"], "count": 0})
        buckets[row["month_key"]]["count"] += 1
    items = [v for k, v in sorted(buckets.items()) if k != "0000-00"]
    items = items[-limit:]
    top = max([i["count"] for i in items], default=0)
    for item in items:
        item["h"] = int(round(item["count"] / top * 100)) if top else 0
    return items


# Validated 8-hue categorical palette (fixed order — see dataviz skill).
# Passes lightness/chroma/CVD/contrast checks against this dashboard's card
# surface in both light (#fff) and dark (#1e293b) mode. Never reordered or
# cycled past slot 8 — a 9th series folds into "Other" instead.
PALETTE = ["#2a78d6", "#eb6834", "#1baf7a", "#eda100",
           "#e87ba4", "#008300", "#4a3aa7", "#e34948"]


def cap_categories(items, n=len(PALETTE)):
    """Never cycle hues past the palette length — fold the tail into 'Other'."""
    if len(items) <= n:
        return items
    kept, rest = items[:n - 1], items[n - 1:]
    kept.append({"label": "Other", "count": sum(i["count"] for i in rest)})
    return kept


def donut_segments(items):
    """Pre-compute SVG stroke offsets so the donut needs no JavaScript."""
    total = sum(i["count"] for i in items) or 1
    circumference = 2 * 3.1415926535 * 54
    offset, segments = 0.0, []
    for index, item in enumerate(items):
        share = item["count"] / total
        length = share * circumference
        segments.append({
            "label": item["label"],
            "count": item["count"],
            "share": round(share * 100, 1),
            "color": PALETTE[index % len(PALETTE)],
            "color_class": f"c{index % len(PALETTE)}",
            "dash": f"{length:.2f} {circumference - length:.2f}",
            "offset": f"{-offset:.2f}",
        })
        offset += length
    return segments


# -------------------------------------------------------------------- routes
@app.route("/")
def dashboard():
    rows = get_rows()

    base_args = request.args.to_dict(flat=False)
    base_args.pop("page", None)

    selections = {key: request.args.getlist(key) for key, _, _, _ in FILTERS}
    query = (request.args.get("q") or "").strip().lower()
    period = request.args.get("period", "all")
    open_key = request.args.get("open")
    sort_key = request.args.get("sort", "enquiry")
    sort_dir = request.args.get("dir", "desc")
    page_size = max(10, min(int(request.args.get("ps", 25) or 25), 200))
    page = max(1, int(request.args.get("page", 1) or 1))

    filtered = [r for r in rows if matches(r, selections, query, period)]

    # ---- sidebar dropdowns (counts respect every OTHER active filter) ----
    dropdowns = []
    for key, label, _, searchable in FILTERS:
        counts = counts_for(rows, key, selections, query, period)
        needle = (request.args.get(f"s_{key}") or "").strip().lower()
        options = []
        for value, count in counts.items():
            if needle and needle not in value.lower():
                continue
            options.append({
                "value": value,
                "count": count,
                "checked": value in selections[key],
                "url": toggle_url(base_args, key, value, open_key=key),
            })
        options.sort(key=lambda o: (not o["checked"], -o["count"], o["value"].lower()))
        visible_values = [o["value"] for o in options]
        dropdowns.append({
            "select_all_url": build_url(base_args, **{key: visible_values,
                                                      "open": key, "page": None}),
            "key": key,
            "label": label,
            "searchable": searchable,
            "options": options,
            "selected": selections[key],
            "search": request.args.get(f"s_{key}", ""),
            "open": open_key == key,
            "clear_url": build_url(base_args, **{key: [], "open": key, "page": None}),
            "toggle_open_url": build_url(base_args, open=None if open_key == key else key),
        })

    # ---- active filter pills ----
    pills = []
    for key, label, _, _ in FILTERS:
        for value in selections[key]:
            pills.append({
                "label": label,
                "value": value,
                "url": toggle_url(base_args, key, value, open_key=open_key),
            })
    if query:
        pills.append({"label": "Search", "value": query,
                      "url": build_url(base_args, q=None, page=None)})
    if period != "all":
        pills.append({"label": "Period", "value": dict(PERIODS).get(period, period),
                      "url": build_url(base_args, period=None, page=None)})

    # ---- KPIs ----
    total = len(filtered)
    # The CRM's raw "customer" flag is 0 on every lead this API returns (that
    # attribute only flips once a lead is promoted to a separate Customer
    # object outside /lead/list). Stage = "Converted (Client)" is what
    # actually marks a conversion within this lead pipeline, so the KPI
    # counts that instead.
    customers = sum(1 for r in filtered if r["progress"] == "Converted (Client)")
    now = datetime.now()
    upcoming = sum(1 for r in filtered if r["next_meeting_date"] and r["next_meeting_date"] >= now)
    this_month = sum(1 for r in filtered
                     if r["enquiry_date"] and r["enquiry_date"].year == now.year
                     and r["enquiry_date"].month == now.month)
    contactable = sum(1 for r in filtered if r["phone"] or r["email"])
    kpis = [
        {"label": "Total Leads", "value": f"{total:,}", "sub": "matching filters", "tone": "blue"},
        {"label": "Customers", "value": f"{customers:,}",
         "sub": f"{customers / total * 100:.1f}% converted" if total else "—", "tone": "green"},
        {"label": "This Month", "value": f"{this_month:,}", "sub": now.strftime("%B %Y"), "tone": "blue"},
        {"label": "Meetings Due", "value": f"{upcoming:,}", "sub": "scheduled ahead", "tone": "amber"},
        {"label": "Contactable", "value": f"{contactable:,}",
         "sub": f"{contactable / total * 100:.1f}% with phone/email" if total else "—", "tone": "green"},
    ]

    # ---- charts (every bar is a filter link -> two-way interaction) ----
    # Each card plots ONE series (count of leads per category), so every bar
    # in a card shares that card's single hue — coloring bars rainbow-per-row
    # would just re-encode the length the bar already shows. Distinctiveness
    # comes from giving each CARD its own fixed palette slot instead.
    stage_items = cap_categories(group_by(filtered, "progress"))
    charts = [
        {"title": "Industry Mix", "key": "industry",
         "bars": group_by(filtered, "industry", limit=10)},
        {"title": "Lead Sources", "key": "source",
         "bars": group_by(filtered, "source", limit=10)},
        {"title": "Leads by Owner", "key": "owner",
         "bars": group_by(filtered, "owner", limit=10)},
        {"title": "Top Cities", "key": "city",
         "bars": group_by(filtered, "city", limit=10)},
        {"title": "Top States", "key": "state",
         "bars": group_by(filtered, "state", limit=10)},
        {"title": "Company Type", "key": "company_type",
         "bars": group_by(filtered, "company_type", limit=10)},
    ]
    for card_index, chart in enumerate(charts):
        chart["color_class"] = f"c{card_index % len(PALETTE)}"
        for item in chart["bars"]:
            item["color_class"] = chart["color_class"]
            item["url"] = toggle_url(base_args, chart["key"], item["label"])

    for index, item in enumerate(stage_items):
        item["color_class"] = f"c{index % len(PALETTE)}"
        item["url"] = toggle_url(base_args, "progress", item["label"])

    trend = month_series(filtered)

    # ---- table: sort, then paginate ----
    attr = SORTABLE.get(sort_key, "enquiry_date")
    reverse = sort_dir == "desc"

    def sort_value(row):
        value = row[attr]
        if value is None:
            return (1, "")
        if isinstance(value, datetime):
            return (0, value.timestamp())
        if isinstance(value, (int, float)):
            return (0, value)
        return (0, str(value).lower())

    ordered = sorted(filtered, key=sort_value, reverse=reverse)

    total_pages = max(1, (len(ordered) + page_size - 1) // page_size)
    page = min(page, total_pages)
    start = (page - 1) * page_size
    page_rows = ordered[start:start + page_size]

    columns = [
        ("id", "ID"), ("name", "Name / Company"), ("enquiry", "Enquiry Date"),
        ("progress", "Stage"), ("industry", "Industry"), ("source", "Source"),
        ("owner", "Owner"), ("city", "City"), ("state", "State"),
        ("score", "Score"), ("meeting", "Next Meeting"), ("type", "Type"),
    ]
    headers = []
    for key, label in columns:
        active = key == sort_key
        headers.append({
            "label": label,
            "active": active,
            "arrow": ("▼" if sort_dir == "desc" else "▲") if active else "",
            "url": build_url(base_args, sort=key,
                             dir="asc" if active and sort_dir == "desc" else "desc",
                             page=None),
        })

    window = range(max(1, page - 2), min(total_pages, page + 2) + 1)
    pagination = {
        "page": page,
        "total_pages": total_pages,
        "start": start + 1 if page_rows else 0,
        "end": start + len(page_rows),
        "total": len(ordered),
        "prev_url": build_url(base_args, page=page - 1) if page > 1 else None,
        "next_url": build_url(base_args, page=page + 1) if page < total_pages else None,
        "pages": [{"n": n, "url": build_url(base_args, page=n), "active": n == page} for n in window],
        "sizes": [{"n": n, "url": build_url(base_args, ps=n, page=None), "active": n == page_size}
                  for n in (25, 50, 100)],
    }

    fetched_at = _CACHE["fetched_at"]
    return render_template(
        "dashboard.html",
        rows=page_rows,
        headers=headers,
        pagination=pagination,
        dropdowns=dropdowns,
        pills=pills,
        kpis=kpis,
        charts=charts,
        stage_items=stage_items,
        donut=donut_segments(stage_items),
        trend=trend,
        query=request.args.get("q", ""),
        periods=[{"key": k, "label": l, "active": period == k,
                  "url": build_url(base_args, period=None if k == "all" else k, page=None)}
                 for k, l in PERIODS],
        reset_url=url_for("dashboard"),
        refresh_url=url_for("refresh"),
        load_more_url=url_for("load_more"),
        pages_read=_CACHE["last_page"],
        cache_complete=_CACHE.get("complete"),
        all_args=[(k, v) for k, values in base_args.items() for v in values],
        total_records=len(rows),
        filtered_records=len(filtered),
        fetched_at=datetime.fromtimestamp(fetched_at).strftime("%d %b %Y, %H:%M") if fetched_at else "—",
        api_error=_CACHE["error"],
    )


@app.route("/refresh")
def refresh():
    """Re-read the newest page of leads (read-only) and merge it into the cache."""
    read_page_into_cache(1)
    return redirect(request.referrer or url_for("dashboard"))


@app.route("/load-more")
def load_more():
    """Read the next page of older leads and merge it into the cache."""
    read_page_into_cache((_CACHE["last_page"] or 1) + 1)
    return redirect(request.referrer or url_for("dashboard"))


if __name__ == "__main__":
    # use_reloader=False: the reloader spawns a child process per file change
    # and can leave orphaned processes running (and quietly re-hitting the
    # rate-limited CRM API) if the parent is ever killed uncleanly.
    app.run(debug=True, use_reloader=False)
