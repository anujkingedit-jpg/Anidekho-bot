"""4KHDHub extractor — high-bitrate, multi-audio anime (movies & series).

Site: https://4khdhub.one  (only the /category/anime section is used)

The site's *anime* section is not a 2160p source: it carries high-bitrate
**1080p** releases (BluRay REMUX, x265/HEVC, AV1 and H.264 WEB-DL variants)
with multi-audio tracks (Hindi + English + Japanese) and dual-audio packs —
i.e. the quality tiers the other sources rarely expose. The site as a whole is
a general release index (Hollywood, Bollywood, K-Drama …); per the operator's
instruction the bot consumes *only* the Anime section, filtered here and at
registration time.

Flow:

1. ``GET /?s=<query>`` returns ``.movie-card`` tiles (title + href + poster).
   Results carry ``.movie-card-format`` tags; a tile is kept only when it looks
   like anime (a ``Anime``/``Animation`` tag, or the anime category marker).
2. A series page exposes per-quality blocks under ``.episode-download-item``
   (filename carries ``SxxEyy`` + resolution + size). Each block's download
   links point at an obfuscated **mediator** (``greenmotors.club/?id=…``).
3. The mediator is an ad-gate: after a "verify" click it opens the real
   **HubCloud** drive URL. We clear it with the shared Playwright browser
   (``extractors.browser_gate``) — the same non-headless/Xvfb machinery used
   for the AnimeDekho DGT gate.
4. ``animedrive._resolve_hubcloud`` turns the HubCloud page into a direct
   stream URL.

Everything degrades gracefully: if Playwright/Xvfb is unavailable the mediator
step returns ``None`` and the source is simply skipped, exactly like the other
providers.
"""

from __future__ import annotations

import asyncio
import logging
import re
from urllib.parse import quote_plus

import requests
from bs4 import BeautifulSoup
from utils.proxy import create_scraper

log = logging.getLogger(__name__)


def _get_scraper() -> requests.Session:
    from extractors._base import get_shared_scraper
    return get_shared_scraper()


#: Tile must show at least one of these to count as anime.
_ANIME_TAGS = {"anime", "animation"}
#: Hard reject — these are the non-anime sections the bot must ignore.
_NON_ANIME_TAGS = {
    "hollywood", "bollywood", "k-drama", "kdrama", "korean drama", "web series",
    "hindi dubbed movie", "tamil", "telugu", "punjabi",
}

_SEASON_EP_RE = re.compile(r"(?i)\bS(\d{1,2})E(\d{1,3})\b")
_QUALITY_RE = re.compile(r"(?i)\b(2160p|1440p|1080p|720p|480p|4k|uhd)\b")
_SIZE_RE = re.compile(r"(?i)(\d+(?:\.\d+)?)\s*(GB|MB)")
_ARCHIVE_EXT_RE = re.compile(r"(?i)\.(?:zip|rar|7z)(?:$|\s|\]|\)|\?)")
_PACK_WORD_RE = re.compile(r"(?i)(?:season[\s._-]*pack|\bbatch\b|\bcomplete\s+season\b|\ball\s+episodes?\b|\bzip\b)")


def _is_zip_or_pack(fname: str, info: str = "") -> bool:
    """True when an item looks like a season zip/batch pack rather than a single episode."""
    blob = f"{fname} {info}"
    return bool(_ARCHIVE_EXT_RE.search(fname or "") or _PACK_WORD_RE.search(blob))

#: Size bands that rank 4KHDHub releases. The site carries no native 2160p, so
#: its de-facto "4K-quality" tier is a high-bitrate **1080p H.264** encode of
#: roughly 900 MB–2 GB per episode; when no H.264 exists there, a 1080p **H.265/
#: HEVC** file in the same band is used instead. 2000 MB is also the Telegram
#: bot upload ceiling, so anything larger cannot be delivered as a single upload.
_SIZE_BANDS = ((900.0, 2000.0),)
_TG_UPLOAD_CAP_MB = 2000.0


