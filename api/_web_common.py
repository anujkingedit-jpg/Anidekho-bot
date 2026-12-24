"""Shared helpers for the standalone website API clients.

These clients are intentionally self-contained (requests + BeautifulSoup +
standard library) so they can be imported without the Telegram bot runtime.
Optional settings are read from the project ``.env`` file, with explicit
constructor arguments taking precedence.
"""

from __future__ import annotations

import base64
import codecs
import html as html_lib
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Iterable, Optional
from urllib.parse import quote_plus, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

BASE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BASE_DIR.parent
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/154.0.0.0 Safari/537.36"
)
HTML_ACCEPT = (
    "text/html,application/xhtml+xml,application/xml;q=0.9,"
    "image/avif,image/webp,*/*;q=0.8"
)


def load_dotenv(*paths: Path) -> Dict[str, str]:
    """Parse simple KEY=VALUE .env files without external dependencies."""
    values: Dict[str, str] = {}
    for path in paths:
        if not path.exists():
            continue
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name, value = line.split("=", 1)
            name = name.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            if name:
                values[name] = value
    return values


_DOTENV = load_dotenv(BASE_DIR / ".env", PROJECT_ROOT / ".env")


def config_value(name: str, default: Optional[str] = None) -> Optional[str]:
    """Read a setting from .env; an env var only fills names .env does not set."""
    if name in _DOTENV and _DOTENV[name] != "":
        return _DOTENV[name]
    return os.environ.get(name, default)


def make_session(user_agent: Optional[str] = None, timeout: float = 30.0) -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": user_agent or config_value("WEB_CLIENT_USER_AGENT") or DEFAULT_USER_AGENT,
            "Accept-Language": "en-US,en;q=0.9",
            "Accept": HTML_ACCEPT,
        }
    )
    session.request_timeout = timeout  # type: ignore[attr-defined]
    return session


def clean_query(query: str) -> str:
    """Strip release/quality noise commonly appended to anime titles."""
    q = re.sub(
        r"(?i)\s*(?:—|-|season\s*\d+\b|s\d{1,2}\b|hindi(?:\s+dubbed)?\b|"
        r"dubbed\b|multi[\s-]*audio\b|tamil\b|telugu\b|uncensored\b|episodes?\b).*$",
        "",
        query or "",
    ).strip()
    q = re.sub(r"[’'\"\-_:!?]+", " ", q)
    return re.sub(r"\s+", " ", q).strip() or (query or "").strip()


def normalize_tokens(text: str) -> set[str]:
    stop = {
        "the", "a", "an", "of", "and", "to", "in", "on", "for", "with",
        "season", "episode", "episodes", "hindi", "dubbed", "dual", "audio",
        "multi", "bluray", "web", "dl", "download", "downloads", "movie",
        "series", "all", "complete", "sub", "dub",
    }
    tokens = set()
    for tok in re.findall(r"[a-z0-9]+", (text or "").lower()):
        if tok in stop:
            continue
        if len(tok) == 1 and not tok.isdigit():
            continue
        tokens.add(tok)
    return tokens


def title_score(query: str, candidate: str, season: Optional[int] = None,
                url: str = "") -> int:
    """Confidence score for a title candidate (higher is better, 0 = reject)."""
    q = normalize_tokens(query)
    c = normalize_tokens(f"{candidate} {url}")
    if not q or not c:
        return 0
    overlap = len(q & c)
    exact = q == normalize_tokens(candidate)
    if not exact and overlap == 0:
        return 0
    extra = len(c - q)
    score = overlap * 10 - extra
    if exact:
        score += 50
    blob = f"{candidate} {url}".lower()
    if season:
        found_seasons: set[int] = set()
        for m in re.finditer(r"(?:season[\s_-]*0?(\d{1,2})\b|\bs0?(\d{1,2})\b)", blob):
            found_seasons.add(int(m.group(1) or m.group(2)))
        if found_seasons:
            if season in found_seasons:
                score += 60
            else:
                return 0
        elif season == 1:
            score += 20
    return score


def rank_candidates(results: Iterable[Dict[str, Any]], query: str,
                    season: Optional[int] = None) -> list[Dict[str, Any]]:
    """Return search results ordered by title/season confidence, weak matches filtered."""
    scored = []
    for item in results:
        score = title_score(query, item.get("title", ""), season, item.get("url", ""))
        if score > 0:
            scored.append((score, item))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in scored]


