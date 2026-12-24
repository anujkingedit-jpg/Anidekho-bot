#!/usr/bin/env python3
"""4KHDHub (anime-only) website API client.

Reverse-engineered from the live site (https://4khdhub.lol) with
``reverse-api-engineer``.  The site is a general release index; this client
consumes **only** its anime section and filters out Hollywood/Bollywood/
K-Drama tiles even when they appear in search results.

Flow:
  1. ``GET /?s=<query>`` → ``.movie-card`` tiles (title, href, poster, format tags)
  2. ``GET <series-url>`` → ``.episode-download-item`` entries, each with
     filename (``SxxEyy`` + resolution + size), badges and two obfuscated
     mediator links (HubCloud + HubDrive).
  3. Follow a ``greenmotors.club/?id=...`` mediator (base64 → base64 → rot13 →
     base64 → JSON) to a HubCloud/HubDrive drive page.
  4. HubCloud → ``hubcloud.php``/``gamerxyt`` generator page → direct
     Pixeldrain/cloud URL.  HubDrive → its ajax endpoint or embedded HubCloud
     link.

Environment override:
    FOURKHDHUB_BASE_URL=https://4khdhub.lol
"""

from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional
from urllib.parse import quote_plus

from bs4 import BeautifulSoup

from ._web_common import (
    absolute_url,
    clean_query,
    clean_text,
    config_value,
    decode_mediator_payload,
    detect_quality,
    make_session,
    parse_size_mb,
    rank_candidates,
    resolve_hubcloud,
    resolve_pixeldrain,
    select_by_quality,
)

DEFAULT_BASE_URL = "https://4khdhub.lol"
ANIME_PATH = "/category/anime/"
SOURCE_NAME = "4KHDHub"

_ANIME_TAGS = {"anime", "animation"}
_NON_ANIME_TAGS = {
    "hollywood", "bollywood", "k-drama", "kdrama", "korean drama",
    "hindi dubbed movie", "tamil", "telugu", "punjabi",
}
_EP_RE = re.compile(r"(?i)\bS(\d{1,2})E(\d{1,3})\b")
_QUALITY_RE = re.compile(r"(?i)\b(2160p?|1440p?|1080p|720p|480p|4k|uhd)\b")
_PACK_RE = re.compile(r"(?i)(?:season[\s._-]*pack|\bbatch\b|\bcomplete\s+season\b|\ball\s+episodes?\b|\.(?:zip|rar|7z)(?:$|\s|\]))")


def _is_anime_card(card) -> bool:
    tags = {clean_text(t).lower() for t in card.select(".movie-card-format")}
    if tags & _ANIME_TAGS:
        return True
    if tags & _NON_ANIME_TAGS:
        return False
    href = card.get("href") or ""
    a = card.find("a", href=True)
    if a:
        href = href or a["href"]
    return "/category/anime" in href.lower()


def _normalize_quality(raw: str) -> str:
    q = (raw or "").lower()
    if q in ("2160p", "2160", "4k", "uhd", "1440p", "1440"):
        return "4K" if q not in ("1440p", "1440") else "1080p"
    if q.startswith("1080"):
        return "1080p"
    if q.startswith("720"):
        return "720p"
    if q.startswith("480"):
        return "480p"
    return detect_quality(raw)