def _size_band_tier(size_mb: float | None) -> int:
    """3 = preferred 900 MB–2 GB band, 1 = any other deliverable size,
    0 = unknown or over the Telegram upload cap."""
    if size_mb is None:
        return 0
    if _SIZE_BANDS[0][0] <= size_mb <= _SIZE_BANDS[0][1]:
        return 3
    if size_mb <= _TG_UPLOAD_CAP_MB:
        return 1
    return 0


def _codec_tier(fname: str) -> int:
    """Prefer H.264/AVC (3), then H.265/HEVC (2), then AV1 (1)."""
    f = (fname or "").lower()
    if any(k in f for k in ("h.264", "h264", "x264", "avc")):
        return 3
    if any(k in f for k in ("h.265", "h265", "x265", "hevc")):
        return 2
    if "av1" in f:
        return 1
    return 2


class FourKHDHubExtractor:
    """Anime-only extractor for 4khdhub.one (high-bitrate 1080p / multi-audio)."""

    def __init__(self):
        self._base_url = "https://4khdhub.lol"
        self._anime_path = "/category/anime/"

    def _get_scraper(self) -> requests.Session:
        return _get_scraper()

    # ── helpers ──────────────────────────────────────────────────────────

    def _is_anime_card(self, card) -> bool:
        """True when a ``.movie-card`` tile is anime (and not an excluded genre)."""
        tags = {
            t.get_text(" ", strip=True).strip().lower()
            for t in card.select(".movie-card-format")
        }
        if tags & _NON_ANIME_TAGS and not (tags & _ANIME_TAGS):
            return False
        if tags & _ANIME_TAGS:
            return True
        # Fallback: the card links into an anime-only category URL.
        for a in card.find_all("a", href=True):
            if "/category/anime" in a["href"] or a["href"].startswith("/anime"):
                return True
        return False

    def _parse_cards(self, html: str) -> list[dict]:
        soup = BeautifulSoup(html, "html.parser")
        out: list[dict] = []
        seen: set[str] = set()
        for card in soup.select(".movie-card"):
            href = card.get("href")
            if not href:
                a = card.find("a", href=True)
                href = a["href"] if a else None
            if not href or href in seen:
                continue
            if not self._is_anime_card(card):
                continue
            seen.add(href)
            title_el = card.select_one(".movie-card-title") or card.find(["h2", "h3", "h4"])
            img = card.find("img")
            raw_p = (img.get("src") or img.get("data-src") or "") if img else ""
            try:
                from utils.anilist import is_valid_poster_url
                poster = raw_p if is_valid_poster_url(raw_p) else ""
            except Exception:
                poster = raw_p
            out.append({
                "title": (title_el.get_text(" ", strip=True) if title_el else "").strip(),
                "url": href if href.startswith("http") else f"{self._base_url}{href}",
                "poster": poster,
            })
        return out

    # ── search / recent ──────────────────────────────────────────────────

    async def search(self, query: str) -> list[dict]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._sync_search, query)

    def _sync_search(self, query: str) -> list[dict]:
        from extractors import domains
        domains.live_base(self, "4khdhub")
        s = _get_scraper()
        clean = re.sub(
            r"(?i)\s*(season\s*\d+|s\d+|hindi|dubbed|multi-audio|tamil|telugu|uncensored|episodes).*$",
            "", query,
        ).strip()
        for q in dict.fromkeys([clean or query, query]):
            try:
                r = s.get(f"{self._base_url}/?s={quote_plus(q)}", timeout=20)
                if r.status_code != 200:
                    continue
                results = self._parse_cards(r.text)
                if results:
                    for item in results:
                        item["source"] = "4KHDHub"
                    return results
            except Exception as e:
                log.warning("4KHDHub search failed for '%s': %s", q, e)
        return []

    async def get_recent(self, page: int = 1) -> list[dict]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._sync_get_recent, page)

    def _sync_get_recent(self, page: int = 1) -> list[dict]:
        from extractors import domains
        domains.live_base(self, "4khdhub")
        s = _get_scraper()
        url = f"{self._base_url}{self._anime_path}"
        if page > 1:
            url += f"?catx=anime&pagex={page}"
        try:
            r = s.get(url, timeout=20)
            if r.status_code != 200:
                return []
            results = self._parse_cards(r.text)
            for item in results:
                item["source"] = "4KHDHub"
            return results
        except Exception as e:
            log.warning("4KHDHub get_recent failed (page %d): %s", page, e)
            return []

    # ── episode resolution ───────────────────────────────────────────────

    async def resolve_episode(
        self,
        anime_title: str,
        season: int = 1,
        episode: int = 1,
        quality_pref: str = "1080p",
    ) -> dict | None:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, self._sync_resolve, anime_title, season, episode, quality_pref
        )

    def _pick_mediators(self, soup_page, season: int, episode: int,
                        quality_pref: str, limit: int = 3) -> list[tuple[str, str, float | None]]:
        """Return top-ranked ``(mediator_url, detected_quality, size_mb)`` candidates."""
        from utils.anime_match import is_native_4k, qualities_match, parse_size_mb, is_movie_candidate
        want = (quality_pref or "").lower()
        is_4k = want in ("4k", "2160p", "2160", "uhd")

        candidates: list[tuple[int, int, str, float | None, str]] = []
        ep_items = soup_page.select(".episode-download-item")
        movie_items = [] if ep_items else soup_page.select(".download-item")
        all_items = [(item, False) for item in ep_items] + [(item, True) for item in movie_items]

        for item, is_movie_item in all_items:
            if is_movie_item:
                title_el = item.select_one(".file-title") or item.select_one(".download-header")
                fname = title_el.get_text(" ", strip=True) if title_el else ""
                info = item.select_one(".download-header").get_text(" ", strip=True) if item.select_one(".download-header") else ""
            else:
                title_el = item.select_one(".episode-file-title")
                fname = title_el.get_text(" ", strip=True) if title_el else ""
                info_el = item.select_one(".episode-file-info")
                info = info_el.get_text(" ", strip=True) if info_el else ""
            if not fname:
                continue
            if _is_zip_or_pack(fname, info):
                continue
            blob = f"{fname} {info}"

            m = _SEASON_EP_RE.search(fname)
            if m:
                if int(m.group(1)) != season or int(m.group(2)) != episode:
                    continue
                explicit = True
            elif is_movie_item:
                if season != 1 or episode != 1:
                    continue
                explicit = False
            else:
                if season != 1 or episode != 1 or is_movie_candidate(fname):
                    continue
                explicit = False

            qm = _QUALITY_RE.search(blob)
            q = qm.group(1) if qm else ""
            if q.lower() in ("4k", "uhd", "2160p"):
                q = "4K"
            size = parse_size_mb(blob)

            if is_4k:
                codec = _codec_tier(blob)
                if q == "4K":
                    qok = 2
                    codec_pref = codec
                elif q in ("1080p", "1080"):
                    qok = 1
                    codec_pref = 2 if codec == 3 else (1 if codec == 2 else 0)
                else:
                    continue
            else:
                if qualities_match(quality_pref, q, size=size):
                    qok = 2
                elif q:
                    qok = 1
                else:
                    qok = 0

            item_links: list[str] = []
            for a in item.find_all("a", href=True):
                href = a["href"].strip()
                if not href or href in item_links:
                    continue
                txt_low = a.get_text(" ", strip=True).lower()
                if "hubcloud" in txt_low or "hubcloud" in href.lower():
                    item_links.insert(0, href)
                elif "hubdrive" in txt_low or "hubdrive" in href.lower():
                    item_links.append(href)
            if not item_links:
                a = item.find("a", href=True)
                if a and a["href"].strip():
                    item_links.append(a["href"].strip())
            if not item_links:
                continue

            if is_4k:
                composite = ((10_000 if explicit else 0)
                             + qok * 1_000
                             + codec_pref * 100
                             + _size_band_tier(size) * 10)
            else:
                composite = ((10_000 if explicit else 0)
                             + qok * 1_000
                             + _size_band_tier(size) * 100
                             + _codec_tier(blob) * 10)
            for idx_link, link in enumerate(item_links):
                # Prefer HubCloud over HubDrive within the same release block
                candidates.append((composite - idx_link, 0 if explicit else 1, q, size, link))

        if not candidates:
            return []

        deliverable = [c for c in candidates if c[3] is None or c[3] <= _TG_UPLOAD_CAP_MB]
        if not deliverable:
            log.info(
                "4KHDHub: skipping %d oversized (>%.0f MB) candidate(s) for S%dE%d [%s]",
                len(candidates), _TG_UPLOAD_CAP_MB, season, episode, quality_pref,
            )
            return []
        pool = deliverable
        pool.sort(key=lambda c: c[0], reverse=True)
        out: list[tuple[str, str, float | None]] = []
        seen_links: set[str] = set()
        for c in pool:
            if c[4] in seen_links:
                continue
            seen_links.add(c[4])
            detected = c[2]
            if is_4k and detected and not is_native_4k(detected):
                detected = "4K"
            out.append((c[4], detected, c[3]))
            if len(out) >= max(1, limit):
                break
        return out

    def _pick_mediator(self, soup_page, season: int, episode: int,
                       quality_pref: str) -> tuple[str | None, str, float | None]:
        """Choose the best mediator link for (season, episode, quality).

        Returns ``(mediator_url, detected_quality, size_mb)``.
        """
        picks = self._pick_mediators(soup_page, season, episode, quality_pref, limit=1)
        return picks[0] if picks else (None, "", None)

    def _sync_resolve(self, anime_title: str, season: int, episode: int,
                      quality_pref: str) -> dict | None:
        from extractors import domains
        from extractors.shortener import is_valid_media_destination
        domains.live_base(self, "4khdhub")
        s = _get_scraper()

        results = self._sync_search(anime_title)
        if not results:
            return None

        from utils.anime_match import rank_series_candidates, normalize_tokens
        # 4KHDHub often lists all seasons on one `-series-` page without a
        # season number in the title, while movies have `-movie-` / `The Movie`.
        ranked = rank_series_candidates(results, anime_title, season)
        if not ranked and season > 1:
            ranked = [
                r for r in rank_series_candidates(results, anime_title, 1)
                if not re.search(r"(?:season[\s_-]*0?1\b|\bs0?1\b)", f"{r.get('title', '')} {r.get('url', '')}", re.I)
            ]
        # Movie pages (e.g. "Evangelion: 3.0+1.0 Thrice Upon a Time") often omit
        # the word "movie" in queries: allow exact-title movie match on S01E01.
        if not ranked and season == 1 and episode == 1:
            q_toks = normalize_tokens(anime_title)
            movie_cands = rank_series_candidates(results, anime_title, 1, allow_movies=True)
            ranked = [
                r for r in movie_cands
                if q_toks and normalize_tokens(r.get("title", "")) == q_toks
            ]
        if not ranked:
            log.info("4KHDHub: no confident S%d match for '%s'", season, anime_title)
            return None

        picks: list[tuple[str, str, float | None]] = []
        poster = None
        for cand_page in ranked[:2]:
            page_url = cand_page.get("url")
            if not page_url:
                continue
            poster = cand_page.get("poster") or poster
            try:
                r = s.get(page_url, timeout=25)
                if r.status_code != 200:
                    continue
                soup = BeautifulSoup(r.text, "html.parser")
            except Exception as e:
                log.warning("4KHDHub: series page fetch failed: %s", e)
                continue

            picks = self._pick_mediators(soup, season, episode, quality_pref, limit=4)
            if picks:
                break
            log.info("4KHDHub: no link for S%dE%d on %s", season, episode, page_url)

        if not picks:
            return None

        resolved_streams: list[tuple[str, str, float | None]] = []
        seen_dest: set[str] = set()
        for mediator, quality, size in picks:
            low_med = mediator.lower()
            if any(x in low_med for x in ("hubcloud", "gamerxyt", "hubdrive", "pixeldrain")):
                final_url = mediator
            else:
                final_url = self._unlock_mediator(mediator)
            if not final_url:
                log.info("4KHDHub: mediator unlock failed (%s)", mediator[:70])
                continue

            # If mediator returned a HubDrive page, unpack its HubCloud / direct mirror first
            if "hubdrive" in final_url.lower():
                unpacked_hd = None
                try:
                    r_hd = s.get(final_url, timeout=15)
                    if r_hd.status_code == 200:
                        soup_hd = BeautifulSoup(r_hd.text, "html.parser")
                        for a_hd in soup_hd.find_all("a", href=True):
                            h_hd = a_hd["href"].strip()
                            if any(x in h_hd.lower() for x in (
                                "hubcloud", "gamerxyt", "cloudflarestorage",
                                "storage.googleapis", "googleusercontent", "r2.dev",
                            )):
                                unpacked_hd = h_hd
                                break
                except Exception as e:
                    log.debug("4KHDHub: hubdrive unpack note: %s", e)
                if not unpacked_hd:
                    log.info("4KHDHub: HubDrive page had no usable mirror (%s)", final_url[:70])
                    continue
                final_url = unpacked_hd

            if final_url in seen_dest:
                continue
            seen_dest.add(final_url)

            stream = None
            if any(x in final_url.lower() for x in ("hubcloud", "gamerxyt")):
                try:
                    from extractors.animedrive import animedrive
                    stream = animedrive._resolve_hubcloud(_get_scraper(), final_url)
                except Exception as e:
                    log.warning("4KHDHub: hubcloud resolve failed: %s", e)
            elif "pixeldrain" in final_url.lower() and "/u/" in final_url:
                stream = final_url.replace("/u/", "/api/file/")
            elif is_valid_media_destination(final_url):
                stream = final_url

            if stream and is_valid_media_destination(stream):
                resolved_streams.append((stream, quality, size))
                # Stop once we have primary + 1 spare mirror to stay fast
                if len(resolved_streams) >= 2:
                    break

        if not resolved_streams:
            return None
        stream, quality, size = resolved_streams[0]
        alts = [st[0] for st in resolved_streams[1:] if st[0] != stream]
        res_dict = {
            "url": stream,
            "quality": quality or "",
            "requested_quality": quality_pref,
            "detected_quality": quality or "",
            "verified_quality": quality or "",
            "size_mb": size,
            "server": "4KHDHub",
            "referer": f"{self._base_url.rstrip('/')}/",
            "poster": poster,
        }
        if alts:
            res_dict["alternates"] = alts
        return res_dict

    def _unlock_mediator(self, mediator_url: str) -> str | None:
        """Clear the ad-gate mediator and return the real HubCloud (or stream) URL.

        Tries fast direct s-b0t/greenmotors HTTP decoding first (no browser
        required), then falls back to the Playwright browser when available.
        """
        ref = f"{self._base_url.rstrip('/')}/"
        try:
            from extractors.browser_gate import (
                browser_available,
                decode_mediator_direct_sync,
                unlock_mediator_sync,
            )
            direct = decode_mediator_direct_sync(mediator_url, referer=ref)
            if direct:
                return direct
            if not browser_available():
                log.info("4KHDHub: browser unavailable — cannot clear mediator gate")
                return None
            return unlock_mediator_sync(mediator_url, referer=ref)
        except Exception as e:
            log.warning("4KHDHub: mediator unlock error: %s", e)
            return None


fourkhdhub = FourKHDHubExtractor()
