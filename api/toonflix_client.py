#!/usr/bin/env python3
"""ToonFlix website API client.

Live site: https://toonflix.in

Reverse-engineered flow:
  * Search/listing: WordPress ``GET /?s=<query>`` → ``<article>`` cards.
  * Season post: anchors to ``drive.toonflix.in/...data=<base64>`` where the
    decoded payload contains ``ep=<N>`` (or ``type=movie``).
  * Drive page: quality cards with
    ``handleLinkClick('<go.php?...>', 'download')`` buttons.
  * go.php: first request exposes ``action=start&token=...``; the start
    request answers 302 with the final stream URL in ``Location``.

The site is fronted by RynGuard (Cloudflare Turnstile) + ``cf_clearance``
and redirects to ``/browser-check/index.html``. If ``CF_BYPASS_URL`` and
``CF_BYPASS_API_KEY`` are configured the client requests cookies from that
external service and retries; otherwise the gated state is reported
clearly (``gated: true`` / ``gate``) instead of fabricated results.

ToonFlix is treated as a 4K-tier source, matching the bot extractor: a
non-4K ``quality_pref`` is skipped unless ``allow_non_4k=True``.

Environment override:
    TOONFLIX_BASE_URL=https://toonflix.in
"""

from __future__ import annotations

import base64
import html as html_lib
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
    detect_gate,
    detect_quality,
    fetch_with_optional_cf_bypass,
    make_session,
    parse_size_mb,
    parse_wordpress_articles,
    query_fallbacks,
    rank_candidates,
)

DEFAULT_BASE_URL = "https://toonflix.in"
SOURCE_NAME = "ToonFlix"


