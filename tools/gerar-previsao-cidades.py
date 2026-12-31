#!/usr/bin/env python3
"""
Static HTML generator for Pesca Certa city fishing forecast pages.

Reads the cached JSON snapshot from the Pesca Certa API (or a local JSON file)
and writes:
  - pescacerta/previsao/<slug>/index.html
  - pescacerta/previsao/index.html
  - sitemap.xml
  - robots.txt (only if absent)

Uses Python stdlib only.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

SITE_BASE_DEFAULT = "https://felipenunes04.github.io"
SAO_PAULO_TZ = ZoneInfo("America/Sao_Paulo")
STALE_THRESHOLD_SECONDS = 36 * 3600
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
FETCH_ATTEMPTS = 3
FETCH_BACKOFF_SEC = (1.0, 3.0)

UF_NAMES: dict[str, str] = {
    "AC": "Acre",
    "AL": "Alagoas",
    "AP": "Amapá",
    "AM": "Amazonas",
    "BA": "Bahia",
    "CE": "Ceará",
    "DF": "Distrito Federal",
    "ES": "Espírito Santo",
    "GO": "Goiás",
    "MA": "Maranhão",
    "MT": "Mato Grosso",
    "MS": "Mato Grosso do Sul",
    "MG": "Minas Gerais",
    "PA": "Pará",
    "PB": "Paraíba",
    "PR": "Paraná",
    "PE": "Pernambuco",
    "PI": "Piauí",
    "RJ": "Rio de Janeiro",
    "RN": "Rio Grande do Norte",
    "RS": "Rio Grande do Sul",
    "RO": "Rondônia",
    "RR": "Roraima",
    "SC": "Santa Catarina",
    "SP": "São Paulo",
    "SE": "Sergipe",
    "TO": "Tocantins",
}

AMBIENTE_LABELS: dict[str, str] = {
    "rio": "rio",
    "barragem": "represa / açude",
    "lago": "lago / lagoa",
    "pesqueiro": "pesqueiro",
}

WEEKDAY_SHORT_PT = ("seg", "ter", "qua", "qui", "sex", "sáb", "dom")
STALE_MESSAGE = "Previsão desatualizada — veja no app"


def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def safe_json_ld(data: dict[str, Any]) -> str:
    # Escape '<' as \u003c so </script> or <!-- can never break out of the JSON-LD script block.
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")


def normalize_api_url(raw_url: str) -> str:
    url = raw_url.strip()
    if not url:
        raise ValueError("Empty API URL")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Invalid API URL: {url}")
    if parsed.path in ("", "/"):
        parsed = parsed._replace(path="/public/previsao-cidades.json")
    return urllib.parse.urlunsplit(parsed)


def fetch_json_from_url(
    url: str,
    timeout: float = 25.0,
    *,
    attempts: int = FETCH_ATTEMPTS,
    backoff_sec: tuple[float, ...] = FETCH_BACKOFF_SEC,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    target = normalize_api_url(url)
    req = urllib.request.Request(
        target,
        headers={
            "Accept": "application/json",
            "User-Agent": "PescaCertaSiteGenerator/1.0 (+https://felipenunes04.github.io/pescacerta/)",
        },
        method="GET",
    )
    last_err: Exception | None = None
    for attempt in range(max(1, attempts)):
        if attempt > 0:
            delay = backoff_sec[min(attempt - 1, len(backoff_sec) - 1)] if backoff_sec else 0.0
            if delay > 0:
                sleep_fn(delay)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
            return json.loads(raw)
        except urllib.error.HTTPError as exc:
            last_err = exc
            if 500 <= exc.code < 600 and attempt + 1 < attempts:
                continue
            raise
        except (urllib.error.URLError, TimeoutError) as exc:
            last_err = exc
            if attempt + 1 < attempts:
                continue
            raise
    assert last_err is not None
    raise last_err


def load_json_from_file(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def parse_generated_at(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SAO_PAULO_TZ)
    return dt


def format_brt_datetime(dt: datetime | None) -> str:
    if dt is None:
        return "data indisponível"
    brt = dt.astimezone(SAO_PAULO_TZ)
    return brt.strftime("%d/%m/%Y às %H:%M")


def format_short_date(iso_date: str) -> str:
    try:
        d = datetime.strptime(iso_date, "%Y-%m-%d")
        return f"{d.day}/{d.month}"
    except ValueError:
        return iso_date


def format_static_day_label(iso_date: str, weekday_short: str | None = None) -> str:
    """Static fallback like 'qui, 31/12' or 'sex, 1/1' (never stale 'Hoje')."""
    try:
        d = datetime.strptime(iso_date, "%Y-%m-%d")
        short = (weekday_short or "").strip() or WEEKDAY_SHORT_PT[d.weekday()]
        return f"{short}, {d.day}/{d.month}"
    except ValueError:
        return weekday_short or iso_date


def score_tier_class(
    *,
    score: float | int | None = None,
    nota: float | int | None = None,
    label_pt: str | None = None,
    tier: str | None = None,
) -> str:
    """Align badge color tier with the exact same value as headline_quality_label_pt."""
    if tier in ("high", "mid", "low"):
        return f"tier-{tier}"
    if score is not None:
        val = float(score)
        if val >= 75.0:
            return "tier-high"
        if val >= 60.0:
            return "tier-mid"
        return "tier-low"
    if label_pt:
        norm = label_pt.strip().lower()
        if norm in ("excelente", "muito bom"):
            return "tier-high"
        if norm == "bom":
            return "tier-mid"
        if norm in ("moderado", "fraco"):
            return "tier-low"
    if nota is not None:
        val = float(nota)
        if val >= 75.0:
            return "tier-high"
        if val >= 60.0:
            return "tier-mid"
    return "tier-low"


def format_window(win: str | None) -> str:
    if not win:
        return "—"
    return win


def download_url(site_base: str, campaign: str) -> str:
    base = site_base.rstrip("/")
    q = urllib.parse.urlencode(
        {
            "utm_source": "site",
            "utm_medium": "cidade",
            "utm_campaign": campaign,
        }
    )
    return f"{base}/pescacerta/?{q}"


def shared_css() -> str:
    return """
    :root {
      --primary: #0B3C5D;
      --primary-dark: #072A42;
      --card: rgba(255, 255, 255, 0.08);
      --card-border: rgba(255, 255, 255, 0.16);
      --accent: #F2A900;
      --accent-ink: #072A42;
      --text: #FFFFFF;
      --muted: #C9D4DB;
      --good: #1E6F46;
      --mid: #F2A900;
      --low: #B83227;
    }
    * { box-sizing: border-box; }
    html {
      -webkit-text-size-adjust: 100%;
      text-size-adjust: 100%;
      background: var(--primary-dark);
      scroll-behavior: smooth;
    }
    body {
      margin: 0;
      min-height: 100vh;
      padding: max(16px, env(safe-area-inset-top)) 16px max(32px, env(safe-area-inset-bottom));
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Arial, sans-serif;
      font-size: 16px;
      line-height: 1.5;
      color: var(--text);
      background: linear-gradient(180deg, var(--primary) 0%, var(--primary-dark) 100%) fixed;
    }
    a { color: var(--accent); }
    a:focus-visible, button:focus-visible {
      outline: 3px solid var(--accent);
      outline-offset: 2px;
    }
    .wrap {
      width: 100%;
      max-width: 760px;
      margin: 0 auto;
    }
    .topbar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      flex-wrap: wrap;
      padding-bottom: 14px;
      margin-bottom: 18px;
      border-bottom: 1px solid var(--card-border);
    }
    .brand {
      display: inline-flex;
      align-items: center;
      gap: 10px;
      text-decoration: none;
      color: var(--text);
      font-weight: 800;
      font-size: 18px;
    }
    .brand img {
      width: 36px;
      height: 36px;
      border-radius: 9px;
      display: block;
    }
    .nav-links {
      display: flex;
      gap: 14px;
      font-size: 14px;
      font-weight: 600;
    }
    .nav-links a {
      color: var(--muted);
      text-decoration: none;
      padding: 6px 2px;
    }
    .nav-links a:hover { color: var(--text); text-decoration: underline; }
    h1 {
      font-size: clamp(26px, 5vw, 34px);
      line-height: 1.15;
      margin: 0 0 8px;
      font-weight: 800;
    }
    h2 {
      font-size: 20px;
      line-height: 1.25;
      margin: 26px 0 10px;
      font-weight: 800;
    }
    h3 {
      font-size: 18px;
      line-height: 1.25;
      margin: 0;
      font-weight: 800;
    }
    .subtitle {
      margin: 0 0 10px;
      color: var(--muted);
      font-size: 16px;
    }
    .scale-line {
      margin: 0 0 14px;
      padding: 10px 14px;
      border-radius: 12px;
      background: rgba(7, 42, 66, 0.7);
      border: 1px solid var(--card-border);
      font-size: 14px;
      color: var(--muted);
    }
    .updated {
      margin: 0 0 16px;
      font-size: 14px;
      color: var(--muted);
    }
    .cta-box {
      margin: 18px 0;
      padding: 16px;
      border-radius: 16px;
      background: rgba(242, 169, 0, 0.12);
      border: 1px solid rgba(242, 169, 0, 0.4);
      display: flex;
      flex-direction: column;
      gap: 10px;
    }
    .cta-box p { margin: 0; font-size: 15px; color: var(--text); }
    .cta-btn {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      min-height: 50px;
      padding: 12px 20px;
      border-radius: 12px;
      background: var(--accent);
      color: var(--accent-ink);
      font-size: 17px;
      font-weight: 800;
      text-decoration: none;
      text-align: center;
      border: 2px solid var(--accent);
    }
    .cta-btn:active { filter: brightness(0.92); }
    @media (hover: hover) {
      .cta-btn:hover { filter: brightness(0.95); }
    }
    .notice {
      margin: 18px 0;
      padding: 14px 16px;
      border-radius: 14px;
      background: var(--card);
      border: 1px solid var(--card-border);
      font-size: 15px;
      color: var(--muted);
    }
    .notice strong { color: var(--text); }
    .stale-box {
      margin: 20px 0;
      padding: 20px;
      border-radius: 16px;
      background: rgba(184, 50, 39, 0.22);
      border: 1px solid rgba(255, 255, 255, 0.28);
    }
    .stale-box h2 { margin-top: 0; color: var(--text); }
    .grid {
      display: grid;
      grid-template-columns: 1fr;
      gap: 12px;
    }
    @media (min-width: 600px) {
      .grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    }
    .card {
      padding: 16px;
      border-radius: 14px;
      background: var(--card);
      border: 1px solid var(--card-border);
      display: flex;
      flex-direction: column;
      gap: 10px;
    }
    .card-head {
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      gap: 12px;
    }
    .score-pill {
      display: inline-flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      min-width: 72px;
      padding: 6px 10px;
      border-radius: 12px;
      font-weight: 800;
      line-height: 1.1;
      text-align: center;
      flex: none;
    }
    .score-pill strong { font-size: 22px; }
    .score-pill small { font-size: 12px; font-weight: 700; margin-top: 2px; }
    .tier-high { background: var(--good); color: #FFFFFF; }
    .tier-mid { background: var(--mid); color: var(--accent-ink); }
    .tier-low { background: var(--low); color: #FFFFFF; }
    .meta-line {
      font-size: 14px;
      color: var(--muted);
      margin: 0;
    }
    .meta-line strong { color: var(--text); }
    .reasons {
      margin: 0;
      padding-left: 18px;
      font-size: 14px;
      color: var(--muted);
    }
    .reasons li + li { margin-top: 4px; }
    .jump-nav {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      margin: 10px 0 16px;
    }
    .jump-nav a {
      display: inline-block;
      padding: 6px 12px;
      border-radius: 999px;
      background: var(--card);
      border: 1px solid var(--card-border);
      color: var(--text);
      text-decoration: none;
      font-size: 14px;
      font-weight: 600;
    }
    .jump-nav a:hover { border-color: var(--accent); color: var(--accent); }
    .days-card {
      margin-bottom: 16px;
      padding: 16px;
      border-radius: 14px;
      background: var(--card);
      border: 1px solid var(--card-border);
    }
    .days-card h3 { margin-bottom: 10px; }
    .days-list {
      list-style: none;
      margin: 0;
      padding: 0;
      display: flex;
      flex-direction: column;
      gap: 8px;
    }
    .day-row {
      display: grid;
      grid-template-columns: 1fr auto;
      grid-template-areas:
        "date badge"
        "info info";
      align-items: center;
      gap: 6px 10px;
      padding: 10px 12px;
      border-radius: 10px;
      background: rgba(7, 42, 66, 0.55);
      border: 1px solid rgba(255, 255, 255, 0.08);
    }
    .day-date { grid-area: date; display: flex; align-items: baseline; gap: 8px; }
    .day-date strong { font-size: 14px; }
    .day-date span { font-size: 13px; color: var(--muted); }
    .day-info { grid-area: info; font-size: 14px; color: var(--muted); min-width: 0; }
    .day-info strong { color: var(--text); display: block; font-size: 14px; }
    .day-badge {
      grid-area: badge;
      justify-self: end;
      display: inline-block;
      padding: 4px 10px;
      border-radius: 999px;
      font-size: 14px;
      font-weight: 800;
      white-space: nowrap;
    }
    @media (min-width: 560px) {
      .day-row {
        grid-template-columns: minmax(105px, auto) 1fr auto;
        grid-template-areas: "date info badge";
        gap: 10px;
      }
      .day-date { display: block; }
      .day-date strong { display: block; }
    }
    .city-grid {
      display: grid;
      grid-template-columns: 1fr;
      gap: 10px;
    }
    @media (min-width: 540px) {
      .city-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    }
    .city-link {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding: 14px 16px;
      border-radius: 12px;
      background: var(--card);
      border: 1px solid var(--card-border);
      color: var(--text);
      text-decoration: none;
    }
    .city-link:hover { border-color: var(--accent); }
    .city-link strong { display: block; font-size: 16px; }
    .city-link span { display: block; font-size: 13px; color: var(--muted); }
    footer {
      margin-top: 32px;
      padding-top: 16px;
      border-top: 1px solid var(--card-border);
      font-size: 14px;
      color: var(--muted);
      display: flex;
      flex-wrap: wrap;
      gap: 10px 18px;
      justify-content: space-between;
    }
    footer a { color: var(--muted); }
    .hidden { display: none !important; }
    @media (prefers-reduced-motion: reduce) {
      * { transition: none !important; animation: none !important; scroll-behavior: auto !important; }
    }
    """


def _city_runtime_script() -> str:
    return f"""<script>
(function () {{
  var box = document.getElementById('forecast-content');
  var stale = document.getElementById('stale-fallback');
  if (!box || !stale) return;
  var iso = box.getAttribute('data-generated-at');
  var ts = iso ? Date.parse(iso) : NaN;
  if (!isFinite(ts) || (Date.now() - ts) > {STALE_THRESHOLD_SECONDS * 1000}) {{
    box.classList.add('hidden');
    stale.classList.remove('hidden');
    return;
  }}
  function localIsoDate(tz) {{
    var now = new Date();
    var zones = [tz, 'America/Sao_Paulo'];
    for (var i = 0; i < zones.length; i++) {{
      if (!zones[i]) continue;
      try {{
        var parts = new Intl.DateTimeFormat('en-US', {{
          timeZone: zones[i], year: 'numeric', month: '2-digit', day: '2-digit'
        }}).formatToParts(now);
        var y = '', m = '', d = '';
        for (var j = 0; j < parts.length; j++) {{
          if (parts[j].type === 'year') y = parts[j].value;
          else if (parts[j].type === 'month') m = parts[j].value;
          else if (parts[j].type === 'day') d = parts[j].value;
        }}
        if (y && m && d) return y + '-' + m + '-' + d;
      }} catch (e) {{}}
    }}
    var mm = String(now.getMonth() + 1);
    var dd = String(now.getDate());
    return now.getFullYear() + '-' + (mm.length < 2 ? '0' + mm : mm) + '-' + (dd.length < 2 ? '0' + dd : dd);
  }}
  function addDays(isoDate, delta) {{
    var p = isoDate.split('-');
    var u = new Date(Date.UTC(Number(p[0]), Number(p[1]) - 1, Number(p[2]) + delta));
    var m = String(u.getUTCMonth() + 1);
    var d = String(u.getUTCDate());
    return u.getUTCFullYear() + '-' + (m.length < 2 ? '0' + m : m) + '-' + (d.length < 2 ? '0' + d : d);
  }}
  var tz = box.getAttribute('data-city-tz') || 'America/Sao_Paulo';
  var todayStr = localIsoDate(tz);
  var tomorrowStr = addDays(todayStr, 1);
  var titleEl = document.getElementById('hoje-titulo');
  if (titleEl && titleEl.getAttribute('data-city-date') === todayStr) {{
    titleEl.textContent = 'Nota de hoje por espécie';
  }}
  var rows = box.querySelectorAll('.day-row[data-date]');
  for (var k = 0; k < rows.length; k++) {{
    var row = rows[k];
    var dStr = row.getAttribute('data-date');
    if (!dStr) continue;
    if (dStr < todayStr) {{
      row.classList.add('hidden');
      continue;
    }}
    var lbl = row.querySelector('.day-label');
    var sub = row.querySelector('.day-sub');
    if (dStr === todayStr && lbl) {{
      lbl.textContent = 'Hoje';
      if (sub) sub.classList.remove('hidden');
    }} else if (dStr === tomorrowStr && lbl) {{
      lbl.textContent = 'Amanhã';
      if (sub) sub.classList.remove('hidden');
    }}
  }}
}})();
</script>"""


def _index_runtime_script() -> str:
    return f"""<script>
(function () {{
  var box = document.getElementById('forecast-content');
  var stale = document.getElementById('stale-fallback');
  if (!box || !stale) return;
  var iso = box.getAttribute('data-generated-at');
  var ts = iso ? Date.parse(iso) : NaN;
  if (!isFinite(ts) || (Date.now() - ts) > {STALE_THRESHOLD_SECONDS * 1000}) {{
    box.classList.add('hidden');
    stale.classList.remove('hidden');
    return;
  }}
  var cache = {{}};
  function localIsoDate(tz) {{
    if (cache[tz]) return cache[tz];
    var now = new Date();
    try {{
      var parts = new Intl.DateTimeFormat('en-US', {{
        timeZone: tz, year: 'numeric', month: '2-digit', day: '2-digit'
      }}).formatToParts(now);
      var y = '', m = '', d = '';
      for (var j = 0; j < parts.length; j++) {{
        if (parts[j].type === 'year') y = parts[j].value;
        else if (parts[j].type === 'month') m = parts[j].value;
        else if (parts[j].type === 'day') d = parts[j].value;
      }}
      if (y && m && d) {{ cache[tz] = y + '-' + m + '-' + d; return cache[tz]; }}
    }} catch (e) {{}}
    return '';
  }}
  var links = box.querySelectorAll('.city-link[data-city-date]');
  for (var i = 0; i < links.length; i++) {{
    var el = links[i];
    var cDate = el.getAttribute('data-city-date');
    var cTz = el.getAttribute('data-city-tz') || 'America/Sao_Paulo';
    var spName = el.getAttribute('data-species-name');
    var amb = el.getAttribute('data-ambiente');
    var sub = el.querySelector('.city-sub');
    if (sub && spName && cDate && cDate === localIsoDate(cTz)) {{
      sub.textContent = amb + ' · ' + spName + ' hoje';
    }}
  }}
}})();
</script>"""


def _species_order_for_city(city: dict[str, Any], global_order: list[str]) -> list[str]:
    sp_map = city.get("species") or {}
    order = [s for s in global_order if s in sp_map]
    for s in sp_map:
        if s not in order:
            order.append(s)
    return order


def _weather_summary(day: dict[str, Any], daily_weather: dict[str, Any] | None = None) -> str:
    d_str = str(day.get("date") or "")
    wx = (daily_weather or {}).get(d_str) or day.get("weather") or {}
    parts: list[str] = []
    t_min = wx.get("temp_min")
    t_max = wx.get("temp_max")
    if t_min is not None and t_max is not None:
        parts.append(f"{t_min}–{t_max}°C" if t_min != t_max else f"{t_max}°C")
    if wx.get("weather"):
        parts.append(str(wx["weather"]))
    if wx.get("wind_kmh") is not None:
        parts.append(f"vento {wx['wind_kmh']} km/h")
    return " · ".join(parts)


def render_city_page(
    city: dict[str, Any],
    *,
    generated_at_iso: str,
    generated_dt: datetime | None,
    generated_at_brt_override: str | None,
    global_species_order: list[str],
    site_base: str,
    is_stale: bool,
    now_utc: datetime,
) -> str:
    slug = str(city["slug"])
    nome = str(city["nome"])
    uf = str(city["uf"])
    city_tz = str(city.get("timezone") or "America/Sao_Paulo")
    city_date = str(city.get("date") or "")
    ambiente_key = str(city.get("ambiente") or "rio")
    ambiente_pt = str(city.get("ambiente_label_pt") or AMBIENTE_LABELS.get(ambiente_key, ambiente_key)).lower()
    canonical = f"{site_base.rstrip('/')}/pescacerta/previsao/{slug}/"
    og_image = f"{site_base.rstrip('/')}/pescacerta/og-image.jpg"
    cta_href = download_url(site_base, slug)

    # Prefer per-city generated_at when present (e.g. preserved city during a partial outage).
    city_gen_iso = str(city.get("generated_at") or generated_at_iso)
    city_gen_dt = parse_generated_at(city_gen_iso) or generated_dt
    city_is_stale = is_stale
    if not city_is_stale:
        if city_gen_dt is None:
            city_is_stale = True
        else:
            age_sec = (now_utc.astimezone(timezone.utc) - city_gen_dt.astimezone(timezone.utc)).total_seconds()
            city_is_stale = age_sec > STALE_THRESHOLD_SECONDS

    if city.get("generated_at") and city_gen_dt is not None and city_gen_iso != generated_at_iso:
        updated_brt = format_brt_datetime(city_gen_dt)
    else:
        updated_brt = generated_at_brt_override or format_brt_datetime(city_gen_dt)

    species_order = _species_order_for_city(city, global_species_order)
    sp_map = city.get("species") or {}
    species_names = [str((sp_map[s] or {}).get("nome_pt") or s).lower() for s in species_order]
    species_phrase = (
        ", ".join(species_names[:-1]) + f" e {species_names[-1]}"
        if len(species_names) > 1
        else (species_names[0] if species_names else "peixes de água doce")
    )

    title = f"Previsão de pesca em {nome} ({uf}) | Pesca Certa"
    description = (
        f"Previsão de pesca em {nome} ({uf}) hoje e nos próximos 7 dias para {species_phrase}: "
        "nota de 0 a 100 e melhores horários."
    )

    ld_data: dict[str, Any] = {
        "@context": "https://schema.org",
        "@type": "WebPage",
        "name": title,
        "description": description,
        "url": canonical,
        "inLanguage": "pt-BR",
        "isPartOf": {
            "@type": "WebSite",
            "name": "Pesca Certa",
            "url": f"{site_base.rstrip('/')}/pescacerta/",
        },
    }
    if not city_is_stale and city_gen_dt is not None:
        ld_data["dateModified"] = city_gen_dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

    stale_block = f"""
    <section class="stale-box" id="stale-fallback" aria-live="polite">
      <h2>{esc(STALE_MESSAGE)}</h2>
      <p>Os dados desta página passaram de 36 horas sem atualização. Abra o Pesca Certa para conferir a nota e os melhores horários atualizados agora.</p>
      <a class="cta-btn" href="{esc(cta_href)}">Baixar o Pesca Certa (grátis)</a>
    </section>"""

    if city_is_stale:
        body_main = stale_block
        runtime_script = ""
    else:
        today_cards: list[str] = []
        jump_links: list[str] = []
        seven_days_sections: list[str] = []
        ref_date_label = format_static_day_label(city_date) if city_date else "dia de referência"

        for sp_key in species_order:
            sp = sp_map[sp_key]
            sp_name = str(sp.get("nome_pt") or sp_key)
            nota = sp.get("nota")
            nota_text = "—" if nota is None else str(nota)
            label_pt = str(sp.get("score_label_pt") or "")
            best_win = format_window(sp.get("best_window"))
            reasons = sp.get("reasons") or []
            tier_cls = score_tier_class(
                score=sp.get("score"),
                nota=nota,
                label_pt=label_pt,
                tier=sp.get("score_tier"),
            )

            reasons_html = (
                '<ul class="reasons">'
                + "".join(f"<li>{esc(r)}</li>" for r in reasons[:3])
                + "</ul>"
                if reasons
                else ""
            )

            today_cards.append(
                f"""      <article class="card">
        <div class="card-head">
          <div>
            <h3>{esc(sp_name)}</h3>
            <p class="meta-line">Melhor horário: <strong>{esc(best_win)}</strong></p>
          </div>
          <div class="score-pill {tier_cls}" aria-label="Nota {esc(nota_text)} de 100, {esc(label_pt)}">
            <strong>{esc(nota_text)}</strong>
            <small>{esc(label_pt)}</small>
          </div>
        </div>
        {reasons_html}
      </article>"""
            )

            jump_links.append(f'<a href="#peixe-{esc(sp_key)}">{esc(sp_name)}</a>')

            day_rows: list[str] = []
            daily_weather = city.get("daily_weather") or {}
            daily_moon = city.get("daily_moon") or {}
            for day in (sp.get("days") or [])[:7]:
                d_str = str(day.get("date") or "")
                d_nota = day.get("nota")
                d_nota_text = "—" if d_nota is None else str(d_nota)
                d_label = str(day.get("score_label_pt") or "")
                d_win = format_window(day.get("best_window"))
                d_tier = score_tier_class(
                    score=day.get("score"),
                    nota=d_nota,
                    label_pt=d_label,
                    tier=day.get("score_tier"),
                )
                wx_line = _weather_summary(day, daily_weather)
                moon = daily_moon.get(d_str) or day.get("moon") or {}
                moon_txt = f"Lua {moon['phase_pt']}" if moon.get("phase_pt") else ""
                extra_parts = [p for p in (wx_line, moon_txt) if p]
                extra_line = " · ".join(extra_parts)
                static_lbl = format_static_day_label(d_str, day.get("weekday_short_pt"))
                short_dm = format_short_date(d_str)
                day_rows.append(
                    f"""          <li class="day-row" data-date="{esc(d_str)}">
            <div class="day-date">
              <strong class="day-label">{esc(static_lbl)}</strong>
              <span class="day-sub hidden">{esc(short_dm)}</span>
            </div>
            <div class="day-info">
              <strong>Melhor horário: {esc(d_win)}</strong>
              {f'<span>{esc(extra_line)}</span>' if extra_line else ''}
            </div>
            <span class="day-badge {d_tier}">{esc(d_nota_text)} · {esc(d_label)}</span>
          </li>"""
                )

            seven_days_sections.append(
                f"""      <section class="days-card" id="peixe-{esc(sp_key)}">
        <h3>{esc(sp_name)} — próximos 7 dias</h3>
        <ul class="days-list">
{chr(10).join(day_rows)}
        </ul>
      </section>"""
            )

        body_main = f"""
    <div id="forecast-content" data-generated-at="{esc(city_gen_iso)}" data-city-tz="{esc(city_tz)}" data-city-date="{esc(city_date)}">
      <p class="updated" id="updated-line">Atualizado em {esc(updated_brt)} (horário de Brasília)</p>
      <p class="scale-line">Escala de 0 a 100: 90+ Excelente · 75–89 Muito bom · 60–74 Bom · 45–59 Moderado · abaixo de 45 Fraco.</p>

      <section aria-labelledby="hoje-titulo">
        <h2 id="hoje-titulo" data-city-date="{esc(city_date)}">Nota de {esc(ref_date_label)} por espécie</h2>
        <div class="grid">
{chr(10).join(today_cards)}
        </div>
      </section>

      <div class="cta-box">
        <p><strong>Quer ver no seu ponto exato?</strong> No app você escolhe o ponto no mapa, a cor da água, a profundidade, as iscas indicadas e alertas de dia bom.</p>
        <a class="cta-btn" href="{esc(cta_href)}">Baixar o Pesca Certa (grátis)</a>
      </div>

      <section aria-labelledby="semana-titulo">
        <h2 id="semana-titulo">Próximos 7 dias</h2>
        <nav class="jump-nav" aria-label="Ir para espécie">
          {''.join(jump_links)}
        </nav>
{chr(10).join(seven_days_sections)}
      </section>

      <div class="cta-box">
        <p>Leve a previsão de pesca de {esc(nome)} no bolso — grátis para iPhone e Android.</p>
        <a class="cta-btn" href="{esc(cta_href)}">Baixar o Pesca Certa (grátis)</a>
      </div>
    </div>

    <section class="stale-box hidden" id="stale-fallback" aria-live="polite">
      <h2>{esc(STALE_MESSAGE)}</h2>
      <p>Os dados desta página passaram de 36 horas sem atualização. Abra o Pesca Certa para conferir a nota e os melhores horários atualizados agora.</p>
      <a class="cta-btn" href="{esc(cta_href)}">Baixar o Pesca Certa (grátis)</a>
    </section>"""
        runtime_script = _city_runtime_script()

    return f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <title>{esc(title)}</title>
  <meta name="description" content="{esc(description)}">
  <meta name="theme-color" content="#0B3C5D">
  <meta name="color-scheme" content="dark">
  <link rel="canonical" href="{esc(canonical)}">
  <meta property="og:type" content="website">
  <meta property="og:locale" content="pt_BR">
  <meta property="og:site_name" content="Pesca Certa">
  <meta property="og:title" content="{esc(title)}">
  <meta property="og:description" content="{esc(description)}">
  <meta property="og:url" content="{esc(canonical)}">
  <meta property="og:image" content="{esc(og_image)}">
  <meta property="og:image:secure_url" content="{esc(og_image)}">
  <meta property="og:image:type" content="image/jpeg">
  <meta property="og:image:width" content="1200">
  <meta property="og:image:height" content="630">
  <meta property="og:image:alt" content="Ícone do Pesca Certa e previsão de pesca grátis para iPhone e Android">
  <meta name="twitter:card" content="summary_large_image">
  <meta name="apple-itunes-app" content="app-id=6760917467">
  <link rel="icon" type="image/png" href="../../icon.png">
  <link rel="apple-touch-icon" href="../../apple-touch-icon.png">
  <style>{shared_css()}</style>
  <script type="application/ld+json">{safe_json_ld(ld_data)}</script>
</head>
<body>
  <div class="wrap">
    <header class="topbar">
      <a class="brand" href="../">
        <img src="../../apple-touch-icon.png" alt="" width="36" height="36">
        <span>Pesca Certa</span>
      </a>
      <nav class="nav-links" aria-label="Navegação">
        <a href="../">Todas as cidades</a>
        <a href="../../?manual">Sobre o app</a>
      </nav>
    </header>

    <main>
      <h1>Previsão de pesca em {esc(nome)} ({esc(uf)})</h1>
      <p class="subtitle">Referência: {esc(ambiente_pt)} de água clara na área urbana de {esc(nome)}.</p>
{body_main}

      <aside class="notice" aria-label="Aviso sobre área da previsão">
        <strong>Aviso importante:</strong> esta nota vale para a região da cidade de {esc(nome)} ({esc(uf)}), usando ambiente de {esc(ambiente_pt)} e água clara. No aplicativo Pesca Certa você consulta a previsão exata para o seu ponto de pesca no mapa, com cor da água, profundidade e sugestão de iscas.
      </aside>
    </main>

    <footer>
      <span>Pesca Certa · Previsão de pesca grátis</span>
      <span><a href="../">Cidades</a> · <a href="/privacy/">Privacidade</a> · <a href="/support/">Suporte</a></span>
    </footer>
  </div>
  {runtime_script}
</body>
</html>
"""


def render_index_page(
    cities: list[dict[str, Any]],
    *,
    generated_at_iso: str,
    generated_dt: datetime | None,
    generated_at_brt_override: str | None,
    global_species_order: list[str],
    site_base: str,
    is_stale: bool,
) -> str:
    canonical = f"{site_base.rstrip('/')}/pescacerta/previsao/"
    og_image = f"{site_base.rstrip('/')}/pescacerta/og-image.jpg"
    cta_href = download_url(site_base, "indice-cidades")
    updated_brt = generated_at_brt_override or format_brt_datetime(generated_dt)
    title = "Previsão de pesca por cidade no Brasil | Pesca Certa"
    description = (
        f"Veja a previsão de pesca hoje e nos próximos 7 dias em {len(cities)} cidades do Piauí, Nordeste e Brasil: "
        "nota de 0 a 100 e melhores horários por espécie."
    )

    ld_data: dict[str, Any] = {
        "@context": "https://schema.org",
        "@type": "WebPage",
        "name": title,
        "description": description,
        "url": canonical,
        "inLanguage": "pt-BR",
        "isPartOf": {
            "@type": "WebSite",
            "name": "Pesca Certa",
            "url": f"{site_base.rstrip('/')}/pescacerta/",
        },
    }
    if not is_stale and generated_dt is not None:
        ld_data["dateModified"] = generated_dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

    by_uf: dict[str, list[dict[str, Any]]] = {}
    for city in cities:
        uf = str(city.get("uf") or "")
        by_uf.setdefault(uf, []).append(city)

    # Preserve Piauí first, then remaining states ordered by first appearance in payload.
    uf_order = list(by_uf.keys())
    if "PI" in uf_order:
        uf_order.remove("PI")
        uf_order.insert(0, "PI")

    sections_html: list[str] = []
    for uf in uf_order:
        state_name = UF_NAMES.get(uf, uf)
        cards: list[str] = []
        for city in by_uf[uf]:
            slug = str(city["slug"])
            nome = str(city["nome"])
            c_date = str(city.get("date") or "")
            c_tz = str(city.get("timezone") or "America/Sao_Paulo")
            ambiente_key = str(city.get("ambiente") or "rio")
            ambiente_pt = str(city.get("ambiente_label_pt") or AMBIENTE_LABELS.get(ambiente_key, ambiente_key))
            sp_order = _species_order_for_city(city, global_species_order)
            first_key = sp_order[0] if sp_order else None
            first_sp = (city.get("species") or {}).get(first_key) if first_key else None
            sp_name = ""
            if first_sp:
                nota = first_sp.get("nota")
                sp_name = str(first_sp.get("nome_pt") or first_key)
                tier = score_tier_class(
                    score=first_sp.get("score"),
                    nota=nota,
                    label_pt=first_sp.get("score_label_pt"),
                    tier=first_sp.get("score_tier"),
                )
                pill = f'<span class="day-badge {tier}">{esc(nota)}</span>'
                date_suffix = f" ({format_short_date(c_date)})" if c_date else ""
                sub = f"{ambiente_pt} · {sp_name}{date_suffix}"
            else:
                pill = ""
                sub = ambiente_pt

            cards.append(
                f"""        <a class="city-link" href="{esc(slug)}/" data-city-date="{esc(c_date)}" data-city-tz="{esc(c_tz)}" data-species-name="{esc(sp_name)}" data-ambiente="{esc(ambiente_pt)}">
          <div>
            <strong>{esc(nome)} ({esc(uf)})</strong>
            <span class="city-sub">{esc(sub)}</span>
          </div>
          {pill}
        </a>"""
            )

        sections_html.append(
            f"""      <section aria-labelledby="uf-{esc(uf)}">
        <h2 id="uf-{esc(uf)}">{esc(state_name)} ({esc(uf)})</h2>
        <div class="city-grid">
{chr(10).join(cards)}
        </div>
      </section>"""
        )

    stale_notice = (
        f"""      <section class="stale-box" id="stale-fallback" aria-live="polite">
        <h2>{esc(STALE_MESSAGE)}</h2>
        <p>Os dados passaram de 36 horas sem atualização. Abra o app Pesca Certa para ver a previsão atualizada.</p>
        <a class="cta-btn" href="{esc(cta_href)}">Baixar o Pesca Certa (grátis)</a>
      </section>"""
        if is_stale
        else f"""      <section class="stale-box hidden" id="stale-fallback" aria-live="polite">
        <h2>{esc(STALE_MESSAGE)}</h2>
        <p>Os dados passaram de 36 horas sem atualização. Abra o app Pesca Certa para ver a previsão atualizada.</p>
        <a class="cta-btn" href="{esc(cta_href)}">Baixar o Pesca Certa (grátis)</a>
      </section>"""
    )

    if is_stale:
        list_wrapper = stale_notice
        runtime_script = ""
    else:
        list_wrapper = f"""      <div id="forecast-content" data-generated-at="{esc(generated_at_iso)}">
        <p class="updated" id="updated-line">Atualizado em {esc(updated_brt)} (horário de Brasília)</p>
        <div class="cta-box">
          <p><strong>Quer previsão para o seu ponto exato?</strong> No app você escolhe o local no mapa, a espécie, a água e a profundidade.</p>
          <a class="cta-btn" href="{esc(cta_href)}">Baixar o Pesca Certa (grátis)</a>
        </div>
        <p class="scale-line">Escala de 0 a 100: 90+ Excelente · 75–89 Muito bom · 60–74 Bom · 45–59 Moderado · abaixo de 45 Fraco.</p>
{chr(10).join(sections_html)}
      </div>
{stale_notice}"""
        runtime_script = _index_runtime_script()

    return f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <title>{esc(title)}</title>
  <meta name="description" content="{esc(description)}">
  <meta name="theme-color" content="#0B3C5D">
  <meta name="color-scheme" content="dark">
  <link rel="canonical" href="{esc(canonical)}">
  <meta property="og:type" content="website">
  <meta property="og:locale" content="pt_BR">
  <meta property="og:site_name" content="Pesca Certa">
  <meta property="og:title" content="{esc(title)}">
  <meta property="og:description" content="{esc(description)}">
  <meta property="og:url" content="{esc(canonical)}">
  <meta property="og:image" content="{esc(og_image)}">
  <meta property="og:image:secure_url" content="{esc(og_image)}">
  <meta property="og:image:type" content="image/jpeg">
  <meta property="og:image:width" content="1200">
  <meta property="og:image:height" content="630">
  <meta property="og:image:alt" content="Ícone do Pesca Certa e previsão de pesca grátis para iPhone e Android">
  <meta name="twitter:card" content="summary_large_image">
  <meta name="apple-itunes-app" content="app-id=6760917467">
  <link rel="icon" type="image/png" href="../icon.png">
  <link rel="apple-touch-icon" href="../apple-touch-icon.png">
  <style>{shared_css()}</style>
  <script type="application/ld+json">{safe_json_ld(ld_data)}</script>
</head>
<body>
  <div class="wrap">
    <header class="topbar">
      <a class="brand" href="../?manual">
        <img src="../apple-touch-icon.png" alt="" width="36" height="36">
        <span>Pesca Certa</span>
      </a>
      <nav class="nav-links" aria-label="Navegação">
        <a href="../?manual">Sobre o app</a>
      </nav>
    </header>

    <main>
      <h1>Previsão de pesca por cidade</h1>
      <p class="subtitle">Escolha sua cidade para ver a nota de hoje, os melhores horários e os próximos 7 dias.</p>

{list_wrapper}

      <aside class="notice" aria-label="Aviso sobre área da previsão">
        <strong>Aviso:</strong> cada página mostra a previsão para a área central da cidade em água clara. Para ver o ponto exato da sua pescaria, use o aplicativo Pesca Certa.
      </aside>
    </main>

    <footer>
      <span>Pesca Certa · Previsão de pesca grátis</span>
      <span><a href="../?manual">Baixar app</a> · <a href="/privacy/">Privacidade</a> · <a href="/support/">Suporte</a></span>
    </footer>
  </div>
  {runtime_script}
</body>
</html>
"""


def _read_existing_sitemap_lastmods(sitemap_path: Path) -> dict[str, str]:
    if not sitemap_path.exists():
        return {}
    try:
        tree = ET.fromstring(sitemap_path.read_text(encoding="utf-8"))
    except (ET.ParseError, OSError):
        return {}
    ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
    out: dict[str, str] = {}
    for url_el in tree.findall(f"{ns}url"):
        loc_el = url_el.find(f"{ns}loc")
        lm_el = url_el.find(f"{ns}lastmod")
        if loc_el is not None and loc_el.text and lm_el is not None and lm_el.text:
            out[loc_el.text.strip()] = lm_el.text.strip()
    return out


def render_sitemap(
    slugs: list[str],
    *,
    site_base: str,
    changed_urls: set[str],
    today_lastmod: str | None,
    prev_lastmods: dict[str, str] | None = None,
) -> str:
    base = site_base.rstrip("/")
    prev = prev_lastmods or {}
    urls = [
        f"{base}/",
        f"{base}/privacy/",
        f"{base}/support/",
        f"{base}/pescacerta/",
        f"{base}/pescacerta/previsao/",
        *[f"{base}/pescacerta/previsao/{slug}/" for slug in slugs],
    ]
    lines: list[str] = []
    for u in urls:
        if u in changed_urls and today_lastmod:
            lm = today_lastmod
        else:
            lm = prev.get(u)
        lastmod_tag = f"<lastmod>{esc(lm)}</lastmod>" if lm else ""
        lines.append(f"  <url><loc>{esc(u)}</loc>{lastmod_tag}</url>")
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "\n".join(lines)
        + "\n</urlset>\n"
    )


def _write_if_changed(path: Path, content: str) -> bool:
    if path.exists():
        try:
            if path.read_text(encoding="utf-8") == content:
                return False
        except OSError:
            pass
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return True


def generate_site(
    payload: dict[str, Any],
    *,
    out_root: Path,
    site_base: str = SITE_BASE_DEFAULT,
    now_utc: datetime | None = None,
    prune: bool = False,
) -> dict[str, Any]:
    cities = payload.get("cities")
    if not isinstance(cities, list) or not cities:
        raise ValueError("JSON payload must contain a non-empty 'cities' list")

    generated_at_iso = str(payload.get("generated_at") or "")
    generated_at_brt_override = (
        str(payload["generated_at_brt"]).strip()
        if isinstance(payload.get("generated_at_brt"), str) and payload["generated_at_brt"].strip()
        else None
    )
    generated_dt = parse_generated_at(generated_at_iso)
    now = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    if generated_dt is None:
        is_stale = True
    else:
        age_sec = (now.astimezone(timezone.utc) - generated_dt.astimezone(timezone.utc)).total_seconds()
        is_stale = age_sec > STALE_THRESHOLD_SECONDS

    global_species_order = [
        str(s) for s in (payload.get("species_order") or ["tucunare", "traira", "tilapia", "tambaqui", "dourado"])
    ]

    valid_cities: list[dict[str, Any]] = []
    seen_slugs: set[str] = set()
    for city in cities:
        slug = str(city.get("slug") or "").strip()
        if not SLUG_RE.match(slug):
            raise ValueError(f"Invalid city slug: {slug!r}")
        if slug in seen_slugs:
            raise ValueError(f"Duplicate city slug: {slug!r}")
        seen_slugs.add(slug)
        valid_cities.append(city)

    previsao_dir = out_root / "pescacerta" / "previsao"
    previsao_dir.mkdir(parents=True, exist_ok=True)

    pruned_slugs: list[str] = []
    if prune:
        for child in sorted(previsao_dir.iterdir()):
            if child.is_dir() and child.name not in seen_slugs:
                shutil.rmtree(child)
                pruned_slugs.append(child.name)

    base = site_base.rstrip("/")
    changed_urls: set[str] = set()

    for city in valid_cities:
        slug = str(city["slug"])
        html_text = render_city_page(
            city,
            generated_at_iso=generated_at_iso,
            generated_dt=generated_dt,
            generated_at_brt_override=generated_at_brt_override,
            global_species_order=global_species_order,
            site_base=site_base,
            is_stale=is_stale,
            now_utc=now,
        )
        if _write_if_changed(previsao_dir / slug / "index.html", html_text):
            changed_urls.add(f"{base}/pescacerta/previsao/{slug}/")

    index_html = render_index_page(
        valid_cities,
        generated_at_iso=generated_at_iso,
        generated_dt=generated_dt,
        generated_at_brt_override=generated_at_brt_override,
        global_species_order=global_species_order,
        site_base=site_base,
        is_stale=is_stale,
    )
    if _write_if_changed(previsao_dir / "index.html", index_html):
        changed_urls.add(f"{base}/pescacerta/previsao/")

    # Include any preserved city directories on disk when --prune is not enabled.
    sitemap_slugs = [str(c["slug"]) for c in valid_cities]
    for child in sorted(previsao_dir.iterdir()):
        if child.is_dir() and SLUG_RE.match(child.name) and child.name not in seen_slugs:
            if (child / "index.html").exists():
                sitemap_slugs.append(child.name)

    sitemap_path = out_root / "sitemap.xml"
    prev_lastmods = _read_existing_sitemap_lastmods(sitemap_path)
    today_lastmod = generated_dt.astimezone(SAO_PAULO_TZ).date().isoformat() if generated_dt else None
    sitemap_xml = render_sitemap(
        sitemap_slugs,
        site_base=site_base,
        changed_urls=changed_urls,
        today_lastmod=today_lastmod,
        prev_lastmods=prev_lastmods,
    )
    _write_if_changed(sitemap_path, sitemap_xml)

    robots_path = out_root / "robots.txt"
    robots_created = False
    if not robots_path.exists():
        robots_path.write_text(
            f"User-agent: *\nAllow: /\n\nSitemap: {base}/sitemap.xml\n",
            encoding="utf-8",
        )
        robots_created = True

    return {
        "cities_written": len(valid_cities),
        "pages_changed": len(changed_urls),
        "pruned_slugs": pruned_slugs,
        "is_stale": is_stale,
        "robots_created": robots_created,
        "out_dir": str(previsao_dir),
    }


def main(argv: list[str] | None = None) -> int:
    default_root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description="Gerador das páginas estáticas de previsão por cidade")
    src = parser.add_mutually_exclusive_group(required=False)
    src.add_argument("--url", help="URL da API ou do endpoint /public/previsao-cidades.json")
    src.add_argument("--input", type=Path, help="Caminho para arquivo JSON local (testes/preview)")
    parser.add_argument("--out-root", type=Path, default=default_root, help="Raiz do repositório estático")
    parser.add_argument("--site-base", default=SITE_BASE_DEFAULT, help="URL base pública do site")
    parser.add_argument("--now", help="Timestamp ISO-8601 opcional para testar expiração de 36h")
    parser.add_argument(
        "--prune",
        action="store_true",
        help="Remove páginas de cidades que não estão mais no JSON (desligado por padrão)",
    )
    args = parser.parse_args(argv)

    api_url = args.url or os.environ.get("PREVISAO_API_URL", "").strip()
    if args.input is not None:
        payload = load_json_from_file(args.input)
    elif api_url:
        try:
            payload = fetch_json_from_url(api_url)
        except (urllib.error.URLError, urllib.error.HTTPError, ValueError, json.JSONDecodeError) as exc:
            print(f"Erro ao buscar JSON da API: {exc}", file=sys.stderr)
            return 1
    else:
        print("Informe --url (ou PREVISAO_API_URL) ou --input <arquivo.json>.", file=sys.stderr)
        return 2

    now_utc: datetime | None = None
    if args.now:
        parsed_now = parse_generated_at(args.now)
        if parsed_now is None:
            print(f"Valor inválido em --now: {args.now}", file=sys.stderr)
            return 2
        now_utc = parsed_now.astimezone(timezone.utc)

    try:
        stats = generate_site(
            payload,
            out_root=args.out_root,
            site_base=args.site_base,
            now_utc=now_utc,
            prune=args.prune,
        )
    except ValueError as exc:
        print(f"Payload inválido: {exc}", file=sys.stderr)
        return 1

    print(
        f"Geradas {stats['cities_written']} cidades em {stats['out_dir']} "
        f"(changed={stats['pages_changed']}, stale={stats['is_stale']}, robots_created={stats['robots_created']})."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
