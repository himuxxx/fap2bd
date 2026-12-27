# language: Python, file: app.py, target: Vercel Python serverless + Browserless CDP
# Faphouse2 clone: homepage grid, search, video player.
# Credentials come only from env vars. Never logged, never sent to client.

import os
import re
import time
import json
from functools import lru_cache
from urllib.parse import urlparse, quote

import requests
from flask import Flask, request, jsonify, render_template_string, redirect
from playwright.sync_api import sync_playwright

# ------------------------------------------------------------------ config
SITE = os.getenv("SITE_URL", "https://faphouse2.com").rstrip("/")
SITE_HOST = urlparse(SITE).hostname or "faphouse2.com"

EMAIL = os.getenv("FH_EMAIL", "")
PASSWORD = os.getenv("FH_PASSWORD", "")

BL_TOKEN = os.getenv("BROWSERLESS_TOKEN", "")
BL_HOST = os.getenv("BROWSERLESS_HOST", "production-sfo.browserless.io")
BL_WS = f"wss://{BL_HOST}/?token={BL_TOKEN}"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)

app = Flask(__name__)

# ------------------------------------------------------------------ cookies cache
_COOKIE_CACHE = {"cookies": None, "exp": 0.0}


def api_login():
    """Server-side login. Returns cookie dict or None. Never prints secrets."""
    if not EMAIL or not PASSWORD:
        return None
    try:
        s = requests.Session()
        s.headers.update({"User-Agent": UA, "Accept": "application/json"})
        s.get(SITE, timeout=15)
        r = s.post(
            f"{SITE}/api/auth/signin",
            json={
                "login": EMAIL,
                "password": PASSWORD,
                "rememberMe": "1",
                "recaptcha": "",
                "trackingParamsBag": "eyJ0eXBlIjoiYXV0aCJ9",
            },
            headers={"Content-Type": "application/json"},
            timeout=20,
        )
        if r.ok:
            c = s.cookies.get_dict()
            return c or None
    except Exception:
        return None
    return None


def get_cookies(force=False):
    now = time.time()
    if not force and _COOKIE_CACHE["cookies"] and now < _COOKIE_CACHE["exp"]:
        return _COOKIE_CACHE["cookies"]
    c = api_login()
    if c:
        _COOKIE_CACHE.update(cookies=c, exp=now + 1800)
        return c
    return _COOKIE_CACHE["cookies"] or {}


# ------------------------------------------------------------------ remote browser
AGE_SELECTORS = [
    'button:has-text("I am 18")',
    'button:has-text("18")',
    'button:has-text("Enter")',
    'button:has-text("Continue")',
    'a:has-text("18")',
    '[data-testid*="age"] button',
]


def pass_age_gate(page):
    for sel in AGE_SELECTORS:
        try:
            loc = page.locator(sel).first
            if loc.count() and loc.is_visible(timeout=1500):
                loc.click(timeout=3000)
                page.wait_for_timeout(800)
                return True
        except Exception:
            continue
    try:
        cb = page.locator('input[type="checkbox"]').first
        if cb.count():
            cb.check(force=True)
            page.locator("button").last.click(timeout=3000)
            page.wait_for_timeout(800)
            return True
    except Exception:
        pass
    return False


class RemoteBrowser:
    """Connect to Browserless over CDP. No local Chromium."""

    def __init__(self):
        self._pw = None
        self.browser = None
        self.context = None

    def __enter__(self):
        if not BL_TOKEN:
            raise RuntimeError("BROWSERLESS_TOKEN is not set")
        self._pw = sync_playwright().start()
        self.browser = self._pw.chromium.connect_over_cdp(
            BL_WS, timeout=30000
        )
        if self.browser.contexts:
            self.context = self.browser.contexts[0]
        else:
            self.context = self.browser.new_context(user_agent=UA)

        cookies = get_cookies()
        if cookies:
            try:
                self.context.add_cookies(
                    [{"name": k, "value": v, "url": SITE} for k, v in cookies.items()]
                )
            except Exception:
                pass
        return self

    def page(self):
        return self.context.new_page()

    def __exit__(self, exc_type, exc, tb):
        try:
            if self.browser:
                self.browser.close()
        except Exception:
            pass
        try:
            if self._pw:
                self._pw.stop()
        except Exception:
            pass


# ------------------------------------------------------------------ listing scrape
CARD_JS = """
() => {
  const out = [], seen = new Set();
  for (const a of document.querySelectorAll('a[href*="/videos/"]')) {
    const href = a.href;
    if (seen.has(href)) continue;
    seen.add(href);
    const img = a.querySelector('img');
    const title = (a.getAttribute('title') || a.textContent || '').trim().slice(0, 160);
    out.push({
      url: href,
      title: title,
      thumb: img ? (img.currentSrc || img.src || img.getAttribute('data-src') || '') : ''
    });
    if (out.length >= 60) break;
  }
  return out;
}
"""

