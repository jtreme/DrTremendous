#!/usr/bin/env python3
"""Weekly impact stats for drtremendous.netlify.app/impact.

Pulls hourly counts per path from GoatCounter's JSON export (needs a token
with the Export permission), sums them per day and path (jtreme.goatcounter.com), sorts them
into groups (Dr. Tremendous tools, homepage card clicks, ABM Drop, job board),
counts open job board listings, and writes impact/data.json.

Needs the GOATCOUNTER_TOKEN environment variable (a read-only API token).
Runs from .github/workflows/impact-stats.yml every Monday morning.
"""
import datetime as dt
import gzip
import io
import zipfile
import html
import json
import os
import re
import sys
import time
import urllib.request
import http.client

SITE = "https://jtreme.goatcounter.com"
START = dt.date(2026, 11, 1)          # earliest day to pull
HOST = "drtremendous.netlify.app"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "impact", "data.json")
JOBS_URL = "https://jtreme.github.io/abm-news/internships/"
TABS = {"internships": "Internships", "jobs": "Full-time jobs", "scholarships": "Scholarships & programs", "clubs": "Clubs & teams"}


def api(method, path, body=None, raw=False):
    token = os.environ.get("GOATCOUNTER_TOKEN", "").strip()
    if not token:
        sys.exit("GOATCOUNTER_TOKEN is not set")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"{SITE}/api/v0/{path}", data=data, method=method, headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json", "Accept": "application/json"})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                payload = r.read()
                return r.status, (payload if raw else (json.loads(payload) if payload else {}))
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(5 + attempt * 5)
                continue
            msg = e.read().decode("utf-8", "replace")[:500]
            sys.exit(f"GoatCounter said {e.code} for {method} {path}: {msg}")
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, ConnectionError) as e:
            print(f"  connection problem ({e.__class__.__name__}), retrying")
            time.sleep(5 + attempt * 5)
    sys.exit(f"GoatCounter did not answer {method} {path}")


def export_stats(start_day):
    """Ask GoatCounter for a JSON export (hourly counts per path) from start_day on.
    Raw pageview collection is off for this site, so the CSV export is empty;
    the JSON export carries the same aggregate counts the dashboard uses.
    GoatCounter allows one export an hour."""
    _, ex = api("POST", "export", {"format": "json", "start_from_day": start_day.isoformat() + "T00:00:00Z"})
    eid = ex["id"]
    for _ in range(60):
        time.sleep(10)
        _, ex = api("GET", f"export/{eid}")
        if ex.get("error"):
            sys.exit(f"GoatCounter export failed: {ex['error']}")
        if ex.get("finished_at"):
            break
    else:
        sys.exit("GoatCounter export did not finish in 10 minutes")
    for _ in range(30):
        status, blob = api("GET", f"export/{eid}/download", raw=True)
        if status == 200 and blob:
            break
        time.sleep(10)
    if blob[:2] == b"\x1f\x8b":
        blob = gzip.decompress(blob)
    z = zipfile.ZipFile(io.BytesIO(blob))
    names = {n.rsplit("/", 1)[-1]: n for n in z.namelist()}
    def jsonl(name):
        if name not in names:
            return []
        return [json.loads(l) for l in z.read(names[name]).decode("utf-8").splitlines() if l.strip()]
    paths = {p["id"]: p for p in jsonl("paths.jsonl")}
    stats = jsonl("hit_stats.jsonl")
    print(f"export {eid}: {len(paths)} paths, {len(stats)} hourly rows")
    return paths, stats


def card_titles():
    """Map each homepage card to its title, keyed by page slug and click slug."""
    s = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
    pages, clicks, n = {}, {}, 0
    a = s.find('<section id="collection"')
    coll = (a, s.find("</section>", a))
    for m in re.finditer(r'<a href="([^"]+)"[^>]*class="tool"[^>]*>.*?<div class="tool-title">(.*?)</div>', s, re.S):
        href, title = m.group(1), m.group(2)
        if coll[0] <= m.start() < coll[1]:
            n += 1
        title = html.unescape(re.sub(r"<br\s*/?>", " ", title)).strip()
        cm = re.search(r'data-goatcounter-click="[^"]*/click/([^"]+)"', m.group(0))
        if cm:
            clicks[cm.group(1)] = title
        if not href.startswith("http"):
            pages[re.sub(r"(\.html|/)$", "", href)] = title
    return pages, clicks, n


def norm_tool(path):
    p = path[len(HOST):].strip("/")
    p = re.sub(r"\.html$", "", p)
    p = re.sub(r"/index$", "", p)
    return p


