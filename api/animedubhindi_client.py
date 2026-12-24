#!/usr/bin/env python3
"""AnimeDubHindi website API client.

Live site: https://www.animedubhindi.link

Reverse-engineered flow:
  * Search: WordPress REST ``GET /wp-json/wp/v2/search?search=<q>&per_page=100``
    (fallback: HTML ``/?s=<q>`` → ``.entry-title a``).
  * Series post: find the ``/episode/...`` directory link (usually on
    ``new.adhlinks.com``).
  * Episode directory: ``details.pro-ep-card`` cards, each with
    ``h4.pro-ep-title`` ("Episode: 001") and one or more
    ``.pro-quality-wrapper`` blocks (``.pro-ep-quality`` + ``.pro-ep-size``)
    containing HubCloud / GDFlix / MEGA / Multi / FileBee buttons.
  * HubCloud drive pages resolve to the direct host URL (Pixeldrain/cloud)
    through the HubCloud generator; Multi ``/re.php?data=...`` is
    base64-encoded destination; MEGA ``/redirect.php?data=...`` 302s out.

Environment override:
    ANIMEDUBHINDI_BASE_URL=https://www.animedubhindi.link
"""

from __future__ import annotations

import base64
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

DEFAULT_BASE_URL = "https://www.animedubhindi.link"
SOURCE_NAME = "AnimeDubHindi"


