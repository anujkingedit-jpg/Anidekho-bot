"""
Player URL resolver — attempts to extract direct video URLs
from known CDN player pages (Vimeo, StreamWish, FileMoon, etc.).

Also handles shortener bypass: if a URL is behind a link shortener,
it is resolved first before player extraction begins.
"""

from __future__ import annotations

import asyncio
import base64
import html as html_lib
import json
import logging
import os
import random
import re
import string
from urllib.parse import quote, urljoin, urlparse

from api.models import Quality
from utils.http import http_client
from extractors.shortener import detect_and_bypass, is_shortener

log = logging.getLogger(__name__)

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
)

#: Canonical list of embed/player host fragments recognized across API & MultiSource.
PLAYER_HOSTS: tuple[str, ...] = (
    "as-cdn", "fireplayer", "ravok", "vidmoly", "streamwish", "swish",
    "playerwish", "awish", "dwish", "embedwish", "flaswish", "hlswish",
    "obeywish", "sfastwish", "strwish", "wishembed", "wishfast", "wishonly",
    "cdnwish", "alions", "filemoon", "kerapoxy", "filelions", "vidhide",
    "dhtpre", "peytonepre", "ryderjet", "streamruby", "sruby", "rubystm",
    "rubyvidhub", "strmup", "streamup", "doodstream", "dood.", "ds2play",
    "ds2video", "d0000d", "d000d", "do0od", "dooood", "streamtape", "strtape",
    "tapebadger", "stape", "mp4upload", "vidguard", "vgfplay", "listeamed",
    "bembed", "vimeo", "megacloud", "rabbitstream", "vidstream", "dokicloud",
    "zephyrflick", "animedekho", "xerver.xyz", "vidsrc", "turboviplay",
    "turbosplayer", "emturbovid", "mixdrop", "luluvdo", "lulustream", "lulu.st",
    "razorshell",
)


def is_player_url(url: str) -> bool:
    """Return True if *url* looks like an embed/player page (not a direct video file)."""
    if not url:
        return False
    low = url.lower()
    if re.search(r"\.(?:m3u8|mp4|mkv|webm|mpd)(?:[?#]|$)", low):
        return False
    return any(k in low for k in (
        "embed", "player", "trembed", "trid", *PLAYER_HOSTS,
    ))


# ── Public API ─────────────────────────────────────────────────────────


async def resolve_player_url(player_url: str, *, _depth: int = 0) -> dict | None:
    """
    Given a CDN player embed URL (or shortener wrapping one), try to
    extract the direct stream URL.

    Returns: ``{"url": "...", "type": "m3u8|mp4", "quality": "...", "qualities": [...]}`` or ``None``.
    """
    if not player_url or _depth > 3:
        return None

    low_in = player_url.lower()
    if re.search(r"\.(?:m3u8|mp4|mkv|webm)(?:[?#]|$)", low_in):
        vtype = "m3u8" if ".m3u8" in low_in else "mp4"
        return {"url": player_url, "type": vtype, "quality": "auto"}

    # Step 1: bypass shortener if applicable
    resolved_url = await detect_and_bypass(player_url, http_client=http_client)

    domain = _get_domain(resolved_url)
    log.info("Resolving URL: %s (domain: %s, original: %s)", resolved_url, domain, player_url)

    try:
        if "pixeldrain" in domain:
            result = _resolve_pixeldrain(resolved_url)
        elif any(x in domain for x in ("hubcloud", "gamerxyt", "hubdrive")):
            result = await _resolve_hubcloud_async(resolved_url)
        elif "vimeo.com" in domain:
            result = await _resolve_vimeo(resolved_url)
        elif any(x in domain for x in ("vidstream", "rabbitstream", "megacloud", "dokicloud", "as-cdn", "fireplayer", "ravok")):
            result = await _resolve_vidstream_sidecar(resolved_url)
        elif any(x in domain for x in ("xerver.xyz", "mirror.xerver", "vidsrc")):
            result = await _resolve_vidsrc_xerver(resolved_url)
        elif "animedekho" in domain:
            result = await _resolve_animedekho(resolved_url, _depth=_depth)
        elif "vidmoly" in domain:
            result = await _resolve_vidmoly(resolved_url)
        elif "razorshell" in domain:
            result = await _resolve_juicycodes(resolved_url)
        elif "mixdrop" in domain:
            result = await _resolve_mixdrop(resolved_url)
        elif any(x in domain for x in ("doodstream", "dood.", "ds2play", "ds2video", "d0000d", "d000d", "do0od", "dooood")):
            result = await _resolve_dood(resolved_url) or await _resolve_packed_player(resolved_url)
        elif any(x in domain for x in ("streamtape", "strtape", "tapebadger", "stape")):
            result = await _resolve_streamtape(resolved_url)
        elif any(x in domain for x in (
            "emturbovid", "turboviplay", "turbosplayer",
            "streamwish", "swish", "playerwish", "awish", "dwish", "embedwish",
            "flaswish", "hlswish", "obeywish", "sfastwish", "strwish", "wishembed",
            "wishfast", "wishonly", "cdnwish", "alions",
            "filemoon", "kerapoxy", "filelions", "vidhide", "dhtpre", "peytonepre",
            "ryderjet", "streamruby", "sruby", "rubystm", "rubyvidhub",
            "strmup", "streamup", "zephyrflick", "luluvdo", "lulustream", "lulu.st",
            "mp4upload", "vidguard", "vgfplay", "listeamed", "bembed",
        )):
            result = await _resolve_packed_player(resolved_url) or await _resolve_generic(resolved_url)
        else:
            # Generic: try packed first, then scan for m3u8/mp4
            result = await _resolve_packed_player(resolved_url) or await _resolve_generic(resolved_url)

        # If we found an m3u8, try to get quality variants (if not already present)
        if result and result["type"] == "m3u8" and not result.get("qualities"):
            qualities = await get_m3u8_qualities(result["url"], referer=result.get("referer", ""))
            result["qualities"] = qualities

        return result
    except Exception as e:
        log.warning("Extractor failed for %s: %s", resolved_url, e)
        return None


