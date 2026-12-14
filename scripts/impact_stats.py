#!/usr/bin/env python3
"""Weekly impact stats for drtremendous.netlify.app/impact.

Pulls daily counts per path from GoatCounter (jtreme.goatcounter.com), sorts them
into groups (Dr. Tremendous tools, homepage card clicks, ABM Drop, job board),
counts open job board listings, and writes impact/data.json.

Needs the GOATCOUNTER_TOKEN environment variable (a read-only API token).
Runs from .github/workflows/impact-stats.yml every Monday morning.
"""
import datetime as dt
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import http.client

SITE = "https://jtreme.goatcounter.com"
START = dt.date(2026, 11, 1)          # earliest day to pull
HOST = "drtremendous.netlify.app"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "impact", "data.json")
JOBS_URL = "https://jtreme.github.io/abm-news/internships/"
TABS = {"internships": "Internships", "jobs": "Full-time jobs", "scholarships": "Scholarships & programs", "clubs": "Clubs & teams"}


class Dropped(Exception):
    """GoatCounter closed the connection; the query was too heavy."""


def api(path, params, tries=3):
    token = os.environ.get("GOATCOUNTER_TOKEN", "").strip()
    if not token:
        sys.exit("GOATCOUNTER_TOKEN is not set")
    q = urllib.parse.urlencode(params, doseq=True)
    req = urllib.request.Request(f"{SITE}/api/v0/{path}?{q}", headers={
        "Authorization": f"Bearer {token}", "Accept": "application/json"})
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(2 + attempt * 2)
                continue
            body = e.read().decode("utf-8", "replace")[:500]
            sys.exit(f"GoatCounter said {e.code} for {path}: {body}")
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, ConnectionError) as e:
            print(f"  dropped ({e.__class__.__name__}), waiting and retrying")
            time.sleep(4 + attempt * 4)
            continue
    raise Dropped(path)


def fetch_window(start, end):
    """Every path with daily counts from start through end (inclusive).
    If GoatCounter drops a heavy query, split the range in half and try again."""
    hits, seen = [], []
    try:
        while True:
            params = {"start": start.isoformat() + "T00:00:00Z",
                      "end": (end + dt.timedelta(days=1)).isoformat() + "T00:00:00Z",
                      "limit": 25, "group": "day"}
            if seen:
                params["exclude_paths"] = seen
            d = api("stats/hits", params, tries=2 if start < end else 4)
            batch = d.get("hits") or []
            hits += batch
            seen += [str(h["path_id"]) for h in batch]
            if not d.get("more") or not batch:
                return hits
            time.sleep(0.5)
    except Dropped:
        if start >= end:
            raise RuntimeError(f"GoatCounter would not answer even for one day ({start})")
        mid = start + dt.timedelta(days=(end - start).days // 2)
        print(f"  splitting {start}..{end}")
        return fetch_window(start, mid) + fetch_window(mid + dt.timedelta(days=1), end)


def fetch_hits(start, end):
    """Query a week at a time; long ranges are too heavy for GoatCounter."""
    out, a = [], start
    while a <= end:
        b = min(end, a + dt.timedelta(days=6))
        out += fetch_window(a, b)
        print(f"fetched {a}..{b}: {len(out)} rows so far")
        a = b + dt.timedelta(days=1)
        time.sleep(0.5)
    return out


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

    # Keep what earlier runs saved and refetch only the last four weeks.
    series = {}
    fetch_from = START
    if old.get("days") and old.get("series"):
        fetch_from = max(START, end - dt.timedelta(days=27))
        oi = {d: i for i, d in enumerate(old["days"])}
        for sid, s0 in old["series"].items():
            s = series.setdefault(sid, {"group": s0["group"], "key": s0["key"], "label": s0["label"], "daily": [0] * len(days)})
            for d, i in index.items():
                if d < fetch_from.isoformat() and d in oi:
                    s["daily"][i] = s0["daily"][oi[d]]
    fresh = set()
    for h in fetch_hits(fetch_from, end):
        c = classify(h, pages, clicks)
        if not c:
            continue
        group, key, label = c
        sid = f"{group}:{key}"
        s = series.setdefault(sid, {"group": group, "key": key, "label": label, "daily": [0] * len(days)})
        s["label"] = label
        if sid not in fresh:  # clear the refetched days once, then add every path that maps here
            fresh.add(sid)
            for d, i in index.items():
                if d >= fetch_from.isoformat():
                    s["daily"][i] = 0
        for st in h.get("stats") or []:
            i = index.get(st.get("day"))
            if i is not None:
                s["daily"][i] += int(st.get("daily") or 0)

    for sid, s in series.items():
        if sid not in fresh:
            for d, i in index.items():
                if d >= fetch_from.isoformat():
                    s["daily"][i] = 0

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
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(data, f, separators=(",", ":"))
    print(f"wrote {len(series)} series over {len(days)} days; listings={n}")


if __name__ == "__main__":
    main()
