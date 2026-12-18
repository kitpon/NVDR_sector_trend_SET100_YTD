#!/usr/bin/env python3
"""
NVDR Study Tool — UOB Kay Hian Securities (Thailand)
Fetches/syncs SETSMART NVDR historical value data and builds:
  1. Main interactive dashboard at <site-dir>/index.html (+ compact web_data.js)
  2. Single publication-ready infographic at <site-dir>/infographic.png
"""

import argparse
import base64
import html
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import pandas as pd
import requests
from bs4 import BeautifulSoup

# ---------------------------------------------------------------------------
# Defaults
# ---------------------------------------------------------------------------
DEFAULT_BASE_URL = "http://setsmart.uobkhth.co.th:9081/ism/nvdrHistorical.html"
DEFAULT_COOKIE_FILE = "session_cookie.txt"
DEFAULT_STOCK_LIST = "set100_list.txt"
DEFAULT_SECTOR_FILE = "set100_list.csv"
DEFAULT_LOGO_FILE = "UOBKH_logo.png"
DEFAULT_OUTPUT_DIR = "NVDR_SET100_since2000"
DEFAULT_SITE_DIR = "."
DEFAULT_START_DATE = "2020-01-01"
DEFAULT_TOP_N = 10
DEFAULT_CHUNK_DAYS = 28

BROWSER_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
]