async def get_m3u8_qualities(m3u8_url: str, *, referer: str = "") -> list[Quality]:
    """
    Fetch an m3u8 URL and parse quality variants from the master playlist.
    If it's not a master playlist (no variants), return a single 'auto' quality.
    """
    try:
        domain = urlparse(m3u8_url).netloc
        headers = {"User-Agent": _UA}
        if referer:
            headers["Referer"] = referer
        elif "megacloud" in domain or "rabbit" in domain or "dokicloud" in domain:
            headers["Referer"] = "https://megacloud.tv/"
        elif "vmeas" in domain or "vidmoly" in domain or "vmbox" in domain:
            headers["Referer"] = "https://vidmoly.to/"
        elif "turboviplay" in domain or "turbosplayer" in domain or "emturbovid" in domain:
            headers["Referer"] = "https://emturbovid.com/"
        elif "as-cdn" in domain or "fireplayer" in domain or "ravok" in domain:
            headers["Referer"] = f"https://{domain}/"
        elif domain:
            headers["Referer"] = f"https://{domain}/"

        content = await http_client.get(m3u8_url, headers=headers, ttl=60)
        if not content:
            log.warning("No content returned from m3u8 %s", m3u8_url)
            return [Quality(resolution="auto", url=m3u8_url, label="Auto")]
        log.info("Master m3u8 content:\n%s", content[:2000])
        qualities = parse_m3u8_qualities(content, m3u8_url)
        if qualities:
            log.info("Found %d quality variants in master m3u8: %s", len(qualities),
                     ", ".join(q.resolution for q in qualities))
            return qualities
        log.info("No variants in m3u8 (single stream): %s", m3u8_url[:80])
        return [Quality(resolution="auto", url=m3u8_url, label="Auto")]
    except Exception as e:
        log.warning("Failed to fetch m3u8 qualities from %s: %s", m3u8_url, e)
        return [Quality(resolution="auto", url=m3u8_url, label="Auto")]


def parse_m3u8_qualities(m3u8_content: str, base_url: str) -> list[Quality]:
    """
    Parse #EXT-X-STREAM-INF lines from a master m3u8 playlist
    to extract available resolutions.
    """
    qualities: list[Quality] = []
    if not m3u8_content:
        return qualities
    lines = m3u8_content.strip().split("\n")

    for i, line in enumerate(lines):
        line = line.strip()
        if not line.startswith("#EXT-X-STREAM-INF"):
            continue

        # Parse attributes
        bandwidth = 0
        resolution = ""

        bw_match = re.search(r"BANDWIDTH=(\d+)", line)
        if bw_match:
            bandwidth = int(bw_match.group(1))

        res_match = re.search(r"RESOLUTION=(\d+)x(\d+)", line)
        if res_match:
            height = int(res_match.group(2))
            resolution = f"{height}p"
            
        name_match = re.search(r'NAME="([^"]+)"', line)
        if name_match and not resolution:
            resolution = name_match.group(1).lower()

        # Next non-empty, non-comment line is the URL
        url = ""
        for j in range(i + 1, min(i + 6, len(lines))):
            candidate = lines[j].strip()
            if candidate and not candidate.startswith("#"):
                url = candidate
                break

        if not url:
            continue

        # Resolve relative URLs — preserve auth query params from master URL
        if not url.startswith("http"):
            from urllib.parse import urlparse, urlunparse, urlencode, parse_qs
            resolved = urljoin(base_url, url)
            # If master URL had query params (auth tokens), append them
            master_parsed = urlparse(base_url)
            resolved_parsed = urlparse(resolved)
            if master_parsed.query and not resolved_parsed.query:
                resolved = resolved + "?" + master_parsed.query
            url = resolved

        if not resolution:
            # Try to infer from bandwidth (anime encodes are highly compressed)
            if bandwidth > 2_500_000:
                resolution = "1080p"
            elif bandwidth > 1_000_000:
                resolution = "720p"
            elif bandwidth > 500_000:
                resolution = "480p"
            else:
                resolution = "360p"

        label = resolution
        if bandwidth > 0:
            mbps = bandwidth / 1_000_000
            label = f"{resolution} ({mbps:.1f}Mbps)"

        qualities.append(Quality(
            resolution=resolution,
            url=url,
            bandwidth=bandwidth,
            label=label,
            master_url=base_url,
        ))

    # Sort by bandwidth (highest first)
    qualities.sort(key=lambda q: q.bandwidth, reverse=True)
    return qualities


