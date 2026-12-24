#!/usr/bin/env python3
"""TOONo website API client.

Live site: https://toono.app

Reverse-engineered flow:
  * Search/listing: WordPress ``GET /?s=<query>`` → ``<article>`` cards
    linking to ``/series/<slug>/`` or ``/movie(s)/...``.
  * Series page lists episode links ``/episode/<slug>-<season>x<episode>/``.
  * Episode page embeds ``?trembed=1&trid=<id>``; that embed page contains
    the real player iframe (e.g. ``https://argon.razorshell.space/embed/...``).
  * Some themes additionally expose base64 ``data-src`` server links inside
    ``ul.bx-lst``; both are collected as ordered candidates.

Environment override:
    TOONO_BASE_URL=https://toono.app
"""

from __future__ import annotations

import base64
import json
import re
from typing import Any, Dict, List, Optional
from urllib.parse import quote_plus, urljoin

from bs4 import BeautifulSoup

from ._web_common import (
    absolute_url,
    clean_query,
    clean_text,
    config_value,
    is_sidebar_or_chrome,
    make_session,
    query_fallbacks,
    rank_candidates,
)

DEFAULT_BASE_URL = "https://toono.app"
SOURCE_NAME = "TOONo"


class ToonoClient:
    def __init__(
        self,
        base_url: Optional[str] = None,
        user_agent: Optional[str] = None,
        timeout: float = 30.0,
    ) -> None:
        self.base_url = (
            base_url or config_value("TOONO_BASE_URL") or DEFAULT_BASE_URL
        ).rstrip("/")
        self.timeout = timeout
        self.source = SOURCE_NAME
        self.session = make_session(user_agent, timeout)

    # ── search / listing ────────────────────────────────────────────────

    def search(self, query: str) -> List[Dict[str, Any]]:
        for q in dict.fromkeys([query, clean_query(query) or query]):
            try:
                r = self.session.get(
                    f"{self.base_url}/?s={quote_plus(q)}", timeout=self.timeout
                )
                if r.status_code != 200:
                    continue
                if self._parse_results(r.text):
                    return self._parse_results(r.text)
                # Parse below from the same response (avoid double parse).
                soup = BeautifulSoup(r.text, "html.parser")
                results = self._parse_soup(soup)
                if results:
                    return results
            except Exception:
                continue
        return []

    def _parse_results(self, html_text: str) -> List[Dict[str, Any]]:
        return self._parse_soup(BeautifulSoup(html_text, "html.parser"))

    def _parse_soup(self, soup: Any) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        seen: set[str] = set()

        def add(title: str, href: str, container: Any) -> None:
            url = absolute_url(self.base_url + "/", href)
            if url in seen:
                return
            if "/series/" not in url and "/movies/" not in url and "/movie/" not in url:
                return
            raw_title = re.sub(r"\s*\d{4}$", "", title or "").strip()
            if not raw_title or raw_title.lower() in ("watch series", "series", "watch movies", "movies"):
                return
            seen.add(url)
            poster = ""
            img = container.find("img") if container else None
            if img:
                poster = img.get("src") or img.get("data-src") or ""
            results.append({"title": raw_title, "url": url, "poster": poster, "source": SOURCE_NAME})

        for art in soup.find_all("article"):
            if is_sidebar_or_chrome(art):
                continue
            a = art.find("a", href=True)
            if not a:
                continue
            h = art.find(["h1", "h2", "h3", "h4", "h5", "header"])
            add(clean_text(h) if h else clean_text(a), a["href"], art)
        if not results:
            for a in soup.find_all("a", href=True):
                if is_sidebar_or_chrome(a):
                    continue
                add(clean_text(a), a["href"], a)
        return results

    def search_titles(self, query: str) -> List[Dict[str, Any]]:
        return self.search(query)

    def get_recent(self, page: int = 1) -> List[Dict[str, Any]]:
        url = f"{self.base_url}/series/page/{page}/" if page > 1 else f"{self.base_url}/series/"
        try:
            r = self.session.get(url, timeout=self.timeout)
            if r.status_code != 200:
                return []
            soup = BeautifulSoup(r.text, "html.parser")
        except Exception:
            return []
        out: List[Dict[str, Any]] = []
        seen: set[str] = set()
        for art in soup.find_all("article"):
            a = art.find("a", href=True)
            if not a:
                continue
            href = absolute_url(self.base_url + "/", a["href"])
            if href in seen or ("/series/" not in href and "/movie" not in href):
                continue
            seen.add(href)
            title_el = art.find(["h1", "h2", "h3", "h4", "h5", "header"])
            title = clean_text(title_el) if title_el else clean_text(a)
            if not title:
                continue
            img = art.find("img")
            poster = (img.get("src") or img.get("data-src") or "") if img else ""
            out.append({"title": title, "url": href, "poster": poster, "source": SOURCE_NAME})
        return out

    # ── series / episode pages ──────────────────────────────────────────

    def get_series(self, url: str) -> Dict[str, Any]:
        page_url = absolute_url(self.base_url + "/", url)
        r = self.session.get(page_url, timeout=self.timeout)
        if r.status_code != 200:
            raise RuntimeError(f"TOONo series HTTP {r.status_code}: {page_url}")
        soup = BeautifulSoup(r.text, "html.parser")
        title_el = soup.find("h1") or soup.find("title")
        title = clean_text(title_el)
        meta = soup.find("meta", property="og:image")
        poster = meta["content"] if meta and meta.get("content") else ""
        episodes: List[Dict[str, Any]] = []
        seen = set()
        for a in soup.find_all("a", href=True):
            href = absolute_url(page_url, a["href"])
            if "/episode/" not in href and "/epi/" not in href:
                continue
            m = re.search(r"[-_](\d+)x0*(\d+)(?:[/?#]|$)", href, re.I)
            if not m:
                continue
            key = (int(m.group(1)), int(m.group(2)), href)
            if key in seen:
                continue
            seen.add(key)
            episodes.append(
                {
                    "season": int(m.group(1)),
                    "episode": int(m.group(2)),
                    "title": clean_text(a) or f"Episode {m.group(2)}",
                    "url": href,
                }
            )
        episodes.sort(key=lambda e: (e["season"], e["episode"]))
        return {
            "title": title,
            "url": page_url,
            "poster": poster,
            "episodes": episodes,
            "source": SOURCE_NAME,
        }

    def get_episode(self, url: str, referer: str = "") -> Dict[str, Any]:
        ep_url = absolute_url(self.base_url + "/", url)
        r = self.session.get(ep_url, headers={"Referer": referer} if referer else None,
                             timeout=self.timeout)
        if r.status_code != 200:
            raise RuntimeError(f"TOONo episode HTTP {r.status_code}: {ep_url}")
        soup = BeautifulSoup(r.text, "html.parser")
        candidates: List[str] = []
        embeds: List[str] = []

        for iframe in soup.find_all("iframe"):
            src = (iframe.get("src") or iframe.get("data-src") or "").strip()
            if not src or src.startswith("about:"):
                continue
            src = absolute_url(ep_url, src)
            if "trembed" in src or "trid=" in src:
                embeds.append(src)
                try:
                    ri = self.session.get(src, headers={"Referer": ep_url}, timeout=self.timeout)
                    if ri.status_code == 200:
                        inner_soup = BeautifulSoup(ri.text, "html.parser")
                        inner = inner_soup.find("iframe")
                        if inner and (inner.get("src") or inner.get("data-src")):
                            player = absolute_url(src, (inner.get("src") or inner.get("data-src")).strip())
                            candidates.append(player)
                except Exception:
                    pass
            elif "embed" in src or "player" in src or src.startswith("http"):
                candidates.append(src)

        for ul in soup.find_all("ul", class_=lambda c: c and "bx-lst" in (c if isinstance(c, list) else [c])):
            for a in ul.find_all("a"):
                ds = (a.get("data-src") or "").strip()
                if not ds:
                    continue
                try:
                    padded = ds + "=" * (-len(ds) % 4)
                    decoded = base64.b64decode(padded).decode("utf-8", errors="ignore").strip()
                    if decoded.startswith("http"):
                        candidates.append(absolute_url(ep_url, decoded))
                except Exception:
                    pass

        uniq = list(dict.fromkeys(c for c in candidates if c))
        return {
            "url": ep_url,
            "embed_url": embeds[0] if embeds else None,
            "embeds": embeds,
            "player_url": uniq[0] if uniq else None,
            "sources": uniq,
        }

    # ── resolve ─────────────────────────────────────────────────────────

    def resolve_episode(
        self,
        anime_title: str,
        season: int = 1,
        episode: int = 1,
        quality_pref: str = "1080p",
    ) -> Optional[Dict[str, Any]]:
        results = self.search(anime_title)
        ranked = rank_candidates(results, anime_title, season)
        if not ranked:
            for query in query_fallbacks(anime_title, season):
                alt = self.search(query)
                ranked = rank_candidates(alt, anime_title, season)
                if ranked:
                    break
        if not ranked:
            return None
        target = ranked[0]
        try:
            series = self.get_series(target["url"])
        except Exception:
            return None
        ep = next(
            (e for e in series["episodes"] if e["season"] == season and e["episode"] == episode),
            None,
        )
        if not ep:
            return None
        try:
            info = self.get_episode(ep["url"], referer=series["url"])
        except Exception:
            return None
        if not info.get("sources"):
            return None
        return {
            "url": info["sources"][0],
            "playable": False,
            "embed_type": "player-embed",
            "quality": "Unknown",
            "requested_quality": quality_pref,
            "detected_quality": "Unknown",
            "verified_quality": "Unknown",
            "source": SOURCE_NAME,
            "server": "TOONo (embed player)",
            "poster": target.get("poster") or series.get("poster"),
            "season": season,
            "episode": episode,
            "series_url": series["url"],
            "episode_url": info["url"],
            "embed_url": info.get("embed_url"),
            "alternates": info["sources"][1:],
        }

    def close(self) -> None:
        self.session.close()


def main() -> None:
    client = ToonoClient()
    try:
        query = "naruto shippuden"
        results = client.search(query)
        ranked = rank_candidates(results, query, 1)
        series_url = ranked[0]["url"] if ranked else (results[0]["url"] if results else None)
        series = client.get_series(series_url) if series_url else None
        episode = client.get_episode(series["episodes"][0]["url"], series["url"]) if series and series["episodes"] else None
        resolved = client.resolve_episode(query, 1, 1, "1080p") if series else None
        print(json.dumps({
            "query": query,
            "search_results": results[:5],
            "series_url": series_url,
            "series": {k: v for k, v in (series or {}).items() if k != "episodes"},
            "episodes_count": len(series["episodes"]) if series else 0,
            "episode": episode,
            "resolved": resolved,
        }, indent=2, ensure_ascii=False))
    finally:
        client.close()


if __name__ == "__main__":
    main()