class FourKHDHubClient:
    """End-to-end client for the anime-only section of 4KHDHub."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        user_agent: Optional[str] = None,
        timeout: float = 30.0,
    ) -> None:
        self.base_url = (
            base_url or config_value("FOURKHDHUB_BASE_URL") or DEFAULT_BASE_URL
        ).rstrip("/")
        self.timeout = timeout
        self.source = SOURCE_NAME
        self.session = make_session(user_agent, timeout)
        self.last_mediator_target: Optional[str] = None

    # ── search / catalog ────────────────────────────────────────────────

    def _parse_cards(self, html: str) -> List[Dict[str, Any]]:
        soup = BeautifulSoup(html, "html.parser")
        results: List[Dict[str, Any]] = []
        seen: set[str] = set()
        for card in soup.select(".movie-card"):
            if not _is_anime_card(card):
                continue
            href = card.get("href")
            if not href:
                a = card.find("a", href=True)
                href = a["href"] if a else None
            if not href:
                continue
            url = absolute_url(self.base_url + "/", href)
            if url in seen:
                continue
            seen.add(url)
            title_el = card.select_one(".movie-card-title") or card.find(["h2", "h3", "h4"])
            title = clean_text(title_el) or (card.get("aria-label") or "").replace(" details", "").strip()
            img = card.find("img")
            poster = ""
            if img:
                poster = img.get("src") or img.get("data-src") or ""
            results.append(
                {
                    "title": title,
                    "url": url,
                    "poster": poster,
                    "formats": [clean_text(t) for t in card.select(".movie-card-format")],
                    "source": SOURCE_NAME,
                    "anime_only": True,
                }
            )
        return results

    def search(self, query: str) -> List[Dict[str, Any]]:
        """Search 4KHDHub and keep only anime-marked result tiles."""
        clean = clean_query(query)
        for q in dict.fromkeys([clean, query]):
            if not q:
                continue
            r = self.session.get(f"{self.base_url}/?s={quote_plus(q)}", timeout=self.timeout)
            if r.status_code != 200:
                continue
            results = self._parse_cards(r.text)
            if results:
                return results
        return []

    def search_titles(self, query: str) -> List[Dict[str, Any]]:
        return self.search(query)

    def get_recent(self, page: int = 1) -> List[Dict[str, Any]]:
        """Fetch the anime-only category listing."""
        url = f"{self.base_url}{ANIME_PATH}"
        if page > 1:
            url += f"?catx=anime&pagex={page}"
        r = self.session.get(url, timeout=self.timeout)
        if r.status_code != 200:
            return []
        return self._parse_cards(r.text)

    # ── series / episodes ───────────────────────────────────────────────

    def get_series(self, url: str) -> Dict[str, Any]:
        """Fetch a series/movie page and return metadata + episode entries."""
        page_url = absolute_url(self.base_url + "/", url)
        r = self.session.get(page_url, timeout=self.timeout)
        if r.status_code != 200:
            raise RuntimeError(f"4KHDHub page returned HTTP {r.status_code}: {page_url}")
        soup = BeautifulSoup(r.text, "html.parser")
        title_el = soup.find("h1") or soup.find("title")
        title = clean_text(title_el)
        poster = ""
        meta_img = soup.find("meta", property="og:image")
        if meta_img and meta_img.get("content"):
            poster = meta_img["content"]
        episodes = self._parse_episode_items(soup, page_url)
        return {
            "title": title,
            "url": page_url,
            "poster": poster,
            "episodes": episodes,
            "episode_files": len(episodes),
            "source": SOURCE_NAME,
        }

    def get_episodes(self, url: str, season: Optional[int] = None) -> List[Dict[str, Any]]:
        """Return downloadable files for a series URL (optionally filtered by season)."""
        info = self.get_series(url)
        episodes = info["episodes"]
        if season is not None:
            episodes = [e for e in episodes if e.get("season") == season]
        return episodes

    def _parse_episode_items(self, soup: BeautifulSoup, page_url: str) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        items = soup.select(".episode-download-item") or soup.select(".download-item")
        for item in items:
            title_el = item.select_one(".episode-file-title") or item.select_one(".file-title") or item.select_one(".download-header")
            fname = clean_text(title_el)
            info_el = item.select_one(".episode-file-info") or item.select_one(".download-header")
            info_txt = clean_text(info_el)
            if not fname:
                continue
            if _PACK_RE.search(fname) or _PACK_RE.search(info_txt):
                continue
            m = _EP_RE.search(fname)
            season = int(m.group(1)) if m else None
            episode = int(m.group(2)) if m else None
            if episode is None:
                bm = re.search(r"(?i)Episode[-\s]*0*(\d+)", info_txt)
                if bm:
                    episode = int(bm.group(1))
                    if season is None:
                        season = 1
            qm = _QUALITY_RE.search(f"{fname} {info_txt}")
            raw_q = qm.group(1) if qm else ""
            quality = _normalize_quality(raw_q)
            size_mb = parse_size_mb(info_txt) or parse_size_mb(fname)
            links: List[Dict[str, str]] = []
            for a in item.find_all("a", href=True):
                href = absolute_url(page_url, a["href"])
                label = clean_text(a)
                if "HubDrive" in label or "hubdrive" in href.lower():
                    host = "HubDrive"
                elif "HubCloud" in label or "hubcloud" in href.lower():
                    host = "HubCloud"
                elif "Pixeldrain" in label:
                    host = "Pixeldrain"
                else:
                    host = label or "Link"
                links.append(
                    {
                        "host": host,
                        "url": href,
                        "label": label,
                        "mediator": "greenmotors" in href.lower() or "s-b0t" in href.lower(),
                    }
                )
            out.append(
                {
                    "filename": fname,
                    "season": season,
                    "episode": episode,
                    "quality": quality,
                    "raw_quality": raw_q,
                    "size": info_txt,
                    "size_mb": size_mb,
                    "codec": self._codec(fname),
                    "links": links,
                }
            )
        return out

    @staticmethod
    def _codec(fname: str) -> str:
        low = (fname or "").lower()
        if any(k in low for k in ("h.264", "h264", "x264", "avc")):
            return "H.264"
        if any(k in low for k in ("h.265", "h265", "x265", "hevc")):
            return "H.265/HEVC"
        if "av1" in low:
            return "AV1"
        return ""

    # ── resolution ──────────────────────────────────────────────────────

    def _seasons_hint(self, season: int) -> bool:
        return season is not None

    def resolve_episode(
        self,
        anime_title: str,
        season: int = 1,
        episode: int = 1,
        quality_pref: str = "1080p",
        preferred_hosts: Optional[List[str]] = None,
        series_url: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Search → pick series → choose SxxEyy/quality link → resolve to direct URL."""
        if not series_url:
            results = self.search(anime_title)
            ranked = rank_candidates(results, anime_title, season)
            if not ranked and season == 1 and episode == 1:
                ranked = rank_candidates(results, anime_title, 1)
            if not ranked:
                return None
            series_url = ranked[0]["url"]
            poster = ranked[0].get("poster", "")
        else:
            poster = ""

        info = self.get_series(series_url)
        poster = poster or info.get("poster", "")
        candidates = []
        for item in info["episodes"]:
            if item.get("season") is not None and item.get("episode") is not None:
                if item["season"] == season and item["episode"] == episode:
                    candidates.append(item)
            elif season == 1 and episode == 1 and item.get("episode") is None:
                # Movie/OVA page without episode numbers.
                candidates.append(item)
        if not candidates:
            return None

        want_quality = detect_quality(quality_pref) if quality_pref else "Unknown"
        pref_order = preferred_hosts or ["HubCloud", "HubDrive"]

        # Prefer items whose detected quality matches the request, then higher quality.
        def q_rank(item: Dict[str, Any]) -> tuple[int, int]:
            q = item.get("quality") or "Unknown"
            exact = 0 if (want_quality != "Unknown" and q == want_quality) else 1
            order = {"4K": 4, "1080p": 3, "720p": 2, "480p": 1, "Unknown": 0}
            return (exact, -order.get(q, 0))

        candidates.sort(key=q_rank)

        attempts: List[Dict[str, Any]] = []
        for item in candidates[:6]:
            # Try host preference order, then any remaining link.
            ordered_links = sorted(
                item["links"],
                key=lambda l: next((i for i, h in enumerate(pref_order) if h.lower() in l["host"].lower()), 99),
            )
            for link in ordered_links:
                attempts.append({"item": item, "link": link})
            if len(attempts) >= 8:
                break

        for attempt in attempts[:8]:
            item, link = attempt["item"], attempt["link"]
            mediator_url = link["url"]
            target = mediator_url
            if link.get("mediator"):
                r_med = self.session.get(mediator_url, headers={"Referer": page_url_for(series_url)}, timeout=self.timeout)
                if r_med.status_code != 200:
                    continue
                decoded = decode_mediator_payload(r_med.text)
                if not decoded:
                    continue
                target = decoded
            self.last_mediator_target = target
            resolved = self.resolve_target(target, referer=page_url_for(series_url), expected_filename=item.get("filename"))
            if resolved and resolved.get("url"):
                resolved.update(
                    {
                        "quality": item.get("quality") or "Unknown",
                        "requested_quality": quality_pref,
                        "detected_quality": item.get("raw_quality") or item.get("quality") or "Unknown",
                        "verified_quality": item.get("quality") or "Unknown",
                        "size_mb": item.get("size_mb"),
                        "filename": item.get("filename"),
                        "season": item.get("season"),
                        "episode": item.get("episode"),
                        "host": link.get("host"),
                        "source": SOURCE_NAME,
                        "server": resolved.get("server") or SOURCE_NAME,
                        "referer": self.base_url + "/",
                        "poster": poster,
                        "mediate_url": mediator_url,
                        "target_url": target,
                        "series_url": series_url,
                    }
                )
                return resolved
        return None

    def resolve_target(self, target_url: str, referer: Optional[str] = None,
                       expected_filename: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Resolve a HubCloud / HubDrive / Pixeldrain / direct target URL."""
        low = target_url.lower()
        ref = referer or (self.base_url + "/")
        if "pixeldrain" in low:
            res = resolve_pixeldrain(self.session, target_url)
            res.setdefault("server", "Pixeldrain")
            return res
        if "hubcloud" in low or "gamerxyt" in low:
            return resolve_hubcloud(self.session, target_url, referer=ref)
        if "hubdrive" in low:
            return self._resolve_hubdrive(target_url, ref)
        # Direct media URL
        if re.search(r"\.(?:mkv|mp4|m3u8|mpd|webm)(?:\?|$)", low):
            return {"url": target_url, "playable": True, "server": "Direct"}
        return None

    def _resolve_hubdrive(self, target_url: str, referer: str) -> Optional[Dict[str, Any]]:
        """Resolve a HubDrive file page via its ajax endpoint or embedded HubCloud link."""
        try:
            r = self.session.get(target_url, headers={"Referer": referer}, timeout=self.timeout)
            if r.status_code != 200:
                return None
            soup = BeautifulSoup(r.text, "html.parser")
            # 1) Embedded HubCloud link
            for a in soup.find_all("a", href=True):
                href = a["href"]
                if "hubcloud" in href.lower() or "gamerxyt" in href.lower():
                    res = resolve_hubcloud(self.session, href, referer=target_url)
                    if res.get("url"):
                        return res
            # 2) ajax direct-download
            m = re.search(r"/file/(\d+)", target_url)
            if m:
                base = target_url.split("/file/")[0]
                ajax = self.session.post(
                    base + "/ajax.php?ajax=direct-download",
                    data={"id": m.group(1)},
                    headers={
                        "Referer": target_url,
                        "Origin": base,
                        "X-Requested-With": "XMLHttpRequest",
                        "X-Tz": "+0.00",
                    },
                    timeout=self.timeout,
                )
                try:
                    data = ajax.json()
                except Exception:
                    data = {}
                if data.get("file"):
                    dl = self.session.get(base + data["file"], timeout=self.timeout)
                    wm = re.search(r'href="(https://[^"]*workers\.dev[^"]+)"', dl.text)
                    if wm:
                        return {
                            "url": wm.group(1),
                            "playable": True,
                            "server": "HubDrive (Worker)",
                            "filename": (data.get("data") or {}).get("n"),
                            "size": (data.get("data") or {}).get("s"),
                            "error": None,
                        }
            return None
        except Exception as exc:
            return {"url": None, "playable": False, "error": f"{type(exc).__name__}: {exc}"}

    def close(self) -> None:
        self.session.close()


def page_url_for(url: str) -> str:
    """Referer used for mediator requests (site root)."""
    m = re.match(r"(https?://[^/]+)", url or "")
    return (m.group(1) + "/") if m else DEFAULT_BASE_URL + "/"


def main() -> None:
    client = FourKHDHubClient()
    try:
        query = "jujutsu kaisen"
        results = client.search(query)
        if not results:
            raise SystemExit(f"No anime results for {query!r}")
        target = None
        for item in results:
            if "jujutsu kaisen" in item["title"].lower():
                target = item
                break
        target = target or results[0]
        series = client.get_series(target["url"])
        episodes = series["episodes"]
        sample = next((e for e in episodes if e.get("season") == 3 and e.get("episode") == 48), episodes[0])
        resolved = client.resolve_episode(
            target["title"], sample.get("season") or 1, sample.get("episode") or 1,
            quality_pref=sample.get("quality") or "1080p",
            series_url=target["url"],
        )
        summary = {
            "query": query,
            "search_results": results[:5],
            "selected_series": target,
            "episode_files_total": len(episodes),
            "sample_episode": {k: v for k, v in sample.items() if k != "links"},
            "resolved": resolved,
        }
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    finally:
        client.close()


if __name__ == "__main__":
    main()
