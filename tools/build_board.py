#!/usr/bin/env python3
"""Self-contained builder for Jay's News Portal (LED Ticker Board).

Runs inside GitHub Actions (see .github/workflows/update-board.yml).
Faithful port of the Dec 23, 2026 production generator that lived in
~/workspace/nook-news-portal (fetch_content.py + mockups/build_led.py +
build_production.py), minus the PIL preview renderer:

  1. Fetches every desk in tools/watchlist.json (Google News RSS +
     StockTwits trending), with 429 retry/backoff.
  2. Per-desk fallback: a desk whose fresh fetch comes back empty keeps
     its headlines from the previous tools/state/content.json, so the
     page never ships with a desk blanked by one bad feed. If EVERY desk
     fails fresh, the run aborts (exit 2) and no page is written.
  3. Fetches fresh Tallahassee weather (Open-Meteo, keyless); on failure
     reuses tools/state/last_weather.json; if there is none, aborts
     (exit 3) rather than shipping a page with fake weather.
  4. Renders the LED page (zero JavaScript, meta refresh 60) and writes
     it to --out (default: <repo>/out/index.html). The workflow then
     publishes that file to the gh-pages branch.

State (content.json / last_weather.json) is read from and written back
to tools/state/ so the fallback survives across runs; the workflow
commits any state changes back to the default branch.

Run: python3 tools/build_board.py [--out PATH]
Exit codes: 0 ok · 2 all feeds failed · 3 weather unavailable
"""
import html
import json
import os
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
STATE_DIR = os.path.join(HERE, "state")
CONTENT_PATH = os.path.join(STATE_DIR, "content.json")
WEATHER_PATH = os.path.join(STATE_DIR, "last_weather.json")
WATCHLIST_PATH = os.path.join(HERE, "watchlist.json")

ET_ZONE = ZoneInfo("America/New_York")
FEED_TMPL = "https://news.google.com/rss/search?q={q}&hl=en-US&gl=US&ceid=US:en"
STOCKTWITS_URL = "https://api.stocktwits.com/api/2/trending/symbols.json"
HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) NookNewsPortal/1.1"}
PER_DESK = 5

# ---------------------------------------------------------------- fetchers
# (from fetch_content.py, verbatim logic)


def fetch_feed(query, limit):
    """One Google News RSS query -> list of items with sortable timestamps."""
    url = FEED_TMPL.format(q=requests.utils.quote(query))
    resp = None
    for delay in (0, 6, 18):
        if delay:
            time.sleep(delay)
        resp = requests.get(url, headers=HEADERS, timeout=30)
        if resp.status_code != 429:
            break
    resp.raise_for_status()
    root = ET.fromstring(resp.content)
    items = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        pub = (item.findtext("pubDate") or "").strip()
        src_el = item.find("source")
        source = (src_el.text or "").strip() if src_el is not None else ""
        if source and title.endswith(" - " + source):
            title = title[: -(len(source) + 3)].strip()
        ts, when = 0.0, pub
        try:
            dt = parsedate_to_datetime(pub).astimezone(ET_ZONE)
            ts = dt.timestamp()
            when = dt.strftime("%a %-I:%M %p")
        except Exception:
            pass
        if title and link:
            items.append({"title": title, "link": link, "source": source,
                          "when": when, "ts": ts})
        if len(items) >= limit:
            break
    return items


def fetch_stocktwits():
    """StockTwits trending symbols. Returns (symbols, status)."""
    resp = requests.get(STOCKTWITS_URL, headers=HEADERS, timeout=25)
    resp.raise_for_status()
    data = resp.json()
    symbols = []
    for s in data.get("symbols", [])[:12]:
        symbols.append({"symbol": s.get("symbol", ""),
                        "title": s.get("title", ""),
                        "watchlist_count": s.get("watchlist_count")})
    if not symbols:
        raise ValueError("no symbols in StockTwits payload")
    return symbols, "ok"


