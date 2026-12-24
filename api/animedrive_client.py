#!/usr/bin/env python3
"""AnimeDrive website API client.

Live site: https://animedrive.in

Reverse-engineered flow:
  * Search/listing: WordPress ``GET /?s=<query>`` → ``<article>`` cards.
  * Post page: contains a ``link.animedrive.in/...`` link page.
  * Link page: ``.adc-ep`` cards hold ``Episode N`` headers and download
    buttons ``/dl/<reversed-base64-url>``; the decoded URL is a file host
    (HubCloud, GDFlix, direct media, ...).
  * HubCloud URLs resolve through the generator to direct host URLs.

``link.animedrive.in`` is protected by Cloudflare and may return a 403
"Just a moment..." challenge. When ``CF_BYPASS_URL`` and
``CF_BYPASS_API_KEY`` are configured the client asks that external service
for clearance and retries; otherwise it clearly reports the gated state
(``gated: true`` / ``gate``).

AnimeDrive is treated as a 4K-tier source, matching the bot extractor: a
non-4K ``quality_pref`` is skipped unless ``allow_non_4k=True``.

Environment override:
    ANIMEDRIVE_BASE_URL=https://animedrive.in
"""

from __future__ import annotations

import base64
import json
import re
from typing import Any, Dict, List, Optional
from urllib.parse import quote_plus, urljoin, urlparse

from bs4 import BeautifulSoup

from ._web_common import (
    absolute_url,
    clean_query,
    clean_text,
    config_value,
    decode_reversed_base64_href,
    detect_gate,
    detect_quality,
    fetch_with_optional_cf_bypass,
    make_session,
    parse_size_mb,
    parse_wordpress_articles,
    query_fallbacks,
    rank_candidates,
    resolve_hubcloud,
)

DEFAULT_BASE_URL = "https://animedrive.in"
SOURCE_NAME = "AnimeDrive"


