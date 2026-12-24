#!/usr/bin/env python3
"""ToonWorld4All website API client.

Live site: https://toonworld4all.me
Episode archive: https://archive.toonworld4all.me

Reverse-engineered flow:
  * Search/listing: WordPress ``GET /?s=<query>`` → ``<article>`` cards.
  * Post page: ``/episode/<slug>-<season>x<episode>`` links (often on
    ``archive.toonworld4all.me``).
  * Archive page embeds ``window.__PROPS__`` JSON with
    ``data.data.encodes[]``; each encode has ``resolution``,
    ``bit_depth``, ``codec``, ``size`` (bytes), ``readable`` and ``files[]``
    with ``host``/``link`` (``/redirect/<token>``).
  * Redirect pages either return 302 to a shortener destination
    (``https://shrinkme.click/...``) or 200 with JSON ``window.__PROPS__``
    containing ``destination`` and a HubCloud ``link.domain`` +
    ``link.hidden`` pair.

When the final redirect is Turnstile-gated the client returns the parsed
mirror metadata with ``gated: true`` / ``gate_url`` instead of pretending a
playable stream was found.

Environment override:
    TOONWORLD4ALL_BASE_URL=https://toonworld4all.me
        TOONWORLD4ALL_ARCHIVE_BASE_URL=https://archive.toonworld4all.me
"""

from __future__ import annotations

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

DEFAULT_BASE_URL = "https://toonworld4all.me"
DEFAULT_ARCHIVE_BASE_URL = "https://archive.toonworld4all.me"
SOURCE_NAME = "ToonWorld4All"