def fetch_all(cfg):
    """Fresh fetch of every desk. Returns (desks, trending, st_status, report)."""
    desks, trending, st_status, report = [], [], "not attempted", {}
    for desk in cfg["desks"]:
        name, dtype = desk["name"], desk["type"]
        entry = {"name": name, "type": dtype, "items": []}
        try:
            if dtype == "rss":
                entry["items"] = fetch_feed(desk["query"], PER_DESK)
                report[name] = {"count": len(entry["items"]), "status": "ok"}
            elif dtype == "merged":
                merged, per_query = [], {}
                for sub in desk["queries"]:
                    got = fetch_feed(sub["query"], 4)
                    per_query[sub["label"]] = len(got)
                    for it in got:
                        it["label"] = sub["label"]
                        merged.append(it)
                merged.sort(key=lambda x: x["ts"], reverse=True)
                entry["items"] = merged[:PER_DESK]
                report[name] = {"queries": per_query,
                                "count": len(entry["items"]), "status": "ok"}
            elif dtype == "stocktwits":
                trending, st_status = fetch_stocktwits()
                entry["symbols"] = trending
                report[name] = {"count": len(trending), "status": st_status}
            else:
                report[name] = {"count": 0, "status": f"unknown type {dtype}"}
        except Exception as e:  # noqa: BLE001
            status = f"FAILED: {type(e).__name__}: {e}"
            report[name] = {"count": 0, "status": status}
            if dtype == "stocktwits":
                st_status = status
        desks.append(entry)
    return desks, trending, st_status, report


def desk_has_content(entry):
    if entry["type"] == "stocktwits":
        return bool(entry.get("symbols"))
    return bool(entry.get("items"))


# ------------------------------------------------------------------ weather
# (from mockups/build_led.py, verbatim)

WMO = {
    0: ("☀", "CLEAR SKY"), 1: ("☀", "MOSTLY CLEAR"), 2: ("☀", "PARTLY CLOUDY"),
    3: ("☁", "OVERCAST"), 45: ("☁", "FOG"), 48: ("☁", "FOG"),
    51: ("☂", "DRIZZLE"), 53: ("☂", "DRIZZLE"), 55: ("☂", "DRIZZLE"),
    56: ("☂", "FREEZING DRIZZLE"), 57: ("☂", "FREEZING DRIZZLE"),
    61: ("☂", "RAIN"), 63: ("☂", "RAIN"), 65: ("☂", "RAIN"),
    66: ("☂", "FREEZING RAIN"), 67: ("☂", "FREEZING RAIN"),
    71: ("❄", "SNOW"), 73: ("❄", "SNOW"), 75: ("❄", "SNOW"), 77: ("❄", "SNOW"),
    80: ("☂", "RAIN SHOWERS"), 81: ("☂", "RAIN SHOWERS"), 82: ("☂", "RAIN SHOWERS"),
    85: ("❄", "SNOW SHOWERS"), 86: ("❄", "SNOW SHOWERS"),
    95: ("⚡", "THUNDERSTORM"), 96: ("⚡", "THUNDERSTORM + HAIL"),
    99: ("⚡", "THUNDERSTORM + HAIL"),
}


def fetch_weather():
    url = ("https://api.open-meteo.com/v1/forecast?latitude=30.4383"
           "&longitude=-84.2807&current=temperature_2m,weather_code"
           "&temperature_unit=fahrenheit")
    data = None
    try:
        data = requests.get(url, timeout=20).json()
    except Exception:
        out = subprocess.run(["curl", "-s", "--max-time", "25", url],
                             capture_output=True, text=True)
        data = json.loads(out.stdout)
    cur = data["current"]
    code = int(cur["weather_code"])
    sym, label = WMO.get(code, ("☁", "—"))
    return {"temp_f": float(cur["temperature_2m"]), "code": code,
            "symbol": sym, "label": label}


# ------------------------------------------------------------------ render
# (from mockups/build_led.py build_html, verbatim)

DESK_COLORS = {
    "US Headlines": (245, 245, 245),
    "Tallahassee Local News": (0, 220, 255),
    "FSU Football": (255, 196, 0),
    "FSU Men's Basketball": (255, 121, 0),
    "FSU Baseball": (46, 230, 96),
    "Carolina Panthers": (41, 151, 255),
    "Charlotte Hornets": (178, 102, 255),
    "Trending StockTwits Stocks": (255, 64, 170),
    "Stock Market Headlines": (166, 255, 0),
    "AI Model Headlines": (255, 64, 64),
}
WHITE = (245, 245, 245)


