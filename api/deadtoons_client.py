#!/usr/bin/env python3
"""DeadToons website API client.

Live site: https://deadtoons.sbs
Public API: https://api.deadbase.host/api/v1/public

Reverse-engineered flow:
  * Search: HTML ``GET /search?q=<query>`` → ``h2/h3 a[href]`` ``/posts/...``.
  * Post page: links to ``/episode/<slug>/<season>x<episode>`` reveal the
    public API anime slug.
  * Episode API: ``GET /anime/<slug>/season/<season>/episode/<episode>``
    returns ``links[]`` with ``quality``, ``size`` and ``servers[]`` carrying
    a ``link_server_id``.
  * Unlock: ``POST /unlock/<id>/start {"shortener_id": 7}`` → own-shortener
    ``POST /own-shortener/gate/<token>`` → wait timer → ``POST .../continue``
    → ``POST /unlock/callback/<token>`` → ``{"url": "https://hubcloud..."}``.
  * HubCloud drive pages resolve through the generator to direct host URLs.

Environment overrides:
    DEADTOONS_BASE_URL=https://deadtoons.sbs
    DEADTOONS_API_BASE_URL=https://api.deadbase.host/api/v1/public
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Dict, List, Optional
from urllib.parse import quote_plus, urljoin, urlparse

from bs4 import BeautifulSoup

from ._web_common import (
    absolute_url,
    clean_query,
    clean_text,
    config_value,
    detect_quality,
    make_session,
    parse_size_mb,
    query_fallbacks,
    rank_candidates,
    resolve_hubcloud,
    resolve_pixeldrain,
)

DEFAULT_BASE_URL = "https://deadtoons.sbs"
DEFAULT_API_BASE_URL = "https://api.deadbase.host/api/v1/public"
SOURCE_NAME = "DeadToons"


class DeadToonsClient:
    def __init__(
        self,
        base_url: Optional[str] = None,
        api_base_url: Optional[str] = None,
        user_agent: Optional[str] = None,
        timeout: float = 30.0,
    ) -> None:
        self.base_url = (
            base_url or config_value("DEADTOONS_BASE_URL") or DEFAULT_BASE_URL
        ).rstrip("/")
        self.api_base_url = (
            api_base_url or config_value("DEADTOONS_API_BASE_URL") or DEFAULT_API_BASE_URL
        ).rstrip("/")
        self.timeout = timeout
        self.source = SOURCE_NAME
        self.session = make_session(user_agent, timeout)

    # ── search / listing ────────────────────────────────────────────────

    def search(self, query: str) -> List[Dict[str, Any]]:
        q = clean_query(query) or query
        for attempt in dict.fromkeys([q, query]):
            results = self._search_once(attempt)
            if results:
                return results
        return []

    def search_titles(self, query: str) -> List[Dict[str, Any]]:
        return self.search(query)

    def _search_once(self, query: str) -> List[Dict[str, Any]]:
        try:
            r = self.session.get(
                f"{self.base_url}/search", params={"q": query}, timeout=self.timeout
            )
            if r.status_code != 200:
                return []
            soup = BeautifulSoup(r.text, "html.parser")
        except Exception:
            return []

        results: List[Dict[str, Any]] = []
        seen: set[str] = set()
        heading_anchors = soup.select("h2 a[href], h3 a[href]")
        anchors = heading_anchors or soup.find_all("a", href=True)
        for a in anchors:
            href = a.get("href", "")
            if "/posts/" not in href:
                continue
            url = absolute_url(self.base_url + "/", href)
            if url in seen:
                continue
            title = clean_text(a)
            if not title or len(title) < 3 or title.lower() in ("completed", "ongoing", "movie"):
                continue
            if not heading_anchors and (
                len(title) < 12
                or re.match(r"(?i)^(completed|ongoing|movie|episode|sub|dub|hd|4k)\b", title)
            ):
                continue
            seen.add(url)
            img = a.find("img") or (a.parent.find("img") if a.parent else None)
            if not img:
                card = a.find_parent(["li", "article"])
                img = card.find("img") if card else None
            poster = ""
            if img:
                poster = img.get("src") or img.get("data-src") or ""
            results.append(
                {"title": title, "url": url, "poster": poster, "source": SOURCE_NAME}
            )
        return results

    def get_recent(self, page: int = 1) -> List[Dict[str, Any]]:
        url = f"{self.base_url}/?page={page}" if page > 1 else self.base_url + "/"
        try:
            r = self.session.get(url, timeout=self.timeout)
            if r.status_code != 200:
                return []
            soup = BeautifulSoup(r.text, "html.parser")
        except Exception:
            return []
        out: List[Dict[str, Any]] = []
        seen: set[str] = set()
        for li in soup.select("li"):
            h = li.select_one("h2 a[href], h3 a[href]")
            if not h:
                continue
            href = h.get("href", "")
            if "/posts/" not in href:
                continue
            u = absolute_url(self.base_url + "/", href)
            if u in seen:
                continue
            title = clean_text(h)
            if not title or len(title) < 3:
                continue
            seen.add(u)
            img = li.find("img")
            poster = (img.get("src") or img.get("data-src") or "") if img else ""
            out.append({"title": title, "url": u, "poster": poster, "source": SOURCE_NAME})
        return out

    # ── post / episode API ──────────────────────────────────────────────

    def get_post(self, url: str) -> Dict[str, Any]:
        page_url = absolute_url(self.base_url + "/", url)
        r = self.session.get(page_url, timeout=self.timeout)
        if r.status_code != 200:
            raise RuntimeError(f"DeadToons post HTTP {r.status_code}: {page_url}")
        soup = BeautifulSoup(r.text, "html.parser")
        title_el = soup.find("h1") or soup.find("title")
        title = clean_text(title_el)
        meta = soup.find("meta", property="og:image")
        poster = meta["content"] if meta and meta.get("content") else ""
        slug = None
        episodes: List[Dict[str, Any]] = []
        seen = set()
        for a in soup.find_all("a", href=True):
            href = absolute_url(page_url, a["href"])
            m = re.search(r"/episode/([^/?#]+)/(\d+)x0*(\d+)", href, re.I)
            if not m:
                continue
            slug = m.group(1)
            s_num, e_num = int(m.group(2)), int(m.group(3))
            key = (s_num, e_num)
            if key in seen:
                continue
            seen.add(key)
            episodes.append(
                {
                    "season": s_num,
                    "episode": e_num,
                    "title": clean_text(a) or f"Episode {e_num}",
                    "url": href,
                }
            )
        episodes.sort(key=lambda e: (e["season"], e["episode"]))
        return {
            "title": title,
            "url": page_url,
            "poster": poster,
            "slug": slug,
            "episodes": episodes,
            "source": SOURCE_NAME,
        }

    def get_episodes(self, url: str) -> List[Dict[str, Any]]:
        return self.get_post(url)["episodes"]

    @staticmethod
    def _slug_from_url(url: str) -> Optional[str]:
        m = re.search(r"/episode/([^/?#]+)", url or "")
        if m:
            return m.group(1)
        m = re.search(r"/movie/([^/?#]+)", url or "")
        return m.group(1) if m else None

    def search_anime_slug(self, name: str) -> Optional[str]:
        try:
            r = self.session.get(
                f"{self.api_base_url}/anime/search",
                params={"q": name},
                timeout=self.timeout,
            )
            if r.status_code != 200:
                return None
            items = r.json()
            if not isinstance(items, list):
                return None
            ranked = rank_candidates(
                [{"title": str(it.get("anime_name") or ""), "url": str(it.get("slug") or ""), "slug": it.get("slug")}
                 for it in items if isinstance(it, dict)],
                name,
                None,
            )
            if ranked:
                return ranked[0].get("slug")
        except Exception:
            pass
        return None

    def get_episode_api(self, slug: str, season: int = 1, episode: int = 1) -> Optional[Dict[str, Any]]:
        try:
            r = self.session.get(
                f"{self.api_base_url}/anime/{slug}/season/{season}/episode/{episode}",
                timeout=self.timeout,
            )
            if r.status_code != 200:
                return None
            data = r.json()
            return data if isinstance(data, dict) and data.get("links") else None
        except Exception:
            return None

    # ── quality selection ───────────────────────────────────────────────

    @staticmethod
    def _is_720p_x265_10bit(raw_q: str) -> bool:
        s = re.sub(r"[\s_\-.]+", "", raw_q or "").lower()
        return "720" in s and ("x265" in s or "hevc" in s) and "10bit" in s

    @staticmethod
    def _is_720p_x265(raw_q: str) -> bool:
        s = re.sub(r"[\s_\-.]+", "", raw_q or "").lower()
        return "720" in s and ("x265" in s or "hevc" in s)

    @staticmethod
    def _size_mb_for(value: Any) -> Optional[float]:
        if isinstance(value, (int, float)):
            num = float(value)
            return round(num / (1024 * 1024), 1) if num > 100_000 else num
        return parse_size_mb(str(value or ""))

    @classmethod
    def _is_4k_satisfying(cls, raw_q: str, size: Any = None) -> bool:
        low = (raw_q or "").lower()
        if any(k in low for k in ("4k", "2160", "uhd")):
            return True
        mb = cls._size_mb_for(size)
        enhanced = any(k in low for k in ("hq", "hevc", "x265", "10bit", "10-bit"))
        return "1080" in low and enhanced and mb is not None and 850 <= mb <= 2600

    @classmethod
    def select_quality_link(cls, links: List[Dict[str, Any]], quality_pref: str) -> Optional[Dict[str, Any]]:
        want = detect_quality(quality_pref)
        if want == "Unknown":
            want = (quality_pref or "").strip().lower()

        if want == "720p":
            for pred in (cls._is_720p_x265_10bit, cls._is_720p_x265):
                for link in links:
                    if pred(link.get("quality", "")):
                        return link
            for link in links:
                if "720" in (link.get("quality") or "").lower():
                    return link

        if want == "4K":
            # Prefer an explicit 4K/2160p link before a size-enhanced 1080p.
            for link in links:
                low = (link.get("quality") or "").lower()
                if any(k in low for k in ("4k", "2160", "uhd")):
                    return link
            for link in links:
                if cls._is_4k_satisfying(link.get("quality", ""), link.get("size")):
                    return link
            return None

        scored = []
        for link in links:
            raw = link.get("quality", "")
            if detect_quality(raw) != want:
                continue
            low = raw.lower()
            score = 100
            if "x265" in low or "hevc" in low:
                score += 20
            if "10bit" in low or "10-bit" in low:
                score += 20
            scored.append((score, link))
        if scored:
            scored.sort(key=lambda p: p[0], reverse=True)
            return scored[0][1]
        return links[0] if links and want not in ("4K",) else None

    # ── unlock flow ─────────────────────────────────────────────────────

    def _unlock_own_shortener(self, token: str) -> Optional[str]:
        try:
            gate_url = f"{self.api_base_url}/own-shortener/gate/{token}"
            g = self.session.post(gate_url, timeout=self.timeout)
            if g.status_code != 200:
                return None
            data = g.json() or {}
            for _ in range(4):
                if data.get("done"):
                    break
                wait = int(data.get("remaining_seconds") or data.get("wait_seconds") or 15)
                time.sleep(max(1, min(wait, 30)) + 1)
                c = self.session.post(f"{gate_url}/continue", timeout=self.timeout)
                if c.status_code != 200:
                    return None
                data = c.json() or {}
            cont = data.get("continue_url")
            return str(cont) if cont else None
        except Exception:
            return None

    def unlock_server(self, link_server_id: int, shortener_id: int = 7) -> Optional[str]:
        """Unlock one API server mirror and return its raw destination URL."""
        try:
            check = self.session.get(
                f"{self.api_base_url}/unlock/{link_server_id}", timeout=self.timeout
            )
            if check.status_code == 200:
                udata = check.json() or {}
                if udata.get("unlocked"):
                    claim = self.session.post(
                        f"{self.api_base_url}/unlock/{link_server_id}/claim",
                        timeout=self.timeout,
                    )
                    if claim.status_code == 200:
                        url = (claim.json() or {}).get("url")
                        if url:
                            return str(url)

            st = self.session.post(
                f"{self.api_base_url}/unlock/{link_server_id}/start",
                json={"shortener_id": shortener_id},
                timeout=self.timeout,
            )
            if st.status_code != 200:
                return None
            redirect_url = (st.json() or {}).get("redirect_url")
            if not redirect_url:
                return None
            token = urlparse(redirect_url).path.strip("/").split("/")[-1]
            callback_url = self._unlock_own_shortener(token)
            if not callback_url:
                return None
            cb_token = urlparse(callback_url).path.strip("/").split("/")[-1]
            cb = self.session.post(
                f"{self.api_base_url}/unlock/callback/{cb_token}", timeout=self.timeout
            )
            if cb.status_code != 200:
                return None
            url = (cb.json() or {}).get("url")
            return str(url) if url else None
        except Exception:
            return None

    def resolve_url(self, url: str, referer: Optional[str] = None) -> Dict[str, Any]:
        low = (url or "").lower()
        ref = referer or (self.base_url + "/")
        if "hubcloud" in low or "gamerxyt" in low:
            return resolve_hubcloud(self.session, url, referer=ref)
        if "pixeldrain" in low:
            return resolve_pixeldrain(self.session, url)
        if re.search(r"\.(?:mkv|mp4|m3u8|webm)(?:\?|$)", low):
            return {"url": url, "playable": True, "server": "Direct"}
        return {"url": url, "playable": False, "server": self._host(url)}

    @staticmethod
    def _host(url: str) -> str:
        m = re.match(r"https?://([^/]+)", url or "")
        return m.group(1) if m else ""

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

        for target in ranked[:5]:
            post_url = target["url"]
            post: Dict[str, Any] = {}
            try:
                post = self.get_post(post_url)
            except Exception:
                post = {"url": post_url, "poster": target.get("poster")}
            slug = post.get("slug") or self._slug_from_url(post_url)
            if not slug:
                slug = self.search_anime_slug(anime_title)
            if not slug:
                continue
            data = self.get_episode_api(slug, season, episode)
            if not data:
                continue
            links = data.get("links") or []
            chosen = self.select_quality_link(links, quality_pref)
            if not chosen:
                continue

            servers = [s for s in (chosen.get("servers") or [])
                       if (s.get("name") or "").lower() != "telegram"]
            order = {"hubcloud": 0, "pixeldrain": 1, "filepress": 2, "gdflix": 3}
            servers.sort(key=lambda s: next(
                (v for k, v in order.items() if k in (s.get("name") or "").lower()), 9))
            raw_q = chosen.get("quality", "")
            for srv in servers:
                lsid = srv.get("link_server_id")
                if not lsid:
                    continue
                unlocked = self.unlock_server(int(lsid))
                if not unlocked:
                    continue
                resolved = self.resolve_url(unlocked, referer=post_url)
                final_url = resolved.get("url") or unlocked
                poster = post.get("poster") or target.get("poster")
                if not poster and isinstance(data.get("img"), dict):
                    poster = data["img"].get("high") or data["img"].get("mid")
                q_name = detect_quality(raw_q)
                return {
                    "url": final_url,
                    "filename": resolved.get("filename") or resolved.get("name"),
                    "size": resolved.get("size"),
                    "quality": q_name,
                    "requested_quality": quality_pref,
                    "detected_quality": raw_q or q_name,
                    "verified_quality": q_name,
                    "size_mb": self._size_mb_for(chosen.get("size")),
                    "source": SOURCE_NAME,
                    "server": f"DeadToons ({srv.get('name', 'Cloud')})",
                    "referer": post_url,
                    "poster": poster,
                    "season": season,
                    "episode": episode,
                    "episode_title": data.get("episode_name"),
                    "post_url": post_url,
                    "slug": slug,
                    "raw_url": unlocked,
                    "resolved": resolved,
                }
        return None

    def close(self) -> None:
        self.session.close()


def main() -> None:
    client = DeadToonsClient()
    try:
        query = "naruto shippuden"
        results = client.search(query)
        ranked = rank_candidates(results, query, 1)
        post_url = ranked[0]["url"] if ranked else (results[0]["url"] if results else None)
        post = client.get_post(post_url) if post_url else None
        resolved = client.resolve_episode(query, 1, 1, "1080p") if post else None
        print(json.dumps({
            "query": query,
            "search_results": results[:5],
            "selected_post": post_url,
            "post": {k: v for k, v in (post or {}).items() if k != "episodes"},
            "episodes_count": len(post["episodes"]) if post else 0,
            "resolved": resolved,
        }, indent=2, ensure_ascii=False))
    finally:
        client.close()


if __name__ == "__main__":
    main()