def query_fallbacks(title: str, season: Optional[int] = None) -> list[str]:
    """Search queries to try when a site's search only returns recent seasons.

    Order: season-qualified query, raw title, cleaned title, then progressively
    shorter title prefixes (site search often AND-matches all terms).
    """
    title = (title or "").strip()
    cleaned = clean_query(title) or title
    queries: list[str] = []
    if season:
        queries.extend([f"{cleaned} season {season}", f"{title} season {season}"])
    queries.extend([title, cleaned])
    words = [w for w in re.split(r"\s+", cleaned) if w]
    for count in range(len(words) - 1, 0, -1):
        queries.append(" ".join(words[:count]))
    return list(dict.fromkeys(q for q in queries if q.strip()))


def parse_size_mb(text: str) -> Optional[float]:
    m = re.search(r"(?i)(\d+(?:\.\d+)?)\s*(GB|MB|GiB|MiB)", text or "")
    if not m:
        return None
    value = float(m.group(1))
    unit = m.group(2).lower()
    return round(value * 1024, 1) if unit.startswith("g") else round(value, 1)


def detect_quality(text: str) -> str:
    low = (text or "").lower()
    if re.search(r"(?i)(?:^|[^0-9])(?:2160p?|4k|uhd)(?:[^0-9]|$)", low):
        return "4K"
    if "1080p" in low or "1080" in low:
        return "1080p"
    if "720p" in low or "720" in low:
        return "720p"
    if "480p" in low or "480" in low:
        return "480p"
    if "360p" in low or "360" in low:
        return "360p"
    return "Unknown"


QUALITY_RANK = {"480p": 1, "360p": 0, "720p": 2, "1080p": 3, "4K": 4, "Unknown": 5}


def select_by_quality(items: list[Dict[str, Any]], quality_pref: str,
                      quality_key: str = "quality") -> list[Dict[str, Any]]:
    """Order items: exact quality match first, then descending quality."""
    want = detect_quality(quality_pref)
    if want == "Unknown" and quality_pref:
        want = quality_pref.strip().lower()

    def key(item: Dict[str, Any]):
        q = detect_quality(str(item.get(quality_key) or item.get("detected_quality") or ""))
        exact = 0 if (want != "Unknown" and q == want) else 1
        return (exact, -QUALITY_RANK.get(q, 0))

    return sorted(items, key=key)


def clean_text(node: Any, sep: str = " ") -> str:
    if node is None:
        return ""
    return re.sub(r"\s+", " ", node.get_text(sep, strip=True)).strip()


def absolute_url(base: str, href: str) -> str:
    return urljoin(base, html_lib.unescape((href or "").strip()))


def parse_javascript_strings(soup_or_html: Any) -> list[str]:
    text = str(soup_or_html)
    return [html_lib.unescape(x) for x in re.findall(r"https?://[^\s\"'<>]+", text)]


# ── WordPress listings & page-state helpers ───────────────────────────

_CHROME_ATTR_RE = re.compile(
    r"(?:^|[\s_-])(?:sidebar|secondary|widget-area|widget_|site-footer|site-header)(?:$|[\s_-])",
    re.I,
)


def is_sidebar_or_chrome(el: Any) -> bool:
    for parent in getattr(el, "parents", ()) or ():
        name = getattr(parent, "name", None)
        if not name or name in ("body", "html", "[document]"):
            continue
        if name in ("aside", "footer", "nav"):
            return True
        pid = parent.get("id") or ""
        pcls = parent.get("class") or ""
        if isinstance(pcls, list):
            pcls = " ".join(pcls)
        if _CHROME_ATTR_RE.search(f"{pid} {pcls}"):
            return True
    return False


def _poster_from(container: Any, base_url: str) -> str:
    if not container:
        return ""
    img = container.find("img")
    if not img:
        return ""
    for attr in ("data-src", "data-lazy-src", "data-original", "src"):
        raw = (img.get(attr) or "").strip()
        if not raw or raw.startswith("data:"):
            continue
        if raw.startswith("//"):
            raw = "https:" + raw
        elif raw.startswith("/") and base_url:
            raw = urljoin(base_url, raw)
        return raw
    return ""