class AnimeDriveClient:
    def __init__(
        self,
        base_url: Optional[str] = None,
        user_agent: Optional[str] = None,
        timeout: float = 30.0,
        allow_non_4k: bool = False,
    ) -> None:
        self.base_url = (
            base_url or config_value("ANIMEDRIVE_BASE_URL") or DEFAULT_BASE_URL
        ).rstrip("/")
        self.timeout = timeout
        self.allow_non_4k = allow_non_4k
        self.source = SOURCE_NAME
        self.session = make_session(user_agent, timeout)

    # ── search / listing ────────────────────────────────────────────────

    def search(self, query: str) -> List[Dict[str, Any]]:
        q = clean_query(query) or query
        attempts = [query, q]
        if ":" in q:
            attempts.append(q.split(":", 1)[0].strip())
        for attempt in dict.fromkeys(a for a in attempts if a):
            try:
                r = self.session.get(
                    f"{self.base_url}/?s={quote_plus(attempt)}", timeout=self.timeout
                )
                if r.status_code != 200:
                    continue
                results = parse_wordpress_articles(
                    r.text, source_name=SOURCE_NAME, base_url=self.base_url + "/"
                )
                if results:
                    return results
            except Exception:
                continue
        return []

    def search_titles(self, query: str) -> List[Dict[str, Any]]:
        return self.search(query)

    def get_recent(self, page: int = 1) -> List[Dict[str, Any]]:
        url = f"{self.base_url}/page/{page}/" if page > 1 else self.base_url + "/"
        try:
            r = self.session.get(url, timeout=self.timeout)
            if r.status_code != 200:
                return []
            return parse_wordpress_articles(
                r.text, source_name=SOURCE_NAME, base_url=self.base_url + "/"
            )
        except Exception:
            return []

    # ── post / link page ────────────────────────────────────────────────

    def get_post(self, url: str) -> Dict[str, Any]:
        page_url = absolute_url(self.base_url + "/", url)
        r = fetch_with_optional_cf_bypass(self.session, page_url, timeout=self.timeout)
        if r.status_code != 200:
            raise RuntimeError(f"AnimeDrive post HTTP {r.status_code}: {page_url}")
        gate = detect_gate(r.text)
        soup = BeautifulSoup(r.text, "html.parser")
        title_el = soup.find("h1") or soup.find("title")
        title = clean_text(title_el)
        meta = soup.find("meta", property="og:image")
        poster = meta["content"] if meta and meta.get("content") else ""
        link_page = None
        for a in soup.find_all("a", href=True):
            href = absolute_url(page_url, a["href"])
            if re.search(r"link\.animedrive\.[a-z]+", href):
                link_page = href
                break
        return {
            "title": title,
            "url": page_url,
            "poster": poster,
            "link_page": link_page,
            "gate": gate,
            "source": SOURCE_NAME,
        }

    @staticmethod
    def _detect_button_quality(anchor: Any, href: str) -> str:
        txt = clean_text(anchor).lower()
        if "?" in href:
            try:
                from urllib.parse import parse_qs
                qs = parse_qs(urlparse(href).query)
                txt += " " + qs.get("q", [""])[0].lower()
            except Exception:
                pass
        if any(k in txt for k in ("4k", "2160", "uhd")):
            return "4K"
        enhanced = any(k in txt for k in ("hq", "x265", "hevc", "10bit", "10-bit", "10 bit"))
        if "1080" in txt and enhanced:
            return "1080p HQ x265"
        if "1080" in txt and "hq" in txt:
            return "1080p HQ"
        if "1080" in txt:
            return "1080p"
        if "720" in txt and any(k in txt for k in ("hq", "x265", "10bit", "10-bit")):
            return "720p HQ"
        if "720" in txt:
            return "720p"
        if "480" in txt:
            return "480p"
        if "360" in txt:
            return "360p"
        parent = anchor.find_parent(["p", "div", "li", "tr", "h2", "h3", "h4"]) if hasattr(anchor, "find_parent") else None
        parent_txt = clean_text(parent).lower() if parent else ""
        if any(k in parent_txt for k in ("4k", "2160", "uhd")):
            return "4K"
        if "1080" in parent_txt and "hq" in parent_txt:
            return "1080p HQ"
        if "1080" in parent_txt:
            return "1080p"
        if "720" in parent_txt:
            return "720p"
        if "480" in parent_txt:
            return "480p"
        return "auto"

    def parse_link_html(self, html_text: str, page_url: str) -> List[Dict[str, Any]]:
        soup = BeautifulSoup(html_text, "html.parser")
        episodes: List[Dict[str, Any]] = []
        cards = soup.find_all(class_=re.compile(r"\badc-ep\b"))
        for card in cards:
            classes = card.get("class") or []
            if isinstance(classes, str):
                classes = [classes]
            if any("zip" in c.lower() for c in classes):
                continue
            hdr = card.find(class_=re.compile(r"adc-hdr|title|header")) or card
            m = re.search(r"\b(?:EP|Episode)\s*0*(\d+)\b", clean_text(hdr), re.I)
            if not m:
                continue
            ep_num = int(m.group(1))
            links = []
            for a in card.find_all("a", href=True):
                href = absolute_url(page_url, a["href"])
                if "/dl/" not in href and not decode_reversed_base64_href(href):
                    continue
                dest = decode_reversed_base64_href(href) or href
                links.append(
                    {
                        "url": href,
                        "destination": dest,
                        "quality": self._detect_button_quality(a, href),
                        "raw_quality": clean_text(a),
                        "size_mb": parse_size_mb(clean_text(a) or clean_text(card)),
                        "label": clean_text(a),
                    }
                )
            episodes.append(
                {
                    "season": 1,
                    "episode": ep_num,
                    "title": f"Episode {ep_num}",
                    "links": links,
                }
            )
        if not episodes:
            # Fallback for pages with /dl/ buttons but no adc-ep cards.
            for a in soup.find_all("a", href=True):
                href = absolute_url(page_url, a["href"])
                if "/dl/" not in href:
                    continue
                parent = a.find_parent(["p", "div", "li", "tr"])
                txt = clean_text(parent) if parent else clean_text(a)
                m = re.search(r"\b(?:EP|Episode)\s*0*(\d+)\b", txt, re.I)
                if not m:
                    continue
                dest = decode_reversed_base64_href(href) or href
                ep_num = int(m.group(1))
                found = next((e for e in episodes if e["episode"] == ep_num), None)
                if not found:
                    found = {"season": 1, "episode": ep_num, "title": f"Episode {ep_num}", "links": []}
                    episodes.append(found)
                found["links"].append(
                    {
                        "url": href,
                        "destination": dest,
                        "quality": self._detect_button_quality(a, href),
                        "raw_quality": clean_text(a),
                        "size_mb": parse_size_mb(clean_text(a)),
                        "label": clean_text(a),
                    }
                )
        episodes.sort(key=lambda e: e["episode"])
        for ep in episodes:
            ep["links"] = sorted(ep["links"], key=lambda l: self._quality_score(l, "4K"), reverse=True)
        return episodes

    def get_link_page(self, url: str, referer: str = "") -> Dict[str, Any]:
        page_url = absolute_url(self.base_url + "/", url)
        r = fetch_with_optional_cf_bypass(
            self.session, page_url,
            headers={"Referer": referer} if referer else None,
            timeout=self.timeout,
        )
        gate = detect_gate(r.text) if r.status_code != 200 or "just a moment" in r.text.lower() else None
        if gate:
            return {
                "url": r.url or page_url,
                "status": r.status_code,
                "gate": gate,
                "gated": True,
                "episodes": [],
            }
        if r.status_code != 200:
            raise RuntimeError(f"AnimeDrive link page HTTP {r.status_code}: {page_url}")
        return {
            "url": r.url or page_url,
            "status": r.status_code,
            "gate": None,
            "gated": False,
            "episodes": self.parse_link_html(r.text, r.url or page_url),
        }

    def get_episodes(self, url: str) -> List[Dict[str, Any]]:
        post = self.get_post(url)
        if not post.get("link_page"):
            return []
        return self.get_link_page(post["link_page"], referer=post["url"])["episodes"]

    # ── quality scoring / resolve ───────────────────────────────────────

    @staticmethod
    def _quality_score(link: Dict[str, Any], quality_pref: str) -> int:
        q = link.get("quality") or "Unknown"
        dest = (link.get("destination") or "").lower()
        hub_bonus = 20 if "hubcloud" in dest else 0
        if q == "4K":
            return 1000 + hub_bonus
        if q in ("1080p HQ x265", "1080p HQ"):
            return 950 + hub_bonus
        if q == "1080p":
            return 940 + hub_bonus
        if q == "720p HQ" or q == "720p":
            return 700 + hub_bonus
        if q == "480p":
            return 500 + hub_bonus
        return 100 + hub_bonus

    def resolve_url(self, destination: str, referer: str = "") -> Dict[str, Any]:
        low = (destination or "").lower()
        if "hubcloud" in low or "gamerxyt" in low:
            return resolve_hubcloud(self.session, destination, referer=referer)
        if re.search(r"\.(?:mkv|mp4|m3u8|webm)(?:\?|$)", low) \
                or any(k in low for k in ("workers.dev", "cloudflarestorage", "storage.googleapis",
                                          ".r2.dev/", "googleusercontent")):
            return {"url": destination, "playable": True, "server": self._host(destination)}
        if "pixeldrain" in low:
            from ._web_common import resolve_pixeldrain
            return resolve_pixeldrain(self.session, destination)
        return {"url": destination, "playable": False, "server": self._host(destination)}

    @staticmethod
    def _host(url: str) -> str:
        m = re.match(r"https?://([^/]+)", url or "")
        return m.group(1) if m else ""

    def resolve_episode(
        self,
        anime_title: str,
        season: int = 1,
        episode: int = 1,
        quality_pref: str = "4K",
    ) -> Optional[Dict[str, Any]]:
        is_4k = detect_quality(quality_pref) == "4K"
        if quality_pref and not is_4k and not self.allow_non_4k:
            return None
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
        post = self.get_post(target["url"])
        link_page = post.get("link_page")
        if not link_page:
            return None
        info = self.get_link_page(link_page, referer=post["url"])
        if info.get("gated"):
            return {
                "url": None,
                "playable": False,
                "gated": True,
                "gate": info.get("gate"),
                "gate_url": info.get("url") or link_page,
                "status": info.get("status"),
                "source": SOURCE_NAME,
                "post_url": post["url"],
                "link_page": link_page,
                "poster": post.get("poster") or target.get("poster"),
                "season": season,
                "episode": episode,
                "error": "AnimeDrive link page is gated (configure CF_BYPASS_URL/CF_BYPASS_API_KEY to solve)",
            }

        ep = next((e for e in info["episodes"] if e["episode"] == episode), None)
        if not ep:
            return None
        want = detect_quality(quality_pref) if self.allow_non_4k else "4K"
        candidates = []
        for link in ep["links"]:
            q = link.get("quality") or "auto"
            if want == "4K":
                if is_4k and q not in ("4K", "1080p HQ x265", "1080p HQ", "1080p"):
                    continue
            elif want != "Unknown" and detect_quality(q) != want:
                continue
            candidates.append(link)
        candidates.sort(key=lambda l: self._quality_score(l, quality_pref), reverse=True)

        for link in candidates:
            dest = link.get("destination") or ""
            if not dest.startswith("http"):
                continue
            resolved = self.resolve_url(dest, referer=info["url"])
            if not resolved.get("url"):
                continue
            q_label = link.get("quality") or "Unknown"
            return {
                "url": resolved["url"],
                "filename": resolved.get("filename") or resolved.get("name"),
                "size": resolved.get("size"),
                "playable": bool(resolved.get("playable")),
                "quality": "4K" if is_4k else detect_quality(q_label),
                "requested_quality": quality_pref,
                "detected_quality": q_label,
                "verified_quality": "4K" if is_4k else detect_quality(q_label),
                "size_mb": link.get("size_mb") or parse_size_mb(str(resolved.get("size") or "")),
                "source": SOURCE_NAME,
                "server": f"AnimeDrive ({resolved.get('server') or 'HubCloud'})",
                "host": self._host(dest),
                "referer": info["url"],
                "poster": post.get("poster") or target.get("poster"),
                "season": season,
                "episode": episode,
                "post_url": post["url"],
                "link_page": link_page,
                "raw_url": link["url"],
                "decoded_url": dest,
                "resolved": resolved,
            }
        return None

    def close(self) -> None:
        self.session.close()


def main() -> None:
    client = AnimeDriveClient()
    try:
        query = "naruto shippuden"
        results = client.search(query)
        ranked = rank_candidates(results, query, 1)
        post_url = ranked[0]["url"] if ranked else (results[0]["url"] if results else None)
        post = client.get_post(post_url) if post_url else None
        resolved = client.resolve_episode(query, 1, 1, "4K") if post else None
        print(json.dumps({
            "query": query,
            "search_results": results[:5],
            "selected_post": post_url,
            "post": post,
            "resolved": resolved,
        }, indent=2, ensure_ascii=False))
    finally:
        client.close()


if __name__ == "__main__":
    main()
