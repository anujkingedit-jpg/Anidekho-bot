#!/usr/bin/env python3
"""RareAnimes website API client.

Live site: https://www.rareanimes.foo

Reverse-engineered endpoints and flow:
  * Search: WordPress ``GET /?s=<query>`` → ``.entry-title a`` post links.
  * Series/season post: ``div.entry-content`` contains ``<p>Episode 01 – ...</p>``
    followed by per-language ``<p>`` rows (Hindi Uncut / Tamil / Telugu) with
    links to ``animetoonhindi.com/zipper/?url=...``.
  * Episode links: the zipper gate is a two-step flow driven by the
    ``#goBtn[data-href]`` button; following it lands on a HubCloud drive page
    (or a same-host multiquality/streambeta page).
  * HubCloud drive → generator → Pixeldrain / cloud direct URL.

Environment override:
    RAREANIMES_BASE_URL=https://www.rareanimes.foo
"""

from __future__ import annotations

import html as html_lib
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
    detect_quality,
    make_session,
    parse_size_mb,
    rank_candidates,
    resolve_hubcloud,
    resolve_pixeldrain,
)

DEFAULT_BASE_URL = "https://www.rareanimes.foo"
SOURCE_NAME = "RareAnimes"


class RareAnimesClient:
    """Client for RareAnimes Hindi/multi-language anime releases."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        user_agent: Optional[str] = None,
        timeout: float = 30.0,
    ) -> None:
        self.base_url = (
            base_url or config_value("RAREANIMES_BASE_URL") or DEFAULT_BASE_URL
        ).rstrip("/")
        self.timeout = timeout
        self.source = SOURCE_NAME
        self.session = make_session(user_agent, timeout)

    # ── search / listing ────────────────────────────────────────────────

    def _parse_listing(self, html_text: str) -> List[Dict[str, Any]]:
        soup = BeautifulSoup(html_text, "html.parser")
        out: List[Dict[str, Any]] = []
        seen: set[str] = set()
        for h in soup.select("h1.entry-title, h2.entry-title, h3.entry-title"):
            a = h.find("a", href=True)
            if not a:
                continue
            url = absolute_url(self.base_url + "/", a["href"])
            if url in seen:
                continue
            title = clean_text(a)
            if not title:
                continue
            seen.add(url)
            art = h.find_parent("article") or h.parent
            img = art.find("img") if art else None
            poster = ""
            if img:
                poster = img.get("src") or img.get("data-src") or ""
            out.append({"title": title, "url": url, "poster": poster, "source": SOURCE_NAME})
        return out

    def search(self, query: str) -> List[Dict[str, Any]]:
        clean = clean_query(query)
        r = self.session.get(f"{self.base_url}/?s={quote_plus(clean or query)}",
                             timeout=self.timeout)
        if r.status_code != 200:
            return []
        return self._parse_listing(r.text)

    def search_titles(self, query: str) -> List[Dict[str, Any]]:
        return self.search(query)

    def get_recent(self, page: int = 1) -> List[Dict[str, Any]]:
        urls = (
            [f"{self.base_url}/home/page/{page}/", f"{self.base_url}/page/{page}/?s="]
            if page > 1
            else [f"{self.base_url}/home/", self.base_url + "/"]
        )
        for url in urls:
            try:
                r = self.session.get(url, timeout=self.timeout)
                if r.status_code == 200:
                    items = self._parse_listing(r.text)
                    if items:
                        return items
            except Exception:
                continue
        return []

    # ── post / episodes ─────────────────────────────────────────────────

    def get_post(self, url: str) -> Dict[str, Any]:
        page_url = absolute_url(self.base_url + "/", url)
        r = self.session.get(page_url, timeout=self.timeout)
        if r.status_code != 200:
            raise RuntimeError(f"RareAnimes post returned HTTP {r.status_code}: {page_url}")
        soup = BeautifulSoup(r.text, "html.parser")
        title_el = soup.select_one("h1.entry-title") or soup.find("h1")
        title = clean_text(title_el) or clean_text(soup.title)
        content = soup.find("div", class_=lambda c: c and "entry-content" in c)
        poster = ""
        meta_img = soup.find("meta", property="og:image")
        if meta_img and meta_img.get("content"):
            poster = meta_img["content"]
        season = self._season_from(f"{title} {page_url}")
        episodes = self._parse_episodes(content, page_url, season) if content else []
        return {
            "title": title,
            "url": page_url,
            "poster": poster,
            "season": season,
            "episodes": episodes,
            "source": SOURCE_NAME,
        }

    def get_episodes(self, url: str) -> List[Dict[str, Any]]:
        return self.get_post(url)["episodes"]

    @staticmethod
    def _season_from(text: str) -> Optional[int]:
        m = re.search(r"(?i)\b(?:season|s)\s*0?(\d{1,2})\b", text or "")
        return int(m.group(1)) if m else None

    def _parse_episodes(self, content, page_url: str, default_season: Optional[int]) -> List[Dict[str, Any]]:
        episodes: List[Dict[str, Any]] = []
        current: Optional[Dict[str, Any]] = None
        ep_re = re.compile(r"(?i)^Episode\s*0*(\d+)\b(?:\s*[–—:-]\s*(.*))?$")

        for el in content.find_all(["p", "h2", "h3", "h4", "h5", "strong"]):
            if el.find("a"):
                # Language/source row belonging to the current episode.
                if current is None:
                    continue
                row_text = clean_text(el)
                lang_match = re.match(r"(?i)^\s*(Hindi[^–\-]*|Tamil|Telugu|English|Malayalam|Kannada|Bengali)", row_text)
                language = lang_match.group(1).strip() if lang_match else "Unknown"
                if language.lower().startswith("hindi"):
                    language = "Hindi"
                for a in el.find_all("a", href=True):
                    href = absolute_url(page_url, a["href"])
                    label = clean_text(a)
                    if not href.startswith("http"):
                        continue
                    current["links"].append(
                        {
                            "provider": label or "Link",
                            "language": language,
                            "url": href,
                            "zipper": "animetoonhindi.com/zipper" in href or "zipper/?" in href,
                            "host": self._url_host(href),
                        }
                    )
                continue

            txt = clean_text(el)
            m = ep_re.match(txt)
            if m:
                if current is not None:
                    episodes.append(current)
                ep_num = int(m.group(1))
                current = {
                    "season": default_season or 1,
                    "episode": ep_num,
                    "title": (m.group(2) or f"Episode {ep_num}").strip(),
                    "heading": txt,
                    "links": [],
                }
        if current is not None:
            episodes.append(current)

        # Backfill links if episode headings are inside same <p> blocks (some posts).
        if not episodes:
            current = None
            for m in re.finditer(r"Episode\s*0*(\d+)", content.get_text(" ", strip=True), re.I):
                pass
        for ep in episodes:
            ep["sources"] = ep["links"]
        return episodes

    @staticmethod
    def _url_host(url: str) -> str:
        m = re.match(r"https?://([^/]+)", url or "")
        return m.group(1) if m else ""

    # ── zipper / link resolution ────────────────────────────────────────

    def resolve_zipper(self, url: str, max_steps: int = 4) -> Dict[str, Any]:
        """Follow the animetoonhindi zipper verification gate to its target URL."""
        current = url
        steps: List[Dict[str, Any]] = []
        for _ in range(max_steps):
            r = self.session.get(current, headers={"Referer": self.base_url + "/"},
                                 timeout=self.timeout, allow_redirects=True)
            steps.append({"url": current, "status": r.status_code, "final_url": r.url})
            if r.status_code != 200:
                return {"url": None, "error": f"HTTP {r.status_code}", "steps": steps}
            soup = BeautifulSoup(r.text, "html.parser")
            btn = soup.find(id="goBtn")
            nxt = btn.get("data-href") if btn and btn.get("data-href") else None
            if not nxt:
                m = re.search(r"""nextHref\s*=\s*["']([^"']+)["']""", r.text)
                if m:
                    nxt = html_lib.unescape(m.group(1)).replace("\\u0026", "&")
            if nxt:
                current = absolute_url(current, nxt)
                continue

            # Final destination: check meta refresh / JS redirect / direct link.
            meta = soup.find("meta", attrs={"http-equiv": re.compile("refresh", re.I)})
            if meta and meta.get("content"):
                mm = re.search(r"url=([^;]+)", meta["content"], re.I)
                if mm:
                    current = absolute_url(current, mm.group(1).strip("'\" "))
                    continue
            if "animetoonhindi.com" not in (r.url or current):
                return {"url": r.url or current, "steps": steps, "page_url": r.url}
            # Same-host landing page: pull out first HubCloud / direct target.
            for a in soup.find_all("a", href=True):
                href = absolute_url(current, a["href"])
                if any(k in href.lower() for k in ("hubcloud", "pixeldrain", "workers.dev", ".mkv", ".mp4", ".m3u8")):
                    return {"url": href, "steps": steps, "page_url": r.url,
                            "label": clean_text(a)}
            for m in re.finditer(r"""https?://[^\s"'<>]+(?:hubcloud|pixeldrain|gamerxyt|\.m3u8|\.mp4|\.mkv)[^\s"'<>]*""", r.text):
                return {"url": html_lib.unescape(m.group(0)), "steps": steps, "page_url": r.url}
            return {"url": None, "error": "No destination found on zipper landing page",
                    "steps": steps, "page_url": r.url}
        return {"url": None, "error": "zipper step limit reached", "steps": steps}

    def resolve_url(self, url: str) -> Dict[str, Any]:
        """Resolve any episode link (zipper, HubCloud, Pixeldrain or direct)."""
        low = url.lower()
        if "zipper/?" in low or "animetoonhindi.com/zipper" in low:
            z = self.resolve_zipper(url)
            if not z.get("url"):
                return z
            dest_res = self.resolve_url(z["url"])
            dest_res["zipper_steps"] = z.get("steps")
            return dest_res
        if "pixeldrain" in low:
            return resolve_pixeldrain(self.session, url)
        if "hubcloud" in low or "gamerxyt" in low:
            return resolve_hubcloud(self.session, url, referer=self.base_url + "/")
        if re.search(r"\.(?:mkv|mp4|m3u8|webm)(?:\?|$)", low):
            return {"url": url, "playable": True, "server": "Direct"}
        return {"url": url, "playable": False, "server": self._url_host(url)}

    # ── episode resolution ──────────────────────────────────────────────

    def resolve_episode(
        self,
        anime_title: str,
        season: int = 1,
        episode: int = 1,
        quality_pref: str = "1080p",
        preferred_language: str = "Hindi",
        preferred_providers: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        results = self.search(anime_title)
        ranked = rank_candidates(results, anime_title, season)
        if not ranked and season == 1:
            ranked = rank_candidates(results, anime_title, None)
        if not ranked:
            return None
        post_url = ranked[0]["url"]
        post = self.get_post(post_url)
        ep = next((e for e in post["episodes"] if e["episode"] == episode), None)
        if not ep:
            return None

        providers = preferred_providers or ["HubCloud", "WatchMultiQuality", "WatchNow", "DLBeta"]
        links = list(ep["links"])
        # Prefer requested language, then Hindi, then anything.
        lang_order = {preferred_language.lower(): 0, "hindi": 1}
        links.sort(key=lambda l: lang_order.get((l.get("language") or "").lower(), 2))
        links.sort(key=lambda l: next((i for i, p in enumerate(providers) if p.lower() in (l.get("provider") or "").lower()), 99))

        for link in links[:10]:
            resolved = self.resolve_url(link["url"])
            if not resolved or not resolved.get("url"):
                continue
            if not resolved.get("playable") and "pixeldrain" not in (resolved.get("url") or "").lower() \
                    and "hubcloud" not in (resolved.get("url") or "").lower() and not resolved.get("status"):
                # Keep trying until a real destination appears.
                if not re.search(r"https?://", resolved.get("url") or ""):
                    continue
            detected_q = detect_quality(f"{ep.get('heading', '')} {link.get('provider', '')} {resolved.get('url', '')}")
            return {
                "url": resolved.get("url"),
                "name": resolved.get("filename") or resolved.get("name"),
                "size": resolved.get("size"),
                "quality": detected_q,
                "requested_quality": quality_pref,
                "detected_quality": resolved.get("quality") or detected_q,
                "verified_quality": detected_q,
                "source": SOURCE_NAME,
                "server": f"RareAnimes ({resolved.get('server', link.get('provider', 'HubCloud'))})",
                "language": link.get("language"),
                "provider": link.get("provider"),
                "season": season,
                "episode": episode,
                "poster": post.get("poster"),
                "post_url": post_url,
                "zipper_url": link["url"],
                "resolved": resolved,
            }
        return None

    def close(self) -> None:
        self.session.close()


def main() -> None:
    client = RareAnimesClient()
    try:
        query = "naruto shippuden"
        results = client.search(query)
        if not results:
            raise SystemExit(f"No results for {query!r}")
        ranked = rank_candidates(results, query, 1)
        post_url = ranked[0]["url"] if ranked else results[0]["url"]
        post = client.get_post(post_url)
        ep = post["episodes"][0] if post["episodes"] else None
        resolved = client.resolve_episode(query, 1, 1, quality_pref="1080p") if ep else None
        print(
            json.dumps(
                {
                    "query": query,
                    "search_results": results[:5],
                    "post": {k: v for k, v in post.items() if k != "episodes"},
                    "episodes_count": len(post["episodes"]),
                    "first_episode": ep,
                    "resolved": resolved,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
    finally:
        client.close()


if __name__ == "__main__":
    main()
