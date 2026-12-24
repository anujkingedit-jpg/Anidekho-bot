#!/usr/bin/env python3
"""ToonAnime website API client.

Known mirrors (best-first):
    https://toonanime.cc
    https://toonanime.biz
    https://toonanime.tv
    https://toonanimes.com

As of the latest live probe every mirror fails:
  * ``toonanime.tv`` / ``toonanime.cc`` answer a JS token challenge
    (``window.location.replace``) that lands on a parked
    ``ww547.toonanime.*`` host.
  * ``toonanime.site`` shows a Namecheap expired-domain page.
  * ``toonanime.xyz`` is Cloudflare-challenged; ``.biz`` drops connections;
    ``.com`` / ``.net`` / ``toonanimes.com`` redirect-loop.

The client reports this honestly via :meth:`check_availability` (each mirror
gets a structured status) and skips parked/challenged mirrors quickly with a
short dead-mirror TTL. If a mirror is revived the generic WordPress-style
search / episode / iframe parser still works.

Environment override:
    TOONANIME_BASE_URL=https://toonanime.example
    TOONANIME_MIRRORS=https://a.example,https://b.example
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Dict, List, Optional
from urllib.parse import quote_plus, urljoin

from bs4 import BeautifulSoup

from ._web_common import (
    absolute_url,
    clean_query,
    clean_text,
    config_value,
    detect_gate,
    detect_quality,
    is_sidebar_or_chrome,
    make_session,
    query_fallbacks,
    rank_candidates,
)

DEFAULT_MIRRORS = [
    "https://toonanime.cc",
    "https://toonanime.biz",
    "https://toonanime.tv",
    "https://toonanimes.com",
]
SOURCE_NAME = "ToonAnime"


class ToonAnimeClient:
    _MIRROR_DEAD_TTL = 600.0

    def __init__(
        self,
        base_url: Optional[str] = None,
        base_urls: Optional[List[str]] = None,
        user_agent: Optional[str] = None,
        timeout: float = 12.0,
    ) -> None:
        env_override = config_value("TOONANIME_BASE_URL")
        env_mirrors = config_value("TOONANIME_MIRRORS")
        if base_urls:
            mirrors = list(base_urls)
        elif base_url:
            mirrors = [base_url]
        elif env_override:
            mirrors = [env_override]
        elif env_mirrors:
            mirrors = [m.strip() for m in env_mirrors.split(",") if m.strip()]
        else:
            mirrors = list(DEFAULT_MIRRORS)
        self.base_urls = list(dict.fromkeys(m.rstrip("/") for m in mirrors if m))
        self.base_url = self.base_urls[0] if self.base_urls else ""
        self.timeout = timeout
        self.source = SOURCE_NAME
        self._mirror_dead: Dict[str, float] = {}
        self.session = make_session(user_agent, timeout)

    # ── mirror state / probing ──────────────────────────────────────────

    def _mark_dead(self, base: str) -> None:
        self._mirror_dead[base] = time.time() + self._MIRROR_DEAD_TTL

    def _live_mirrors(self) -> List[str]:
        now = time.time()
        live = [b for b in self.base_urls if self._mirror_dead.get(b, 0.0) <= now]
        if not live:
            # Allow an explicit force probe after the TTL.
            live = [b for b in self.base_urls if self._mirror_dead.get(b, 0.0) <= now]
        return live

    def reset_dead_mirrors(self) -> None:
        self._mirror_dead.clear()

    @staticmethod
    def _is_dead_challenge_page(text: str, final_url: str = "") -> bool:
        low = (text or "").lower()
        if "window.location.replace" in low and len(text or "") < 2000:
            return True
        hints = (
            "ww547.", "ww80.", "?tkn=", "parking", "domain is parked",
            "/lander", "sedo", "bodis", "/?subid1=", "domain registration has expired",
            "renewal instructions", "related searches:", "attention required! | cloudflare",
        )
        hay = (text or "") + (final_url or "")
        if any(h in hay for h in hints) or any(h in low for h in hints):
            return True
        if re.search(r"https?://ww\d+\.", final_url or ""):
            return True
        if len(text or "") < 40000 and "<title>toonanime</title>" in low and "max-width: 600px" in low:
            return True
        return False

    def _probe_url(self, base: str, path: str, timeout: Optional[float] = None) -> Dict[str, Any]:
        url = path if path.startswith(("http://", "https://")) else f"{base}{path}"
        out: Dict[str, Any] = {
            "base": base, "requested_url": url, "final_url": url, "status": None,
            "live": False, "gate": None, "error": None, "response": None,
        }
        try:
            r = self.session.get(url, timeout=timeout or self.timeout, allow_redirects=True)
            out["status"] = r.status_code
            out["final_url"] = r.url or url
            text = r.text or ""
            m = re.search(r"window\.location\.replace\(\s*['\"]([^'\"]+)['\"]\s*\)", text)
            if m:
                nxt = absolute_url(url, m.group(1))
                try:
                    r = self.session.get(nxt, headers={"Referer": url},
                                         timeout=timeout or self.timeout, allow_redirects=True)
                    out["status"] = r.status_code
                    out["final_url"] = r.url or nxt
                    text = r.text or ""
                except Exception as exc:
                    out["error"] = f"challenge follow failed: {type(exc).__name__}: {exc}"
                    self._mark_dead(base)
                    return out
            gate = detect_gate(text)
            dead = self._is_dead_challenge_page(text, out["final_url"])
            if gate or dead:
                out["gate"] = gate or "JS/parked challenge page"
                self._mark_dead(base)
                return out
            if r.status_code != 200 or len(text) < 1000:
                out["gate"] = f"HTTP {r.status_code}" if r.status_code != 200 else "empty/tiny page"
                self._mark_dead(base)
                return out
            out["live"] = True
            out["response"] = r
            return out
        except Exception as exc:
            out["error"] = f"{type(exc).__name__}: {exc}"
            self._mark_dead(base)
            return out

    def check_availability(self, query: str = "naruto") -> List[Dict[str, Any]]:
        """Probe every configured mirror and return structured statuses."""
        self.reset_dead_mirrors()
        report: List[Dict[str, Any]] = []
        path = f"/?s={quote_plus(clean_query(query) or query)}"
        for base in self.base_urls:
            info = self._probe_url(base, path)
            resp = info.pop("response", None)
            title = ""
            if resp is not None:
                soup = BeautifulSoup(resp.text, "html.parser")
                title = clean_text(soup.find("title"))
            info["title"] = title
            if info["live"]:
                self.base_url = base
            report.append(info)
        return report

    # ── search / listing ────────────────────────────────────────────────

    @staticmethod
    def _parse_listing(html_text: str, base: str) -> List[Dict[str, Any]]:
        soup = BeautifulSoup(html_text, "html.parser")
        results: List[Dict[str, Any]] = []
        seen = set()
        candidates = soup.find_all(
            ["article", "div"],
            class_=lambda c: c and any(k in str(c).lower() for k in ("post", "item", "result", "anime", "film")),
        )
        for art in candidates:
            if is_sidebar_or_chrome(art):
                continue
            a = art.find("a", href=True)
            if not a:
                continue
            url = absolute_url(base + "/", a["href"])
            if url in seen:
                continue
            h = art.find(["h1", "h2", "h3", "h4", "h5", "header", "span"])
            title = clean_text(h) if h else clean_text(a)
            title = re.sub(r"\d{4}$", "", title).strip()
            if not title or len(title) < 3 or title.lower() in ("watch series", "series", "movies", "menu", "home"):
                continue
            seen.add(url)
            img = art.find("img")
            poster = (img.get("src") or img.get("data-src") or "") if img else ""
            results.append({"title": title, "url": url, "poster": poster, "source": SOURCE_NAME})
        return results

    def search(self, query: str) -> List[Dict[str, Any]]:
        for q in dict.fromkeys([query, clean_query(query) or query]):
            for base in self._live_mirrors():
                info = self._probe_url(base, f"/?s={quote_plus(q)}")
                resp = info.get("response")
                if info.get("live") and resp is not None:
                    results = self._parse_listing(resp.text, base)
                    if results:
                        self.base_url = base
                        return results
                    self._mark_dead(base)
        return []

    def search_titles(self, query: str) -> List[Dict[str, Any]]:
        return self.search(query)

    def get_recent(self, page: int = 1) -> List[Dict[str, Any]]:
        path = f"/page/{page}/" if page > 1 else "/"
        for base in self._live_mirrors():
            info = self._probe_url(base, path)
            resp = info.get("response")
            if info.get("live") and resp is not None:
                results = self._parse_listing(resp.text, base)
                if results:
                    self.base_url = base
                    return results
                self._mark_dead(base)
        return []

    # ── post / episode ──────────────────────────────────────────────────

    def get_post(self, url: str) -> Dict[str, Any]:
        page_url = absolute_url(self.base_url + "/", url)
        info = self._probe_url(self.base_url, page_url)
        resp = info.get("response")
        if not info.get("live") or resp is None:
            return {
                "title": "", "url": info.get("final_url") or page_url, "poster": "",
                "episodes": [], "gated": True, "gate": info.get("gate") or info.get("error"),
                "source": SOURCE_NAME,
            }
        soup = BeautifulSoup(resp.text, "html.parser")
        title = clean_text(soup.find("h1") or soup.find("title"))
        meta = soup.find("meta", property="og:image")
        poster = meta["content"] if meta and meta.get("content") else ""
        episodes: List[Dict[str, Any]] = []
        seen = set()
        for a in soup.find_all("a", href=True):
            href = absolute_url(resp.url or page_url, a["href"])
            m = re.search(r"[-_](\d+)x0*(\d+)(?:[/?#]|$)", href, re.I)
            if m:
                season, ep = int(m.group(1)), int(m.group(2))
            else:
                m2 = re.search(r"(?:episode|ep)[-_]?0*(\d+)\b", href, re.I)
                if not m2:
                    continue
                season, ep = 1, int(m2.group(1))
            key = (season, ep, href)
            if key in seen:
                continue
            seen.add(key)
            episodes.append(
                {"season": season, "episode": ep, "title": clean_text(a) or f"Episode {ep}", "url": href}
            )
        episodes.sort(key=lambda e: (e["season"], e["episode"]))
        return {
            "title": title,
            "url": resp.url or page_url,
            "poster": poster,
            "episodes": episodes,
            "gated": False,
            "gate": None,
            "source": SOURCE_NAME,
        }

    def get_episodes(self, url: str) -> List[Dict[str, Any]]:
        return self.get_post(url)["episodes"]

    def get_episode_sources(self, episode_url: str, quality_pref: str = "1080p") -> Dict[str, Any]:
        base = self.base_url
        info = self._probe_url(base, episode_url)
        resp = info.get("response")
        if not info.get("live") or resp is None:
            return {"url": info.get("final_url") or episode_url, "sources": [], "gated": True,
                    "gate": info.get("gate") or info.get("error")}
        soup = BeautifulSoup(resp.text, "html.parser")
        candidates: List[Dict[str, Any]] = []
        for iframe in soup.find_all("iframe"):
            src = (iframe.get("src") or iframe.get("data-src") or "").strip()
            if not src or src.startswith("about:") or len(src) < 10:
                continue
            full = absolute_url(resp.url or episode_url, src)
            parent_txt = clean_text(iframe.parent)[:200] if iframe.parent else ""
            q = detect_quality(f"{full} {parent_txt}")
            candidates.append({"url": full, "quality": q, "kind": "iframe"})
        for a in soup.find_all("a", href=True):
            href = absolute_url(resp.url or episode_url, a["href"])
            low = href.lower()
            if not any(k in low for k in (
                "drive.google", "mega.nz", "mediafire", "streamwish", "hubcloud",
                "pixeldrain", ".mp4", ".mkv", ".m3u8",
            )):
                continue
            q = detect_quality(f"{href} {clean_text(a)[:200]}")
            candidates.append({"url": href, "quality": q, "kind": "link"})
        # Deduplicate preserving order.
        unique: List[Dict[str, Any]] = []
        seen = set()
        for c in candidates:
            if c["url"] in seen:
                continue
            seen.add(c["url"])
            unique.append(c)
        want = detect_quality(quality_pref)
        matching = [c for c in unique if want != "Unknown" and c["quality"] == want]
        return {
            "url": resp.url or episode_url,
            "sources": matching or (unique if want == "Unknown" else []),
            "all_sources": unique,
            "gated": False,
            "gate": None,
        }

    def resolve_episode(
        self,
        anime_title: str,
        season: int = 1,
        episode: int = 1,
        quality_pref: str = "1080p",
    ) -> Optional[Dict[str, Any]]:
        results = self.search(anime_title)
        if not results:
            return None
        ranked = rank_candidates(results, anime_title, season)
        if not ranked:
            for query in query_fallbacks(anime_title, season):
                results = self.search(query)
                if not results:
                    continue
                ranked = rank_candidates(results, anime_title, season)
                if ranked:
                    break
        if not ranked:
            return None
        target = ranked[0]
        post = self.get_post(target["url"])
        if post.get("gated"):
            return {
                "url": None, "playable": False, "gated": True,
                "gate": post.get("gate"), "gate_url": post.get("url"),
                "source": SOURCE_NAME, "poster": target.get("poster"),
                "season": season, "episode": episode,
                "error": "ToonAnime mirror is parked/challenged",
            }
        ep = next(
            (e for e in post["episodes"] if e["season"] == season and e["episode"] == episode),
            None,
        )
        if not ep:
            return None
        sources = self.get_episode_sources(ep["url"], quality_pref)
        if sources.get("gated") or not sources.get("sources"):
            return {
                "url": None, "playable": False, "gated": bool(sources.get("gated")),
                "gate": sources.get("gate"),
                "gate_url": sources.get("url") or ep["url"],
                "source": SOURCE_NAME,
                "poster": post.get("poster") or target.get("poster"),
                "season": season, "episode": episode,
            }
        best = sources["sources"][0]
        return {
            "url": best["url"],
            "playable": best["kind"] == "link",
            "gated": False,
            "quality": best["quality"],
            "requested_quality": quality_pref,
            "detected_quality": best["quality"],
            "verified_quality": best["quality"],
            "source": SOURCE_NAME,
            "server": "ToonAnime",
            "poster": post.get("poster") or target.get("poster"),
            "season": season,
            "episode": episode,
            "series_url": post["url"],
            "episode_url": sources["url"],
            "alternates": [c["url"] for c in sources["sources"][1:]],
        }

    def close(self) -> None:
        self.session.close()


def main() -> None:
    client = ToonAnimeClient()
    try:
        query = "naruto"
        report = client.check_availability(query)
        results = client.search(query)
        resolved = None
        if results:
            ranked = rank_candidates(results, "naruto shippuden", 1)
            if ranked:
                resolved = client.resolve_episode("naruto shippuden", 1, 1, "1080p")
        print(json.dumps({
            "query": query,
            "mirrors": report,
            "search_results": results[:5],
            "resolved": resolved,
        }, indent=2, ensure_ascii=False))
    finally:
        client.close()


if __name__ == "__main__":
    main()