def parse_wordpress_articles(
    html_text: str,
    *,
    source_name: str,
    base_url: str = "",
    exclude_href_parts: tuple[str, ...] = (),
    include_source: bool = True,
) -> list[Dict[str, Any]]:
    """Parse standard WordPress ``<article>`` listings (title, url, poster)."""
    if not html_text:
        return []
    soup = BeautifulSoup(html_text, "html.parser")
    results: list[Dict[str, Any]] = []
    seen: set[str] = set()
    for art in soup.find_all("article"):
        if is_sidebar_or_chrome(art):
            continue
        a = art.find("a", href=True)
        title_el = art.find(["h1", "h2", "h3", "h4"])
        if not a or not title_el:
            continue
        href = absolute_url(base_url or "/", a["href"]) if base_url else a["href"].strip()
        if not href or href in seen:
            continue
        if exclude_href_parts and any(p in href.lower() for p in exclude_href_parts):
            continue
        title = clean_text(title_el)
        if not title:
            continue
        seen.add(href)
        item: Dict[str, Any] = {"title": title, "url": href,
                                "poster": _poster_from(art, base_url)}
        if include_source:
            item["source"] = source_name
        results.append(item)
    return results


def detect_gate(html_text: str) -> Optional[str]:
    """Return a human-readable gate name when a response is an anti-bot page."""
    low = (html_text or "").lower()[:20000]
    if 'name="rynguard"' in low or "rynguard security check" in low or "/browser-check/" in low:
        return "RynGuard browser check"
    if "bot verification" in low or "verifying that you are not a robot" in low:
        return "Bot verification challenge"
    if "just a moment..." in low or "cf-browser-verification" in low or "__cf_chl_" in low:
        return "Cloudflare challenge"
    if "challenges.cloudflare.com/turnstile" in low:
        return "Cloudflare Turnstile"
    if "domain registration has expired" in low or "renewal instructions" in low:
        return "Expired/parked domain"
    return None


# ── Optional CF-Bypass service (external API, disabled when no key) ────

def cf_bypass_config() -> tuple[str, str]:
    url = (config_value("CF_BYPASS_URL") or os.environ.get("CF_BYPASS_URL", "") or "").strip().rstrip("/")
    key = (
        config_value("CF_BYPASS_API_KEY")
        or os.environ.get("CF_BYPASS_API_KEY", "")
        or os.environ.get("CF_BYPASS_KEY", "")
    ).strip()
    return url, key


def cf_bypass_enabled() -> bool:
    return bool(cf_bypass_config()[1])


def solve_clearance(url: str, timeout: int = 120) -> Optional[Dict[str, Any]]:
    """Request a Cloudflare clearance from the configured external service."""
    base, key = cf_bypass_config()
    if not base or not key or not url:
        return None
    try:
        r = requests.post(
            f"{base}/solve/clearance/pass",
            json={"url": url, "timeout": timeout},
            headers={"X-Api-Key": key, "Accept": "application/json"},
            timeout=min(max(timeout, 15), 180),
        )
        if r.status_code != 200:
            return None
        data = r.json()
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def solve_turnstile(url: str, sitekey: str = "", timeout: int = 120) -> Optional[str]:
    base, key = cf_bypass_config()
    if not base or not key or not (url or sitekey):
        return None
    try:
        payload: Dict[str, Any] = {"timeout": timeout}
        if url:
            payload["url"] = url
        if sitekey:
            payload["sitekey"] = sitekey
        r = requests.post(
            f"{base}/solve/turnstile/pass",
            json=payload,
            headers={"X-Api-Key": key, "Accept": "application/json"},
            timeout=min(max(timeout, 15), 180),
        )
        if r.status_code != 200:
            return None
        data = r.json()
        if isinstance(data, dict) and data.get("token"):
            return str(data["token"])
    except Exception:
        return None
    return None


def apply_cf_cookies(session: requests.Session, url: str) -> bool:
    """Fetch clearance via external CF-Bypass service and apply cookies."""
    solved = solve_clearance(url)
    if not solved:
        return False
    cookies = solved.get("cookies") if isinstance(solved.get("cookies"), dict) else {}
    if solved.get("cf_clearance") and "cf_clearance" not in cookies:
        cookies["cf_clearance"] = solved["cf_clearance"]
    ua = solved.get("user_agent") or solved.get("ua")
    if ua:
        session.headers["User-Agent"] = str(ua)
    host = urlparse(url).hostname or ""
    for name, value in cookies.items():
        session.cookies.set(name, value, domain=host)
    return bool(cookies)