# ── Helpers ────────────────────────────────────────────────────────────


def _get_domain(url: str) -> str:
    from urllib.parse import urlparse
    return urlparse(url).netloc.lower()


# ── eval(function(p,a,c,k,e,d)) unpacker ──────────────────────────────


def _unpack_packed_js(html: str, *, max_depth: int = 2) -> str | None:
    """
    Decode Dean Edwards / eval(function(p,a,c,k,e,d){...}) packed JS.

    Handles escaped quotes (``\\'`` / ``\\"``), single- or double-quoted
    payloads and keyword dictionaries, base-62 tokens, and up to *max_depth*
    nested packing layers.
    """
    if not html:
        return None

    packed_re = re.compile(
        r"""eval\s*\(\s*function\s*\(\s*p\s*,\s*a\s*,\s*c\s*,\s*k\s*,\s*e\s*,\s*[dr]\s*\)"""
        r"""\s*\{.*?\}\s*\(\s*(['"])((?:\\.|(?!\1).)*)\1\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*"""
        r"""(['"])((?:\\.|(?!\5).)*)\5\s*\.split\s*\(\s*(['"])([|])\7\s*\)""",
        re.DOTALL,
    )

    def _unescape_js(val: str, quote_char: str) -> str:
        val = val.replace(f"\\{quote_char}", quote_char).replace("\\\\", "\\")
        return val

    results: list[str] = []
    for m in packed_re.finditer(html):
        q1, raw_payload, radix_s, count_s, q2, raw_dict, _, sep = m.groups()
        payload = _unescape_js(raw_payload, q1)
        keywords = _unescape_js(raw_dict, q2).split(sep)
        radix = int(radix_s)
        count = int(count_s)

        try:
            unpacked = _do_unpack(payload, radix, count, keywords)
            if unpacked:
                if max_depth > 1 and "eval(function(p,a,c,k,e," in unpacked:
                    nested = _unpack_packed_js(unpacked, max_depth=max_depth - 1)
                    if nested:
                        results.append(nested)
                results.append(unpacked)
        except Exception as e:
            log.debug("Packed JS unpack error: %s", e)

    return "\n".join(results) if results else None