def classify(h, pages, clicks):
    path, event = h["path"], h.get("event", False)
    if path.startswith("/" + HOST):
        path = path[1:]
    if path.startswith(HOST + "/click/"):
        slug = path.split("/click/", 1)[1]
        return "click", slug, clicks.get(slug, slug)
    if path.startswith(HOST):
        slug = norm_tool(path)
        if slug in ("", "index"):
            return "home", "home", "Homepage"
        if slug.startswith("impact"):
            return None
        return "tool", slug, pages.get(slug, h.get("title") or slug)
    if event and path.startswith("apply-"):
        rest = path[len("apply-"):]
        for tab in TABS:
            if rest == tab:
                return "jobs-apply", tab, TABS[tab]
            if rest.startswith(tab + "-"):
                t = (h.get("title") or rest).replace("Apply: ", "")
                return "jobs-listing", rest, t
        return "jobs-listing", rest, h.get("title") or rest
    if event and (path.startswith("tab-") or path.startswith("arrive-")):
        return "jobs-nav", path, h.get("title") or path
    if path.startswith("/abm-news/internships"):
        return "jobs-page", "internships", "Job board page"
    m = re.match(r"^/abm-news/issue-(\d+)/?([^/]*)", path)
    if m:
        issue, story = m.group(1), m.group(2)
        key = f"issue-{issue}" + (f"/{story}" if story else "")
        return "drop", key, h.get("title") or key
    if path.startswith("/abm-news"):
        key = path[len("/abm-news"):].strip("/") or "home"
        return "drop-other", key, h.get("title") or key
    return "other", path, h.get("title") or path


def count_listings():
    try:
        with urllib.request.urlopen(JOBS_URL, timeout=60) as r:
            s = r.read().decode("utf-8", "replace")
        return len(re.findall(r'class="job"', s))
    except Exception as e:  # keep the run going if the job board is down
        print("listing count failed:", e)
        return None


QB_URL = "https://quiz-bowl-trainer-default-rtdb.firebaseio.com/hist.json"
QB_EARLIER = 1200  # answers logged in the trainer's earlier database, as the trainer's own header counts them


def qb_daily(index):
    """Count Quiz Bowl Trainer answers per day (Eastern time) from the trainer's public practice log.
    Only daily counts are kept: no names, questions or scores."""
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    try:
        with urllib.request.urlopen(QB_URL, timeout=120) as r:
            hist = json.loads(r.read().decode("utf-8")) or {}
    except Exception as e:  # keep the run going if the trainer's database is unreachable
        print("quiz bowl count failed:", e)
        return None, None
    daily = [0] * len(index)
    for rec in hist.values():
        ts = rec.get("ts") if isinstance(rec, dict) else None
        if not ts:
            continue
        day = dt.datetime.fromtimestamp(ts / 1000, et).date().isoformat()
        i = index.get(day)
        if i is not None:
            daily[i] += 1
    return daily, len(hist) + QB_EARLIER


def main():
    today = dt.date.today()
    end = today - dt.timedelta(days=1)
    days = [(START + dt.timedelta(days=i)).isoformat() for i in range((end - START).days + 1)]
    index = {d: i for i, d in enumerate(days)}
    pages, clicks, ncards = card_titles()

    old = {}
    if os.path.exists(OUT):
        try:
            old = json.load(open(OUT, encoding="utf-8"))
        except Exception:
            old = {}

    # Keep what earlier runs saved; refetch the last four weeks so late counts settle.
    fetch_from = START
    if old.get("series"):
        fetch_from = max(START, end - dt.timedelta(days=27))
    cut = fetch_from.isoformat()
    series = {}
    oi = {d: i for i, d in enumerate(old.get("days", []))}
    for sid, s0 in (old.get("series") or {}).items():
        s = series.setdefault(sid, {"group": s0["group"], "key": s0["key"], "label": s0["label"], "daily": [0] * len(days)})
        for d, i in index.items():
            if d < cut and d in oi:
                s["daily"][i] = s0["daily"][oi[d]]

    paths, stats = export_stats(fetch_from)
    added = 0
    for row in stats:
        day = (row.get("hour") or "")[:10]
        i = index.get(day)
        if i is None or day < cut:
            continue
        p = paths.get(row.get("path_id"))
        if not p:
            continue
        c = classify({"path": p.get("path", ""), "title": p.get("title", ""), "event": bool(p.get("event"))}, pages, clicks)
        if not c:
            continue
        group, key, label = c
        sid = f"{group}:{key}"
        s = series.setdefault(sid, {"group": group, "key": key, "label": label, "daily": [0] * len(days)})
        s["label"] = label
        s["daily"][i] += int(row.get("count") or 0)
        added += int(row.get("count") or 0)

    qb, qb_total = qb_daily(index)
    if qb is None:
        qb_total = old.get("qb_total")
    else:
        series["qb:answers"] = {"group": "qb", "key": "answers", "label": "Quiz Bowl Trainer", "daily": qb}

    listings = [x for x in old.get("listings", []) if x.get("date") != today.isoformat()]
    n = count_listings()
    if n is not None:
        listings.append({"date": today.isoformat(), "count": n})

    data = {
        "updated": today.isoformat(),
        "days": days,
        "series": series,
        "listings": listings[-104:],
        "tools_on_site": ncards,
        "qb_total": qb_total,
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(data, f, separators=(",", ":"))
    print(f"counted {added} pageviews since {cut}; {len(series)} series over {len(days)} days; listings={n}")


if __name__ == "__main__":
    main()