def fetch_with_optional_cf_bypass(
    session: requests.Session,
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 30.0,
) -> requests.Response:
    """GET *url*; if gated and CF_BYPASS is configured, clear and retry once."""
    r = session.get(url, headers=headers, timeout=timeout)
    if r.status_code == 200 and not detect_gate(r.text):
        return r
    if cf_bypass_enabled() and apply_cf_cookies(session, r.url or url):
        r2 = session.get(url, headers=headers, timeout=timeout)
        if r2.status_code == 200:
            return r2
    return r


# ── Shortener / decoder helpers ────────────────────────────────────────

def decode_reversed_base64_href(href: str) -> Optional[str]:
    """Decode AnimeDrive ``/dl/<reversed-base64-url>`` links."""
    if not href or "/dl/" not in href:
        return None
    try:
        raw = href.split("/dl/", 1)[1].split("?", 1)[0]
        padded = raw + "=" * (-len(raw) % 4)
        decoded = base64.b64decode(padded).decode("utf-8", errors="ignore").strip()
        rev = decoded[::-1]
        return rev if rev.startswith("http") else (decoded if decoded.startswith("http") else None)
    except Exception:
        return None


def bypass_shrinkme_sync(url: str, timeout: float = 20.0) -> Optional[str]:
    """Bypass ShrinkMe/MrProBlogger when the form is served (no Turnstile)."""
    alias = urlparse(url).path.strip("/").split("/")[-1]
    if not alias:
        return None
    sess = make_session()
    try:
        mr_url = f"https://en.mrproblogger.com/{alias}"
        r = sess.get(mr_url, headers={"Referer": "https://themezon.net/"}, timeout=timeout)
        soup = BeautifulSoup(r.text, "html.parser")
        form = soup.select_one("form#go-link")
        if not form:
            try:
                hop = sess.post(
                    "https://themezon.net/?redirect_to=random",
                    data={"newwpsafelink": alias},
                    headers={"Referer": "https://themezon.net/", "Origin": "https://themezon.net"},
                    timeout=timeout,
                    allow_redirects=False,
                )
                loc = hop.headers.get("Location")
                if loc:
                    r = sess.get(mr_url, headers={"Referer": loc}, timeout=timeout)
                    soup = BeautifulSoup(r.text, "html.parser")
                    form = soup.select_one("form#go-link")
            except Exception:
                pass
        if not form:
            return None
        hidden = {inp.get("name"): inp.get("value", "") for inp in form.select("input[name]")}
        action = urljoin(r.url, form.get("action") or "/links/go")
        counter = 12
        m = re.search(r"counter_value[\"']?\s*:\s*[\"']?(\d+)", r.text)
        if m:
            try:
                counter = max(4, min(int(m.group(1)), 15))
            except Exception:
                pass
        time.sleep(counter)
        go = sess.post(
            action,
            data=hidden,
            headers={
                "Referer": r.url,
                "Origin": f"{urlparse(r.url).scheme}://{urlparse(r.url).netloc}",
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json, text/javascript, */*; q=0.01",
            },
            timeout=timeout,
        )
        if go.status_code == 200:
            data = go.json()
            if isinstance(data, dict) and data.get("url"):
                return str(data["url"])
    except Exception:
        return None
    finally:
        sess.close()
    return None


# ── HubCloud / mediator resolution ─────────────────────────────────────

_HUBCLOUD_BAD_PARTS = (
    "/drive/admin", "/adminv2", "/login", "/tg/", "t.me/",
    "tinyurl.com", "snvhost.com", "hdhub4u", "one.one.one.one",
    "google.com/search", "bonuscaf.com", "winexch.com",
)


def _is_bad_link(url: str) -> bool:
    low = (url or "").lower()
    return any(part in low for part in _HUBCLOUD_BAD_PARTS)


def pixeldrain_direct_url(url: str) -> Optional[str]:
    """Convert a Pixeldrain /u/<id> page URL to its direct API download URL."""
    m = re.search(r"pixeldrain\.(?:com|dev|net)/(?:u|file|api/file)/([A-Za-z0-9]+)", url or "")
    if not m:
        return None
    return f"https://pixeldrain.dev/api/file/{m.group(1)}?download"


def _verify_media_url(session: requests.Session, url: str) -> Dict[str, Any]:
    """Probe a stream URL with a tiny ranged request and return metadata."""
    result: Dict[str, Any] = {"url": url, "status": None, "content_type": None,
                              "content_range": None, "playable": False}
    try:
        r = session.get(url, headers={"Range": "bytes=0-255", "Referer": "https://pixeldrain.dev/"},
                        stream=True, allow_redirects=True, timeout=20)
        try:
            result["status"] = r.status_code
            result["content_type"] = r.headers.get("Content-Type")
            result["content_range"] = r.headers.get("Content-Range") or r.headers.get("Content-Length")
            result["final_url"] = r.url
            if r.status_code not in (200, 206):
                result["error"] = r.text[:300] if not r.raw.closed else ""
                return result
            chunk = next(r.iter_content(128), b"")
            ctype = (result["content_type"] or "").lower()
            if chunk and not chunk.lstrip().startswith(b"{") and not chunk.lstrip().startswith(b"<!DOCTYPE"):
                result["playable"] = True
            elif "video" in ctype or "octet-stream" in ctype or "matroska" in ctype:
                result["playable"] = True
            else:
                result["error"] = chunk[:200].decode("utf-8", "ignore")
        finally:
            try:
                r.close()
            except Exception:
                pass
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    return result


def resolve_pixeldrain(session: requests.Session, url: str) -> Dict[str, Any]:
    direct = pixeldrain_direct_url(url)
    if not direct:
        return {"playable": False, "error": "not a pixeldrain URL"}
    fid = direct.split("/file/")[1].split("?")[0]
    info: Dict[str, Any] = {}
    try:
        r = session.get(f"https://pixeldrain.dev/api/file/{fid}/info", timeout=20)
        if r.status_code == 200:
            info = r.json()
    except Exception:
        pass
    probe = _verify_media_url(session, direct)
    probe["url"] = direct
    probe["filename"] = info.get("name")
    probe["size"] = info.get("size")
    if info.get("availability"):
        probe["availability"] = info.get("availability")
        probe["availability_message"] = info.get("availability_message")
    return probe


def _extract_gamer_targets(session: requests.Session, gamer_url: str,
                           referer: str = "") -> list[str]:
    """Extract possible direct media / Pixeldrain URLs from a HubCloud generator page."""
    targets: list[str] = []
    r = session.get(gamer_url, headers={"Referer": referer} if referer else None, timeout=30)
    if r.status_code != 200:
        return targets
    text = r.text
    # JS-overridden pixeldrain URL, e.g. var pxl = "https://pixeldrain.dev/u/...";
    for m in re.finditer(r"""(?:var|let|const)\s+\w+\s*=\s*['"](https?://[^'"]+)['"]""", text):
        val = html_lib.unescape(m.group(1).strip())
        if pixeldrain_direct_url(val):
            targets.append(pixeldrain_direct_url(val) or val)
        elif any(k in val.lower() for k in ("video", "video-hls", "video1", "download")):
            # HubCloud emits a `var video = ...` direct stream on some pages.
            pass
    for m in re.finditer(r"""getElementById\([^)]*\)\.href\s*=\s*(?:(['"])(https?://[^'"]+)\1|(\w+))""", text):
        val = m.group(2) or ""
        if val and not _is_bad_link(val):
            targets.append(pixeldrain_direct_url(val) or val)
    for href in re.findall(r'href="([^"]+)"', text):
        href = html_lib.unescape(href)
        if any(k in href.lower() for k in (
            "pixeldrain", "workers.dev", "cloudflarestorage", "storage.googleapis",
            "googleusercontent", ".r2.dev/", "dl.php",
        )) and not _is_bad_link(href):
            targets.append(pixeldrain_direct_url(href) or href)
    # Preserve order, drop duplicates.
    return list(dict.fromkeys(targets))


def resolve_hubcloud(session: requests.Session, hubcloud_url: str,
                     referer: str = "") -> Dict[str, Any]:
    """Resolve a HubCloud page to a direct stream URL.

    Returns ``{"url", "playable", "target_url", "server", ...}``.  When the
    final file host (Pixeldrain) answers 403 because of its anti-hotlink
    policy, the direct API URL is still returned with ``availability`` set.
    """
    out: Dict[str, Any] = {"url": None, "playable": False, "target_url": hubcloud_url,
                           "server": "HubCloud"}
    try:
        r = session.get(hubcloud_url, headers={"Referer": referer} if referer else None,
                        timeout=30, allow_redirects=True)
        if r.status_code != 200 and "/video/" in hubcloud_url:
            alt = hubcloud_url.replace("/video/", "/drive/")
            r = session.get(alt, timeout=30, allow_redirects=True)
            if r.status_code == 200:
                hubcloud_url = alt
        if r.status_code != 200:
            out["error"] = f"HubCloud page HTTP {r.status_code}"
            return out
        page_url = r.url or hubcloud_url
        text = r.text

        # 1. Find generator page link (hubcloud.php / gamerxyt).
        gen_url = None
        m = re.search(
            r"""https?://[^\s"'<>]+(?:hubcloud\.php|gamerxyt)[^\s"'<>]*""",
            text,
        )
        if m:
            gen_url = html_lib.unescape(m.group(0))
        if not gen_url:
            for m2 in re.finditer(r"""(?:var\s+url|window\.location(?:\.href)?)\s*=\s*['"]([^'"]*(?:hubcloud\.php|gamerxyt)[^'"]*)['"]""", text, re.I):
                gen_url = absolute_url(page_url, html_lib.unescape(m2.group(1).strip()))
        if not gen_url:
            # Already a generator page?
            if "hubcloud.php" in page_url or "gamerxyt" in page_url:
                gen_url = page_url
            else:
                out["error"] = "No HubCloud generator link found"
                return out
        out["generator_url"] = gen_url

        targets = _extract_gamer_targets(session, gen_url, referer=page_url)

        # Also check direct cloud links on the generator page immediately.
        for cand in targets:
            if "pixeldrain" in cand.lower():
                pr = resolve_pixeldrain(session, cand)
                out.update(pr)
                out["server"] = "HubCloud (Pixeldrain)"
                out["target_url"] = hubcloud_url
                out["playable"] = bool(pr.get("playable"))
                return out
            if any(k in cand.lower() for k in (
                "cloudflarestorage", "storage.googleapis", "googleusercontent",
                ".r2.dev/", "workers.dev", "dl.php",
            )):
                probe = _verify_media_url(session, cand)
                if probe.get("playable") or probe.get("status") in (200, 206):
                    out.update(probe)
                    out["target_url"] = hubcloud_url
                    return out

        # 2. Some HubCloud pages expose a direct `var video = ...` / m3u8 link.
        for pat in (
            r"""(?:var|let|const)\s+(?:video|link|file|stream)\s*=\s*['"](https?://[^'"]+)['"]""",
            r"""<source[^>]+src=['"]([^'"]+)['"]""",
            r"""file\s*:\s*['"](https?://[^'"]+)['"]""",
        ):
            m3 = re.search(pat, r.text + "\n" + (session.get(gen_url, timeout=20).text if gen_url else ""))
            if m3:
                cand = html_lib.unescape(m3.group(1))
                if not _is_bad_link(cand):
                    probe = _verify_media_url(session, cand)
                    if probe.get("status") in (200, 206):
                        out.update(probe)
                        out["target_url"] = hubcloud_url
                        return out

        out["error"] = "No resolvable download target on HubCloud generator page"
        return out
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
        return out


def decode_mediator_payload(html_text: str) -> Optional[str]:
    """Decode s('o', '<blob>') mediator payloads (greenmotors / s-b0t)."""
    if not html_text:
        return None
    m = re.search(r"s\(\s*['\"]o['\"]\s*,\s*['\"]([A-Za-z0-9+/=]+)['\"]", html_text)
    if not m:
        return None
    try:
        def b64(val: str) -> str:
            val = val.strip()
            val += "=" * (-len(val) % 4)
            return base64.b64decode(val).decode("utf-8", errors="ignore")

        step1 = b64(m.group(1))
        step2 = b64(step1)
        step3 = codecs.decode(step2, "rot_13")
        data = json.loads(b64(step3))
        if isinstance(data, dict) and data.get("o"):
            target = b64(str(data["o"])).strip()
            if target.startswith(("http://", "https://")):
                return target
    except Exception:
        return None
    return None


def resolve_mediator(session: requests.Session, mediator_url: str,
                     referer: str = "") -> Optional[str]:
    """Decode an ad-mediator URL (greenmotors.club/?id=...) to its real target URL."""
    try:
        r = session.get(mediator_url, headers={"Referer": referer} if referer else None,
                        timeout=30, allow_redirects=True)
        if r.status_code != 200:
            return None
        target = decode_mediator_payload(r.text)
        if target:
            return target
        # Fallback: meta refresh / JS redirect on simpler gates.
        m = re.search(r"""(?:location\.href|location\.replace\(|window\.location)\s*=?\s*['"]([^'"]+)['"]""", r.text)
        if m and m.group(1).startswith("http"):
            return html_lib.unescape(m.group(1))
    except Exception:
        return None
    return None