def _do_unpack(payload: str, radix: int, count: int, keywords: list[str]) -> str:
    """Core unpacker: substitute base-N tokens with dictionary words."""

    def _base_n(num: int, base: int) -> str:
        """Convert *num* to a base-*base* string (up to base 36)."""
        if num < 0:
            return "-" + _base_n(-num, base)
        digits = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
        if num < base:
            return digits[num]
        return _base_n(num // base, base) + digits[num % base]

    # Build substitution lookup  (token → keyword)
    lookup: dict[str, str] = {}
    for i in range(count):
        token = _base_n(i, radix)
        if i < len(keywords) and keywords[i]:
            lookup[token] = keywords[i]
        else:
            lookup[token] = token

    # Replace word-boundary tokens in the payload
    def replacer(match: re.Match) -> str:
        word = match.group(0)
        return lookup.get(word, word)

    return re.sub(r'\b\w+\b', replacer, payload)


# ── Per-site resolvers ─────────────────────────────────────────────────


def _player_headers(url: str, referer: str = "") -> dict[str, str]:
    parsed = urlparse(url)
    origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else ""
    return {
        "User-Agent": _UA,
        "Referer": referer or (origin + "/" if origin else "https://google.com/"),
    }


async def _resolve_vimeo(url: str) -> dict | None:
    """Vimeo player — extract from config JSON."""
    html = await http_client.get(url, headers=_player_headers(url), ttl=60)
    m = re.search(r'"hls":\s*\{[^}]*"url":\s*"([^"]+)"', html)
    if m:
        return {"url": m.group(1), "type": "m3u8", "quality": "auto", "referer": url}
    m = re.search(r'"url":\s*"(https://[^"]+\.mp4[^"]*)"', html)
    if m:
        return {"url": m.group(1), "type": "mp4", "quality": "auto", "referer": url}
    return None


async def _resolve_packed_player(url: str) -> dict | None:
    """
    Generic packed/obfuscated player resolver.

    1. Fetch the page (with player Referer).
    2. Try to find m3u8/mp4 URLs in plain HTML.
    3. If not found, unpack any eval(function(p,a,c,k,e,d)...) blocks
       and search the unpacked JS for stream URLs.
    """
    html = await http_client.get(url, headers=_player_headers(url), ttl=60)
    if not html:
        return None

    # Try plain-text patterns first
    result = _scan_for_stream(html, referer=url)
    if result:
        return result

    # Unpack obfuscated JS and scan again
    unpacked = _unpack_packed_js(html)
    if unpacked:
        log.debug("Unpacked %d chars of packed JS from %s", len(unpacked), url[:60])
        result = _scan_for_stream(unpacked, referer=url)
        if result:
            return result

    return None


def _scan_for_stream(text: str, referer: str = "") -> dict | None:
    """Scan *text* for m3u8/mp4 stream URLs.

    Priority: master playlist / hls2/hls4 > generic m3u8 > mp4.
    Handles JSON-escaped slashes (``\\/``), HTML entities, and ``atob(...)`` URLs.
    """
    if not text:
        return None

    cleaned = html_lib.unescape(text.replace("\\/", "/"))
    # Also expand any base64-encoded stream URLs inside atob('...')
    extra_decoded: list[str] = []
    for m_b64 in re.finditer(r'atob\s*\(\s*["\']([A-Za-z0-9+/=]{20,})["\']\s*\)', cleaned):
        try:
            raw_b64 = m_b64.group(1)
            raw_b64 += "=" * (-len(raw_b64) % 4)
            dec = base64.b64decode(raw_b64).decode("utf-8", errors="ignore")
            if dec.startswith("http"):
                extra_decoded.append(f'"{dec}"')
        except Exception:
            pass
    if extra_decoded:
        cleaned = cleaned + "\n" + "\n".join(extra_decoded)

    all_m3u8: list[str] = []

    m3u8_patterns = [
        r'["\']hls4["\']\s*:\s*["\'](https?://[^"\']+)["\']',
        r'["\']hls2["\']\s*:\s*["\'](https?://[^"\']+\.m3u8[^"\']*)["\']',
        r'["\']hls3["\']\s*:\s*["\'](https?://[^"\']+\.m3u8[^"\']*)["\']',
        r'file\s*:\s*"(https?://[^"]+\.m3u8[^"]*)"',
        r'source\s*:\s*"(https?://[^"]+\.m3u8[^"]*)"',
        r'src\s*:\s*"(https?://[^"]+\.m3u8[^"]*)"',
        r"file\s*:\s*'(https?://[^']+\.m3u8[^']*)'",
        r"source\s*:\s*'(https?://[^']+\.m3u8[^']*)'",
        r'sources\s*:\s*\[\s*\{[^}]*(?:file|src|url)\s*:\s*["\'](https?://[^"\']+\.m3u8[^"\']*)["\']',
        r'<source[^>]+src=["\'](https?://[^"\']+\.m3u8[^"\']*)["\']',
        r'"(https?://[^"\s<>]+\.m3u8[^"\s<>]*)"',
        r"'(https?://[^'\s<>]+\.m3u8[^'\s<>]*)'",
    ]

    seen: set[str] = set()
    for pattern in m3u8_patterns:
        for m in re.finditer(pattern, cleaned, re.IGNORECASE):
            u = m.group(1).strip()
            if u not in seen:
                seen.add(u)
                all_m3u8.append(u)

    if all_m3u8:
        master_keywords = ("master", "index", "playlist", "main", "hls4")
        variant_keywords = ("240", "360", "480", "720", "1080", "/chunk", "/seg")

        def _score(url: str) -> int:
            u = url.lower()
            score = 0
            for kw in master_keywords:
                if kw in u:
                    score += 10
            for kw in variant_keywords:
                if kw in u:
                    score -= 5
            return score

        best = max(all_m3u8, key=_score)
        log.info("Found %d m3u8 URLs, selected best: %s", len(all_m3u8), best[:100])
        if len(all_m3u8) > 1:
            log.debug("All m3u8 URLs found: %s", [u[:80] for u in all_m3u8])
        out = {"url": best, "type": "m3u8", "quality": "auto"}
        if referer:
            out["referer"] = referer
        return out

    # Fallback: mp4 / mkv URLs
    mp4_patterns = [
        r'file\s*:\s*["\'](https?://[^"\']+\.(?:mp4|mkv)[^"\']*)["\']',
        r'source\s*:\s*["\'](https?://[^"\']+\.(?:mp4|mkv)[^"\']*)["\']',
        r'src\s*:\s*["\'](https?://[^"\']+\.(?:mp4|mkv)[^"\']*)["\']',
        r'<source[^>]+src=["\'](https?://[^"\']+\.(?:mp4|mkv)[^"\']*)["\']',
        r'["\'](https?://[^"\'\s<>]+\.mp4(?:\?[^"\'\s<>]*)?)["\']',
    ]
    for pattern in mp4_patterns:
        m = re.search(pattern, cleaned, re.IGNORECASE)
        if m:
            out = {"url": m.group(1).strip(), "type": "mp4", "quality": "auto"}
            if referer:
                out["referer"] = referer
            return out

    return None


def _resolve_pixeldrain(url: str) -> dict | None:
    """Convert a Pixeldrain file view URL (/u/<id>) to direct /api/file/<id>."""
    m = re.search(r"pixeldrain\.(?:com|dev|net)/u/([A-Za-z0-9_-]+)", url, re.I)
    if m:
        parsed = urlparse(url)
        direct = f"{parsed.scheme}://{parsed.netloc}/api/file/{m.group(1)}"
        return {"url": direct, "type": "mp4", "quality": "auto", "referer": url}
    if "/api/file/" in url:
        return {"url": url, "type": "mp4", "quality": "auto", "referer": url}
    return None


async def _resolve_hubcloud_async(url: str) -> dict | None:
    """Resolve HubCloud / Gamerxyt / HubDrive pages via animedrive._resolve_hubcloud."""
    from extractors.animedrive import animedrive
    loop = asyncio.get_running_loop()

    def _sync():
        s = animedrive._get_scraper()
        target = url
        if "hubdrive" in target.lower():
            try:
                r = s.get(target, timeout=15)
                if r.status_code == 200:
                    from bs4 import BeautifulSoup
                    soup = BeautifulSoup(r.text, "html.parser")
                    for a in soup.find_all("a", href=True):
                        h = a["href"]
                        if any(k in h.lower() for k in ("hubcloud", "gamerxyt", "cloudflarestorage", "storage.googleapis", "googleusercontent", "workers.dev")):
                            target = h
                            break
            except Exception:
                pass
        if any(k in target.lower() for k in ("hubcloud", "gamerxyt")):
            return animedrive._resolve_hubcloud(s, target)
        return target if target != url else None

    stream = await loop.run_in_executor(None, _sync)
    if not stream:
        return None
    vtype = "m3u8" if ".m3u8" in stream.lower() else "mp4"
    return {"url": stream, "type": vtype, "quality": "auto", "referer": "https://hubcloud.ist/"}


async def _resolve_vidmoly(url: str) -> dict | None:
    """Vidmoly player — extract HLS/MP4 sources with Vidmoly Referer."""
    ref = "https://vidmoly.to/"
    html = await http_client.get(url, headers={"Referer": ref, "User-Agent": _UA}, ttl=60)
    if not html:
        return None
    res = _scan_for_stream(html, referer=ref)
    if res:
        return res
    unpacked = _unpack_packed_js(html)
    if unpacked:
        return _scan_for_stream(unpacked, referer=ref)
    return None


def _decode_juicycodes(html_text: str) -> str | None:
    r"""Decode ``_juicycodes(...)`` obfuscated JWPlayer config (e.g. argon.razorshell.space).

    Format: last 3 chars are salt digits shifted by +100; remaining payload is
    base64 → symbolMap (``\`%-+*$!_^=`` → digits ``0..9``) → 4-digit chunks ``(n % 1000) - salt`` → char.
    """
    if not html_text or "_juicycodes(" not in html_text:
        return None
    m = re.search(r"_juicycodes\((.*?)\);", html_text, re.S)
    if not m:
        return None
    raw = "".join(re.findall(r'["\']([^"\']*)["\']', m.group(1)))
    if len(raw) <= 3:
        return None
    try:
        salt_str = "".join(str(ord(c) - 100) for c in raw[-3:])
        salt = int(salt_str)
        payload = raw[:-3]
        padded = payload + "=" * (-len(payload) % 4)
        decoded = base64.b64decode(padded).decode("utf-8", errors="ignore")
        smap = ("`", "%", "-", "+", "*", "$", "!", "_", "^", "=")
        digits = "".join(str(smap.index(c)) for c in decoded if c in smap)
        chars: list[str] = []
        for i in range(0, len(digits) - 3, 4):
            code = (int(digits[i:i + 4]) % 1000) - salt
            if 0 <= code <= 0x10FFFF:
                chars.append(chr(code))
        return "".join(chars) or None
    except Exception as e:
        log.debug("JuicyCodes decode failed: %s", e)
        return None


async def _resolve_juicycodes(url: str) -> dict | None:
    """Resolve JuicyCodes-protected JWPlayer embed (e.g. argon.razorshell.space)."""
    p = urlparse(url)
    origin = f"{p.scheme}://{p.netloc}/" if p.scheme and p.netloc else url
    html = await http_client.get(
        url,
        headers={"Referer": "https://toono.app/", "User-Agent": _UA},
        ttl=60,
    )
    if not html:
        return None
    decoded_js = _decode_juicycodes(html)
    if decoded_js:
        m_cfg = re.search(r"var\s+config\s*=\s*(\{.*\})\s*;?", decoded_js, re.S)
        if m_cfg:
            try:
                cfg = json.loads(m_cfg.group(1))
                sources = cfg.get("sources")
                if isinstance(sources, dict) and sources.get("file"):
                    stream_url = str(sources["file"]).strip()
                    stype = str(sources.get("type") or "").lower()
                    vtype = "m3u8" if ("mpegurl" in stype or ".m3u8" in stream_url.lower() or "/stream/" in stream_url.lower()) else "mp4"
                    return {"url": stream_url, "type": vtype, "quality": "auto", "referer": origin}
                if isinstance(sources, list):
                    for src in sources:
                        if isinstance(src, dict) and src.get("file"):
                            stream_url = str(src["file"]).strip()
                            vtype = "m3u8" if ("mpegurl" in str(src.get("type") or "").lower() or ".m3u8" in stream_url.lower()) else "mp4"
                            return {"url": stream_url, "type": vtype, "quality": str(src.get("label") or "auto"), "referer": origin}
            except Exception as e:
                log.debug("JuicyCodes config JSON parse failed: %s", e)
        res = _scan_for_stream(decoded_js, referer=origin)
        if res:
            return res
    return _scan_for_stream(html, referer=origin)


async def _resolve_mixdrop(url: str) -> dict | None:
    """MixDrop player — unpack JS and read MDCore.wurl."""
    html = await http_client.get(url, headers=_player_headers(url), ttl=60)
    if not html:
        return None
    unpacked = _unpack_packed_js(html) or html
    m = re.search(r'MDCore\.wurl\s*=\s*["\']([^"\']+)["\']', unpacked)
    if m:
        direct = m.group(1).strip()
        if direct.startswith("//"):
            direct = "https:" + direct
        return {"url": direct, "type": "mp4", "quality": "auto", "referer": url}
    return _scan_for_stream(unpacked, referer=url)


async def _resolve_dood(url: str) -> dict | None:
    """Doodstream / ds2play / d000d /pass_md5/ resolver."""
    try:
        final_url, html = await http_client.get_with_redirects(url, headers=_player_headers(url))
    except Exception:
        html = await http_client.get(url, headers=_player_headers(url), ttl=60)
        final_url = url
    if not html:
        return None

    m_pass = re.search(r"['\"](/pass_md5/[^'\"]+)['\"]", html)
    if not m_pass:
        return None

    pass_url = urljoin(final_url or url, m_pass.group(1))
    m_tok = re.search(r"token=([a-zA-Z0-9]+)", html)
    token = m_tok.group(1) if m_tok else ""
    if not token:
        parts = m_pass.group(1).rstrip("/").split("/")
        if len(parts) >= 2:
            token = parts[-1]

    prefix = await http_client.get_no_cache(pass_url, headers={"Referer": final_url or url, "User-Agent": _UA})
    if not prefix or not prefix.strip().startswith("http"):
        return None

    rand_str = "".join(random.choices(string.ascii_letters + string.digits, k=10))
    import time as _time
    expiry = int(_time.time() * 1000)
    direct = f"{prefix.strip()}{rand_str}?token={token}&expiry={expiry}"
    return {"url": direct, "type": "mp4", "quality": "auto", "referer": final_url or url}


async def _resolve_streamtape(url: str) -> dict | None:
    """Streamtape extractor (supports modern substring() obfuscation)."""
    html = await http_client.get(url, headers=_player_headers(url), ttl=60)
    if not html:
        return None
    # Modern pattern: getElementById('norobotlink' or 'robotlink').innerHTML = 'part1' + ('part2').substring(N)
    m_sub = re.search(
        r"getElementById\(['\"](?:no)?robotlink['\"]\)\.innerHTML\s*=\s*['\"]([^'\"]+)['\"]\s*\+\s*\(['\"]([^'\"]+)['\"]\)\.substring\((\d+)\)",
        html,
    )
    if m_sub:
        part1, part2, offset = m_sub.group(1), m_sub.group(2), int(m_sub.group(3))
        direct = "https:" + part1 + part2[offset:]
        return {"url": direct, "type": "mp4", "quality": "auto", "referer": url}

    m = re.search(
        r"getElementById\(['\"](?:no)?robotlink['\"]\)\.innerHTML\s*=\s*'([^']+)'\s*\+\s*\('([^']+)'\)",
        html,
    )
    if m:
        direct = "https:" + m.group(1) + m.group(2)
        return {"url": direct, "type": "mp4", "quality": "auto", "referer": url}
    return None


async def _resolve_generic(url: str) -> dict | None:
    """Last resort — scan page for JuicyCodes config or any m3u8/mp4 URL."""
    html = await http_client.get(url, headers=_player_headers(url), ttl=60)
    if not html:
        return None
    if "_juicycodes(" in html:
        decoded_js = _decode_juicycodes(html)
        if decoded_js:
            m_cfg = re.search(r"var\s+config\s*=\s*(\{.*\})\s*;?", decoded_js, re.S)
            if m_cfg:
                try:
                    cfg = json.loads(m_cfg.group(1))
                    sources = cfg.get("sources")
                    if isinstance(sources, dict) and sources.get("file"):
                        stream_url = str(sources["file"]).strip()
                        stype = str(sources.get("type") or "").lower()
                        vtype = "m3u8" if ("mpegurl" in stype or ".m3u8" in stream_url.lower() or "/stream/" in stream_url.lower()) else "mp4"
                        p = urlparse(url)
                        origin = f"{p.scheme}://{p.netloc}/" if p.scheme and p.netloc else url
                        return {"url": stream_url, "type": vtype, "quality": "auto", "referer": origin}
                except Exception:
                    pass
            res = _scan_for_stream(decoded_js, referer=url)
            if res:
                return res
    return _scan_for_stream(html, referer=url)

async def _resolve_vidstream_sidecar(url: str) -> dict | None:
    """
    Resolve VidStream / FirePlayer URLs (as-cdn*.top and similar).
    
    Calls the FirePlayer getVideo API to obtain the master m3u8 with all qualities.
    Falls back to the Node.js sidecar for rabbitstream/megacloud domains.
    """
    import os
    from urllib.parse import quote, urlparse
    
    parsed = urlparse(url)
    domain = parsed.netloc
    
    # FirePlayer domains (as-cdn*.top pattern, ravok.buzz, etc.) — use direct API
    if any(x in domain for x in ("as-cdn", "fireplayer", "ravok")):
        return await _resolve_fireplayer(url)
    
    # RabbitStream/MegaCloud — use Node.js sidecar
    sidecar_url = os.environ.get("VIDSTREAM_API_URL", "http://localhost:4030")
    
    try:
        res = await http_client.get_json(f"{sidecar_url}/decrypt?url={quote(url)}")
        
        if not res or not res.get("sources"):
            return None
            
        source = res["sources"][0]
        stream_url = source.get("file")
        if not stream_url:
            return None
            
        vtype = "m3u8" if "hls" in source.get("type", "").lower() or ".m3u8" in stream_url else "mp4"
        return {"url": stream_url, "type": vtype, "quality": "auto"}
    except Exception as e:
        log.warning("VidStream sidecar extraction failed for %s: %s", url, e)
        return None


async def _resolve_fireplayer(url: str) -> dict | None:
    """
    Extract stream from FirePlayer (as-cdn*.top / ravok.buzz) by calling its getVideo API.
    Returns master m3u8 URL with all quality variants, or falls back to page/packed scan.
    """
    parsed = urlparse(url)
    base_url = f"{parsed.scheme}://{parsed.netloc}"
    path_parts = parsed.path.strip("/").split("/")
    if len(path_parts) < 2:
        return None
    video_id = path_parts[-1]

    try:
        api_url = f"{base_url}/player/index.php?data={video_id}&do=getVideo"
        headers = {
            "Referer": url,
            "X-Requested-With": "XMLHttpRequest",
            "Origin": base_url,
            "User-Agent": _UA,
        }
        site_ref = os.environ.get("ANIME_SITE_URL", "").strip()
        if not site_ref:
            try:
                from extractors.domains import cached_origins
                site_ref = cached_origins().get("animedekho", "")
            except Exception:
                site_ref = ""
        site_ref = (site_ref or "https://animedekho.tv").rstrip("/") + "/"
        post_data = {"hash": video_id, "r": site_ref}

        res_text = await http_client.post_no_cache(api_url, data=post_data, headers=headers)
        if res_text:
            res = json.loads(res_text)
            stream_url = res.get("videoSource") or res.get("securedLink")
            if not stream_url and isinstance(res.get("sources"), list) and res["sources"]:
                first = res["sources"][0]
                if isinstance(first, dict):
                    stream_url = first.get("file") or first.get("src") or first.get("url")
            if stream_url:
                if stream_url.startswith("/"):
                    stream_url = urljoin(base_url + "/", stream_url)
                vtype = "m3u8" if ".m3u8" in stream_url or res.get("hls") else "mp4"
                log.info("FirePlayer resolved: %s (type: %s)", stream_url, vtype)
                return {"url": stream_url, "type": vtype, "quality": "auto", "referer": url}
    except Exception as e:
        log.warning("FirePlayer API extraction failed for %s: %s", url, e)

    # Fallback: packed JS or plain stream inside player HTML
    return await _resolve_packed_player(url)


async def _resolve_vidsrc_xerver(url: str) -> dict | None:
    """
    Extract stream from VidSrc (mirror.xerver.xyz / xerver.xyz).
    Calls fetch=1 endpoint to obtain direct MP4 stream or mirrors.
    """
    from urllib.parse import parse_qs

    parsed = urlparse(url)
    base_url = f"{parsed.scheme}://{parsed.netloc}"
    qs = parse_qs(parsed.query)
    encrypted_url = qs.get("url", [""])[0]

    if not encrypted_url:
        site_ref = os.environ.get("ANIME_SITE_URL", "").strip()
        if not site_ref:
            try:
                from extractors.domains import cached_origins
                site_ref = cached_origins().get("animedekho", "")
            except Exception:
                site_ref = ""
        site_ref = (site_ref or "https://animedekho.tv").rstrip("/") + "/"
        html = await http_client.get(url, headers={"Referer": site_ref, "User-Agent": _UA})
        m = re.search(r'ENCRYPTED_URL\s*=\s*["\']([^"\']+)["\']', html or "")
        if m:
            encrypted_url = m.group(1)

    if not encrypted_url:
        return None

    fetch_url = f"{base_url}{parsed.path}?url={quote(encrypted_url)}&fetch=1"
    headers = {
        "Referer": url,
        "X-Requested-With": "XMLHttpRequest",
        "User-Agent": _UA,
    }
    try:
        resp_text = await http_client.get_no_cache(fetch_url, headers=headers)
        if not resp_text:
            return None
        data = json.loads(resp_text)
        results = data.get("results", {})
        if isinstance(results, dict):
            # Priority: instant_dl -> cloud_r2 -> direct_mgt -> gdrive -> stream
            for key in ("instant_dl", "cloud_r2", "direct_mgt", "gdrive", "stream"):
                src = results.get(key)
                if src and isinstance(src, dict) and src.get("url"):
                    stream_url = src["url"]
                    vtype = "m3u8" if ".m3u8" in stream_url else "mp4"
                    log.info("VidSrc resolved: %s (type: %s, source: %s)", stream_url[:80], vtype, key)
                    return {"url": stream_url, "type": vtype, "quality": "auto", "referer": url}
    except Exception as e:
        log.warning("VidSrc xerver extraction failed for %s: %s", url, e)

    return None


async def _resolve_animedekho(url: str, *, _depth: int = 0) -> dict | None:
    """
    Extract stream from AnimeDekho player/embed/api endpoints.
    Handles:
      - /aaa/myth/play2.php or /aaa/myth/fetch.php (NeoCDN)
      - /aaa/get/play.php or /aaa/get/file.php (direct GDrive/UserContent via _resolve_vidsrc_xerver)
      - /player.php?url=... (iframes play.php or other CDN)
      - /download.php?url=... or /download2.php?url=... (links to file.php or gdflix)
      - /embed/... (iframes ravok.buzz or other player)
    """
    if _depth > 3:
        return None
    parsed = urlparse(url)
    path = parsed.path
    base_url = f"{parsed.scheme}://{parsed.netloc}"

    # 1. NeoCDN (play2.php)
    if "play2.php" in path or "/aaa/myth/" in path:
        try:
            html = await http_client.get(url, headers={"Referer": f"{base_url}/"})
            m = re.search(r'/aaa/myth/fetch\.php\?id=([a-zA-Z0-9_-]+)', html or "")
            if m:
                fetch_url = f"{base_url}/aaa/myth/fetch.php?id={m.group(1)}"
                resp_text = await http_client.get(fetch_url, headers={"Referer": url})
                if resp_text:
                    resp = json.loads(resp_text)
                    if resp and resp.get("sources"):
                        worker = os.environ.get(
                            "CF_WORKER_PROXY_URL",
                            "https://young-dust-31f3.reimoto.workers.dev/?url=",
                        )
                        qualities = []
                        for s in resp["sources"]:
                            q_res = s.get("type", "auto")
                            q_url = worker + quote(s.get("url", ""))
                            qualities.append(Quality(
                                resolution=q_res,
                                url=q_url,
                                label=f"{q_res} - {s.get('size', '')}".strip(" -"),
                            ))
                        if qualities:
                            return {
                                "url": qualities[-1].url,
                                "type": "mp4",
                                "quality": qualities[-1].resolution,
                                "qualities": qualities,
                                "referer": url,
                            }
        except Exception as e:
            log.warning("AnimeDekho play2 extraction failed for %s: %s", url, e)

    # 2. VidSrc / GDFlix get endpoint (aaa/get/play.php or aaa/get/file.php)
    if any(p in path for p in ("play.php", "file.php")) and ("/aaa/get/" in path or "url=" in parsed.query):
        return await _resolve_vidsrc_xerver(url)

    # 3. AnimeDekho player wrapper (/player.php?url=...)
    if "player.php" in path:
        try:
            html = await http_client.get(url, headers={"Referer": f"{base_url}/"})
            if html:
                iframe_m = re.search(r'<iframe[^>]+(?:src|data-src)\s*=\s*["\']([^"\']+)["\']', html, re.IGNORECASE)
                if iframe_m:
                    iframe_src = urljoin(url, iframe_m.group(1).strip())
                    if iframe_src != url:
                        return await resolve_player_url(iframe_src, _depth=_depth + 1)
                direct = _scan_for_stream(html, referer=url)
                if direct:
                    return direct
        except Exception as e:
            log.warning("AnimeDekho player.php extraction failed for %s: %s", url, e)

    # 4. AnimeDekho embed wrapper (/embed/{post_id}/{ep})
    if "/embed/" in path:
        try:
            html = await http_client.get(url, headers={"Referer": f"{base_url}/"})
            if html:
                iframe_m = re.search(r'<iframe[^>]+(?:src|data-src)\s*=\s*["\']([^"\']+)["\']', html, re.IGNORECASE)
                if iframe_m:
                    iframe_src = urljoin(url, iframe_m.group(1).strip())
                    if iframe_src != url:
                        return await resolve_player_url(iframe_src, _depth=_depth + 1)
                direct = _scan_for_stream(html, referer=url)
                if direct:
                    return direct
        except Exception as e:
            log.warning("AnimeDekho embed extraction failed for %s: %s", url, e)

    # 5. AnimeDekho download wrapper (/download.php or /download2.php)
    if "download.php" in path or "download2.php" in path:
        try:
            html = await http_client.get(url, headers={"Referer": f"{base_url}/"})
            if html:
                for href_m in re.finditer(
                    r'href\s*=\s*["\']([^"\']*(?:file\.php|play\.php|gdflix|hubcloud|gamerxyt|pixeldrain|workers\.dev)[^"\']*)["\']',
                    html,
                    re.IGNORECASE,
                ):
                    cand = urljoin(url, html_lib.unescape(href_m.group(1).strip()))
                    if cand == url:
                        continue
                    res = await resolve_player_url(cand, _depth=_depth + 1)
                    if res:
                        return res
        except Exception as e:
            log.warning("AnimeDekho download page extraction failed for %s: %s", url, e)

    return None