class ToonFlixClient:
    def __init__(
        self,
        base_url: Optional[str] = None,
        user_agent: Optional[str] = None,
        timeout: float = 30.0,
        allow_non_4k: bool = False,
    ) -> None:
        self.base_url = (
            base_url or config_value("TOONFLIX_BASE_URL") or DEFAULT_BASE_URL
        ).rstrip("/")
        self.timeout = timeout
        self.allow_non_4k = allow_non_4k
        self.source = SOURCE_NAME
        self.session = make_session(user_agent, timeout)
        self.last_gate: Optional[Dict[str, Any]] = None

    # ── search / listing ────────────────────────────────────────────────

    def _fetch(self, url: str, headers: Optional[Dict[str, str]] = None) -> Any:
        return fetch_with_optional_cf_bypass(self.session, url, headers=headers, timeout=self.timeout)

    def search(self, query: str) -> List[Dict[str, Any]]:
        self.last_gate = None
        for q in dict.fromkeys([query, clean_query(query) or query]):
            try:
                search_url = f"{self.base_url}/?s={quote_plus(q)}"
                r = self._fetch(search_url)
                gate = detect_gate(r.text)
                if r.status_code != 200 or gate:
                    if gate and not self.last_gate:
                        self.last_gate = {"gate": gate, "gate_url": r.url or search_url}
                    continue
                results = parse_wordpress_articles(
                    r.text, source_name=SOURCE_NAME, base_url=self.base_url + "/",
                    include_source=True,
                )
                if results:
                    self.last_gate = None
                    return results
            except Exception:
                continue
        return []

    def search_titles(self, query: str) -> List[Dict[str, Any]]:
        return self.search(query)

    def get_recent(self, page: int = 1) -> List[Dict[str, Any]]:
        url = f"{self.base_url}/page/{page}/" if page > 1 else self.base_url + "/"
        try:
            r = self._fetch(url)
            if r.status_code != 200 or detect_gate(r.text):
                return []
            return parse_wordpress_articles(
                r.text, source_name=SOURCE_NAME, base_url=self.base_url + "/"
            )
        except Exception:
            return []

    # ── post / drive page ───────────────────────────────────────────────

    @staticmethod
    def decode_drive_payload(href: str) -> Optional[str]:
        if "data=" not in (href or ""):
            return None
        raw = href.split("data=", 1)[1].split("&", 1)[0]
        try:
            padded = raw + "=" * (-len(raw) % 4)
            return base64.b64decode(padded).decode("utf-8", errors="ignore")
        except Exception:
            return None

    def get_post(self, url: str) -> Dict[str, Any]:
        page_url = absolute_url(self.base_url + "/", url)
        r = self._fetch(page_url)
        gate = detect_gate(r.text) if r.status_code == 200 else None
        if gate or r.status_code != 200:
            return {
                "title": "",
                "url": r.url or page_url,
                "poster": "",
                "episodes": [],
                "gate": gate or f"HTTP {r.status_code}",
                "gated": True,
                "source": SOURCE_NAME,
            }
        soup = BeautifulSoup(r.text, "html.parser")
        title_el = soup.find("h1") or soup.find("title")
        title = clean_text(title_el)
        meta = soup.find("meta", property="og:image")
        poster = meta["content"] if meta and meta.get("content") else ""
        tf_poster = soup.find("div", class_="tf-poster")
        if not poster and tf_poster:
            img = tf_poster.find("img")
            if img:
                poster = img.get("src") or img.get("data-src") or ""

        episodes: List[Dict[str, Any]] = []
        seen = set()
        fallback_links: List[str] = []
        for a in soup.find_all("a", href=True):
            href = absolute_url(page_url, a["href"])
            if "drive.toonflix.in" not in href:
                continue
            fallback_links.append(href)
            dec = self.decode_drive_payload(href) or ""
            ep_match = re.search(r"ep=(\d+)", dec)
            if ep_match:
                ep_num = int(ep_match.group(1))
            elif "type=movie" in dec:
                ep_num = 1
            else:
                continue
            if href in seen:
                continue
            seen.add(href)
            episodes.append(
                {
                    "season": 1,
                    "episode": ep_num,
                    "title": f"Episode {ep_num}",
                    "url": href,
                    "decoded_data": dec,
                }
            )
        if not episodes and fallback_links:
            for idx, href in enumerate(dict.fromkeys(fallback_links), 1):
                episodes.append(
                    {
                        "season": 1,
                        "episode": idx,
                        "title": f"Episode {idx}",
                        "url": href,
                        "decoded_data": self.decode_drive_payload(href) or "",
                    }
                )
        episodes.sort(key=lambda e: e["episode"])
        return {
            "title": title,
            "url": page_url,
            "poster": poster,
            "episodes": episodes,
            "gate": None,
            "gated": False,
            "source": SOURCE_NAME,
        }

    def get_episodes(self, url: str) -> List[Dict[str, Any]]:
        return self.get_post(url)["episodes"]

    @staticmethod
    def _detect_card_quality(card: Any) -> str:
        text = clean_text(card).lower()
        classes = card.get("class") or []
        if isinstance(classes, str):
            classes = [classes]
        combined = f"{text} {' '.join(classes).lower()}"
        if any(k in combined for k in ("4k", "2160", "s2160", "uhd")):
            return "4K"
        if "1080" in combined and "hq" in combined and any(k in combined for k in ("x265", "hevc", "10bit", "10-bit")):
            return "1080p HQ x265"
        if "s1080hq" in combined or ("1080" in combined and "hq" in combined):
            return "1080p HQ"
        if "1080" in combined or "s1080" in combined:
            return "1080p"
        if "720" in combined and ("hq" in combined or "10bit" in combined):
            return "720p HQ"
        if "720" in combined or "s720" in combined:
            return "720p"
        if "480" in combined or "s480" in combined:
            return "480p"
        return "auto"

    def get_drive(self, drive_url: str) -> Dict[str, Any]:
        drive_url = absolute_url(self.base_url + "/", drive_url)
        self.session.cookies.set("toon_short_count", "3")
        self.session.cookies.set("tf_sys_pref", "12h")
        r = self._fetch(drive_url)
        gate = detect_gate(r.text) if r.status_code == 200 else None
        if gate or r.status_code != 200:
            return {
                "url": r.url or drive_url,
                "status": r.status_code,
                "gate": gate or f"HTTP {r.status_code}",
                "gated": True,
                "cards": [],
            }
        soup = BeautifulSoup(r.text, "html.parser")
        cards = []
        seen = set()
        for card in soup.find_all(class_=re.compile(r"quality-card|card")):
            m = re.search(r"handleLinkClick\('([^']+)',\s*'download'\)", str(card))
            if not m:
                continue
            rel = html_lib.unescape(m.group(1))
            if rel in seen:
                continue
            seen.add(rel)
            text = clean_text(card)
            cards.append(
                {
                    "quality": self._detect_card_quality(card),
                    "size_mb": parse_size_mb(text),
                    "size_text": text,
                    "go_path": rel,
                }
            )
        return {
            "url": r.url or drive_url,
            "status": r.status_code,
            "gate": None,
            "gated": False,
            "cards": cards,
        }

    def resolve_go(self, drive_url: str, go_path: str) -> Dict[str, Any]:
        go_path = html_lib.unescape(go_path)
        parsed = urlparse(drive_url)
        origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else "https://drive.toonflix.in"
        full_go = urljoin(origin + "/", go_path)
        if "sys=" not in full_go:
            full_go += ("&" if "?" in full_go else "?") + "sys=12h"
        r_go = self.session.get(full_go, headers={"Referer": drive_url}, timeout=self.timeout)
        m = re.search(r"action=start&token=([a-zA-Z0-9]+)", r_go.text)
        if not m:
            return {
                "url": None, "playable": False, "gated": bool(detect_gate(r_go.text)),
                "gate": detect_gate(r_go.text), "gate_url": r_go.url or full_go,
                "go_url": full_go, "error": "go.php token not found",
            }
        token = m.group(1)
        start_url = f"{origin}/go.php?action=start&token={token}"
        r_start = self.session.get(
            start_url, headers={"Referer": full_go}, allow_redirects=False, timeout=self.timeout
        )
        loc = r_start.headers.get("Location")
        if not loc or parsed.netloc in loc:
            return {
                "url": None, "playable": False, "gated": True,
                "gate": "go.php did not redirect to stream",
                "gate_url": full_go, "go_url": full_go,
                "start_url": start_url, "token": token,
                "error": f"start HTTP {r_start.status_code}",
            }
        final_url = absolute_url(full_go, loc)
        return {
            "url": final_url,
            "playable": True,
            "gated": False,
            "go_url": full_go,
            "start_url": start_url,
            "token": token,
            "server": "ToonFlix (direct)",
        }

    # ── quality selection / resolve ─────────────────────────────────────

    @staticmethod
    def _card_score(card: Dict[str, Any], quality_pref: str, allow_non_4k: bool) -> int:
        q = card.get("quality") or "auto"
        want = detect_quality(quality_pref)
        size = card.get("size_mb")
        if want == "4K":
            if q == "4K":
                return 1000
            if q == "1080p HQ x265" and size is not None and 850 <= size <= 2600:
                return 950
            return -1
        if not allow_non_4k:
            return -1
        if want == "Unknown":
            return 100
        if detect_quality(q) == want:
            if q == "1080p HQ x265":
                return 990
            if q == "1080p HQ":
                return 980
            return 900
        return -1

    def resolve_episode(
        self,
        anime_title: str,
        season: int = 1,
        episode: int = 1,
        quality_pref: str = "4K",
    ) -> Optional[Dict[str, Any]]:
        want = detect_quality(quality_pref)
        if quality_pref and want != "4K" and not self.allow_non_4k:
            return None
        cleaned = re.sub(
            r"(?i)\s*(season\s*\d+|hindi|dubbed|multi-audio|tamil|telugu).*$",
            "", anime_title or "",
        ).strip()
        results = self.search(cleaned or anime_title) or self.search(anime_title)
        if not results:
            if self.last_gate:
                return {
                    "url": None, "playable": False, "gated": True,
                    "gate": self.last_gate.get("gate"),
                    "gate_url": self.last_gate.get("gate_url"),
                    "source": SOURCE_NAME, "poster": "",
                    "season": season, "episode": episode,
                    "error": "ToonFlix search is gated by RynGuard/Turnstile",
                }
            return None
        ranked = rank_candidates(results, anime_title, season)
        if not ranked:
            for query in query_fallbacks(cleaned or anime_title, season):
                ranked = rank_candidates(self.search(query), anime_title, season)
                if ranked:
                    break
        if not ranked:
            return None
        target = ranked[0]
        post = self.get_post(target["url"])
        if post.get("gated"):
            return {
                "url": None, "playable": False, "gated": True,
                "gate": post.get("gate"),
                "gate_url": post.get("url") or target["url"],
                "source": SOURCE_NAME, "post_url": target["url"],
                "poster": target.get("poster"),
                "season": season, "episode": episode,
                "error": "ToonFlix is gated by RynGuard/Turnstile",
            }
        drive = next((e for e in post["episodes"] if e["episode"] == episode), None)
        if not drive:
            return None
        drive_info = self.get_drive(drive["url"])
        if drive_info.get("gated"):
            return {
                "url": None, "playable": False, "gated": True,
                "gate": drive_info.get("gate"),
                "gate_url": drive_info.get("url"),
                "source": SOURCE_NAME, "post_url": target["url"],
                "drive_url": drive["url"],
                "poster": post.get("poster") or target.get("poster"),
                "season": season, "episode": episode,
                "error": "ToonFlix drive page is gated",
            }
        scored = []
        for card in drive_info.get("cards") or []:
            sc = self._card_score(card, quality_pref, self.allow_non_4k)
            if sc >= 0:
                scored.append((sc, card))
        if not scored:
            return None
        scored.sort(key=lambda p: p[0], reverse=True)
        chosen = scored[0][1]
        go = self.resolve_go(drive_info["url"], chosen["go_path"])
        if not go.get("url"):
            return {
                "url": None, "playable": False, "gated": bool(go.get("gated")),
                "gate": go.get("gate"), "gate_url": go.get("gate_url"),
                "source": SOURCE_NAME, "post_url": target["url"],
                "drive_url": drive["url"], "go_path": chosen["go_path"],
                "error": go.get("error") or "ToonFlix go.php failed",
                "poster": post.get("poster") or target.get("poster"),
                "season": season, "episode": episode,
            }
        verified = "4K" if want == "4K" else detect_quality(chosen["quality"])
        return {
            "url": go["url"],
            "playable": True,
            "gated": False,
            "quality": verified,
            "requested_quality": quality_pref,
            "detected_quality": chosen["quality"],
            "verified_quality": verified,
            "size_mb": chosen.get("size_mb"),
            "source": SOURCE_NAME,
            "server": "ToonFlix",
            "referer": drive_info["url"],
            "poster": post.get("poster") or target.get("poster"),
            "season": season,
            "episode": episode,
            "post_url": target["url"],
            "drive_url": drive["url"],
            "go_url": go.get("go_url"),
            "start_url": go.get("start_url"),
            "token": go.get("token"),
            "decoded_data": drive.get("decoded_data"),
        }

    def close(self) -> None:
        self.session.close()


def main() -> None:
    client = ToonFlixClient()
    try:
        query = "naruto shippuden"
        results = client.search(query)
        ranked = rank_candidates(results, query, 1)
        post_url = ranked[0]["url"] if ranked else (results[0]["url"] if results else None)
        post = client.get_post(post_url) if post_url else None
        resolved = client.resolve_episode(query, 1, 1, "4K") if post and not post.get("gated") else None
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