class AnimeDubHindiClient:
    def __init__(
        self,
        base_url: Optional[str] = None,
        user_agent: Optional[str] = None,
        timeout: float = 30.0,
    ) -> None:
        self.base_url = (
            base_url or config_value("ANIMEDUBHINDI_BASE_URL") or DEFAULT_BASE_URL
        ).rstrip("/")
        self.timeout = timeout
        self.source = SOURCE_NAME
        self.session = make_session(user_agent, timeout)

    # ── search / listing ────────────────────────────────────────────────

    def search(self, query: str) -> List[Dict[str, Any]]:
        q = clean_query(query) or query
        results = self._search_rest(q)
        if not results:
            results = self._search_html(q)
        return results

    def search_titles(self, query: str) -> List[Dict[str, Any]]:
        return self.search(query)

    def _search_rest(self, query: str) -> List[Dict[str, Any]]:
        try:
            r = self.session.get(
                f"{self.base_url}/wp-json/wp/v2/search",
                params={"search": query, "per_page": 100},
                timeout=self.timeout,
            )
            if r.status_code != 200:
                return []
            data = r.json()
            if not isinstance(data, list):
                return []
            out = []
            for item in data:
                title = html_lib.unescape(re.sub(r"<[^>]+>", "", str(item.get("title") or "")))
                url = str(item.get("url") or "")
                if not title or not url:
                    continue
                out.append(
                    {
                        "title": title,
                        "url": url,
                        "poster": "",
                        "id": item.get("id"),
                        "source": SOURCE_NAME,
                    }
                )
            return out
        except Exception:
            return []

    def _search_html(self, query: str) -> List[Dict[str, Any]]:
        try:
            r = self.session.get(f"{self.base_url}/?s={quote_plus(query)}", timeout=self.timeout)
            if r.status_code != 200:
                return []
            soup = BeautifulSoup(r.text, "html.parser")
            out = []
            seen = set()
            for a in soup.select("article h2 a[href], article h3 a[href], .entry-title a[href]"):
                url = absolute_url(self.base_url + "/", a["href"])
                if url in seen:
                    continue
                title = clean_text(a)
                if not title:
                    continue
                seen.add(url)
                art = a.find_parent("article")
                img = art.find("img") if art else None
                poster = (img.get("src") or img.get("data-src") or "") if img else ""
                out.append({"title": title, "url": url, "poster": poster, "source": SOURCE_NAME})
            return out
        except Exception:
            return []

    def get_recent(self, page: int = 1) -> List[Dict[str, Any]]:
        url = f"{self.base_url}/page/{page}/" if page > 1 else self.base_url + "/"
        try:
            r = self.session.get(url, timeout=self.timeout)
            if r.status_code != 200:
                return []
            soup = BeautifulSoup(r.text, "html.parser")
            out, seen = [], set()
            for a in soup.select("article h2 a[href], article h3 a[href], .entry-title a[href]"):
                u = absolute_url(self.base_url + "/", a["href"])
                if u in seen:
                    continue
                title = clean_text(a)
                if not title:
                    continue
                seen.add(u)
                art = a.find_parent("article")
                img = art.find("img") if art else None
                poster = (img.get("src") or img.get("data-src") or "") if img else ""
                out.append({"title": title, "url": u, "poster": poster, "source": SOURCE_NAME})
            return out
        except Exception:
            return []

    # ── post / episode directory ────────────────────────────────────────

    @staticmethod
    def _season_from(text: str) -> Optional[int]:
        m = re.search(r"(?i)\b(?:season|s)\s*0?(\d{1,2})\b", text or "")
        if not m:
            m = re.search(r"(?i)season[\s_-]*0?(\d{1,2})\b", text or "")
        return int(m.group(1)) if m else None

    def get_post(self, url: str) -> Dict[str, Any]:
        page_url = absolute_url(self.base_url + "/", url)
        r = self.session.get(page_url, timeout=self.timeout)
        if r.status_code != 200:
            raise RuntimeError(f"AnimeDubHindi post HTTP {r.status_code}: {page_url}")
        soup = BeautifulSoup(r.text, "html.parser")
        title_el = soup.select_one("h1.entry-title") or soup.find("h1")
        title = clean_text(title_el) or clean_text(soup.title)
        meta_img = soup.find("meta", property="og:image")
        poster = meta_img["content"] if meta_img and meta_img.get("content") else ""
        directory_url = None
        for a in soup.find_all("a", href=True):
            href = absolute_url(page_url, a["href"])
            if "/episode/" in href or "adhlinks" in href:
                directory_url = href
                break
        season = self._season_from(f"{title} {page_url}")
        episodes: List[Dict[str, Any]] = []
        if directory_url:
            episodes = self.get_directory_episodes(directory_url, season)
        return {
            "title": title,
            "url": page_url,
            "poster": poster,
            "season": season,
            "directory_url": directory_url,
            "episodes": episodes,
            "source": SOURCE_NAME,
        }

    def get_episodes(self, url: str) -> List[Dict[str, Any]]:
        return self.get_post(url)["episodes"]

    def get_directory_episodes(self, directory_url: str,
                               default_season: Optional[int] = None) -> List[Dict[str, Any]]:
        try:
            r = self.session.get(directory_url, headers={"Referer": self.base_url + "/"},
                                 timeout=self.timeout)
            if r.status_code != 200:
                return []
            soup = BeautifulSoup(r.text, "html.parser")
            base_url = r.url or directory_url
        except Exception:
            return []

        episodes: List[Dict[str, Any]] = []
        cards = soup.find_all(class_="pro-ep-card")
        if cards:
            for card in cards:
                title_el = card.find(class_="pro-ep-title") or card.find(["h4", "h3", "h2"])
                title_txt = clean_text(title_el)
                m = re.search(r"(?i)(?:Episode|Ep)\s*:?\s*0*(\d+)", title_txt)
                if not m:
                    continue
                ep_num = int(m.group(1))
                qualities = []
                for qw in card.find_all(class_="pro-quality-wrapper"):
                    q_el = qw.find(class_="pro-ep-quality")
                    raw_q = clean_text(q_el)
                    size_el = qw.find(class_="pro-ep-size")
                    size_txt = clean_text(size_el)
                    links = []
                    for a in qw.find_all("a", href=True):
                        href = absolute_url(base_url, a["href"])
                        label = clean_text(a)
                        links.append(
                            {
                                "label": label,
                                "url": href,
                                "host": label or self._host(href),
                            }
                        )
                    qualities.append(
                        {
                            "quality": detect_quality(raw_q),
                            "raw_quality": raw_q,
                            "size": size_txt,
                            "size_mb": parse_size_mb(size_txt),
                            "links": links,
                        }
                    )
                episodes.append(
                    {
                        "season": default_season or 1,
                        "episode": ep_num,
                        "title": title_txt or f"Episode {ep_num}",
                        "qualities": qualities,
                        "links": [l for q in qualities for l in q["links"]],
                    }
                )
            return episodes

        # Fallback: sibling headers (older layout).
        header_re = re.compile(r"(?i)Episode\s*:?\s*0*(\d+)\b")
        current: Optional[Dict[str, Any]] = None
        for h in soup.find_all(["h2", "h3", "h4", "p", "div"]):
            txt = clean_text(h)
            m = header_re.match(txt)
            if m and len(txt) < 60:
                if current:
                    episodes.append(current)
                current = {
                    "season": default_season or 1,
                    "episode": int(m.group(1)),
                    "title": txt,
                    "qualities": [{"quality": "Unknown", "raw_quality": "", "size": "",
                                   "size_mb": None, "links": []}],
                }
                continue
            if current and h.find_all("a", href=True) and len(txt) < 500:
                for a in h.find_all("a", href=True):
                    current["qualities"][0]["links"].append(
                        {
                            "label": clean_text(a),
                            "url": absolute_url(base_url, a["href"]),
                            "host": clean_text(a),
                        }
                    )
        if current:
            episodes.append(current)
        for ep in episodes:
            ep["links"] = [l for q in ep["qualities"] for l in q["links"]]
        return episodes

    @staticmethod
    def _host(url: str) -> str:
        m = re.match(r"https?://([^/]+)", url or "")
        return m.group(1) if m else ""

    # ── link resolution ─────────────────────────────────────────────────

    def resolve_url(self, url: str, referer: Optional[str] = None) -> Dict[str, Any]:
        low = (url or "").lower()
        ref = referer or (self.base_url + "/")
        if "hubcloud" in low or "gamerxyt" in low:
            return resolve_hubcloud(self.session, url, referer=ref)
        if "pixeldrain" in low:
            return resolve_pixeldrain(self.session, url)
        if "re.php" in low:
            r = self.session.get(url, headers={"Referer": ref}, timeout=self.timeout)
            m = re.search(r"""redirectUrl\s*=\s*["']([^"']+)["']""", r.text)
            if m:
                raw = m.group(1).strip()
                raw += "=" * (-len(raw) % 4)
                try:
                    dest = base64.b64decode(raw).decode("utf-8", errors="ignore").strip()
                except Exception:
                    dest = ""
                if dest.startswith("http"):
                    return self.resolve_url(dest, referer=ref)
            return {"url": None, "playable": False, "error": "re.php destination not found"}
        if "redirect.php" in low:
            r = self.session.get(url, headers={"Referer": ref}, allow_redirects=False,
                                 timeout=self.timeout)
            loc = r.headers.get("Location")
            if loc:
                dest = absolute_url(url, loc)
                if "hubcloud" in dest.lower() or "pixeldrain" in dest.lower():
                    return self.resolve_url(dest, referer=ref)
                return {"url": dest, "playable": False, "server": self._host(dest)}
            return {"url": None, "playable": False, "error": "redirect.php had no Location"}
        if re.search(r"\.(?:mkv|mp4|m3u8|webm)(?:\?|$)", low):
            return {"url": url, "playable": True, "server": "Direct"}
        if any(k in low for k in ("gdflix", "gdflink", "filebee", "filepress", "fpgo")):
            return {"url": url, "playable": False, "server": self._host(url)}
        return {"url": url, "playable": False, "server": self._host(url)}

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
            # Try a season-qualified query (some seasons are only shown beyond page 1).
            alt = self.search(f"{anime_title} season {season}")
            ranked = rank_candidates(alt, anime_title, season)
            results = alt or results
        if not ranked:
            return None
        post_url = ranked[0]["url"]
        post = self.get_post(post_url)
        ep = next((e for e in post["episodes"] if e["episode"] == episode), None)
        if not ep:
            return None

        want = detect_quality(quality_pref)
        q_blocks = list(ep.get("qualities") or [])
        q_blocks.sort(key=lambda q: (0 if (want != "Unknown" and q.get("quality") == want) else 1,
                                     -int(q.get("size_mb") or 0)))
        matched_q = next((q for q in q_blocks if want != "Unknown" and q.get("quality") == want), q_blocks[0] if q_blocks else None)
        if not matched_q:
            return None

        link_order = ["HubCloud", "Multi", "GDFlix", "MEGA", "FileBee"]
        links = sorted(
            matched_q.get("links") or [],
            key=lambda l: next((i for i, n in enumerate(link_order) if n.lower() in (l.get("label") or l.get("host") or "").lower()), 99),
        )
        for link in links[:6]:
            resolved = self.resolve_url(link["url"], referer=post.get("directory_url") or post_url)
            if not resolved or not resolved.get("url"):
                continue
            if not resolved.get("playable") and not resolved.get("status") \
                    and "pixeldrain" not in resolved["url"].lower():
                # Keep the first real destination even if it is a file locker page.
                pass
            return {
                "url": resolved["url"],
                "filename": resolved.get("filename") or resolved.get("name"),
                "size": resolved.get("size") or parse_size_mb(matched_q.get("size", "")) and int((parse_size_mb(matched_q.get("size", "")) or 0) * 1024 * 1024),
                "quality": matched_q.get("quality") or "Unknown",
                "requested_quality": quality_pref,
                "detected_quality": matched_q.get("raw_quality") or matched_q.get("quality"),
                "verified_quality": matched_q.get("quality") or "Unknown",
                "size_mb": matched_q.get("size_mb"),
                "source": SOURCE_NAME,
                "server": f"AnimeDubHindi ({resolved.get('server') or link.get('label')})",
                "referer": post_url,
                "poster": post.get("poster"),
                "season": season,
                "episode": episode,
                "post_url": post_url,
                "directory_url": post.get("directory_url"),
                "episode_title": ep.get("title"),
                "host": link.get("label"),
                "raw_url": link["url"],
                "resolved": resolved,
            }
        return None

    def close(self) -> None:
        self.session.close()


def main() -> None:
    client = AnimeDubHindiClient()
    try:
        query = "naruto shippuden"
        results = client.search(query)
        post_url = None
        ranked = rank_candidates(results, query, 1)
        if ranked:
            post_url = ranked[0]["url"]
        post = client.get_post(post_url) if post_url else None
        resolved = client.resolve_episode(query, 1, 1, "1080p") if post else None
        print(
            json.dumps(
                {
                    "query": query,
                    "search_results": results[:5],
                    "selected_post": post_url,
                    "post": {k: v for k, v in (post or {}).items() if k != "episodes"},
                    "episodes_count": len(post["episodes"]) if post else 0,
                    "first_episode": post["episodes"][0] if post and post["episodes"] else None,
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