def esc(s):
    return html.escape(str(s or ""))


def hexcol(rgb):
    return "#%02x%02x%02x" % rgb


def tint(rgb, f=0.45):
    return tuple(round(c + (255 - c) * f) for c in rgb)


def build_html(c, wx, now):
    time_s = now.strftime("%I:%M %p").lstrip("0")
    date_s = now.strftime("%a %b %d").upper()
    stamp = now.strftime("%A, %B %d, %Y · %I:%M %p ET").replace(" 0", " ")
    temp = int(round(wx["temp_f"]))
    rows = []
    for desk in c["desks"]:
        col = DESK_COLORS.get(desk["name"], WHITE)
        glow = f"text-shadow:0 0 7px {hexcol(col)},0 0 18px {hexcol(col)};"
        name_html = (f'<td class="dname" style="color:{hexcol(col)};{glow}">'
                     f'{esc(desk["name"].upper())}</td>')
        if desk["type"] == "stocktwits":
            syms = desk.get("symbols") or []
            bits = []
            for s in syms:
                wc = (f' <span class="src">{s["watchlist_count"]:,} watching</span>'
                      if s.get("watchlist_count") else "")
                bits.append(f'<span style="color:{hexcol(tint(col))}">'
                            f'${esc(s["symbol"])}</span>{wc}')
            body = " &nbsp;●&nbsp; ".join(bits) or "Trending feed unavailable."
            lines = f'<div class="hl">{body}</div>'
        else:
            parts = []
            for it in desk["items"][:3]:
                pre = f'{esc(it["label"].upper())}: ' if it.get("label") else ""
                src = (f' <span class="src">— {esc(it["source"])}</span>'
                       if it.get("source") else "")
                parts.append(
                    f'<div class="hl"><a href="{esc(it["link"])}" '
                    f'style="color:{hexcol(tint(col))};'
                    f'text-shadow:0 0 7px {hexcol(col)};">'
                    f'{pre}{esc(it["title"].upper())}</a>{src}</div>')
            lines = "\n".join(parts) or '<div class="hl">NO HEADLINES RIGHT NOW.</div>'
        rows.append(f'<table class="board"><tr>{name_html}'
                    f'<td class="hlines">{lines}</td></tr></table>')
    css = """
  body { background:#000000; color:#f5f5f5; font-family:'Courier New', Courier, monospace;
         margin:0; padding:16px 26px 30px 26px; }
  table.head { width:100%; border-collapse:collapse; }
  .clock { font-size:96px; font-weight:bold; color:#ffffff; letter-spacing:2px;
           text-shadow:0 0 9px #ffffff, 0 0 26px #8fb4ff; line-height:1.0; }
  .date { font-size:26px; font-weight:bold; color:#00dcff; letter-spacing:4px;
          text-shadow:0 0 8px #00dcff; margin-top:6px; }
  .wx { text-align:right; }
  .wxcity { font-size:29px; font-weight:bold; color:#ffc400; letter-spacing:4px;
            text-shadow:0 0 8px #ffc400; }
  .wxtemp { font-size:58px; font-weight:bold; color:#ffffff;
            text-shadow:0 0 9px #ffffff, 0 0 22px #ffd76a; margin-top:2px; }
  .wxcond { font-size:20px; font-weight:bold; color:#00dcff; letter-spacing:3px;
            text-shadow:0 0 8px #00dcff; margin-top:2px; }
  .ticker { background:#140d00; border-top:1px solid #3a2a00; border-bottom:1px solid #3a2a00;
            color:#ffb300; font-size:21px; font-weight:bold; padding:7px 0; margin:14px -26px 4px -26px;
            text-shadow:0 0 8px #ff9500; }
  table.board { width:100%; border-collapse:collapse; border-bottom:1px dotted #2c2c2c; }
  td.dname { width:200px; vertical-align:top; font-size:19px; font-weight:bold;
             letter-spacing:2px; padding:11px 10px 11px 0; line-height:1.25; }
  td.hlines { vertical-align:top; padding:9px 0 11px 0; }
  .hl { font-size:19px; letter-spacing:1px; line-height:1.3; margin:0 0 5px 0; }
  .hl a { text-decoration:none; }
  .src { color:#8a8a8a; font-size:14px; letter-spacing:0; }
  .foot { margin-top:16px; font-size:13px; color:#5a5a5a; letter-spacing:2px; }
"""
    body = f"""<table class="head"><tr>
<td><div class="clock">{esc(time_s)}</div><div class="date">{esc(date_s)}</div></td>
<td class="wx"><div class="wxcity">TALLAHASSEE</div>
<div class="wxtemp">{esc(wx['symbol'])} {temp}&deg;</div>
<div class="wxcond">{esc(wx['label'])}</div></td>
</tr></table>
<div class="ticker"><marquee behavior="scroll" direction="left" scrollamount="5">{esc(c['ticker'].upper())}</marquee></div>
{chr(10).join(rows)}
<div class="foot">JAY&#8217;S NEWS PORTAL &#183; LED BOARD &#183; REFRESHES EVERY MINUTE &#183; GENERATED {esc(stamp.upper())}</div>"""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="refresh" content="60">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Jay's News Portal — LED Ticker Board</title>
<style>
{css}
</style>
</head>
<body>
{body}
</body>
</html>
"""


# -------------------------------------------------------------------- main
# (from build_production.py, adapted for in-repo state paths)


def load_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return None


def main():
    out_path = os.path.join(ROOT, "out", "index.html")
    if "--out" in sys.argv:
        out_path = sys.argv[sys.argv.index("--out") + 1]

    cfg = load_json(WATCHLIST_PATH)
    prev = load_json(CONTENT_PATH) or {"desks": [], "trending": []}
    prev_by_name = {d["name"]: d for d in prev.get("desks", [])}

    desks, trending, st_status, report = fetch_all(cfg)

    fresh = sum(1 for d in desks if desk_has_content(d))
    if fresh == 0:
        print(json.dumps({"result": "ABORT all feeds failed; last good page "
                                   "left untouched", "feeds": report}))
        return 2

    # per-desk fallback to previous headlines
    fell_back = []
    for entry in desks:
        if not desk_has_content(entry) and entry["name"] in prev_by_name:
            old = prev_by_name[entry["name"]]
            if desk_has_content(old):
                if entry["type"] == "stocktwits":
                    entry["symbols"] = old.get("symbols", [])
                    trending = entry["symbols"]
                else:
                    entry["items"] = old.get("items", [])
                fell_back.append(entry["name"])
    if not trending and prev.get("trending"):
        trending = prev["trending"]

    # ticker: latest headline per desk + trending symbols (same as fetch_content)
    bits = []
    for entry in desks:
        if entry["type"] == "stocktwits":
            if entry.get("symbols"):
                bits.append("TRENDING: " + " ".join(
                    "$" + s["symbol"] for s in entry["symbols"][:8]))
        elif entry.get("items"):
            bits.append(f"{entry['name'].upper()}: {entry['items'][0]['title']}")
    ticker_text = "  •  ".join(bits)

    now = datetime.now(ET_ZONE)
    content = {"generated": now.strftime("%A, %B %-d, %Y · %-I:%M %p ET"),
               "ticker": ticker_text, "desks": desks, "trending": trending,
               "stocktwits_status": st_status, "feed_report": report}
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(CONTENT_PATH, "w") as f:
        json.dump(content, f, indent=2)

    # weather: fresh, else last good, else abort
    try:
        wx = fetch_weather()
        with open(WEATHER_PATH, "w") as f:
            json.dump(wx, f)
        wx_source = "fresh"
    except Exception as e:  # noqa: BLE001
        wx = load_json(WEATHER_PATH)
        if not wx:
            print(json.dumps({"result": f"ABORT weather failed ({e}) and no "
                                        "last good weather on file"}))
            return 3
        wx_source = "fallback"

    html_out = build_html(content, wx, now)
    assert "<script" not in html_out.lower(), "page must stay zero-JS"
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    tmp = out_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(html_out)
    os.replace(tmp, out_path)

    summary = {"result": "built", "generated": content["generated"],
               "desks_fresh": fresh, "desks_fallback": fell_back,
               "weather": wx, "weather_source": wx_source,
               "page": out_path}
    print(json.dumps(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