NEXT_JS = """
() => {
  const a = document.querySelector('a[rel="next"], a.next, .pagination a.next');
  return a ? a.href : null;
}
"""


def same_host_path(href):
    if not href:
        return None
    u = urlparse(href)
    if not u.hostname:
        return href
    if u.hostname.endswith(SITE_HOST):
        return u.path + (("?" + u.query) if u.query else "")
    return None


def normalize_cards(cards):
    out = []
    for c in cards:
        u = c.get("url")
        if not u:
            continue
        c["play_url"] = "/video?url=" + quote(u, safe="")
        out.append(c)
    return out


def scrape_listing(path):
    with RemoteBrowser() as rb:
        page = rb.page()
        page.goto(SITE + path, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(1800)
        pass_age_gate(page)
        try:
            page.wait_for_selector('a[href*="/videos/"]', timeout=12000)
        except Exception:
            pass
        cards = page.evaluate(CARD_JS) or []
        next_href = page.evaluate(NEXT_JS)
        return normalize_cards(cards), same_host_path(next_href)


# ------------------------------------------------------------------ m3u8 extraction
M3U8_PATTERNS = [
    r'https?://[^\s"\'<>]+?\.m3u8[^\s"\'<>]*',
    r'["\'](https?://[^"\']+?\.m3u8[^"\']*)["\']',
    r'src\s*[:=]\s*["\']([^"\']+?\.m3u8[^"\']*)["\']',
    r'file\s*[:=]\s*["\']([^"\']+?\.m3u8[^"\']*)["\']',
    r'["\']([^"\']*?\.m3u8[^"\']*)["\']',
]


def extract_m3u8(html):
    for pat in M3U8_PATTERNS:
        m = re.search(pat, html, re.I | re.S)
        if m:
            u = m.group(1) if m.groups() else m.group(0)
            u = u.replace("\\/", "/").replace("\\u0026", "&")
            if u.startswith("//"):
                u = "https:" + u
            return u
    return None


def allowed_video_url(url):
    try:
        u = urlparse(url)
        return bool(u.hostname and u.hostname.endswith(SITE_HOST))
    except Exception:
        return False


@lru_cache(maxsize=128)
def resolve_m3u8(video_url):
    if not allowed_video_url(video_url):
        return None

    cookies = get_cookies()
    if not cookies:
        cookies = get_cookies(force=True)

    try:
        s = requests.Session()
        s.headers.update({
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml",
            "Referer": SITE + "/",
        })
        if cookies:
            s.cookies.update(cookies)
        r = s.get(video_url, timeout=20)
        u = extract_m3u8(r.text)
        if u:
            return u
    except Exception:
        pass

    try:
        with RemoteBrowser() as rb:
            page = rb.page()
            page.goto(video_url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(2500)
            pass_age_gate(page)
            return extract_m3u8(page.content())
    except Exception:
        return None


# ------------------------------------------------------------------ templates
PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{ title }}</title>
<link href="https://vjs.zencdn.net/8.10.0/video-js.css" rel="stylesheet">
<style>
:root{--bg:#0b0b0f;--card:#15151c;--fg:#ececf1;--muted:#9a9aa8;--accent:#e6a70c}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
font:15px/1.4 system-ui,Segoe UI,Roboto,sans-serif}
header{display:flex;gap:16px;align-items:center;padding:16px 24px;
border-bottom:1px solid #22222c;position:sticky;top:0;
background:#0b0b0fdd;backdrop-filter:blur(8px);z-index:9}
header a.logo{color:var(--accent);font-weight:800;font-size:20px;text-decoration:none}
form.search{display:flex;flex:1;gap:8px;max-width:620px}
form.search input{flex:1;background:#191922;border:1px solid #2a2a36;
color:var(--fg);padding:10px 14px;border-radius:8px;outline:none}
form.search button{background:var(--accent);color:#111;border:0;
padding:10px 18px;border-radius:8px;font-weight:700;cursor:pointer}
main{padding:24px}
h1{font-size:20px;font-weight:700;margin:0 0 16px}
.grid{display:grid;gap:16px;grid-template-columns:repeat(auto-fill,minmax(230px,1fr))}
.card{background:var(--card);border-radius:10px;overflow:hidden;
text-decoration:none;color:inherit;display:block;transition:transform .12s}
.card:hover{transform:translateY(-3px)}
.card img{width:100%;aspect-ratio:16/9;object-fit:cover;background:#222;display:block}
.card .t{padding:10px 12px;font-size:13px;font-weight:600;line-height:1.3;
display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.pager{display:flex;gap:12px;justify-content:center;margin:28px 0}
.pager a{color:var(--accent);text-decoration:none;padding:8px 14px;
border:1px solid #2a2a36;border-radius:8px}
.player{max-width:1100px;margin:0 auto}
video{width:100%;border-radius:10px;background:#000}
.meta{color:var(--muted);font-size:13px;margin-top:10px;word-break:break-all}
.error{max-width:640px;margin:80px auto;text-align:center;color:var(--muted)}
</style>
</head>
<body>
<header>
  <a class="logo" href="/">FH</a>
  <form class="search" action="/search" method="get">
    <input name="q" placeholder="Search videos..." value="{{ q or '' }}">
    <button type="submit">Search</button>
  </form>
</header>
<main>{% block body %}{% endblock %}</main>
<script src="https://vjs.zencdn.net/8.10.0/video.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/videojs-contrib-hls@5.15.0/dist/videojs-contrib-hls.min.js"></script>
</body>
</html>"""

GRID = """{% extends "page" %}{% block body %}
<h1>{{ heading }}</h1>
<div class="grid">
{% for c in cards %}
  <a class="card" href="{{ c.play_url }}">
    {% if c.thumb %}<img loading="lazy" src="{{ c.thumb }}" alt="">{% endif %}
    <div class="t">{{ c.title or c.url }}</div>
  </a>
{% endfor %}
</div>
{% if next_path %}
<div class="pager">
  <a href="/browse?path={{ next_path|urlencode }}">Next →</a>
</div>
{% endif %}
{% endblock %}"""

VIDEO = """{% extends "page" %}{% block body %}
<div class="player">
  <video id="v" class="video-js" controls playsinline preload="auto" width="1100" height="619"></video>
  <div class="meta">{{ src }}</div>
</div>
<script>
const v = videojs('v');
v.src({ src: {{ src|tojson }}, type: 'application/x-mpegURL' });
</script>
{% endblock %}"""

ERROR = """{% extends "page" %}{% block body %}
<div class="error">
  <h1>{{ message }}</h1>
  <p>Check Vercel env vars or try again.</p>
</div>
{% endblock %}"""


def render(tpl, **kw):
    from jinja2 import DictLoader, Environment
    env = Environment(loader=DictLoader({
        "page": PAGE, "grid": GRID, "video": VIDEO, "error": ERROR
    }))
    env.filters["urlencode"] = lambda s: quote(str(s), safe="")
    return env.get_template(tpl).render(**kw)


# ------------------------------------------------------------------ routes
@app.get("/")
def home():
    try:
        cards, next_path = scrape_listing("/videos")
    except Exception:
        return render("error", title="Error", message="Browserless connection failed"), 502
    return render(
        "grid", title="Faphouse — Home", heading="Latest videos",
        cards=cards, q=None, next_path=next_path
    )


@app.get("/browse")
def browse():
    path = request.args.get("path", "/videos")
    if not path.startswith("/"):
        return render("error", title="Bad path", message="Invalid listing path"), 400
    try:
        cards, next_path = scrape_listing(path)
    except Exception:
        return render("error", title="Error", message="Listing scrape failed"), 502
    return render(
        "grid", title="Faphouse — Browse", heading="Videos",
        cards=cards, q=None, next_path=next_path
    )


@app.get("/search")
def search():
    q = (request.args.get("q") or "").strip()
    if not q:
        return redirect("/")
    path = f"/search/videos?q={quote(q)}"
    try:
        cards, next_path = scrape_listing(path)
    except Exception:
        return render("error", title="Error", message="Search failed"), 502
    return render(
        "grid", title=f"Search: {q}", heading=f"Results for “{q}”",
        cards=cards, q=q, next_path=next_path
    )


@app.get("/video")
def video():
    url = request.args.get("url") or ""
    if not allowed_video_url(url):
        return render("error", title="Bad URL", message="Invalid video URL"), 400
    src = resolve_m3u8(url)
    if not src:
        return render(
            "error", title="No stream",
            message="No .m3u8 found. Login cookie expire hole abar try koro."
        ), 404
    return render("video", title="Playing", src=src, q=None)


@app.get("/api/m3u8")
def api_m3u8():
    url = request.args.get("url") or ""
    if not allowed_video_url(url):
        return jsonify({"success": False, "error": "invalid url"}), 400
    src = resolve_m3u8(url)
    return jsonify({"success": bool(src), "m3u8_url": src, "video_url": url})


@app.get("/health")
def health():
    return jsonify({
        "ok": True,
        "site": SITE,
        "browserless_token_set": bool(BL_TOKEN),
        "credentials_set": bool(EMAIL and PASSWORD),
    })


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")), debug=False)