# ---------------------------------------------------------------------------
# CLI & Helpers
# ---------------------------------------------------------------------------
def parse_args():
    default_stock = DEFAULT_STOCK_LIST if os.path.exists(DEFAULT_STOCK_LIST) else "stock_list.txt"
    default_sector = DEFAULT_SECTOR_FILE if os.path.exists(DEFAULT_SECTOR_FILE) else "set50_list.csv"
    today_iso = datetime.now().strftime("%Y-%m-%d")

    parser = argparse.ArgumentParser(description="NVDR Study Tool — Sync, Dashboard & Infographic")
    parser.add_argument("--start", default=DEFAULT_START_DATE, help="Start date YYYY-MM-DD (default: 2020-01-01)")
    parser.add_argument("--end", default=today_iso, help="End date YYYY-MM-DD (default: today)")
    parser.add_argument("--stock-list", default=default_stock, help="Text file with one symbol per line")
    parser.add_argument("--sector-file", default=default_sector, help="CSV file with Symbol,Sector columns")
    parser.add_argument("--logo-file", default=DEFAULT_LOGO_FILE, help="Logo image used in dashboard & infographic")
    parser.add_argument("--symbol", action="append", dest="symbol_list", default=[], help="Add one symbol")
    parser.add_argument("--symbols", dest="symbols_csv", help="Add multiple symbols (comma separated)")
    parser.add_argument("--cookie-file", default=DEFAULT_COOKIE_FILE, help="Cookie header text file")
    parser.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR, help="Directory holding raw/ CSVs")
    parser.add_argument("--site-dir", default=DEFAULT_SITE_DIR, help="Output dir for main index.html, web_data.js, infographic.png")
    parser.add_argument("--top-n", type=int, default=DEFAULT_TOP_N, help="Rows for top buy/sell tables (default: 10)")
    parser.add_argument("--concurrency", type=int, default=4, help="Parallel request count")
    parser.add_argument("--chunk-days", type=int, default=DEFAULT_CHUNK_DAYS, help="Max calendar days per request")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help="Override SETSMART source URL")
    parser.add_argument("--logo", choices=["on", "off"], default="on", help="Show UOBKH logo (default: on)")
    parser.add_argument("--sync", action="store_true", help="Incremental sync after latest date in raw/*.csv")
    parser.add_argument("--build-only", action="store_true", help="Skip fetching; rebuild site & infographic from existing raw/*.csv")
    parser.add_argument("--no-infographic", action="store_true", help="Skip generating infographic.png")
    parser.add_argument("--infographic-start", help="Override infographic start date YYYY-MM-DD (default: YTD)")

    args = parser.parse_args()

    all_symbols = list(args.symbol_list or [])
    if args.symbols_csv:
        all_symbols.extend(args.symbols_csv.split(","))
    args.symbols = all_symbols

    try:
        args.start = datetime.strptime(args.start, "%Y-%m-%d").strftime("%Y-%m-%d")
        args.end = datetime.strptime(args.end, "%Y-%m-%d").strftime("%Y-%m-%d")
        if args.infographic_start:
            args.infographic_start = datetime.strptime(args.infographic_start, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError as e:
        parser.error(f"Invalid date format: {e}")

    if args.start > args.end:
        parser.error(f"--start must be on or before --end ({args.start} > {args.end}).")

    return args


def ensure_dir(path):
    if path and not os.path.exists(path):
        os.makedirs(path, exist_ok=True)


def read_symbols(stock_list_path, inline_symbols):
    symbols = []
    if stock_list_path and os.path.exists(stock_list_path):
        with open(stock_list_path, "r", encoding="utf-8") as f:
            for line in f:
                val = line.strip()
                if val and not val.startswith("#"):
                    symbols.append(val.upper())
    for s in inline_symbols:
        if s.strip():
            symbols.append(s.strip().upper())
    return sorted(set(symbols))


def read_sector_map(csv_path):
    if not csv_path or not os.path.exists(csv_path):
        print(f"Warning: Sector file not found: {csv_path}")
        return {}
    df = pd.read_csv(csv_path)
    df.columns = [c.strip().lower() for c in df.columns]
    if "symbol" not in df.columns or "sector" not in df.columns:
        print(f"Warning: Sector file missing Symbol/Sector columns: {csv_path}")
        return {}
    return dict(zip(df["symbol"].astype(str).str.strip().str.upper(), df["sector"].astype(str).str.strip()))


def load_logo_data_uri(logo_path, enabled=True):
    if not enabled or not logo_path or not os.path.exists(logo_path):
        return ""
    ext = os.path.splitext(logo_path)[1].lower().lstrip(".") or "png"
    mime = "image/svg+xml" if ext == "svg" else f"image/{'jpeg' if ext in ('jpg', 'jpeg') else ext}"
    with open(logo_path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def fmt_short_date(iso_date, with_year=False):
    dt = datetime.strptime(iso_date, "%Y-%m-%d")
    return f"{dt.day} {dt.strftime('%b %Y' if with_year else '%b')}"


def fmt_num(val, decimals=2, signed=False):
    if val is None or pd.isna(val):
        return "–"
    if abs(round(float(val), decimals)) == 0:
        val = 0.0
    prefix = "+" if signed and val > 0 else ""
    return f"{prefix}{val:,.{decimals}f}"


# ---------------------------------------------------------------------------
# SETSMART Fetching & Syncing
# ---------------------------------------------------------------------------
def iso_to_site_date(iso_date):
    return datetime.strptime(iso_date, "%Y-%m-%d").strftime("%d/%m/%Y")


def split_date_range(start_iso, end_iso, chunk_days):
    ranges = []
    cursor = datetime.strptime(start_iso, "%Y-%m-%d")
    end_dt = datetime.strptime(end_iso, "%Y-%m-%d")
    while cursor <= end_dt:
        chunk_end = min(cursor + timedelta(days=chunk_days - 1), end_dt)
        ranges.append((cursor.strftime("%Y-%m-%d"), chunk_end.strftime("%Y-%m-%d")))
        cursor = chunk_end + timedelta(days=1)
    return ranges


def parse_number(text):
    if not text:
        return 0.0
    cleaned = text.replace(",", "").strip()
    if cleaned in ("", "-"):
        return 0.0
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def build_url(base_url, symbol, start_iso, end_iso):
    site_start = iso_to_site_date(start_iso)
    site_end = iso_to_site_date(end_iso)
    params = {
        "symbol": symbol,
        "beginDate": site_start,
        "endDate": site_end,
        "showBeginDate": site_start,
        "showEndDate": site_end,
        "quickPeriod": "",
        "lstDisplay": "value",
        "lstPeriod": "D",
        "locale": "en_US",
    }
    return f"{base_url}?{urllib.parse.urlencode(params)}"


def parse_rows(html_text):
    soup = BeautifulSoup(html_text, "html.parser")
    rows = []
    for tr in soup.find_all("tr", class_=["odd", "even"]):
        cells = [td.get_text(strip=True) for td in tr.find_all("td")]
        if len(cells) < 6:
            continue
        try:
            date_iso = datetime.strptime(cells[0], "%d/%m/%Y").strftime("%Y-%m-%d")
            rows.append({
                "date": date_iso,
                "buy_mb": parse_number(cells[1]),
                "sell_mb": parse_number(cells[2]),
                "buy_sell_mb": parse_number(cells[3]),
                "net_mb": parse_number(cells[4]),
                "nvdr_pct": parse_number(cells[5]),
            })
        except ValueError:
            continue
    return rows


def fetch_symbol(symbol, args, cookie_header, raw_dir):
    csv_path = os.path.join(raw_dir, f"{symbol}_nvdr_value.csv")
    existing_df = None
    ranges = split_date_range(args.start, args.end, args.chunk_days)

    if args.sync and os.path.exists(csv_path):
        try:
            existing_df = pd.read_csv(csv_path)
            if not existing_df.empty:
                existing_df["date"] = existing_df["date"].astype(str)
                last_date = existing_df["date"].max()
                if last_date >= args.end:
                    return existing_df
                sync_start = (datetime.strptime(last_date, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
                ranges = split_date_range(sync_start, args.end, args.chunk_days)
        except Exception as e:
            print(f"  {symbol}: Sync read error ({e}), running full fetch.")
            existing_df = None

    session = requests.Session()
    headers = {
        "Cookie": cookie_header,
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Python/3.x NVDRStudy",
    }
    new_rows = []
    for r_start, r_end in ranges:
        url = build_url(args.base_url, symbol, r_start, r_end)
        resp = session.get(url, headers=headers, timeout=30)
        resp.raise_for_status()
        new_rows.extend(parse_rows(resp.text))

    frames = []
    if existing_df is not None and not existing_df.empty:
        frames.append(existing_df)
    if new_rows:
        frames.append(pd.DataFrame(new_rows))
    if not frames:
        return pd.DataFrame()

    combined = pd.concat(frames, ignore_index=True)
    combined = combined.drop_duplicates(subset=["date"]).sort_values("date").reset_index(drop=True)
    return combined


def load_data(symbols, sector_map, args, raw_dir):
    """Load existing raw CSVs (--build-only) or fetch/sync from SETSMART."""
    all_frames = []
    failures = []

    if args.build_only:
        print(f"Build-only mode: loading raw CSVs from {raw_dir}...")
        for sym in symbols:
            csv_path = os.path.join(raw_dir, f"{sym}_nvdr_value.csv")
            if not os.path.exists(csv_path):
                failures.append((sym, "CSV not found"))
                continue
            df = pd.read_csv(csv_path)
            if df.empty:
                continue
            df["date"] = df["date"].astype(str)
            df["symbol"] = sym
            df["sector"] = sector_map.get(sym, df["sector"].iloc[0] if "sector" in df.columns else "Unknown")
            df = df.drop_duplicates(subset=["date"]).sort_values("date").reset_index(drop=True)
            all_frames.append(df)
        return all_frames, failures

    if not os.path.exists(args.cookie_file):
        print(f"Error: Cookie file not found: {args.cookie_file}")
        sys.exit(1)
    with open(args.cookie_file, "r", encoding="utf-8") as f:
        cookie_header = f.read().strip()

    print(f"Syncing NVDR history for {len(symbols)} symbols ({args.start} to {args.end})...")

    def _worker(sym):
        try:
            df = fetch_symbol(sym, args, cookie_header, raw_dir)
            return True, sym, df, None
        except Exception as exc:
            return False, sym, None, str(exc)

    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        results = list(pool.map(_worker, symbols))

    for ok, sym, df, err in results:
        if not ok:
            failures.append((sym, err))
            continue
        if df is None or df.empty:
            continue
        df["symbol"] = sym
        df["sector"] = sector_map.get(sym, "Unknown")
        df["cumulative_net_mb"] = df["net_mb"].cumsum()
        df.to_csv(os.path.join(raw_dir, f"{sym}_nvdr_value.csv"), index=False)
        all_frames.append(df)

    return all_frames, failures


# ---------------------------------------------------------------------------
# Compact Web Data Export (single web_data.js — ~8x smaller than before)
# ---------------------------------------------------------------------------
def export_web_data(all_frames, site_dir, universe_label):
    full_df = pd.concat(all_frames, ignore_index=True)
    all_dates = sorted(full_df["date"].unique().tolist())
    date_to_idx = {d: i for i, d in enumerate(all_dates)}

    stocks_payload = {}
    for df in sorted(all_frames, key=lambda x: x["symbol"].iloc[0]):
        sym = df["symbol"].iloc[0]
        sec = df["sector"].iloc[0]
        idxs = [date_to_idx[d] for d in df["date"].tolist()]
        nets = [round(float(v), 2) for v in df["net_mb"].tolist()]
        turns = [round(float(v), 2) for v in df["buy_sell_mb"].tolist()]
        stocks_payload[sym] = {"s": sec, "i": idxs, "n": nets, "t": turns}

    sectors = sorted({v["s"] for v in stocks_payload.values()})
    payload = {
        "meta": {
            "generated": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "universe": universe_label,
            "count": len(stocks_payload),
            "sectorCount": len(sectors),
            "minDate": all_dates[0],
            "maxDate": all_dates[-1],
        },
        "dates": all_dates,
        "stocks": stocks_payload,
    }

    js_path = os.path.join(site_dir, "web_data.js")
    with open(js_path, "w", encoding="utf-8") as f:
        f.write("window.NVDR_DATA=")
        json.dump(payload, f, separators=(",", ":"))
        f.write(";")
    size_mb = os.path.getsize(js_path) / (1024 * 1024)
    print(f"Wrote {js_path} ({size_mb:.2f} MB)")
    return payload


# ---------------------------------------------------------------------------
# Single-File Infographic Generator (infographic.png only)
# ---------------------------------------------------------------------------
def _find_browser():
    for path in BROWSER_CANDIDATES:
        if os.path.exists(path):
            return path
    for cmd in ("msedge", "chrome", "google-chrome", "chromium"):
        found = shutil.which(cmd)
        if found:
            return found
    return None


def _heat_style(val, max_abs):
    if val is None or pd.isna(val):
        return "background:#F5F7F8;color:#7A868D"
    alpha = min(0.52, (abs(val) / max(max_abs, 1.0)) * 0.52)
    if val > 0:
        return f"background:rgba(30,122,95,{alpha:.3f});color:#165A45"
    if val < 0:
        return f"background:rgba(195,59,50,{alpha:.3f});color:#96241D"
    return "background:#F5F7F8;color:#7A868D"


def _build_infographic_html(full_df, logo_uri, universe_label, top_n, start_override=None):
    all_dates = sorted(full_df["date"].unique().tolist())
    max_date = all_dates[-1]
    ytd_start = start_override or f"{max_date[:4]}-01-01"

    period_df = full_df[full_df["date"] >= ytd_start].copy()
    if period_df.empty:
        period_df = full_df.copy()
        ytd_start = all_dates[0]

    actual_start = period_df["date"].min()
    last_10_dates = all_dates[-10:]
    last_5_dates = all_dates[-5:]
    last_3_dates = all_dates[-3:]
    m1_cutoff = (datetime.strptime(max_date, "%Y-%m-%d") - timedelta(days=31)).strftime("%Y-%m-%d")

    # KPI totals
    latest_df = full_df[full_df["date"] == max_date]
    kpi_latest = latest_df["net_mb"].sum()
    kpi_5d = full_df[full_df["date"].isin(last_5_dates)]["net_mb"].sum()
    kpi_1m = full_df[full_df["date"] > m1_cutoff]["net_mb"].sum()
    kpi_ytd = period_df["net_mb"].sum()

    # Sector summary
    sec_period = period_df.groupby("sector")["net_mb"].sum()
    sec_5d = full_df[full_df["date"].isin(last_5_dates)].groupby("sector")["net_mb"].sum()
    sec_1m = full_df[full_df["date"] > m1_cutoff].groupby("sector")["net_mb"].sum()
    sec_syms = full_df.groupby("sector")["symbol"].apply(lambda s: sorted(s.unique().tolist()))

    sector_rows = []
    for sec, net_val in sec_period.sort_values(ascending=False).items():
        syms = sec_syms.get(sec, [])
        preview = ", ".join(syms[:6]) + (f" +{len(syms) - 6}" if len(syms) > 6 else "")
        sector_rows.append({
            "sector": sec,
            "count": len(syms),
            "preview": preview,
            "net_5d": float(sec_5d.get(sec, 0.0)),
            "net_1m": float(sec_1m.get(sec, 0.0)),
            "net_period": float(net_val),
        })
    max_sec_abs = max((abs(r["net_period"]) for r in sector_rows), default=1.0) or 1.0

    # Sector 10D heatmap pivot
    recent_sec = full_df[full_df["date"].isin(last_10_dates)].groupby(["sector", "date"])["net_mb"].sum().unstack(fill_value=0.0)
    recent_sec = recent_sec.reindex(columns=last_10_dates, fill_value=0.0)
    heat_max = float(recent_sec.abs().to_numpy().max()) if not recent_sec.empty else 1.0

    # Stock summary (period + last 3 days + 5D)
    stk_period = period_df.groupby(["symbol", "sector"])["net_mb"].sum().reset_index()
    stk_5d = full_df[full_df["date"].isin(last_5_dates)].groupby("symbol")["net_mb"].sum()
    stk_daily = full_df[full_df["date"].isin(last_3_dates)].pivot_table(index="symbol", columns="date", values="net_mb", aggfunc="sum")
    stk_period["net_5d"] = stk_period["symbol"].map(stk_5d).fillna(0.0)
    for d in last_3_dates:
        stk_period[d] = stk_period["symbol"].map(stk_daily[d] if d in stk_daily.columns else {}).fillna(0.0)

    top_buy = stk_period.sort_values("net_mb", ascending=False).head(top_n)
    top_sell = stk_period.sort_values("net_mb", ascending=True).head(top_n)

    # Latest day top 5 buy / sell
    latest_sorted = latest_df.sort_values("net_mb", ascending=False)
    ytd_map = dict(zip(stk_period["symbol"], stk_period["net_mb"]))
    top5_buy = latest_sorted.head(5)
    top5_sell = latest_sorted.tail(5).iloc[::-1]

    def _cls(v):
        return "up" if v > 0 else ("dn" if v < 0 else "fl")

    # Build Sector summary HTML rows
    sec_table_html = []
    for r in sector_rows:
        bar_w = min(100.0, abs(r["net_period"]) / max_sec_abs * 100.0)
        bar_col = "#1E7A5F" if r["net_period"] >= 0 else "#C33B32"
        sec_table_html.append(f"""
        <tr>
          <td class="l sym-sec">{html.escape(r['sector'])}</td>
          <td class="l syms"><span class="cnt">{r['count']}</span> {html.escape(r['preview'])}</td>
          <td class="{_cls(r['net_5d'])}">{fmt_num(r['net_5d'], 0, signed=True)}</td>
          <td class="{_cls(r['net_1m'])}">{fmt_num(r['net_1m'], 0, signed=True)}</td>
          <td class="net-col {_cls(r['net_period'])}">
            <div>{fmt_num(r['net_period'], 1, signed=True)}</div>
            <div class="mbar"><i style="width:{bar_w:.1f}%;background:{bar_col}"></i></div>
          </td>
        </tr>""")

    # Build Sector heatmap rows (aligned to exact same sector order!)
    heat_headers = "".join(
        f'<th class="{"asof" if i == len(last_10_dates) - 1 else ""}">{fmt_short_date(d)}</th>'
        for i, d in enumerate(last_10_dates)
    )
    heat_rows_html = []
    for r in sector_rows:
        sec = r["sector"]
        cells = []
        for i, d in enumerate(last_10_dates):
            v = float(recent_sec.loc[sec, d]) if sec in recent_sec.index else 0.0
            asof_cls = " asof" if i == len(last_10_dates) - 1 else ""
            cells.append(f'<td class="hcell{asof_cls}" style="{_heat_style(v, heat_max)}">{fmt_num(v, 0)}</td>')
        heat_rows_html.append(f'<tr><td class="l sym-sec">{html.escape(sec)}</td>{"".join(cells)}</tr>')

    # Build Top Buy / Top Sell stock rows
    d3_headers = "".join(f"<th>{fmt_short_date(d)}</th>" for d in last_3_dates)
    def _mover_rows(df_part, accent_cls):
        out = []
        for idx, row in enumerate(df_part.itertuples(), 1):
            d_cells = "".join(
                f'<td class="{_cls(df_part.loc[row.Index, d])}">{fmt_num(df_part.loc[row.Index, d], 1)}</td>'
                for d in last_3_dates
            )
            out.append(f"""
            <tr>
              <td class="rank">{idx}</td>
              <td class="l sym {accent_cls}">{html.escape(row.symbol)}</td>
              <td class="l muted">{html.escape(row.sector)}</td>
              <td class="bold {_cls(row.net_mb)}">{fmt_num(row.net_mb, 1, signed=True)}</td>
              <td class="{_cls(row.net_5d)}">{fmt_num(row.net_5d, 1, signed=True)}</td>
              {d_cells}
            </tr>""")
        return "".join(out)

    # Build Top 5 Latest Day cards
    def _top5_cards(df_part, accent_color):
        cards = []
        for idx, row in enumerate(df_part.itertuples(), 1):
            ytd_v = ytd_map.get(row.symbol, 0.0)
            cards.append(f"""
            <div class="t5-card">
              <div class="t5-top"><span class="t5-rank">#{idx}</span><span class="t5-sec">{html.escape(row.sector)}</span></div>
              <div class="t5-sym" style="color:{accent_color}">{html.escape(row.symbol)}</div>
              <div class="t5-val {_cls(row.net_mb)}">{fmt_num(row.net_mb, 2, signed=True)} <span class="u">M฿</span></div>
              <div class="t5-sub">YTD: <span class="{_cls(ytd_v)}">{fmt_num(ytd_v, 0, signed=True)}</span></div>
            </div>""")
        return "".join(cards)

    period_label = f"{fmt_short_date(actual_start, True)} – {fmt_short_date(max_date, True)}"
    latest_label = fmt_short_date(max_date, True)
    logo_img = f'<img src="{logo_uri}" alt="UOB Kay Hian">' if logo_uri else ""

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<style>
:root {{
  --ink:#3F4C54; --red:#C33B32; --vino:#760E3A; --gold:#A89983;
  --steel:#DBE0E4; --up:#1E7A5F; --bg:#FFFFFF; --bg-alt:#F5F7F8;
  --line:#E2E7EA; --line-strong:#C7D0D5; --muted:#7A868D;
  --mono:"Cascadia Mono","Consolas","SF Mono",monospace;
  --sans:"Inter","Segoe UI",Arial,sans-serif;
}}
* {{ box-sizing:border-box; }}
html,body {{ margin:0; padding:0; background:var(--bg-alt); color:var(--ink); font-family:var(--sans); width:1600px; }}
.page {{ padding:22px 26px 24px; }}
.hdr {{
  display:flex; align-items:center; gap:18px; background:var(--bg);
  border:1px solid var(--line); border-bottom:3px solid var(--ink);
  border-radius:8px; padding:14px 20px; margin-bottom:16px;
}}
.hdr img {{ height:38px; width:auto; display:block; }}
.hdr-title h1 {{ margin:0; font-size:22px; font-weight:700; color:var(--vino); letter-spacing:.01em; }}
.hdr-title .sub {{ font-size:12.5px; color:var(--muted); margin-top:2px; }}
.hdr-kpis {{ margin-left:auto; display:flex; gap:10px; }}
.kpi {{
  background:var(--bg-alt); border:1px solid var(--line); border-radius:6px;
  padding:6px 14px; text-align:right; min-width:128px;
}}
.kpi .k {{ font-size:10px; text-transform:uppercase; letter-spacing:.06em; color:var(--muted); font-weight:700; }}
.kpi .v {{ font-family:var(--mono); font-size:16px; font-weight:700; margin-top:2px; }}
.up {{ color:var(--up); }} .dn {{ color:var(--red); }} .fl {{ color:var(--muted); }}
.bold {{ font-weight:700; }} .muted {{ color:var(--muted); }}

.grid-top {{ display:grid; grid-template-columns:1.05fr 1fr; gap:16px; margin-bottom:16px; align-items:stretch; }}
.grid-mid {{ display:grid; grid-template-columns:1fr 1fr; gap:16px; margin-bottom:16px; }}

.panel {{
  background:var(--bg); border:1px solid var(--line); border-radius:8px; overflow:hidden;
  display:flex; flex-direction:column;
}}
.panel h2 {{
  margin:0; padding:9px 14px; font-size:13.5px; font-weight:700; letter-spacing:.02em;
  background:var(--ink); color:#fff; display:flex; align-items:center; justify-content:space-between;
}}
.panel.vino h2 {{ background:var(--vino); }}
.panel.gold h2 {{ background:var(--gold); color:#2A2118; }}
.panel h2 span {{ font-size:11px; font-weight:400; opacity:.85; }}

table {{ border-collapse:collapse; width:100%; font-size:12px; }}
thead th {{
  background:var(--steel); color:var(--ink); font-size:10.5px; font-weight:700;
  text-transform:uppercase; letter-spacing:.03em; padding:6px 7px; text-align:right;
  border-bottom:1px solid var(--line-strong); white-space:nowrap;
}}
thead th.l {{ text-align:left; }}
thead th.asof {{ background:var(--ink); color:#fff; }}
tbody td {{
  padding:4.5px 7px; text-align:right; border-bottom:1px solid var(--line);
  font-family:var(--mono); font-variant-numeric:tabular-nums; white-space:nowrap;
}}
tbody td.l {{ text-align:left; font-family:var(--sans); }}
tbody tr:nth-child(even) {{ background:#FAFBFC; }}
td.sym-sec {{ font-weight:700; color:var(--ink); }}
td.syms {{ font-size:11px; color:var(--muted); max-width:255px; overflow:hidden; text-overflow:ellipsis; }}
.cnt {{
  display:inline-block; background:var(--steel); color:var(--ink); font-family:var(--mono);
  font-size:10px; font-weight:700; padding:1px 5px; border-radius:3px; margin-right:4px;
}}
td.net-col {{ font-weight:700; min-width:96px; }}
.mbar {{ height:3px; background:var(--steel); border-radius:2px; margin-top:2px; overflow:hidden; }}
.mbar i {{ display:block; height:100%; margin-left:auto; }}
td.hcell {{ text-align:center; font-size:11px; padding:4.5px 4px; font-weight:600; }}
td.hcell.asof {{ box-shadow:inset 1.5px 0 0 var(--ink), inset -1.5px 0 0 var(--ink); }}
td.rank {{ color:var(--muted); width:26px; font-size:11px; }}
td.sym {{ font-family:var(--mono); font-weight:700; font-size:12.5px; }}
.sym-buy {{ color:var(--up); }} .sym-sell {{ color:var(--red); }}

.legend {{
  margin-top:auto; padding:8px 14px; font-size:11px; color:var(--muted);
  border-top:1px solid var(--line); display:flex; align-items:center; gap:10px;
}}
.sw {{ width:14px; height:10px; border-radius:2px; display:inline-block; }}

.t5-strip {{
  display:grid; grid-template-columns:230px repeat(5, 1fr); gap:12px;
  background:var(--bg); border:1px solid var(--line); border-radius:8px;
  padding:10px; margin-bottom:12px; align-items:stretch;
}}
.t5-badge {{
  border-radius:6px; color:#fff; padding:12px 16px;
  display:flex; flex-direction:column; justify-content:space-between;
}}
.t5-badge.buy {{ background:var(--vino); }}
.t5-badge.sell {{ background:var(--red); }}
.t5-badge .bt {{ font-size:17px; font-weight:700; }}
.t5-badge .bs {{ font-size:11.5px; opacity:.88; }}
.t5-card {{
  background:var(--bg-alt); border:1px solid var(--line); border-radius:6px;
  padding:10px 13px; display:flex; flex-direction:column; justify-content:space-between;
}}
.t5-top {{ display:flex; justify-content:space-between; align-items:center; font-size:11px; color:var(--muted); }}
.t5-rank {{ font-family:var(--mono); font-weight:700; color:var(--gold); }}
.t5-sym {{ font-family:var(--mono); font-size:20px; font-weight:700; margin:2px 0; }}
.t5-val {{ font-family:var(--mono); font-size:15px; font-weight:700; }}
.t5-val .u {{ font-size:11px; font-weight:400; color:var(--muted); }}
.t5-sub {{ font-size:11px; color:var(--muted); margin-top:3px; font-family:var(--mono); }}

.foot {{
  display:flex; justify-content:space-between; font-size:11px; color:var(--muted); padding:4px 4px 0;
}}
</style>
</head>
<body>
<div class="page">
  <div class="hdr">
    {logo_img}
    <div class="hdr-title">
      <h1>NVDR Movement Summary ({period_label})</h1>
      <div class="sub">{html.escape(universe_label)} universe · {full_df['symbol'].nunique()} stocks · {full_df['sector'].nunique()} sectors · Net foreign NVDR value in Million Baht (M฿)</div>
    </div>
    <div class="hdr-kpis">
      <div class="kpi"><div class="k">Latest ({fmt_short_date(max_date)})</div><div class="v {_cls(kpi_latest)}">{fmt_num(kpi_latest, 0, signed=True)}</div></div>
      <div class="kpi"><div class="k">5D Net</div><div class="v {_cls(kpi_5d)}">{fmt_num(kpi_5d, 0, signed=True)}</div></div>
      <div class="kpi"><div class="k">1M Net</div><div class="v {_cls(kpi_1m)}">{fmt_num(kpi_1m, 0, signed=True)}</div></div>
      <div class="kpi"><div class="k">Period Net</div><div class="v {_cls(kpi_ytd)}">{fmt_num(kpi_ytd, 0, signed=True)}</div></div>
    </div>
  </div>

  <div class="grid-top">
    <section class="panel">
      <h2>Sector NVDR Summary <span>All {len(sector_rows)} sectors · ranked by period net (M฿)</span></h2>
      <table>
        <thead>
          <tr><th class="l">Sector</th><th class="l">Stocks</th><th>5D</th><th>1M</th><th>Period Net</th></tr>
        </thead>
        <tbody>{"".join(sec_table_html)}</tbody>
      </table>
    </section>

    <section class="panel gold">
      <h2>Sector Rotation Heatmap (Latest 10 Days) <span>Daily net NVDR (M฿) · latest right</span></h2>
      <table>
        <thead><tr><th class="l">Sector</th>{heat_headers}</tr></thead>
        <tbody>{"".join(heat_rows_html)}</tbody>
      </table>
      <div class="legend">
        <span class="sw" style="background:rgba(30,122,95,.52)"></span> Net Buy
        <span class="sw" style="background:rgba(195,59,50,.52)"></span> Net Sell
        <span>· Outlined column = latest trading day ({latest_label})</span>
      </div>
    </section>
  </div>

  <div class="grid-mid">
    <section class="panel">
      <h2>Top {top_n} NVDR Net Buy <span>Period total &amp; recent daily flow (M฿)</span></h2>
      <table>
        <thead><tr><th>#</th><th class="l">Symbol</th><th class="l">Sector</th><th>Period Net</th><th>5D</th>{d3_headers}</tr></thead>
        <tbody>{_mover_rows(top_buy, "sym-buy")}</tbody>
      </table>
    </section>

    <section class="panel vino">
      <h2>Top {top_n} NVDR Net Sell <span>Period total &amp; recent daily flow (M฿)</span></h2>
      <table>
        <thead><tr><th>#</th><th class="l">Symbol</th><th class="l">Sector</th><th>Period Net</th><th>5D</th>{d3_headers}</tr></thead>
        <tbody>{_mover_rows(top_sell, "sym-sell")}</tbody>
      </table>
    </section>
  </div>

  <div class="t5-strip">
    <div class="t5-badge buy">
      <div class="bt">Top 5 NVDR Buy</div>
      <div class="bs">Latest day: {latest_label}</div>
    </div>
    {_top5_cards(top5_buy, "#1E7A5F")}
  </div>

  <div class="t5-strip">
    <div class="t5-badge sell">
      <div class="bt">Top 5 NVDR Sell</div>
      <div class="bs">Latest day: {latest_label}</div>
    </div>
    {_top5_cards(top5_sell, "#C33B32")}
  </div>

  <div class="foot">
    <div>*Numbers in Million Baht (M฿). NVDR Net = Buy Value − Sell Value. 5D = last 5 trading days; 1M = last 1 month.</div>
    <div>Source: SETSMART · UOB Kay Hian Securities (Thailand) · Generated {datetime.now().strftime("%Y-%m-%d %H:%M")}</div>
  </div>
</div>
</body>
</html>"""


def generate_infographic(all_frames, site_dir, logo_uri, universe_label, top_n, start_override=None):
    """Render a single clean infographic.png with zero leftover intermediate files."""
    full_df = pd.concat(all_frames, ignore_index=True)
    html_doc = _build_infographic_html(full_df, logo_uri, universe_label, top_n, start_override)
    out_png = os.path.abspath(os.path.join(site_dir, "infographic.png"))

    browser = _find_browser()
    with tempfile.TemporaryDirectory(prefix="nvdr_infog_") as tmpdir:
        tmp_html = os.path.join(tmpdir, "infographic.html")
        with open(tmp_html, "w", encoding="utf-8") as f:
            f.write(html_doc)

        # Method 1: Playwright driving local Edge/Chrome -> exact full_page height!
        if browser:
            try:
                from playwright.sync_api import sync_playwright
                with sync_playwright() as p:
                    b = p.chromium.launch(executable_path=browser, headless=True)
                    page = b.new_page(viewport={"width": 1600, "height": 1200}, device_scale_factor=2)
                    page.goto(f"file:///{tmp_html.replace(os.sep, '/')}", wait_until="load")
                    page.screenshot(path=out_png, full_page=True)
                    b.close()
                print(f"Wrote {out_png} (via Playwright + {os.path.basename(browser)})")
                return True
            except Exception as e:
                print(f"  Playwright screenshot fallback ({e}), using headless browser CLI...")

            # Method 2: Direct headless Edge/Chrome CLI
            file_url = "file:///" + tmp_html.replace("\\", "/")
            cmd = [
                browser,
                "--headless=new",
                "--disable-gpu",
                "--hide-scrollbars",
                "--force-device-scale-factor=1.5",
                "--window-size=1600,1780",
                f"--screenshot={out_png}",
                file_url,
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            if res.returncode == 0 and os.path.exists(out_png):
                print(f"Wrote {out_png} (via headless {os.path.basename(browser)})")
                return True
            print(f"Warning: Headless browser failed to render infographic: {res.stderr.strip()}")
            return False

    print("Warning: No Chromium/Edge browser found; skipped infographic.png.")
    return False


# ---------------------------------------------------------------------------
# Modern 3-Tab Interactive Dashboard (Root Main Page: index.html)
# ---------------------------------------------------------------------------
DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>NVDR Foreign Flow &amp; Sector Trend | UOB Kay Hian</title>
<script src="https://cdn.plot.ly/plotly-2.35.2.min.js"></script>
<script src="web_data.js"></script>
<style>
:root{
  --ink:#3F4C54;
  --red:#C33B32;
  --vino:#760E3A;
  --gold:#A89983;
  --steel:#DBE0E4;
  --up:#1E7A5F;
  --bg:#FFFFFF;
  --bg-alt:#F5F7F8;
  --line:#E2E7EA;
  --line-strong:#C7D0D5;
  --muted:#7A868D;
  --radius:6px;
  --mono:"SF Mono",ui-monospace,"Cascadia Mono","Consolas","Roboto Mono",monospace;
  --sans:"Inter","Segoe UI",-apple-system,BlinkMacSystemFont,Helvetica,Arial,sans-serif;
}
*{box-sizing:border-box}
html,body{margin:0;padding:0}
body{
  font-family:var(--sans);
  background:var(--bg-alt);
  color:var(--ink);
  font-size:13px;
  -webkit-font-smoothing:antialiased;
}
.num{font-family:var(--mono);font-variant-numeric:tabular-nums}
.up{color:var(--up)}
.dn{color:var(--red)}
.fl{color:var(--muted)}
.bold{font-weight:700}

/* ---------- header ---------- */
header{
  position:sticky;top:0;z-index:40;
  display:flex;align-items:center;gap:16px;flex-wrap:wrap;
  padding:10px 22px;
  background:var(--bg);
  border-bottom:2px solid var(--ink);
}
header img{height:34px;width:auto;display:block}
.title-block{line-height:1.25}
.title-block h1{margin:0;font-size:15.5px;font-weight:700;letter-spacing:.02em}
.title-block .sub{font-size:11px;color:var(--muted)}
.header-spacer{flex:1}
.header-meta{
  display:flex;gap:18px;align-items:center;flex-wrap:wrap;
  font-size:11px;color:var(--muted);text-align:right;
}
.header-meta b{display:block;font-size:13px;color:var(--ink);font-family:var(--mono)}
.btn-infog{
  display:inline-flex;align-items:center;gap:5px;
  padding:6px 11px;border-radius:var(--radius);
  background:var(--vino);color:#fff;text-decoration:none;
  font-size:11.5px;font-weight:600;letter-spacing:.02em;
  transition:opacity .15s;
}
.btn-infog:hover{opacity:.88}

/* ---------- main container ---------- */
main{max-width:1460px;margin:0 auto;padding:16px 22px 54px}

/* ---------- kpi strip ---------- */
.strip{
  display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));
  gap:1px;background:var(--line);
  border:1px solid var(--line);border-radius:var(--radius);
  overflow:hidden;margin-bottom:14px;
}
.stat{background:var(--bg);padding:9px 12px}
.stat .k{font-size:10px;letter-spacing:.06em;text-transform:uppercase;color:var(--muted);font-weight:600}
.stat .v{font-size:16.5px;font-weight:600;font-family:var(--mono);margin-top:2px}
.stat .u{font-size:10px;color:var(--muted);font-weight:400;margin-left:3px}
.stat .s{font-size:10.5px;color:var(--muted);margin-top:2px;font-family:var(--mono)}
.breadth{display:flex;height:4px;margin-top:5px;border-radius:2px;overflow:hidden;background:var(--steel)}
.breadth i{display:block;height:100%}

/* ---------- tabs ---------- */
nav.tabs{display:flex;gap:3px;border-bottom:2px solid var(--ink);margin-bottom:14px;flex-wrap:wrap}
.tab{
  cursor:pointer;border:0;background:none;font-family:inherit;font-size:12.5px;font-weight:600;
  color:var(--muted);padding:9px 16px;border-radius:var(--radius) var(--radius) 0 0;
  transition:background .12s,color .12s;
}
.tab:hover{background:var(--bg);color:var(--ink)}
.tab.active{background:var(--ink);color:#fff}
.tab .badge{font-weight:400;opacity:.78;font-size:10.5px;margin-left:6px}

/* ---------- toolbar / pills ---------- */
.toolbar{
  display:flex;flex-wrap:wrap;gap:10px;align-items:center;
  background:var(--bg);border:1px solid var(--line);border-radius:var(--radius);
  padding:9px 13px;margin-bottom:14px;
}
.tb-group{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.tb-label{font-size:10.5px;font-weight:700;text-transform:uppercase;letter-spacing:.05em;color:var(--muted);margin-right:2px}
.tb-sep{width:1px;height:22px;background:var(--line);margin:0 4px}
.pill{
  cursor:pointer;border:1px solid var(--line-strong);background:var(--bg);color:var(--ink);
  font-family:inherit;font-size:11.5px;font-weight:600;padding:4px 10px;border-radius:4px;
  transition:all .12s;
}
.pill:hover{background:var(--bg-alt);border-color:var(--ink)}
.pill.active{background:var(--ink);color:#fff;border-color:var(--ink)}
.pill.vino.active{background:var(--vino);border-color:var(--vino);color:#fff}
.pill.up.active{background:var(--up);border-color:var(--up);color:#fff}
.pill.dn.active{background:var(--red);border-color:var(--red);color:#fff}
input[type="date"],input[type="text"],select.ctrl{
  border:1px solid var(--line-strong);border-radius:4px;padding:4px 8px;
  font-family:var(--sans);font-size:12px;color:var(--ink);background:var(--bg);
}
input[type="date"]{font-family:var(--mono);font-size:11.5px}
.btn-sm{
  cursor:pointer;border:0;border-radius:4px;padding:5px 11px;
  background:var(--ink);color:#fff;font-size:11.5px;font-weight:600;
}
.btn-sm:hover{opacity:.88}
.btn-sm.ghost{background:var(--steel);color:var(--ink)}

/* ---------- panels & grids ---------- */
.grid-2{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin-bottom:14px}
.grid-info{display:grid;grid-template-columns:1fr 1.15fr;gap:14px;margin-bottom:14px}
@media (max-width:1120px){
  .grid-2,.grid-info{grid-template-columns:1fr}
}
.panel{
  background:var(--bg);border:1px solid var(--line);
  border-radius:var(--radius);margin-bottom:14px;overflow:hidden;
}
.grid-2 .panel,.grid-info .panel{margin-bottom:0}
.panel > h2{
  margin:0;padding:9px 13px;font-size:12px;font-weight:700;letter-spacing:.03em;
  background:var(--ink);color:#fff;
  display:flex;align-items:center;gap:10px;flex-wrap:wrap;
}
.panel > h2 .note{font-weight:400;font-size:10.5px;opacity:.82;margin-left:auto;text-align:right}
.panel.vino > h2{background:var(--vino)}
.panel.gold > h2{background:var(--gold);color:#2A2118}
.scroll{overflow-x:auto}
.scroll-y{max-height:560px;overflow-y:auto}

/* ---------- tables ---------- */
table{border-collapse:separate;border-spacing:0;width:100%;font-size:12px}
thead th{
  position:sticky;top:0;z-index:2;
  background:var(--steel);color:var(--ink);
  font-size:10.5px;font-weight:700;letter-spacing:.03em;text-transform:uppercase;
  padding:6px 8px;text-align:right;white-space:nowrap;
  border-bottom:1px solid var(--line-strong);
  cursor:pointer;user-select:none;
}
thead th:hover{background:#CBD3D8}
thead th.nosort{cursor:default}
thead th.nosort:hover{background:var(--steel)}
thead th.l{text-align:left}
thead th.c{text-align:center}
thead th .arrow{opacity:.45;font-size:9px;margin-left:2px}
thead th.sorted{background:var(--ink);color:#fff}
thead th.sorted .arrow{opacity:1}
thead th.asof{background:var(--ink);color:#fff}
tbody td{
  padding:4.5px 8px;text-align:right;white-space:nowrap;
  border-bottom:1px solid var(--line);
  font-family:var(--mono);font-variant-numeric:tabular-nums;
}
tbody td.l{text-align:left;font-family:var(--sans)}
tbody td.c{text-align:center}
tbody tr:nth-child(even){background:#FAFBFC}
tbody tr:hover{background:#EEF2F4}
tbody tr.clickable{cursor:pointer}
tbody tr.selected-row{background:#EDF4F1}
td.rank{color:var(--muted);font-size:11px;width:28px}
td.sym{font-weight:700;font-family:var(--mono);letter-spacing:.02em}
td.sec-name{color:var(--muted);font-size:11px}
td.cell{font-size:11px;padding:3px 5px;min-width:54px;text-align:center}
td.cell.asof{box-shadow:inset 1px 0 0 var(--ink),inset -1px 0 0 var(--ink)}
.empty{padding:26px 14px;text-align:center;color:var(--muted);font-size:12px}
.legend{display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-size:10.5px;color:var(--muted);padding:7px 13px;border-top:1px solid var(--line)}
.legend .sw{width:14px;height:10px;border-radius:2px;display:inline-block}

/* ---------- top 5 highlight strips (summary infographic feel) ---------- */
.t5-row{
  display:grid;grid-template-columns:195px repeat(5,minmax(0,1fr));gap:8px;
  background:var(--bg);border:1px solid var(--line);border-radius:var(--radius);
  padding:8px;margin-bottom:10px;
}
@media (max-width:960px){.t5-row{grid-template-columns:repeat(2,1fr)}}
.t5-head{
  border-radius:5px;color:#fff;padding:10px 13px;
  display:flex;flex-direction:column;justify-content:space-between;
}
.t5-head.buy{background:var(--vino)}
.t5-head.sell{background:var(--red)}
.t5-head .t{font-size:13.5px;font-weight:700}
.t5-head .d{font-size:11px;opacity:.85;font-family:var(--mono)}
.t5-card{
  background:var(--bg-alt);border:1px solid var(--line);border-radius:5px;
  padding:8px 10px;cursor:pointer;transition:border-color .12s,background .12s;
}
.t5-card:hover{border-color:var(--ink);background:#EEF2F4}
.t5-meta{display:flex;justify-content:space-between;font-size:10.5px;color:var(--muted)}
.t5-rank{font-family:var(--mono);font-weight:700;color:var(--gold)}
.t5-sym{font-family:var(--mono);font-size:16px;font-weight:700;margin:2px 0}
.t5-val{font-family:var(--mono);font-size:13px;font-weight:700}
.t5-sub{font-size:10.5px;color:var(--muted);font-family:var(--mono);margin-top:2px}

/* ---------- sector strip (matching daily_market_movement) ---------- */
.sectors{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:1px;background:var(--line);padding:1px}
@media (max-width:1120px){.sectors{grid-template-columns:repeat(auto-fill,minmax(140px,1fr))}}
.sec{
  background:var(--bg);padding:7px 10px;min-width:0;
  cursor:pointer;transition:background .12s;
}
.sec:hover{background:#EEF2F4}
.sec.active{background:#EEF2F4;box-shadow:inset 0 2px 0 var(--vino)}
.sec .n{font-size:10.5px;color:var(--muted);display:flex;justify-content:space-between;gap:4px}
.sec .v{font-family:var(--mono);font-size:13px;font-weight:600;margin-top:1px}
.sec .bar{height:3px;margin-top:4px;background:var(--steel);border-radius:2px;overflow:hidden}
.sec .bar i{display:block;height:100%}

/* ---------- micro bars & badges ---------- */
.fbar{display:inline-flex;align-items:center;gap:6px;justify-content:flex-end}
.fbar-track{width:64px;height:6px;background:var(--steel);border-radius:3px;overflow:hidden;display:inline-block}
.fbar-track i{display:block;height:100%}
.sig{
  display:inline-block;padding:2px 7px;border-radius:10px;
  font-size:10.5px;font-weight:700;font-family:var(--sans);letter-spacing:.02em;
}
.sig-acc{background:#E3F3EE;color:#145A45}
.sig-mom{background:#E8F1F8;color:#184E77}
.sig-trn{background:#FBF3E4;color:#7B5B17}
.sig-sel{background:#FCEAE8;color:#9B251E}
.sig-mix{background:var(--bg-alt);color:var(--muted)}

/* ---------- chip selector & chart area ---------- */
.chips{display:flex;flex-wrap:wrap;gap:5px;padding:10px 13px;border-bottom:1px solid var(--line);background:#FAFBFC}
.chip{
  cursor:pointer;border:1px solid var(--line-strong);background:var(--bg);color:var(--ink);
  padding:3px 9px;border-radius:12px;font-size:11.5px;font-weight:600;
  display:inline-flex;align-items:center;gap:5px;transition:all .12s;
}
.chip:hover{border-color:var(--ink)}
.chip.on{background:var(--ink);color:#fff;border-color:var(--ink)}
.chip .x{opacity:.7;font-size:12px;line-height:1}
.chart-box{padding:8px 12px 6px;min-height:370px}
.cmp-cards{
  display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));
  gap:1px;background:var(--line);border-top:1px solid var(--line);
}
.cmp-card{background:var(--bg);padding:8px 11px}
.cmp-card .h{display:flex;justify-content:space-between;align-items:center;margin-bottom:4px}
.cmp-card .h b{font-family:var(--mono);font-size:13px}
.cmp-card .h span{font-size:10.5px;color:var(--muted)}
.cmp-card .m{display:grid;grid-template-columns:1fr 1fr;gap:2px 8px;font-size:11px;font-family:var(--mono)}
.cmp-card .m span{color:var(--muted);font-family:var(--sans);font-size:10px}

footer{padding:14px 4px 10px;font-size:10.5px;color:var(--muted);line-height:1.7}
footer b{color:var(--ink)}
</style>
</head>
<body>

<header>
  __LOGO_IMG__
  <div class="title-block">
    <h1>NVDR Foreign Flow &amp; Sector Trend</h1>
    <div class="sub" id="hdr-sub">SET100 · movement summary, sectoral rotation &amp; multi-horizon accumulation</div>
  </div>
  <div class="header-spacer"></div>
  <div class="header-meta">
    <div>Latest day<b id="hdr-date">—</b></div>
    <div>Latest net (M฿)<b id="hdr-latest">—</b></div>
    <div>YTD net (M฿)<b id="hdr-ytd">—</b></div>
    <div>Built<b id="hdr-built">—</b></div>
    <a class="btn-infog" href="infographic.png" target="_blank" title="Open printable infographic PNG">Infographic PNG ↗</a>
  </div>
</header>

<main>
  <div class="strip" id="strip"></div>
  <nav class="tabs" id="tabs"></nav>
  <div id="view"></div>
  <footer id="footer"></footer>
</main>

<script>
const RAW = window.NVDR_DATA;
const PALETTE = ['#3F4C54','#760E3A','#1E7A5F','#C33B32','#A89983','#2B6CB0','#B7791F','#5A67D8','#2C7A7B','#9B2C2C'];

/* ---------- formatters ---------- */
const normZero = (v, d) => Math.abs(Number(v.toFixed(d))) === 0 ? 0 : v;
const nf = (v, d = 1) => (v === null || v === undefined || Number.isNaN(v))
  ? '<span class="fl">–</span>'
  : normZero(v, d).toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d });
const sgn = (v, d = 1) => {
  if (v === null || v === undefined || Number.isNaN(v)) return '<span class="fl">–</span>';
  const z = normZero(v, d);
  return (z > 0 ? '+' : '') + z.toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d });
};
const cls = v => (v === null || v === undefined) ? 'fl' : (v > 0 ? 'up' : v < 0 ? 'dn' : 'fl');
const esc = s => String(s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

const MONTHS = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
function fmtDate(iso, withYear = false) {
  if (!iso) return '—';
  const [y, m, d] = iso.split('-').map(Number);
  return withYear ? `${d} ${MONTHS[m - 1]} ${y}` : `${d} ${MONTHS[m - 1]}`;
}
function shiftMonths(iso, months) {
  const dt = new Date(iso + 'T00:00:00');
  dt.setMonth(dt.getMonth() + months);
  return dt.toISOString().slice(0, 10);
}

/* ---------- precompute horizon indices & fast lookup ---------- */
const DATES = RAW.dates;
const N_DATES = DATES.length;
const MAX_DATE = RAW.meta.maxDate;
const MIN_DATE = RAW.meta.minDate;

function firstIdxOnOrAfter(targetIso) {
  let lo = 0, hi = N_DATES - 1, ans = N_DATES;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (DATES[mid] >= targetIso) { ans = mid; hi = mid - 1; } else { lo = mid + 1; }
  }
  return ans;
}
function lastIdxOnOrBefore(targetIso) {
  let lo = 0, hi = N_DATES - 1, ans = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (DATES[mid] <= targetIso) { ans = mid; lo = mid + 1; } else { hi = mid - 1; }
  }
  return ans;
}

const IDX_LATEST = N_DATES - 1;
const IDX_5D = Math.max(0, N_DATES - 5);
const IDX_10D = Math.max(0, N_DATES - 10);
const IDX_1M = firstIdxOnOrAfter(shiftMonths(MAX_DATE, -1));
const IDX_3M = firstIdxOnOrAfter(shiftMonths(MAX_DATE, -3));
const IDX_YTD = firstIdxOnOrAfter(MAX_DATE.slice(0, 4) + '-01-01');
const IDX_1Y = firstIdxOnOrAfter(shiftMonths(MAX_DATE, -12));
const IDX_3Y = firstIdxOnOrAfter(shiftMonths(MAX_DATE, -36));

const HORIZON_START = {
  '5D': DATES[IDX_5D],
  '1M': DATES[IDX_1M] || MIN_DATE,
  '3M': DATES[IDX_3M] || MIN_DATE,
  'YTD': DATES[IDX_YTD] || MIN_DATE,
  '1Y': DATES[IDX_1Y] || MIN_DATE,
  '3Y': DATES[IDX_3Y] || MIN_DATE,
  'ALL': MIN_DATE,
};

const SYMBOLS = Object.keys(RAW.stocks).sort();
const SECTORS = [...new Set(SYMBOLS.map(s => RAW.stocks[s].s))].sort();

/* Build dense per-stock multi-horizon metrics once at load */
const STOCK_METRICS = [];
const STOCK_MAP = {};
const SECTOR_DAILY = {}; // sector -> Float64Array(N_DATES)
const SECTOR_TURN = {};  // sector -> Float64Array(N_DATES)
SECTORS.forEach(sec => {
  SECTOR_DAILY[sec] = new Float64Array(N_DATES);
  SECTOR_TURN[sec] = new Float64Array(N_DATES);
});

SYMBOLS.forEach(sym => {
  const st = RAW.stocks[sym];
  const sec = st.s;
  const secNetArr = SECTOR_DAILY[sec];
  const secTurnArr = SECTOR_TURN[sec];

  let latest = 0, n5 = 0, n1m = 0, n3m = 0, nYtd = 0, turnYtd = 0;
  let pos5 = 0, days5 = 0, pos1m = 0, days1m = 0;
  const last10 = new Array(Math.min(10, N_DATES)).fill(0);
  const last10Base = N_DATES - last10.length;

  const idxs = st.i, nets = st.n, turns = st.t;
  for (let k = 0; k < idxs.length; k++) {
    const di = idxs[k], nv = nets[k], tv = turns[k];
    secNetArr[di] += nv;
    secTurnArr[di] += tv;
    if (di === IDX_LATEST) latest += nv;
    if (di >= IDX_5D) { n5 += nv; days5++; if (nv > 0) pos5++; }
    if (di >= IDX_1M) { n1m += nv; days1m++; if (nv > 0) pos1m++; }
    if (di >= IDX_3M) n3m += nv;
    if (di >= IDX_YTD) { nYtd += nv; turnYtd += tv; }
    if (di >= last10Base) last10[di - last10Base] = nv;
  }

  const posCount = (n5 > 0 ? 1 : 0) + (n1m > 0 ? 1 : 0) + (n3m > 0 ? 1 : 0) + (nYtd > 0 ? 1 : 0);
  let sigCode = 'mix', sigLabel = 'Mixed', sigRank = 2;
  if (n5 > 0 && n1m > 0 && n3m > 0 && nYtd > 0) { sigCode = 'acc'; sigLabel = '4/4 Accum'; sigRank = 5; }
  else if (n5 > 0 && n1m > 0 && nYtd < 0) { sigCode = 'trn'; sigLabel = 'Turnaround'; sigRank = 4; }
  else if (n5 > 0 && n1m > 0) { sigCode = 'mom'; sigLabel = 'Momentum'; sigRank = 3; }
  else if (n5 < 0 && n1m < 0 && n3m < 0 && nYtd < 0) { sigCode = 'sel'; sigLabel = '4/4 Sell'; sigRank = 0; }
  else if (posCount >= 3) { sigCode = 'mom'; sigLabel = '3/4 Buy'; sigRank = 3; }

  const rec = {
    sym, sec, latest, n5, n1m, n3m, nYtd, turnYtd,
    pos5, days5, pos1m, days1m,
    pos5Ratio: days5 ? pos5 / days5 : 0,
    pos1mRatio: days1m ? pos1m / days1m : 0,
    last10, posCount, sigCode, sigLabel, sigRank,
  };
  STOCK_METRICS.push(rec);
  STOCK_MAP[sym] = rec;
});

function rangeStatsForStock(sym, startIdx, endIdx) {
  const st = RAW.stocks[sym];
  let net = 0, turn = 0;
  const idxs = st.i, nets = st.n, turns = st.t;
  for (let k = 0; k < idxs.length; k++) {
    const di = idxs[k];
    if (di < startIdx) continue;
    if (di > endIdx) break;
    net += nets[k];
    turn += turns[k];
  }
  return { net, turn };
}

function rangeSeriesForStock(sym, startIdx, endIdx) {
  const st = RAW.stocks[sym];
  const x = [], daily = [], cum = [];
  let run = 0;
  const idxs = st.i, nets = st.n;
  for (let k = 0; k < idxs.length; k++) {
    const di = idxs[k];
    if (di < startIdx) continue;
    if (di > endIdx) break;
    run += nets[k];
    x.push(DATES[di]);
    daily.push(nets[k]);
    cum.push(run);
  }
  return { x, daily, cum };
}

function rangeSeriesForSector(sec, startIdx, endIdx) {
  const arr = SECTOR_DAILY[sec];
  const x = [], daily = [], cum = [];
  let run = 0;
  for (let di = startIdx; di <= endIdx; di++) {
    const v = arr[di];
    run += v;
    x.push(DATES[di]);
    daily.push(v);
    cum.push(run);
  }
  return { x, daily, cum, total: run };
}

/* ---------- UI state ---------- */
const defaultTopAcc = [...STOCK_METRICS]
  .filter(r => r.sigCode === 'acc')
  .sort((a, b) => b.n1m - a.n1m)
  .slice(0, 5)
  .map(r => r.sym);
const defaultPinned = defaultTopAcc.length >= 3
  ? defaultTopAcc
  : [...STOCK_METRICS].sort((a, b) => b.n5 - a.n5).slice(0, 5).map(r => r.sym);

const defaultSecOrder = SECTORS
  .map(sec => ({ sec, ytd: rangeSeriesForSector(sec, IDX_YTD, IDX_LATEST).total }))
  .sort((a, b) => b.ytd - a.ytd);
const defaultSelectedSectors = [
  ...defaultSecOrder.slice(0, 4).map(x => x.sec),
  ...defaultSecOrder.slice(-2).map(x => x.sec),
];

const STATE = {
  tab: 'summary',
  sumPeriod: 'YTD',
  sumStart: HORIZON_START.YTD,
  sumEnd: MAX_DATE,

  secPeriod: 'YTD',
  secStart: HORIZON_START.YTD,
  secEnd: MAX_DATE,
  secSelected: [...new Set(defaultSelectedSectors)],
  secFocus: defaultSecOrder[0] ? defaultSecOrder[0].sec : SECTORS[0],
  secChartMode: 'cum',

  indFilter: 'all',
  indSector: 'ALL',
  indQuery: '',
  indPeriod: '3M',
  indStart: HORIZON_START['3M'],
  indEnd: MAX_DATE,
  indPinned: defaultPinned,
  indChartMode: 'cum',

  sort: {
    sumSec: { col: 3, dir: 'desc' },
    secMat: { col: 7, dir: 'desc' },
    secCon: { col: 6, dir: 'desc' },
    indTbl: { col: 5, dir: 'desc' },
  },
};

/* ---------- generic sortable table helper (daily_market_movement style) ---------- */
function renderTable(key, cols, rows, opts = {}) {
  if (!rows.length) return `<div class="empty">${opts.emptyMsg || 'No matching rows.'}</div>`;
  const st = STATE.sort[key];
  const body = rows.slice();
  if (st && cols[st.col] && cols[st.col].k !== undefined) {
    const k = cols[st.col].k;
    body.sort((A, B) => {
      const a = typeof k === 'function' ? k(A) : A[k];
      const b = typeof k === 'function' ? k(B) : B[k];
      if (a === null || a === undefined) return 1;
      if (b === null || b === undefined) return -1;
      const d = typeof a === 'string' ? a.localeCompare(b) : a - b;
      return st.dir === 'asc' ? d : -d;
    });
  }
  const head = cols.map((c, i) => {
    const sortable = c.s !== false;
    const on = st && st.col === i;
    const arrow = on ? (st.dir === 'asc' ? '▲' : '▼') : (sortable ? '⇅' : '');
    const align = c.a === 'l' ? 'l ' : (c.a === 'c' ? 'c ' : '');
    return `<th class="${align}${c.hcl ? c.hcl + ' ' : ''}${sortable ? '' : 'nosort '}${on ? 'sorted' : ''}"
      ${sortable ? `data-sort-t="${key}" data-sort-c="${i}"` : ''}>${esc(c.t)}<span class="arrow">${arrow}</span></th>`;
  }).join('');

  const trs = body.map((r, i) => {
    const rowCls = opts.rowClass ? opts.rowClass(r) : '';
    const rowAttr = opts.rowAttr ? opts.rowAttr(r) : '';
    return `<tr class="${rowCls}" ${rowAttr}>` + cols.map(c => {
      const align = c.a === 'l' ? ' l' : (c.a === 'c' ? ' c' : '');
      return `<td class="${(c.cl || '') + align}">${c.f(r, i)}</td>`;
    }).join('') + '</tr>';
  }).join('');

  return `<div class="scroll ${opts.scrollY ? 'scroll-y' : ''}"><table><thead><tr>${head}</tr></thead><tbody>${trs}</tbody></table></div>`;
}

function heatBg(v, maxAbs) {
  if (!v) return '';
  const a = Math.min(0.45, Math.abs(v) / Math.max(maxAbs, 1) * 0.45);
  return v > 0 ? `rgba(30,122,95,${a.toFixed(3)})` : `rgba(195,59,50,${a.toFixed(3)})`;
}

function heatCell(v, maxAbs, dec = 1) {
  const bg = heatBg(v, maxAbs);
  return `<span style="display:block;margin:-3px -5px;padding:3px 5px;background:${bg}" class="${cls(v)}">${nf(v, dec)}</span>`;
}

function sparkBars(vals) {
  const maxAbs = Math.max(...vals.map(v => Math.abs(v)), 1);
  const w = 86, h = 20, mid = 10, bw = 6, gap = 2;
  const rects = vals.map((v, i) => {
    const bh = Math.max(1.5, Math.abs(v) / maxAbs * 9);
    const y = v >= 0 ? mid - bh : mid;
    const fill = v > 0 ? '#1E7A5F' : (v < 0 ? '#C33B32' : '#DBE0E4');
    return `<rect x="${i * (bw + gap) + 3}" y="${y.toFixed(1)}" width="${bw}" height="${bh.toFixed(1)}" rx="1" fill="${fill}"><title>${fmtDate(DATES[N_DATES - vals.length + i])}: ${v > 0 ? '+' : ''}${v.toFixed(1)} M฿</title></rect>`;
  }).join('');
  return `<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" style="vertical-align:middle"><line x1="0" y1="${mid}" x2="${w}" y2="${mid}" stroke="#C7D0D5" stroke-width="0.8"/>${rects}</svg>`;
}

/* ---------- header & KPI strip ---------- */
function renderHeaderAndStrip() {
  const totLatest = STOCK_METRICS.reduce((s, r) => s + r.latest, 0);
  const tot5d = STOCK_METRICS.reduce((s, r) => s + r.n5, 0);
  const tot1m = STOCK_METRICS.reduce((s, r) => s + r.n1m, 0);
  const tot3m = STOCK_METRICS.reduce((s, r) => s + r.n3m, 0);
  const totYtd = STOCK_METRICS.reduce((s, r) => s + r.nYtd, 0);

  const buyCnt = STOCK_METRICS.filter(r => r.latest > 0).length;
  const sellCnt = STOCK_METRICS.filter(r => r.latest < 0).length;
  const flatCnt = STOCK_METRICS.length - buyCnt - sellCnt;
  const accCnt = STOCK_METRICS.filter(r => r.sigCode === 'acc').length;
  const topSec = defaultSecOrder[0];
  const top5dStk = [...STOCK_METRICS].sort((a, b) => b.n5 - a.n5)[0];

  document.getElementById('hdr-sub').textContent =
    `${RAW.meta.universe} · ${RAW.meta.count} stocks · ${RAW.meta.sectorCount} sectors · history ${fmtDate(MIN_DATE, true)} – ${fmtDate(MAX_DATE, true)}`;
  document.getElementById('hdr-date').textContent = fmtDate(MAX_DATE, true);
  document.getElementById('hdr-latest').innerHTML = `<span class="${cls(totLatest)}">${sgn(totLatest, 0)}</span>`;
  document.getElementById('hdr-ytd').innerHTML = `<span class="${cls(totYtd)}">${sgn(totYtd, 0)}</span>`;
  document.getElementById('hdr-built').textContent = RAW.meta.generated;

  document.getElementById('strip').innerHTML = `
    <div class="stat"><div class="k">Latest Day (${fmtDate(MAX_DATE)})</div><div class="v ${cls(totLatest)}">${sgn(totLatest, 1)}<span class="u">M฿</span></div></div>
    <div class="stat"><div class="k">5D Net Flow</div><div class="v ${cls(tot5d)}">${sgn(tot5d, 0)}<span class="u">M฿</span></div></div>
    <div class="stat"><div class="k">1M Net Flow</div><div class="v ${cls(tot1m)}">${sgn(tot1m, 0)}<span class="u">M฿</span></div></div>
    <div class="stat"><div class="k">3M Net Flow</div><div class="v ${cls(tot3m)}">${sgn(tot3m, 0)}<span class="u">M฿</span></div></div>
    <div class="stat"><div class="k">YTD Net Flow</div><div class="v ${cls(totYtd)}">${sgn(totYtd, 0)}<span class="u">M฿</span></div></div>
    <div class="stat">
      <div class="k">Latest Breadth</div>
      <div class="v"><span class="up">${buyCnt}</span><span class="u">buy /</span><span class="dn">${sellCnt}</span><span class="u">sell</span></div>
      <div class="breadth">
        <i style="width:${buyCnt / STOCK_METRICS.length * 100}%;background:var(--up)"></i>
        <i style="width:${flatCnt / STOCK_METRICS.length * 100}%;background:var(--gold)"></i>
        <i style="width:${sellCnt / STOCK_METRICS.length * 100}%;background:var(--red)"></i>
      </div>
    </div>
    <div class="stat"><div class="k">4/4 Accumulating</div><div class="v up">${accCnt}<span class="u">stocks</span></div><div class="s">5D·1M·3M·YTD &gt; 0</div></div>
    <div class="stat"><div class="k">Lead Sector (YTD)</div><div class="v" style="font-size:14.5px">${esc(topSec.sec)}</div><div class="s ${cls(topSec.ytd)}">${sgn(topSec.ytd, 0)} M฿</div></div>
    <div class="stat"><div class="k">Top 5D Buyer</div><div class="v" style="font-size:14.5px">${esc(top5dStk.sym)}</div><div class="s ${cls(top5dStk.n5)}">${sgn(top5dStk.n5, 0)} M฿</div></div>`;
}

function renderTabs() {
  const accCnt = STOCK_METRICS.filter(r => r.sigCode === 'acc').length;
  const defs = [
    ['summary', 'Summary', 'Infographic view'],
    ['sector', 'Sector', `${SECTORS.length} sectors`],
    ['individual', 'Individual', `${accCnt} accumulating`],
  ];
  document.getElementById('tabs').innerHTML = defs.map(([k, t, b]) =>
    `<button class="tab ${STATE.tab === k ? 'active' : ''}" data-tab="${k}">${t}<span class="badge">${b}</span></button>`
  ).join('');
}

/* =====================================================================
   TAB 1: SUMMARY (Infographic-like Movement Summary)
   ===================================================================== */
function viewSummary() {
  const sIdx = firstIdxOnOrAfter(STATE.sumStart);
  const eIdx = lastIdxOnOrBefore(STATE.sumEnd);
  const pLabel = `${fmtDate(DATES[Math.min(sIdx, IDX_LATEST)], true)} – ${fmtDate(DATES[Math.max(eIdx, 0)], true)}`;

  // Top 5 latest day buy / sell
  const byLatest = [...STOCK_METRICS].sort((a, b) => b.latest - a.latest);
  const top5Buy = byLatest.slice(0, 5);
  const top5Sell = byLatest.slice(-5).reverse();

  const renderT5 = (list, isSell) => list.map((r, i) => `
    <div class="t5-card" data-jump-stock="${r.sym}" title="Inspect ${r.sym} in Individual tab">
      <div class="t5-meta"><span class="t5-rank">#${i + 1}</span><span>${esc(r.sec)}</span></div>
      <div class="t5-sym ${isSell ? 'dn' : 'up'}">${esc(r.sym)}</div>
      <div class="t5-val ${cls(r.latest)}">${sgn(r.latest, 2)} <span style="font-size:10px;color:var(--muted);font-weight:400">M฿</span></div>
      <div class="t5-sub">5D: <span class="${cls(r.n5)}">${sgn(r.n5, 0)}</span> · YTD: <span class="${cls(r.nYtd)}">${sgn(r.nYtd, 0)}</span></div>
    </div>`).join('');

  // Sector period summary
  const secRows = SECTORS.map(sec => {
    const arr = SECTOR_DAILY[sec];
    let pNet = 0, n5 = 0, n1m = 0;
    for (let d = sIdx; d <= eIdx; d++) pNet += arr[d];
    for (let d = IDX_5D; d <= IDX_LATEST; d++) n5 += arr[d];
    for (let d = IDX_1M; d <= IDX_LATEST; d++) n1m += arr[d];
    const syms = STOCK_METRICS.filter(r => r.sec === sec).map(r => r.sym);
    return { sec, count: syms.length, preview: syms.slice(0, 5).join(', ') + (syms.length > 5 ? ` +${syms.length - 5}` : ''), pNet, n5, n1m };
  });
  const maxSecAbs = Math.max(...secRows.map(r => Math.abs(r.pNet)), 1);
  const secSortedForHeat = [...secRows].sort((a, b) => b.pNet - a.pNet);

  const secCols = [
    { t: 'Sector', k: 'sec', a: 'l', cl: 'sym', f: r => esc(r.sec) },
    { t: 'Stocks', k: 'count', a: 'l', cl: 'sec-name', f: r => `<b>${r.count}</b> · ${esc(r.preview)}` },
    { t: '5D', k: 'n5', f: r => `<span class="${cls(r.n5)}">${sgn(r.n5, 0)}</span>` },
    { t: 'Period Net (M฿)', k: 'pNet', f: r => {
      const w = Math.min(100, Math.abs(r.pNet) / maxSecAbs * 100);
      const col = r.pNet >= 0 ? 'var(--up)' : 'var(--red)';
      return `<div class="fbar"><span class="bold ${cls(r.pNet)}">${sgn(r.pNet, 1)}</span><span class="fbar-track"><i style="width:${w.toFixed(1)}%;background:${col}"></i></span></div>`;
    }},
  ];

  // 10-day Sector Rotation Heatmap
  const d10Idxs = [];
  for (let d = IDX_10D; d <= IDX_LATEST; d++) d10Idxs.push(d);
  let heatMax = 1;
  secSortedForHeat.forEach(r => d10Idxs.forEach(di => { heatMax = Math.max(heatMax, Math.abs(SECTOR_DAILY[r.sec][di])); }));
  const heatCols = [
    { t: 'Sector', k: 'sec', a: 'l', cl: 'sym', s: false, f: r => esc(r.sec) },
    ...d10Idxs.map((di, i) => ({
      t: fmtDate(DATES[di]), s: false,
      cl: 'cell' + (i === d10Idxs.length - 1 ? ' asof' : ''),
      hcl: i === d10Idxs.length - 1 ? 'asof' : '',
      f: r => heatCell(SECTOR_DAILY[r.sec][di], heatMax, 0),
    })),
  ];

  // Top 10 Buy / Sell in selected period
  const last3Idxs = [Math.max(0, IDX_LATEST - 2), Math.max(0, IDX_LATEST - 1), IDX_LATEST];
  const stkPeriod = STOCK_METRICS.map(r => {
    const st = rangeStatsForStock(r.sym, sIdx, eIdx);
    const d3 = last3Idxs.map(di => {
      const pos = RAW.stocks[r.sym].i.indexOf(di);
      return pos >= 0 ? RAW.stocks[r.sym].n[pos] : 0;
    });
    return { ...r, pNet: st.net, pTurn: st.turn, d3 };
  }).sort((a, b) => b.pNet - a.pNet);

  const top10Buy = stkPeriod.slice(0, 10);
  const top10Sell = stkPeriod.slice(-10).reverse();
  const d3Max = Math.max(...[...top10Buy, ...top10Sell].flatMap(r => r.d3.map(Math.abs)), 1);

  const moverCols = [
    { t: '#', s: false, cl: 'rank', f: (r, i) => i + 1 },
    { t: 'Symbol', k: 'sym', a: 'l', cl: 'sym', s: false, f: r => esc(r.sym) },
    { t: 'Sector', k: 'sec', a: 'l', cl: 'sec-name', s: false, f: r => esc(r.sec) },
    { t: 'Period Net', k: 'pNet', s: false, f: r => `<span class="bold ${cls(r.pNet)}">${sgn(r.pNet, 1)}</span>` },
    { t: '5D', k: 'n5', s: false, f: r => `<span class="${cls(r.n5)}">${sgn(r.n5, 0)}</span>` },
    ...last3Idxs.map((di, idx) => ({
      t: fmtDate(DATES[di]), s: false, cl: 'cell',
      f: r => heatCell(r.d3[idx], d3Max, 1),
    })),
  ];

  const pills = ['5D','1M','3M','YTD','1Y','ALL'].map(p =>
    `<button class="pill ${STATE.sumPeriod === p ? 'active' : ''}" data-sum-period="${p}">${p}</button>`
  ).join('');

  return `
  <div class="toolbar">
    <div class="tb-group"><span class="tb-label">Summary Period</span>${pills}</div>
    <div class="tb-sep"></div>
    <div class="tb-group">
      <input type="date" id="sum-start" value="${STATE.sumStart}" min="${MIN_DATE}" max="${MAX_DATE}">
      <span style="color:var(--muted)">to</span>
      <input type="date" id="sum-end" value="${STATE.sumEnd}" min="${MIN_DATE}" max="${MAX_DATE}">
      <button class="btn-sm" id="btn-sum-apply">Apply</button>
    </div>
    <div style="margin-left:auto;font-size:11.5px;color:var(--muted)">Showing: <b style="color:var(--ink)">${pLabel}</b></div>
  </div>

  <div class="t5-row">
    <div class="t5-head buy">
      <div class="t">Top 5 NVDR Buy</div>
      <div class="d">Latest · ${fmtDate(MAX_DATE, true)}</div>
    </div>
    ${renderT5(top5Buy, false)}
  </div>

  <div class="t5-row" style="margin-bottom:14px">
    <div class="t5-head sell">
      <div class="t">Top 5 NVDR Sell</div>
      <div class="d">Latest · ${fmtDate(MAX_DATE, true)}</div>
    </div>
    ${renderT5(top5Sell, true)}
  </div>

  <div class="grid-info">
    <section class="panel">
      <h2>Sector NVDR Summary <span class="note">click any sector to drill down · M฿</span></h2>
      ${renderTable('sumSec', secCols, secRows, {
        rowClass: () => 'clickable',
        rowAttr: r => `data-jump-sector="${esc(r.sec)}"`,
      })}
    </section>

    <section class="panel gold">
      <h2>Sector Rotation Heatmap (Latest 10 Days) <span class="note">daily net M฿ · oldest left, latest right</span></h2>
      ${renderTable('sumHeat', heatCols, secSortedForHeat, {
        rowClass: () => 'clickable',
        rowAttr: r => `data-jump-sector="${esc(r.sec)}"`,
      })}
      <div class="legend">
        <span class="sw" style="background:rgba(30,122,95,.45)"></span> Net Buy
        <span class="sw" style="background:rgba(195,59,50,.45)"></span> Net Sell
        <span>· Outlined column = latest day (${fmtDate(MAX_DATE, true)})</span>
      </div>
    </section>
  </div>

  <div class="grid-2">
    <section class="panel">
      <h2>Top 10 NVDR Net Buy (${STATE.sumPeriod}) <span class="note">click stock to compare · M฿</span></h2>
      ${renderTable('sumBuy', moverCols, top10Buy, {
        rowClass: () => 'clickable',
        rowAttr: r => `data-jump-stock="${esc(r.sym)}"`,
      })}
    </section>

    <section class="panel vino">
      <h2>Top 10 NVDR Net Sell (${STATE.sumPeriod}) <span class="note">click stock to compare · M฿</span></h2>
      ${renderTable('sumSell', moverCols, top10Sell, {
        rowClass: () => 'clickable',
        rowAttr: r => `data-jump-stock="${esc(r.sym)}"`,
      })}
    </section>
  </div>`;
}

/* =====================================================================
   TAB 2: SECTOR (Sectoral Picture & Rotation)
   ===================================================================== */
function viewSector() {
  const sIdx = firstIdxOnOrAfter(STATE.secStart);
  const eIdx = lastIdxOnOrBefore(STATE.secEnd);

  const secMatrix = SECTORS.map(sec => {
    const arr = SECTOR_DAILY[sec];
    const tArr = SECTOR_TURN[sec];
    let pNet = 0, pTurn = 0, n5 = 0, n1m = 0, n3m = 0, nYtd = 0;
    for (let d = sIdx; d <= eIdx; d++) { pNet += arr[d]; pTurn += tArr[d]; }
    for (let d = IDX_5D; d <= IDX_LATEST; d++) n5 += arr[d];
    for (let d = IDX_1M; d <= IDX_LATEST; d++) n1m += arr[d];
    for (let d = IDX_3M; d <= IDX_LATEST; d++) n3m += arr[d];
    for (let d = IDX_YTD; d <= IDX_LATEST; d++) nYtd += arr[d];
    const members = STOCK_METRICS.filter(r => r.sec === sec);
    const ytdBuyers = members.filter(r => r.nYtd > 0).length;
    return {
      sec, count: members.length, latest: arr[IDX_LATEST],
      n5, n1m, n3m, nYtd, pNet, pTurn, ytdBuyers,
      breadthRatio: members.length ? ytdBuyers / members.length : 0,
    };
  });

  const secByPeriod = [...secMatrix].sort((a, b) => b.pNet - a.pNet);
  const maxPeriodAbs = Math.max(...secMatrix.map(r => Math.abs(r.pNet)), 1);
  const max5d = Math.max(...secMatrix.map(r => Math.abs(r.n5)), 1);
  const max1m = Math.max(...secMatrix.map(r => Math.abs(r.n1m)), 1);
  const max3m = Math.max(...secMatrix.map(r => Math.abs(r.n3m)), 1);
  const maxYtd = Math.max(...secMatrix.map(r => Math.abs(r.nYtd)), 1);

  const sectorTiles = secByPeriod.map(r => `
    <div class="sec ${r.sec === STATE.secFocus ? 'active' : ''}" data-sec-focus="${esc(r.sec)}">
      <div class="n"><span>${esc(r.sec)}</span><span>${r.count}</span></div>
      <div class="v ${cls(r.pNet)}">${sgn(r.pNet, 0)}</div>
      <div class="bar"><i style="width:${(Math.abs(r.pNet) / maxPeriodAbs * 100).toFixed(1)}%;background:${r.pNet >= 0 ? 'var(--up)' : 'var(--red)'}"></i></div>
    </div>`).join('');

  const chips = secByPeriod.map(r => {
    const on = STATE.secSelected.includes(r.sec);
    return `<button class="chip ${on ? 'on' : ''}" data-sec-toggle="${esc(r.sec)}">${esc(r.sec)}</button>`;
  }).join('');

  const matCols = [
    { t: '#', s: false, cl: 'rank', f: (r, i) => i + 1 },
    { t: 'Sector', k: 'sec', a: 'l', cl: 'sym', f: r => esc(r.sec) },
    { t: 'Stocks', k: 'count', f: r => r.count },
    { t: 'Latest', k: 'latest', f: r => `<span class="${cls(r.latest)}">${sgn(r.latest, 1)}</span>` },
    { t: '5D', k: 'n5', cl: 'cell', f: r => heatCell(r.n5, max5d, 0) },
    { t: '1M', k: 'n1m', cl: 'cell', f: r => heatCell(r.n1m, max1m, 0) },
    { t: '3M', k: 'n3m', cl: 'cell', f: r => heatCell(r.n3m, max3m, 0) },
    { t: 'YTD', k: 'nYtd', cl: 'cell', f: r => heatCell(r.nYtd, maxYtd, 0) },
    { t: `Period (${STATE.secPeriod})`, k: 'pNet', f: r => `<span class="bold ${cls(r.pNet)}">${sgn(r.pNet, 1)}</span>` },
    { t: 'Turnover (M฿)', k: 'pTurn', f: r => nf(r.pTurn, 0) },
    { t: 'YTD Breadth', k: 'breadthRatio', f: r => `<span class="${r.breadthRatio >= 0.5 ? 'up' : 'dn'}">${r.ytdBuyers}/${r.count}</span>` },
  ];

  // Constituent drill-down for focused sector
  const focusMembers = STOCK_METRICS.filter(r => r.sec === STATE.secFocus);
  const fMax5 = Math.max(...focusMembers.map(r => Math.abs(r.n5)), 1);
  const fMax1m = Math.max(...focusMembers.map(r => Math.abs(r.n1m)), 1);
  const fMax3m = Math.max(...focusMembers.map(r => Math.abs(r.n3m)), 1);
  const fMaxYtd = Math.max(...focusMembers.map(r => Math.abs(r.nYtd)), 1);

  const conCols = [
    { t: '#', s: false, cl: 'rank', f: (r, i) => i + 1 },
    { t: 'Symbol', k: 'sym', a: 'l', cl: 'sym', f: r => esc(r.sym) },
    { t: 'Latest', k: 'latest', f: r => `<span class="${cls(r.latest)}">${sgn(r.latest, 1)}</span>` },
    { t: '5D', k: 'n5', cl: 'cell', f: r => heatCell(r.n5, fMax5, 1) },
    { t: '1M', k: 'n1m', cl: 'cell', f: r => heatCell(r.n1m, fMax1m, 1) },
    { t: '3M', k: 'n3m', cl: 'cell', f: r => heatCell(r.n3m, fMax3m, 1) },
    { t: 'YTD', k: 'nYtd', cl: 'cell', f: r => heatCell(r.nYtd, fMaxYtd, 1) },
    { t: '1M Buy Days', k: 'pos1mRatio', f: r => `${r.pos1m}/${r.days1m}` },
    { t: 'Signal', k: 'sigRank', a: 'c', f: r => `<span class="sig sig-${r.sigCode}">${r.sigLabel}</span>` },
    { t: '10D Flow', s: false, a: 'c', f: r => sparkBars(r.last10) },
  ];

  const pills = ['5D','1M','3M','YTD','1Y','3Y','ALL'].map(p =>
    `<button class="pill ${STATE.secPeriod === p ? 'active' : ''}" data-sec-period="${p}">${p}</button>`
  ).join('');

  return `
  <div class="toolbar">
    <div class="tb-group"><span class="tb-label">Chart Horizon</span>${pills}</div>
    <div class="tb-sep"></div>
    <div class="tb-group">
      <input type="date" id="sec-start" value="${STATE.secStart}" min="${MIN_DATE}" max="${MAX_DATE}">
      <span style="color:var(--muted)">to</span>
      <input type="date" id="sec-end" value="${STATE.secEnd}" min="${MIN_DATE}" max="${MAX_DATE}">
      <button class="btn-sm" id="btn-sec-apply">Apply</button>
    </div>
    <div class="tb-sep"></div>
    <div class="tb-group">
      <button class="pill ${STATE.secChartMode === 'cum' ? 'active' : ''}" data-sec-mode="cum">Cumulative Trend</button>
      <button class="pill ${STATE.secChartMode === 'bar' ? 'active' : ''}" data-sec-mode="bar">Period Bar Ranking</button>
    </div>
  </div>

  <section class="panel gold">
    <h2>Sector Net Flow Snapshot (${STATE.secPeriod}) <span class="note">click a tile to inspect its stocks below · M฿</span></h2>
    <div class="sectors">${sectorTiles}</div>
  </section>

  <section class="panel">
    <h2>Sectoral Flow Comparison
      <span class="note">
        <button class="pill" data-sec-preset="top5" style="margin-right:4px">Top 5 Buy</button>
        <button class="pill" data-sec-preset="bot5" style="margin-right:4px">Top 5 Sell</button>
        <button class="pill" data-sec-preset="major" style="margin-right:4px">Major 6</button>
        <button class="pill" data-sec-preset="clear">Clear</button>
      </span>
    </h2>
    ${STATE.secChartMode === 'cum' ? `<div class="chips">${chips}</div>` : ''}
    <div id="sector-chart" class="chart-box"></div>
  </section>

  <section class="panel">
    <h2>Multi-Horizon Sector Matrix <span class="note">click column header to sort · click row to inspect constituents · M฿</span></h2>
    ${renderTable('secMat', matCols, secMatrix, {
      rowClass: r => 'clickable' + (r.sec === STATE.secFocus ? ' selected-row' : ''),
      rowAttr: r => `data-sec-focus="${esc(r.sec)}"`,
    })}
  </section>

  <section class="panel vino">
    <h2>Sector Constituents — ${esc(STATE.secFocus)} (${focusMembers.length} stocks)
      <span class="note">click any stock to compare in Individual tab</span>
    </h2>
    ${renderTable('secCon', conCols, focusMembers, {
      rowClass: () => 'clickable',
      rowAttr: r => `data-jump-stock="${esc(r.sym)}"`,
    })}
  </section>`;
}

function drawSectorChart() {
  const el = document.getElementById('sector-chart');
  if (!el) return;
  const sIdx = firstIdxOnOrAfter(STATE.secStart);
  const eIdx = lastIdxOnOrBefore(STATE.secEnd);

  if (STATE.secChartMode === 'bar') {
    const ranked = SECTORS.map(sec => ({
      sec, val: rangeSeriesForSector(sec, sIdx, eIdx).total
    })).sort((a, b) => a.val - b.val);
    Plotly.newPlot(el, [{
      type: 'bar', orientation: 'h',
      y: ranked.map(r => r.sec),
      x: ranked.map(r => r.val),
      marker: { color: ranked.map(r => r.val >= 0 ? '#1E7A5F' : '#C33B32') },
      text: ranked.map(r => (r.val >= 0 ? '+' : '') + r.val.toLocaleString('en-US', { maximumFractionDigits: 0 })),
      textposition: 'outside',
      hovertemplate: '<b>%{y}</b><br>Net NVDR: %{x:,.1f} M฿<extra></extra>',
    }], {
      height: Math.max(420, ranked.length * 22 + 60),
      margin: { t: 16, b: 42, l: 105, r: 65 },
      paper_bgcolor: '#FFFFFF', plot_bgcolor: '#FFFFFF',
      font: { family: 'Inter, Segoe UI, sans-serif', size: 11.5, color: '#3F4C54' },
      xaxis: { title: 'Net NVDR Flow (M฿)', gridcolor: '#E2E7EA', zerolinecolor: '#3F4C54', zerolinewidth: 1.5, tickformat: ',.0f' },
      yaxis: { automargin: true },
    }, { responsive: true, displayModeBar: false });
    return;
  }

  const chosen = STATE.secSelected.length ? STATE.secSelected : defaultSelectedSectors;
  const traces = chosen.map((sec, idx) => {
    const ser = rangeSeriesForSector(sec, sIdx, eIdx);
    return {
      x: ser.x, y: ser.cum, name: sec,
      type: 'scatter', mode: 'lines',
      line: { width: 2.3, color: PALETTE[idx % PALETTE.length] },
      hovertemplate: `<b>${sec}</b>: %{y:,.1f} M฿<extra></extra>`,
    };
  });

  Plotly.newPlot(el, traces, {
    height: 390,
    margin: { t: 14, b: 46, l: 68, r: 20 },
    paper_bgcolor: '#FFFFFF', plot_bgcolor: '#FFFFFF',
    font: { family: 'Inter, Segoe UI, sans-serif', size: 11.5, color: '#3F4C54' },
    hovermode: 'x unified',
    xaxis: { gridcolor: '#EEF2F4', linecolor: '#C7D0D5' },
    yaxis: { title: 'Cumulative Net NVDR (M฿)', gridcolor: '#EEF2F4', zerolinecolor: '#3F4C54', zerolinewidth: 1.2, tickformat: ',.0f' },
    legend: { orientation: 'h', y: -0.18 },
  }, { responsive: true, displayModeBar: false });
}

/* =====================================================================
   TAB 3: INDIVIDUAL (5D / 1M / 3M / YTD Foreign Accumulation Screener)
   ===================================================================== */
function viewIndividual() {
  const q = STATE.indQuery.trim().toUpperCase();
  const filtered = STOCK_METRICS.filter(r => {
    if (STATE.indSector !== 'ALL' && r.sec !== STATE.indSector) return false;
    if (q && !r.sym.includes(q) && !r.sec.toUpperCase().includes(q)) return false;
    if (STATE.indFilter === 'acc') return r.n5 > 0 && r.n1m > 0 && r.n3m > 0 && r.nYtd > 0;
    if (STATE.indFilter === 'mom') return r.n5 > 0 && r.n1m > 0;
    if (STATE.indFilter === 'trn') return r.n5 > 0 && r.n1m > 0 && r.nYtd < 0;
    if (STATE.indFilter === 'sel') return r.n5 < 0 && r.n1m < 0 && r.n3m < 0 && r.nYtd < 0;
    return true;
  });

  const max5 = Math.max(...STOCK_METRICS.map(r => Math.abs(r.n5)), 1);
  const max1m = Math.max(...STOCK_METRICS.map(r => Math.abs(r.n1m)), 1);
  const max3m = Math.max(...STOCK_METRICS.map(r => Math.abs(r.n3m)), 1);
  const maxYtd = Math.max(...STOCK_METRICS.map(r => Math.abs(r.nYtd)), 1);

  const cols = [
    { t: 'Cmp', s: false, a: 'c', f: r => {
      const checked = STATE.indPinned.includes(r.sym) ? 'checked' : '';
      return `<input type="checkbox" data-pin="${r.sym}" ${checked} style="cursor:pointer;accent-color:var(--vino)">`;
    }},
    { t: '#', s: false, cl: 'rank', f: (r, i) => i + 1 },
    { t: 'Symbol', k: 'sym', a: 'l', cl: 'sym', f: r => esc(r.sym) },
    { t: 'Sector', k: 'sec', a: 'l', cl: 'sec-name', f: r => esc(r.sec) },
    { t: 'Latest', k: 'latest', f: r => `<span class="${cls(r.latest)}">${sgn(r.latest, 1)}</span>` },
    { t: '5D Net', k: 'n5', cl: 'cell', f: r => heatCell(r.n5, max5, 1) },
    { t: '1M Net', k: 'n1m', cl: 'cell', f: r => heatCell(r.n1m, max1m, 1) },
    { t: '3M Net', k: 'n3m', cl: 'cell', f: r => heatCell(r.n3m, max3m, 1) },
    { t: 'YTD Net', k: 'nYtd', cl: 'cell', f: r => heatCell(r.nYtd, maxYtd, 1) },
    { t: '5D Buy Days', k: 'pos5Ratio', f: r => `<span class="${r.pos5 >= 4 ? 'up bold' : ''}">${r.pos5}/${r.days5}</span>` },
    { t: '1M Buy Days', k: 'pos1mRatio', f: r => `<span class="${r.pos1mRatio >= 0.65 ? 'up bold' : ''}">${r.pos1m}/${r.days1m}</span>` },
    { t: 'Signal', k: 'sigRank', a: 'c', f: r => `<span class="sig sig-${r.sigCode}">${r.sigLabel}</span>` },
    { t: '10D Flow', s: false, a: 'c', f: r => sparkBars(r.last10) },
  ];

  const filterBtns = [
    ['all', `All (${STOCK_METRICS.length})`, ''],
    ['acc', `4/4 Consistent Buy (${STOCK_METRICS.filter(r => r.sigCode === 'acc').length})`, 'up'],
    ['mom', `5D & 1M Momentum (${STOCK_METRICS.filter(r => r.n5 > 0 && r.n1m > 0).length})`, 'vino'],
    ['trn', `Turnaround (${STOCK_METRICS.filter(r => r.n5 > 0 && r.n1m > 0 && r.nYtd < 0).length})`, ''],
    ['sel', `4/4 Consistent Sell (${STOCK_METRICS.filter(r => r.sigCode === 'sel').length})`, 'dn'],
  ].map(([k, lab, extra]) =>
    `<button class="pill ${extra} ${STATE.indFilter === k ? 'active' : ''}" data-ind-filter="${k}">${lab}</button>`
  ).join('');

  const secOpts = `<option value="ALL">All Sectors</option>` + SECTORS.map(s =>
    `<option value="${esc(s)}" ${STATE.indSector === s ? 'selected' : ''}>${esc(s)}</option>`
  ).join('');

  const chartPills = ['1M','3M','YTD','1Y','3Y','ALL'].map(p =>
    `<button class="pill ${STATE.indPeriod === p ? 'active' : ''}" data-ind-period="${p}">${p}</button>`
  ).join('');

  const pinnedChips = STATE.indPinned.map((sym, i) => `
    <span class="chip on" style="background:${PALETTE[i % PALETTE.length]};border-color:${PALETTE[i % PALETTE.length]}" data-unpin="${sym}">
      ${esc(sym)} <span class="x">×</span>
    </span>`).join('') || '<span style="font-size:11.5px;color:var(--muted)">Tick checkboxes below or pick a preset to compare stocks.</span>';

  const cmpCards = STATE.indPinned.map(sym => {
    const r = STOCK_MAP[sym];
    if (!r) return '';
    return `
    <div class="cmp-card">
      <div class="h"><b>${esc(r.sym)}</b><span>${esc(r.sec)} · <span class="sig sig-${r.sigCode}">${r.sigLabel}</span></span></div>
      <div class="m">
        <div><span>5D </span><b class="${cls(r.n5)}">${sgn(r.n5, 0)}</b></div>
        <div><span>1M </span><b class="${cls(r.n1m)}">${sgn(r.n1m, 0)}</b></div>
        <div><span>3M </span><b class="${cls(r.n3m)}">${sgn(r.n3m, 0)}</b></div>
        <div><span>YTD </span><b class="${cls(r.nYtd)}">${sgn(r.nYtd, 0)}</b></div>
      </div>
    </div>`;
  }).join('');

  return `
  <section class="panel">
    <h2>Stock Accumulation Comparison (${STATE.indPinned.length} selected)
      <span class="note">
        <button class="pill" data-ind-preset="acc5" style="margin-right:4px">Top 5 4/4 Accum</button>
        <button class="pill" data-ind-preset="buy5d" style="margin-right:4px">Top 5 (5D)</button>
        <button class="pill" data-ind-preset="buy1m" style="margin-right:4px">Top 5 (1M)</button>
        <button class="pill" data-ind-preset="buyYtd" style="margin-right:4px">Top 5 (YTD)</button>
        <button class="pill" data-ind-preset="clear">Clear</button>
      </span>
    </h2>
    <div class="toolbar" style="margin:0;border:0;border-bottom:1px solid var(--line);border-radius:0">
      <div class="tb-group"><span class="tb-label">Window</span>${chartPills}</div>
      <div class="tb-sep"></div>
      <div class="tb-group">
        <input type="date" id="ind-start" value="${STATE.indStart}" min="${MIN_DATE}" max="${MAX_DATE}">
        <span style="color:var(--muted)">to</span>
        <input type="date" id="ind-end" value="${STATE.indEnd}" min="${MIN_DATE}" max="${MAX_DATE}">
        <button class="btn-sm" id="btn-ind-apply">Apply</button>
      </div>
      <div class="tb-sep"></div>
      <div class="tb-group">
        <button class="pill ${STATE.indChartMode === 'cum' ? 'active' : ''}" data-ind-mode="cum">Cumulative Flow</button>
        <button class="pill ${STATE.indChartMode === 'daily' ? 'active' : ''}" data-ind-mode="daily">Daily Bars</button>
      </div>
    </div>
    <div class="chips">${pinnedChips}</div>
    <div id="individual-chart" class="chart-box"></div>
    ${cmpCards ? `<div class="cmp-cards">${cmpCards}</div>` : ''}
  </section>

  <div class="toolbar">
    <div class="tb-group"><span class="tb-label">Screener</span>${filterBtns}</div>
    <div class="tb-sep"></div>
    <div class="tb-group">
      <select class="ctrl" id="ind-sector">${secOpts}</select>
      <input type="text" id="ind-search" value="${esc(STATE.indQuery)}" placeholder="Search symbol or sector..." style="width:185px">
    </div>
    <div style="margin-left:auto;font-size:11.5px;color:var(--muted)">Matched: <b style="color:var(--ink)">${filtered.length}</b> / ${STOCK_METRICS.length}</div>
  </div>

  <section class="panel">
    <h2>Foreign Accumulation Screener — 5D · 1M · 3M · YTD
      <span class="note">tick checkboxes to add/remove from chart · click column headers to sort · M฿</span>
    </h2>
    ${renderTable('indTbl', cols, filtered, {
      scrollY: true,
      rowClass: r => STATE.indPinned.includes(r.sym) ? 'selected-row' : '',
    })}
    <div class="legend">
      <span class="sig sig-acc">4/4 Accum</span> Net buy across 5D, 1M, 3M &amp; YTD
      <span class="sig sig-mom">Momentum</span> Net buy in 5D &amp; 1M
      <span class="sig sig-trn">Turnaround</span> Fresh 5D &amp; 1M buying despite negative YTD
      <span class="sig sig-sel">4/4 Sell</span> Net sell across all 4 horizons
    </div>
  </section>`;
}

function drawIndividualChart() {
  const el = document.getElementById('individual-chart');
  if (!el) return;
  const sIdx = firstIdxOnOrAfter(STATE.indStart);
  const eIdx = lastIdxOnOrBefore(STATE.indEnd);
  if (!STATE.indPinned.length) {
    el.innerHTML = '<div class="empty">Select one or more stocks from the screener below (or click a preset button above) to plot foreign accumulation trends.</div>';
    return;
  }
  const traces = STATE.indPinned.map((sym, idx) => {
    const ser = rangeSeriesForStock(sym, sIdx, eIdx);
    const col = PALETTE[idx % PALETTE.length];
    if (STATE.indChartMode === 'daily') {
      return {
        x: ser.x, y: ser.daily, name: sym, type: 'bar',
        marker: { color: col, opacity: 0.85 },
        hovertemplate: `<b>${sym}</b>: %{y:,.1f} M฿<extra></extra>`,
      };
    }
    return {
      x: ser.x, y: ser.cum, name: sym, type: 'scatter', mode: 'lines',
      line: { width: 2.3, color: col },
      hovertemplate: `<b>${sym}</b>: %{y:,.1f} M฿<extra></extra>`,
    };
  });

  Plotly.newPlot(el, traces, {
    height: 360,
    barmode: 'group',
    margin: { t: 14, b: 44, l: 68, r: 20 },
    paper_bgcolor: '#FFFFFF', plot_bgcolor: '#FFFFFF',
    font: { family: 'Inter, Segoe UI, sans-serif', size: 11.5, color: '#3F4C54' },
    hovermode: 'x unified',
    xaxis: { gridcolor: '#EEF2F4', linecolor: '#C7D0D5' },
    yaxis: {
      title: STATE.indChartMode === 'daily' ? 'Daily Net NVDR (M฿)' : 'Cumulative Net NVDR (M฿)',
      gridcolor: '#EEF2F4', zerolinecolor: '#3F4C54', zerolinewidth: 1.2, tickformat: ',.0f',
    },
    legend: { orientation: 'h', y: -0.18 },
  }, { responsive: true, displayModeBar: false });
}

/* ---------- main render ---------- */
function render() {
  renderTabs();
  const view = document.getElementById('view');
  if (STATE.tab === 'summary') {
    view.innerHTML = viewSummary();
  } else if (STATE.tab === 'sector') {
    view.innerHTML = viewSector();
    drawSectorChart();
  } else {
    view.innerHTML = viewIndividual();
    drawIndividualChart();
  }

  document.getElementById('footer').innerHTML = `
    <b>Horizons.</b> 5D = last 5 trading days (${fmtDate(DATES[IDX_5D])} – ${fmtDate(MAX_DATE)}) ·
    1M = last 1 month (from ${fmtDate(DATES[IDX_1M])}) ·
    3M = last 3 months (from ${fmtDate(DATES[IDX_3M])}) ·
    YTD = year-to-date (from ${fmtDate(DATES[IDX_YTD], true)}).<br>
    <b>Definitions.</b> NVDR Net = NVDR Buy Value − NVDR Sell Value in Million Baht (M฿).
    4/4 Accum = positive cumulative NVDR net flow across all four horizons (5D, 1M, 3M, YTD).
    Buy Days = count of trading days with positive net NVDR inflow.<br>
    <b>Source.</b> SETSMART NVDR Historical Value · ${esc(RAW.meta.universe)} (${RAW.meta.count} symbols) · generated ${esc(RAW.meta.generated)} · UOB Kay Hian Securities (Thailand).`;
}

/* ---------- delegated event handling ---------- */
document.addEventListener('click', e => {
  const tabBtn = e.target.closest('[data-tab]');
  if (tabBtn) { STATE.tab = tabBtn.dataset.tab; render(); window.scrollTo({ top: 0 }); return; }

  const sortTh = e.target.closest('th[data-sort-t]');
  if (sortTh) {
    const t = sortTh.dataset.sortT, c = +sortTh.dataset.sortC, cur = STATE.sort[t];
    STATE.sort[t] = (cur && cur.col === c && cur.dir === 'desc') ? { col: c, dir: 'asc' } : { col: c, dir: 'desc' };
    render(); return;
  }

  const sumP = e.target.closest('[data-sum-period]');
  if (sumP) {
    STATE.sumPeriod = sumP.dataset.sumPeriod;
    STATE.sumStart = HORIZON_START[STATE.sumPeriod];
    STATE.sumEnd = MAX_DATE;
    render(); return;
  }
  if (e.target.id === 'btn-sum-apply') {
    const s = document.getElementById('sum-start').value, en = document.getElementById('sum-end').value;
    if (s && en && s <= en) { STATE.sumStart = s; STATE.sumEnd = en; STATE.sumPeriod = 'Custom'; render(); }
    return;
  }

  const jumpSec = e.target.closest('[data-jump-sector]');
  if (jumpSec) {
    const sec = jumpSec.dataset.jumpSector;
    STATE.secFocus = sec;
    if (!STATE.secSelected.includes(sec)) STATE.secSelected = [sec, ...STATE.secSelected].slice(0, 7);
    STATE.tab = 'sector'; render(); window.scrollTo({ top: 0 }); return;
  }

  const jumpStk = e.target.closest('[data-jump-stock]');
  if (jumpStk) {
    const sym = jumpStk.dataset.jumpStock;
    if (!STATE.indPinned.includes(sym)) STATE.indPinned = [sym, ...STATE.indPinned].slice(0, 8);
    STATE.tab = 'individual'; render(); window.scrollTo({ top: 0 }); return;
  }

  const secP = e.target.closest('[data-sec-period]');
  if (secP) {
    STATE.secPeriod = secP.dataset.secPeriod;
    STATE.secStart = HORIZON_START[STATE.secPeriod];
    STATE.secEnd = MAX_DATE;
    render(); return;
  }
  if (e.target.id === 'btn-sec-apply') {
    const s = document.getElementById('sec-start').value, en = document.getElementById('sec-end').value;
    if (s && en && s <= en) { STATE.secStart = s; STATE.secEnd = en; STATE.secPeriod = 'Custom'; render(); }
    return;
  }
  const secM = e.target.closest('[data-sec-mode]');
  if (secM) { STATE.secChartMode = secM.dataset.secMode; render(); return; }

  const secT = e.target.closest('[data-sec-toggle]');
  if (secT) {
    const sec = secT.dataset.secToggle;
    STATE.secSelected = STATE.secSelected.includes(sec)
      ? STATE.secSelected.filter(x => x !== sec)
      : [...STATE.secSelected, sec];
    render(); return;
  }
  const secPre = e.target.closest('[data-sec-preset]');
  if (secPre) {
    const p = secPre.dataset.secPreset;
    const sIdx = firstIdxOnOrAfter(STATE.secStart), eIdx = lastIdxOnOrBefore(STATE.secEnd);
    const ord = SECTORS.map(sec => ({ sec, v: rangeSeriesForSector(sec, sIdx, eIdx).total })).sort((a, b) => b.v - a.v);
    if (p === 'top5') STATE.secSelected = ord.slice(0, 5).map(x => x.sec);
    else if (p === 'bot5') STATE.secSelected = ord.slice(-5).map(x => x.sec);
    else if (p === 'major') STATE.secSelected = ['Energy','Banking','Commerce','ICT','Helth','Etron'].filter(s => SECTORS.includes(s));
    else STATE.secSelected = [];
    render(); return;
  }
  const secF = e.target.closest('[data-sec-focus]');
  if (secF) { STATE.secFocus = secF.dataset.secFocus; render(); return; }

  const indF = e.target.closest('[data-ind-filter]');
  if (indF) { STATE.indFilter = indF.dataset.indFilter; render(); return; }

  const indP = e.target.closest('[data-ind-period]');
  if (indP) {
    STATE.indPeriod = indP.dataset.indPeriod;
    STATE.indStart = HORIZON_START[STATE.indPeriod];
    STATE.indEnd = MAX_DATE;
    render(); return;
  }
  if (e.target.id === 'btn-ind-apply') {
    const s = document.getElementById('ind-start').value, en = document.getElementById('ind-end').value;
    if (s && en && s <= en) { STATE.indStart = s; STATE.indEnd = en; STATE.indPeriod = 'Custom'; render(); }
    return;
  }
  const indM = e.target.closest('[data-ind-mode]');
  if (indM) { STATE.indChartMode = indM.dataset.indMode; render(); return; }

  const unpin = e.target.closest('[data-unpin]');
  if (unpin) { STATE.indPinned = STATE.indPinned.filter(x => x !== unpin.dataset.unpin); render(); return; }

  const indPre = e.target.closest('[data-ind-preset]');
  if (indPre) {
    const p = indPre.dataset.indPreset;
    if (p === 'acc5') STATE.indPinned = STOCK_METRICS.filter(r => r.sigCode === 'acc').sort((a, b) => b.n1m - a.n1m).slice(0, 5).map(r => r.sym);
    else if (p === 'buy5d') STATE.indPinned = [...STOCK_METRICS].sort((a, b) => b.n5 - a.n5).slice(0, 5).map(r => r.sym);
    else if (p === 'buy1m') STATE.indPinned = [...STOCK_METRICS].sort((a, b) => b.n1m - a.n1m).slice(0, 5).map(r => r.sym);
    else if (p === 'buyYtd') STATE.indPinned = [...STOCK_METRICS].sort((a, b) => b.nYtd - a.nYtd).slice(0, 5).map(r => r.sym);
    else STATE.indPinned = [];
    render(); return;
  }
});

document.addEventListener('change', e => {
  if (e.target.matches('input[data-pin]')) {
    const sym = e.target.dataset.pin;
    if (e.target.checked) {
      if (!STATE.indPinned.includes(sym)) STATE.indPinned = [...STATE.indPinned, sym].slice(0, 10);
    } else {
      STATE.indPinned = STATE.indPinned.filter(x => x !== sym);
    }
    render(); return;
  }
  if (e.target.id === 'ind-sector') {
    STATE.indSector = e.target.value; render(); return;
  }
});

document.addEventListener('input', e => {
  if (e.target.id === 'ind-search') {
    STATE.indQuery = e.target.value;
    const pos = e.target.selectionStart;
    render();
    const el = document.getElementById('ind-search');
    if (el) { el.focus(); el.setSelectionRange(pos, pos); }
  }
});

renderHeaderAndStrip();
render();
</script>
</body>
</html>
"""


def generate_dashboard(site_dir, logo_uri):
    logo_img = f'<img src="{logo_uri}" alt="UOB Kay Hian">' if logo_uri else ""
    html_out = DASHBOARD_HTML.replace("__LOGO_IMG__", logo_img)
    out_path = os.path.join(site_dir, "index.html")
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(html_out)
    print(f"Wrote {out_path}")


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------
def main():
    args = parse_args()
    raw_dir = os.path.join(args.output_dir, "raw")
    ensure_dir(raw_dir)
    ensure_dir(args.site_dir)

    sector_map = read_sector_map(args.sector_file)
    symbols = read_symbols(args.stock_list, args.symbols)
    if not symbols:
        print("Error: No symbols found.")
        sys.exit(1)

    all_frames, failures = load_data(symbols, sector_map, args, raw_dir)
    if not all_frames:
        print("Error: No NVDR data available.")
        sys.exit(1)

    if failures:
        print(f"Warning: {len(failures)} symbol(s) failed/missing: {', '.join(s for s, _ in failures[:10])}")

    universe_label = "SET100" if len(all_frames) > 60 else f"SET{len(all_frames)}"
    logo_uri = load_logo_data_uri(args.logo_file, enabled=(args.logo == "on"))

    # 1. Compact single data bundle (web_data.js) + main page (index.html)
    export_web_data(all_frames, args.site_dir, universe_label)
    generate_dashboard(args.site_dir, logo_uri)

    # 2. Single publication-ready infographic (infographic.png)
    if not args.no_infographic:
        generate_infographic(
            all_frames,
            args.site_dir,
            logo_uri,
            universe_label,
            args.top_n,
            start_override=args.infographic_start,
        )

    print(f"\nDone. Main page: {os.path.abspath(os.path.join(args.site_dir, 'index.html'))}")


if __name__ == "__main__":
    main()