class ToonWorld4AllClient:
    def __init__(
        self,
        base_url: Optional[str] = None,
        archive_base_url: Optional[str] = None,
        user_agent: Optional[str] = None,
        timeout: float = 30.0,
    ) -> None:
        self.base_url = (
            base_url or config_value("TOONWORLD4ALL_BASE_URL") or DEFAULT_BASE_URL
        ).rstrip("/")
        self.archive_base_url = (
            archive_base_url
            or config_value("TOONWORLD4ALL_ARCHIVE_BASE_URL")
            or DEFAULT_ARCHIVE_BASE_URL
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
                results = parse_wordpress_articles(
                    r.text,
                    source_name=SOURCE_NAME,
                    base_url=self.base_url + "/",
                    exclude_href_parts=("how-to-download", "anime-shows-list"),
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
                r.text,
                source_name=SOURCE_NAME,
                base_url=self.base_url + "/",
                exclude_href_parts=("how-to-download", "anime-shows-list"),
            )
        except Exception:
            return []

    # ── props helpers ───────────────────────────────────────────────────

    @staticmethod
    def extract_props(html_text: str) -> Optional[Dict[str, Any]]:
        if not html_text or "window.__PROPS__" not in html_text:
            return None
        idx = html_text.find("window.__PROPS__")
        eq = html_text.find("=", idx)
        if eq < 0:
            return None
        try:
            obj, _ = json.JSONDecoder().raw_decode(html_text[eq + 1:].lstrip())
            return obj if isinstance(obj, dict) else None
        except Exception:
            m = re.search(r"window\.__PROPS__\s*=\s*(\{.*?\});", html_text, re.S)
            if not m:
                return None
            try:
                obj = json.loads(m.group(1))
                return obj if isinstance(obj, dict) else None
            except Exception:
                return None

    @classmethod
    def parse_archive_props(cls, props: Dict[str, Any]) -> Dict[str, Any]:
        outer = props.get("data") if isinstance(props, dict) else {}
        if isinstance(outer, dict) and isinstance(outer.get("data"), dict):
            outer = outer["data"]
        if not isinstance(outer, dict):
            outer = {}
        encodes = outer.get("encodes") or []
        normalized: List[Dict[str, Any]] = []
        if isinstance(encodes, list):
            for enc in encodes:
                if not isinstance(enc, dict):
                    continue
                readable = enc.get("readable") if isinstance(enc.get("readable"), dict) else {}
                files = [f for f in (enc.get("files") or []) if isinstance(f, dict) and f.get("link")]
                normalized.append(
                    {
                        "resolution": enc.get("resolution") or "",
                        "codec": enc.get("codec") or "",
                        "bit_depth": enc.get("bit_depth"),
                        "display_codec": readable.get("codec") or enc.get("codec") or "",
                        "size_text": readable.get("size") or "",
                        "size_bytes": enc.get("size"),
                        "is_hq": bool(enc.get("is_hq")),
                        "files": files,
                    }
                )
        return {
            "metadata": outer.get("metadata") or {},
            "encodes": normalized,
            "streams": outer.get("streams") or [],
            "updated_at": outer.get("updated_at"),
        }

    def get_archive(self, url: str) -> Dict[str, Any]:
        page_url = absolute_url(self.base_url + "/", url)
        r = fetch_with_optional_cf_bypass(self.session, page_url, timeout=self.timeout)
        if r.status_code != 200:
            raise RuntimeError(f"ToonWorld4All archive HTTP {r.status_code}: {page_url}")
        gate = detect_gate(r.text)
        props = self.extract_props(r.text)
        if not props:
            return {"url": r.url or page_url, "gate": gate, "encodes": [], "props": None}
        parsed = self.parse_archive_props(props)
        parsed.update({"url": r.url or page_url, "gate": gate, "props": props})
        return parsed

    def get_episodes(self, url: str) -> List[Dict[str, Any]]:
        return self.get_post(url)["episodes"]

    def get_post(self, url: str) -> Dict[str, Any]:
        page_url = absolute_url(self.base_url + "/", url)
        r = self.session.get(page_url, timeout=self.timeout)
        if r.status_code != 200:
            raise RuntimeError(f"ToonWorld4All post HTTP {r.status_code}: {page_url}")
        soup = BeautifulSoup(r.text, "html.parser")
        title_el = soup.find("h1") or soup.find("title")
        title = clean_text(title_el)
        meta = soup.find("meta", property="og:image")
        poster = meta["content"] if meta and meta.get("content") else ""
        content = soup.find(
            "div", class_=lambda c: c and ("entry-content" in c or "post-content" in c)
        ) or soup
        episodes: List[Dict[str, Any]] = []
        seen = set()
        for a in content.find_all("a", href=True):
            href = absolute_url(page_url, a["href"])
            m = re.search(r"[-/](\d+)x0*(\d+)(?:[/?#]|$)", href, re.I)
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

    # ── quality / mirror resolution ─────────────────────────────────────

    @classmethod
    def _encode_matches(cls, enc: Dict[str, Any], quality_pref: str) -> bool:
        want = detect_quality(quality_pref)
        if want == "Unknown":
            return True
        raw = f"{enc.get('resolution', '')} {enc.get('display_codec', '')} {enc.get('codec', '')}"
        q = detect_quality(enc.get("resolution") or raw)
        if want == "4K":
            if q == "4K":
                return True
            mb = parse_size_mb(enc.get("size_text") or "")
            if mb is None and enc.get("size_bytes"):
                try:
                    mb = round(float(enc["size_bytes"]) / 1048576, 1)
                except Exception:
                    mb = None
            enhanced = any(k in raw.lower() for k in ("hq", "hevc", "x265", "10bit", "10-bit"))
            return q == "1080p" and enhanced and mb is not None and 850 <= mb <= 2600
        return q == want

    def select_encode(self, encodes: List[Dict[str, Any]], quality_pref: str) -> Optional[Dict[str, Any]]:
        want = detect_quality(quality_pref)
        matching = [e for e in encodes if self._encode_matches(e, quality_pref)]
        if not matching:
            return None
        if want == "1080p":
            # Prefer standard x264 over HEVC/HQ when both exist for the same resolution.
            matching.sort(key=lambda e: (
                0 if "x264" in (e.get("display_codec") or "").lower() else 1,
                0 if "hq" not in (e.get("display_codec") or "").lower() else 1,
            ))
        elif want == "720p":
            matching.sort(key=lambda e: (
                0 if "10bit" in (e.get("display_codec") or "").lower()
                and any(k in (e.get("display_codec") or "").lower() for k in ("x265", "hevc")) else 1,
            ))
        return matching[0]

    @staticmethod
    def _size_mb(enc: Dict[str, Any]) -> Optional[float]:
        mb = parse_size_mb(enc.get("size_text") or "")
        if mb is None and enc.get("size_bytes"):
            try:
                mb = round(float(enc["size_bytes"]) / 1048576, 1)
            except Exception:
                pass
        return mb

    def resolve_redirect(self, redirect_url: str, referer: str = "") -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "url": None, "destination": None, "gated": False, "gate_url": None,
            "gate": None, "props": None, "raw_url": redirect_url,
        }
        try:
            r = self.session.get(
                redirect_url,
                headers={"Referer": referer} if referer else None,
                allow_redirects=False,
                timeout=self.timeout,
            )
            loc = r.headers.get("Location") or r.headers.get("location")
            if r.status_code in (301, 302, 303, 307, 308) and loc:
                dest = absolute_url(redirect_url, loc)
                out["destination"] = dest
                out["gate_url"] = dest
                out["gate"] = detect_gate(dest) or "shortener redirect"
                out["gated"] = True
                return out
            props = self.extract_props(r.text)
            if props:
                out["props"] = props
                if props.get("destination"):
                    out["destination"] = str(props["destination"])
                link = props.get("link") if isinstance(props.get("link"), dict) else {}
                dom = str(link.get("domain") or "")
                hid = str(link.get("hidden") or "")
                if dom and hid:
                    root = dom.rstrip("/") + "/" + hid.lstrip("/")
                    out["url"] = root.replace("/video/", "/drive/")
                gate = detect_gate(r.text)
                if gate:
                    out["gate"] = gate
                    out["gated"] = True
                    out["gate_url"] = out["destination"] or redirect_url
                return out
            gate = detect_gate(r.text)
            out["gate"] = gate
            if gate:
                out["gated"] = True
                out["gate_url"] = redirect_url
            else:
                out["error"] = f"redirect HTTP {r.status_code}"
        except Exception as exc:
            out["error"] = f"{type(exc).__name__}: {exc}"
        return out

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
        post_url = target["url"]
        post = self.get_post(post_url)
        ep = next(
            (e for e in post["episodes"] if e["season"] == season and e["episode"] == episode),
            None,
        )
        if not ep:
            return None

        archive_url = ep["url"]
        try:
            archive = self.get_archive(archive_url)
        except Exception as exc:
            return {
                "url": None, "playable": False, "gated": False,
                "error": str(exc), "source": SOURCE_NAME,
                "post_url": post_url, "archive_url": archive_url,
                "season": season, "episode": episode,
            }
        if archive.get("gate") and not archive.get("encodes"):
            return {
                "url": None, "playable": False, "gated": True,
                "gate": archive.get("gate"), "gate_url": archive_url,
                "source": SOURCE_NAME, "post_url": post_url,
                "archive_url": archive_url, "season": season, "episode": episode,
                "poster": post.get("poster") or target.get("poster"),
            }
        enc = self.select_encode(archive.get("encodes") or [], quality_pref)
        if not enc:
            return None

        host_rank = {"hubcloud": 0, "gdflix": 1, "filepress": 2, "mega": 3}
        files = sorted(
            enc.get("files") or [],
            key=lambda f: host_rank.get(str(f.get("host") or "").lower(), 9),
        )
        gated_candidate: Optional[Dict[str, Any]] = None
        q_name = detect_quality(enc.get("resolution") or enc.get("display_codec") or "")
        for f in files[:4]:
            redirect_url = absolute_url(archive["url"], f.get("link") or "")
            red = self.resolve_redirect(redirect_url, referer=archive["url"])
            candidate_url = red.get("url")
            if candidate_url:
                resolved = resolve_hubcloud(self.session, candidate_url, referer=redirect_url)
                if resolved.get("url") and (resolved.get("playable") or resolved.get("status") in (200, 206)
                                             or "pixeldrain" in str(resolved.get("url")).lower()):
                    return {
                        "url": resolved.get("url"),
                        "filename": resolved.get("filename") or resolved.get("name"),
                        "size": resolved.get("size"),
                        "playable": bool(resolved.get("playable")),
                        "quality": q_name,
                        "requested_quality": quality_pref,
                        "detected_quality": enc.get("display_codec") or q_name,
                        "verified_quality": q_name,
                        "size_mb": self._size_mb(enc),
                        "source": SOURCE_NAME,
                        "server": f"ToonWorld4All ({f.get('host')})",
                        "host": f.get("host"),
                        "referer": archive["url"],
                        "poster": post.get("poster") or target.get("poster"),
                        "season": season,
                        "episode": episode,
                        "post_url": post_url,
                        "archive_url": archive["url"],
                        "redirect_url": redirect_url,
                        "hubcloud_url": candidate_url,
                        "raw_url": candidate_url,
                        "resolved": resolved,
                    }
                gated_candidate = gated_candidate or {
                    "url": candidate_url,
                    "playable": False,
                    "gated": True,
                    "gate": "HubCloud link unavailable",
                    "gate_url": red.get("destination"),
                    "destination": red.get("destination"),
                    "error": resolved.get("error") or "HubCloud mirror returned 404",
                    "quality": q_name,
                    "requested_quality": quality_pref,
                    "detected_quality": enc.get("display_codec") or q_name,
                    "verified_quality": q_name,
                    "size_mb": self._size_mb(enc),
                    "source": SOURCE_NAME,
                    "server": f"ToonWorld4All ({f.get('host')})",
                    "host": f.get("host"),
                    "referer": archive["url"],
                    "poster": post.get("poster") or target.get("poster"),
                    "season": season,
                    "episode": episode,
                    "post_url": post_url,
                    "archive_url": archive["url"],
                    "redirect_url": redirect_url,
                    "hubcloud_url": candidate_url,
                    "raw_url": candidate_url,
                    "resolved": resolved,
                }
            elif red.get("gated"):
                gated_candidate = gated_candidate or {
                    "url": None,
                    "playable": False,
                    "gated": True,
                    "gate": red.get("gate") or "shortener gate",
                    "gate_url": red.get("gate_url") or red.get("destination"),
                    "destination": red.get("destination"),
                    "error": f"Final mirror is behind {red.get('gate') or 'a shortener'}",
                    "quality": q_name,
                    "requested_quality": quality_pref,
                    "detected_quality": enc.get("display_codec") or q_name,
                    "verified_quality": q_name,
                    "size_mb": self._size_mb(enc),
                    "source": SOURCE_NAME,
                    "server": f"ToonWorld4All ({f.get('host')})",
                    "host": f.get("host"),
                    "referer": archive["url"],
                    "poster": post.get("poster") or target.get("poster"),
                    "season": season,
                    "episode": episode,
                    "post_url": post_url,
                    "archive_url": archive["url"],
                    "redirect_url": redirect_url,
                    "raw_url": redirect_url,
                }
        return gated_candidate

    def close(self) -> None:
        self.session.close()


def main() -> None:
    client = ToonWorld4AllClient()
    try:
        query = "naruto shippuden"
        results = client.search(query)
        post_url = results[0]["url"] if results else None
        post = client.get_post(post_url) if post_url else None
        archive = None
        if post and post["episodes"]:
            archive = client.get_archive(post["episodes"][0]["url"])
        resolved = client.resolve_episode(query, 1, 1, "1080p") if post else None
        print(json.dumps({
            "query": query,
            "search_results": results[:5],
            "selected_post": post_url,
            "post": {k: v for k, v in (post or {}).items() if k != "episodes"},
            "episodes_count": len(post["episodes"]) if post else 0,
            "archive": {k: v for k, v in (archive or {}).items() if k != "props"},
            "resolved": resolved,
        }, indent=2, ensure_ascii=False))
    finally:
        client.close()


if __name__ == "__main__":
    main()
