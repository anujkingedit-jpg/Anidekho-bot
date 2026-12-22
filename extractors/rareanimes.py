"""RareAnimes extractor — fallback source for Hindi dubbed anime."""

from __future__ import annotations
import asyncio
import logging
import re
from urllib.parse import quote_plus, urljoin
from bs4 import BeautifulSoup
import requests

from utils.proxy import create_scraper
from utils.anilist import is_valid_poster_url

log = logging.getLogger(__name__)


def _get_scraper() -> requests.Session:
    from extractors._base import get_shared_scraper
    return get_shared_scraper()


class RareAnimesExtractor:
    """Extracts Hindi dubbed anime episodes from RareAnimes (rareanimes.foo)."""

    def __init__(self):
        self._base_url = "https://www.rareanimes.foo"

    def _get_scraper(self) -> requests.Session:
        return _get_scraper()

    def _parse_listing(self, html_text: str) -> list[dict]:
        from extractors._base import extract_poster_url, is_sidebar_or_chrome
        soup = BeautifulSoup(html_text, "html.parser")
        results: list[dict] = []
        seen: set[str] = set()
        for h2 in soup.find_all(["h2", "h3", "h1"], class_=lambda c: c and "entry-title" in c):
            if is_sidebar_or_chrome(h2):
                continue
            a = h2.find("a", href=True)
            if not a:
                continue
            href = a["href"]
            if href in seen:
                continue
            seen.add(href)
            title = a.get_text(strip=True)
            if not title:
                continue
            art = h2.find_parent("article")
            poster = extract_poster_url(art, self._base_url) if art else ""
            results.append({
                "title": title,
                "url": href,
                "poster": poster,
                "source": "RareAnimes",
            })
        return results

    async def search(self, query: str) -> list[dict]:
        """Search RareAnimes catalog for anime series."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._sync_search, query)

    def _sync_search(self, query: str) -> list[dict]:
        s = _get_scraper()
        from extractors import domains
        from extractors._base import clean_search_query
        domains.live_base(self, "rareanimes")
        search_query = clean_search_query(query)
        url = f"{self._base_url}/?s={quote_plus(search_query)}"

        try:
            r = s.get(url, timeout=12)
            if r.status_code != 200:
                return []
            return self._parse_listing(r.text)
        except Exception as e:
            log.warning("RareAnimes search failed for '%s': %s", query, e)
            return []

    async def get_recent(self, page: int = 1) -> list[dict]:
        """Fetch recently released anime from RareAnimes."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._sync_get_recent, page)

    def _sync_get_recent(self, page: int = 1) -> list[dict]:
        s = _get_scraper()
        from extractors import domains
        domains.live_base(self, "rareanimes")
        candidates = (
            [f"{self._base_url}/home/page/{page}/", f"{self._base_url}/page/{page}/?s="]
            if page > 1
            else [f"{self._base_url}/home/", f"{self._base_url}/page/1/?s="]
        )
        for url in candidates:
            try:
                r = s.get(url, timeout=12)
                if r.status_code != 200:
                    continue
                items = self._parse_listing(r.text)
                if items:
                    return items
            except Exception as e:
                log.warning("RareAnimes get_recent failed (%s): %s", url, e)
        return []

    async def resolve_episode(
        self,
        anime_title: str,
        season: int = 1,
        episode: int = 1,
        quality_pref: str = "1080p",
    ) -> dict | None:
        """Resolve an episode stream/download link from RareAnimes."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, self._sync_resolve, anime_title, season, episode, quality_pref
        )

    def _sync_resolve(
        self,
        anime_title: str,
        season: int,
        episode: int,
        quality_pref: str,
    ) -> dict | None:
        s = _get_scraper()
        search_results = self._sync_search(anime_title)
        if not search_results:
            return None

        # V3 #5: confident title match (no single-keyword guess).
        from extractors._base import pick_confident_post
        target_post = pick_confident_post(search_results, anime_title, season)

        if not target_post:
            log.info("RareAnimes: No verified season %d post for '%s'", season, anime_title)
            return None

        post_url = target_post["url"]
        try:
            r = s.get(post_url, timeout=12)
            if r.status_code != 200:
                return None
            soup = BeautifulSoup(r.text, "html.parser")
            content = soup.find("div", class_=lambda c: c and "entry-content" in c)
            if not content:
                content = soup

            # Search for episode-specific link or download section.
            # Issue #33 item 1: collect EVERY server for this episode instead of
            # the first <a> we meet — the site lists several mirrors per ep and
            # the first one is frequently the dead one.
            seen_hrefs: list[str] = []
            ep_qualities: dict[str, str] = {}
            ep_re = re.compile(rf"(?:ep|episode|e)\s*0*{episode}\b|\b{season}x0*{episode}\b|s0*{season}e0*{episode}\b", re.I)

            def _detect_q(blob: str) -> str:
                low = blob.lower()
                for q_tok, q_out in (("2160p", "4K"), ("4k", "4K"), ("1080p", "1080p"), ("720p", "720p"), ("480p", "480p"), ("360p", "360p")):
                    if q_tok in low:
                        return q_out
                return "Unknown"

            for a in content.find_all("a", href=True):
                txt = a.get_text(" ", strip=True)
                raw_href = a["href"].strip()
                if not raw_href or raw_href.startswith("#") or raw_href.startswith("javascript:"):
                    continue
                href = urljoin(post_url, raw_href)
                if not href.startswith("http") or href in seen_hrefs:
                    continue
                parent_txt = (a.parent.get_text(" ", strip=True) if a.parent else "")[:160]
                if ep_re.search(txt) or ep_re.search(href) or (
                    ep_re.search(parent_txt) and any(h in href.lower() for h in (
                        "codedew", "animetoonhindi", "zipper", "hubcloud", "mega",
                        "drive.google", "streamwish", "filemoon", "pixeldrain", "workers.dev",
                    ))
                ):
                    seen_hrefs.append(href)
                    ep_qualities[href] = _detect_q(f"{txt} {href} {parent_txt}")

            if not seen_hrefs:
                for ifr in content.find_all("iframe"):
                    src = (ifr.get("src") or ifr.get("data-src") or "").strip()
                    if not src or src.startswith("about:"):
                        continue
                    src = urljoin(post_url, src)
                    if src.startswith("http") and src not in seen_hrefs:
                        seen_hrefs.append(src)
                        ep_qualities[src] = _detect_q(src)

            if not seen_hrefs:
                return None

            # Prefer servers matching quality_pref (when known), and available (non-benched) mirrors
            from extractors import reliability as _rel
            from utils.anime_match import qualities_match
            available = [u for u in seen_hrefs if _rel.is_available(u)]
            ordered = available + [u for u in seen_hrefs if u not in available]
            ordered.sort(key=lambda u: 0 if (ep_qualities.get(u, "Unknown") != "Unknown" and qualities_match(quality_pref, ep_qualities[u])) else 1)
            ep_url = ordered[0]
            det_q = ep_qualities.get(ep_url, "Unknown")

            return {
                "url": ep_url,
                "quality": det_q,
                "requested_quality": quality_pref,
                "detected_quality": det_q,
                "verified_quality": det_q,
                "source": "RareAnimes",
                "poster": target_post.get("poster"),
                # Issue #33 item 1: remaining mirrors for failover.
                "alternates": [u for u in ordered if u != ep_url],
                "servers_found": len(seen_hrefs),
            }
        except Exception as e:
            log.warning("RareAnimes resolve error for %s: %s", post_url, e)

        return None


rareanimes = RareAnimesExtractor()
