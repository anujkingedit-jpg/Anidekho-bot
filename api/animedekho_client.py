#!/usr/bin/env python3
"""AnimeDekho API client.

Replicates the site's public/search JSON APIs, page-embedded JSON metadata,
the gated watch endpoint, and the VidStream/ravok player stream resolver.

Optional credentials live in the project ``.env`` file:
    ANIMEDEKHO_COOKIE, ANIMEDEKHO_WP_NONCE, ANIMEDEKHO_USER_AGENT,
    ANIMEDEKHO_BASE_URL

The client also works without cookies: it fetches a fresh WordPress REST
nonce from ``/browse/`` and clears the ad-verification gate automatically.
"""

from __future__ import annotations

import html as html_lib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin, urlparse

import requests

BASE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BASE_DIR.parent
DEFAULT_BASE_URL = "https://animedekho.tv"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/154.0.0.0 Safari/537.36"
)
HTML_ACCEPT = (
    "text/html,application/xhtml+xml,application/xml;q=0.9,"
    "image/avif,image/webp,*/*;q=0.8"
)


def _load_dotenv(*paths: Path) -> Dict[str, str]:
    """Parse simple KEY=VALUE .env files without external dependencies."""
    values: Dict[str, str] = {}
    for path in paths:
        if not path.exists():
            continue
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            name, value = line.split("=", 1)
            name = name.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            if name:
                values[name] = value
    return values


_DOTENV = _load_dotenv(BASE_DIR / ".env", PROJECT_ROOT / ".env")


def _config(name: str, default: Optional[str] = None) -> Optional[str]:
    """Read a setting from .env; an env var only fills names .env does not set."""
    if name in _DOTENV and _DOTENV[name] != "":
        return _DOTENV[name]
    return os.environ.get(name, default)


def _parse_tag_attrs(tag: str) -> Dict[str, str]:
    """Extract HTML attributes from a single opening tag."""
    attrs: Dict[str, str] = {}
    for match in re.finditer(
        r"""([A-Za-z0-9_:.-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""", tag, re.S
    ):
        value = match.group(2) if match.group(2) is not None else match.group(3)
        attrs[match.group(1).lower()] = html_lib.unescape(value or "")
    return attrs


def _find_tag_by_id(document: str, element_id: str) -> Optional[str]:
    pattern = re.compile(
        r"""<[^>]*\bid=["']""" + re.escape(element_id) + r"""["'][^>]*>""",
        re.I | re.S,
    )
    match = pattern.search(document)
    return match.group(0) if match else None


def _json_attr(tag: str, attr: str) -> Any:
    attrs = _parse_tag_attrs(tag)
    raw = attrs.get(attr.lower())
    if raw is None:
        return None
    return json.loads(raw)


def _parse_season_label(label: str) -> tuple[Optional[int], Optional[int]]:
    season_match = re.search(r"Season\s+(\d+)", label, re.I)
    count_match = re.search(r"\((\d+)\)", label)
    return (
        int(season_match.group(1)) if season_match else None,
        int(count_match.group(1)) if count_match else None,
    )


def _find_input_value(document: str, input_name: str) -> Optional[str]:
    for match in re.finditer(r"<input\b[^>]*>", document, re.I | re.S):
        attrs = _parse_tag_attrs(match.group(0))
        if attrs.get("name") == input_name:
            return attrs.get("value")
    return None


class AnimeDekhoClient:
    """HTTP client for AnimeDekho's JSON API and page metadata."""

    def __init__(
        self,
        cookie: Optional[str] = None,
        nonce: Optional[str] = None,
        user_agent: Optional[str] = None,
        base_url: Optional[str] = None,
        timeout: float = 30.0,
    ) -> None:
        self.base_url = (
            base_url or _config("ANIMEDEKHO_BASE_URL") or DEFAULT_BASE_URL
        ).rstrip("/")
        self.cookie = cookie if cookie is not None else (_config("ANIMEDEKHO_COOKIE") or "")
        self.nonce = (
            nonce if nonce is not None else (_config("ANIMEDEKHO_WP_NONCE") or "")
        )
        self.user_agent = (
            user_agent
            or _config("ANIMEDEKHO_USER_AGENT")
            or DEFAULT_USER_AGENT
        )
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": self.user_agent,
                "Accept-Language": "en-US,en;q=0.9",
            }
        )
        if self.cookie:
            self._apply_cookie_string(self.cookie)

    # ------------------------------------------------------------------ auth
    def _apply_cookie_string(self, cookie_string: str) -> None:
        """Set a raw Cookie header value on the session cookie jar."""
        host = urlparse(self.base_url).hostname or "animedekho.tv"
        for part in cookie_string.split(";"):
            part = part.strip()
            if not part or "=" not in part:
                continue
            name, value = part.split("=", 1)
            name = name.strip()
            value = value.strip()
            if not name:
                continue
            for existing in list(self.session.cookies):
                if existing.name == name:
                    self.session.cookies.clear(
                        existing.domain, existing.path, existing.name
                    )
            self.session.cookies.set(name, value, domain=host, path="/")

    def _refresh_nonce(self) -> str:
        """Fetch a fresh WordPress REST nonce from a cached page's DGT object."""
        response = self.session.get(
            f"{self.base_url}/browse/",
            headers={"Accept": HTML_ACCEPT, "Referer": f"{self.base_url}/"},
            timeout=self.timeout,
        )
        response.raise_for_status()
        match = re.search(r"var\s+DGT\s*=\s*(\{.*?\});", response.text, re.S)
        if not match:
            raise RuntimeError("Could not find DGT config/nonce in page HTML")
        config = json.loads(match.group(1))
        nonce = str(config.get("nonce") or "")
        if not nonce:
            raise RuntimeError("DGT config did not contain a REST nonce")
        self.nonce = nonce
        return nonce

    def _unlock_gate(self, gate_url: str, referer: Optional[str] = None) -> None:
        """Complete the signed skip-ad verification URL to refresh dgt_verified."""
        gate_response = self.session.get(
            gate_url,
            headers={
                "Accept": HTML_ACCEPT,
                "Referer": referer or f"{self.base_url}/",
            },
            timeout=self.timeout,
        )
        gate_response.raise_for_status()
        shortlink = _find_input_value(gate_response.text, "shortlink")
        if not shortlink:
            raise RuntimeError("Gate page did not expose a verification shortlink")
        verify_response = self.session.get(
            urljoin(self.base_url + "/", shortlink),
            headers={"Accept": HTML_ACCEPT, "Referer": gate_url},
            allow_redirects=False,
            timeout=self.timeout,
        )
        if verify_response.status_code not in (200, 301, 302, 303, 307, 308):
            verify_response.raise_for_status()
        if not self.session.cookies.get("dgt_verified", domain=urlparse(self.base_url).hostname):
            # Some edge configurations only persist the cookie after the redirect.
            self.session.get(
                verify_response.headers.get("location") or gate_url,
                headers={"Accept": HTML_ACCEPT, "Referer": gate_url},
                timeout=self.timeout,
            )
            if not self.session.cookies.get("dgt_verified"):
                raise RuntimeError("Gate verification did not set dgt_verified cookie")

    # ---------------------------------------------------------------- helpers
    def _page_url(self, value: str, kind: str) -> str:
        value = value.strip()
        if value.startswith("http://") or value.startswith("https://"):
            return value
        value = value.strip("/")
        if value.startswith("series/") or value.startswith("episode/") or value.startswith("movie/"):
            return f"{self.base_url}/{value}/"
        return f"{self.base_url}/{kind}/{value}/"

    def _get_html(self, url: str, referer: Optional[str] = None) -> requests.Response:
        response = self.session.get(
            url,
            headers={
                "Accept": HTML_ACCEPT,
                "Referer": referer or f"{self.base_url}/",
            },
            timeout=self.timeout,
        )
        response.raise_for_status()
        return response

    # ----------------------------------------------------------------- search
    def search_titles(self, query: str, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """Search AnimeDekho via the JSON suggest endpoint and return title items."""
        response = self.session.get(
            f"{self.base_url}/wp-json/dgt/v1/suggest",
            params={"q": query},
            headers={"Accept": "application/json", "Referer": f"{self.base_url}/"},
            timeout=self.timeout,
        )
        response.raise_for_status()
        items = response.json().get("items", [])
        return items[:limit] if limit is not None else items

    def find_first_series(self, query: str) -> Optional[Dict[str, Any]]:
        """Return the first search result whose type is ``series``."""
        for item in self.search_titles(query):
            if item.get("type") == "series":
                return item
        return None

    # ----------------------------------------------------------------- series
    def get_series(self, series_url_or_slug: str) -> Dict[str, Any]:
        """Fetch a series page and extract metadata, seasons, and start episode."""
        url = self._page_url(series_url_or_slug, "series")
        response = self._get_html(url)
        document = response.text

        title_tag = _find_tag_by_id(document, "dgt-title")
        if not title_tag:
            raise RuntimeError(f"Series metadata node not found at {url}")
        attrs = _parse_tag_attrs(title_tag)
        snapshot = _json_attr(title_tag, "data-snapshot") or {}

        seasons: List[Dict[str, Any]] = []
        for match in re.finditer(
            r"<button\b([^>]*)>(.*?)</button>", document, re.I | re.S
        ):
            button_attrs = _parse_tag_attrs(match.group(1))
            season_value = button_attrs.get("data-season")
            if not season_value or not season_value.isdigit():
                continue
            label = html_lib.unescape(
                re.sub(r"<[^>]+>", "", match.group(2))
            ).strip()
            season_num, episode_count = _parse_season_label(label)
            seasons.append(
                {
                    "season": int(season_value),
                    "label": label,
                    "episode_count": episode_count,
                }
            )

        return {
            "url": url,
            "series_id": int(attrs.get("data-series") or snapshot.get("id") or 0),
            "start_url": attrs.get("data-start") or None,
            "series": snapshot,
            "seasons": seasons,
        }

    def get_seasons(self, series_url_or_slug: str) -> List[Dict[str, Any]]:
        """Return the seasons (with labels and episode counts) for a series."""
        return self.get_series(series_url_or_slug)["seasons"]

    # --------------------------------------------------------------- episodes
    def get_episodes(self, series_id: int, season: int = 1) -> List[Dict[str, Any]]:
        """Fetch all episodes for a series season from the JSON episodes API."""
        response = self.session.get(
            f"{self.base_url}/wp-json/dgt/v1/episodes",
            params={"series": int(series_id), "season": int(season)},
            headers={
                "Accept": "application/json",
                "Referer": f"{self.base_url}/",
            },
            timeout=self.timeout,
        )
        response.raise_for_status()
        return response.json().get("episodes", [])

    def get_episode(self, episode_url_or_slug: str) -> Dict[str, Any]:
        """Fetch an episode page and extract its embedded watch metadata."""
        url = self._page_url(episode_url_or_slug, "episode")
        response = self._get_html(url)
        document = response.text
        watch_tag = _find_tag_by_id(document, "dgt-watch")
        if not watch_tag:
            raise RuntimeError(f"Episode watch metadata node not found at {url}")
        attrs = _parse_tag_attrs(watch_tag)

        title_match = re.search(r"<title[^>]*>(.*?)</title>", document, re.I | re.S)
        page_title = (
            html_lib.unescape(re.sub(r"<[^>]+>", "", title_match.group(1))).strip()
            if title_match
            else ""
        )

        tabs_raw = _json_attr(watch_tag, "data-tabs") or []
        seasons: List[Dict[str, Any]] = []
        for tab in tabs_raw:
            label = str(tab.get("label") or "")
            season_num, episode_count = _parse_season_label(label)
            seasons.append(
                {
                    "season": tab.get("season", season_num),
                    "label": label,
                    "episode_count": episode_count,
                }
            )

        snapshot = _json_attr(watch_tag, "data-snapshot") or {}
        episode = _json_attr(watch_tag, "data-episode") or {}
        runtime_raw = attrs.get("data-runtime") or "0"
        unreleased_raw = attrs.get("data-unreleased") or "0"
        return {
            "url": url,
            "page_title": page_title,
            "series_id": int(
                attrs.get("data-series")
                or attrs.get("data-title")
                or snapshot.get("id")
                or 0
            ),
            "episode_id": int(attrs.get("data-term") or episode.get("id") or 0),
            "season": int(attrs.get("data-season") or episode.get("season") or 0),
            "unreleased": unreleased_raw == "1",
            "runtime": int(runtime_raw) if runtime_raw.isdigit() else 0,
            "next_url": attrs.get("data-next") or None,
            "prev_url": attrs.get("data-prev") or None,
            "series": snapshot,
            "episode": episode,
            "seasons": seasons,
            "vidstream": _json_attr(watch_tag, "data-vs") or {},
        }

    # ------------------------------------------------------------- watch API
    def record_view(self, post_id: int) -> Dict[str, Any]:
        """Record a view ping (POST /wp-json/dgt/v1/view)."""
        body = {"post_id": int(post_id)}
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": self.base_url,
            "Referer": f"{self.base_url}/",
        }
        if self.nonce:
            headers["X-WP-Nonce"] = self.nonce
        response = self.session.post(
            f"{self.base_url}/wp-json/dgt/v1/view",
            headers=headers,
            json=body,
            timeout=self.timeout,
        )
        if response.status_code in (401, 403):
            try:
                self._refresh_nonce()
                headers["X-WP-Nonce"] = self.nonce
                response = self.session.post(
                    f"{self.base_url}/wp-json/dgt/v1/view",
                    headers=headers,
                    json=body,
                    timeout=self.timeout,
                )
            except Exception:
                pass
        response.raise_for_status()
        return response.json()

    def get_watch_sources(
        self,
        series_id: int,
        episode_id: int,
        referer: Optional[str] = None,
    ) -> Dict[str, Any]:
        """POST to the watch API; unlock the ad gate automatically if needed."""
        watch_url = f"{self.base_url}/wp-json/dgt/v1/watch"
        body = {"post_id": int(series_id), "episode_id": int(episode_id)}
        base_headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": self.base_url,
            "Referer": referer or f"{self.base_url}/",
        }

        def post_watch(with_nonce: bool = True) -> requests.Response:
            headers = dict(base_headers)
            if with_nonce and self.nonce:
                headers["X-WP-Nonce"] = self.nonce
            return self.session.post(
                watch_url, headers=headers, json=body, timeout=self.timeout
            )

        response = post_watch(True)
        if response.status_code in (401, 403):
            payload: Dict[str, Any] = {}
            try:
                payload = response.json()
            except ValueError:
                pass
            if payload.get("code") == "rest_cookie_invalid_nonce" or not payload:
                try:
                    self._refresh_nonce()
                    response = post_watch(True)
                except Exception:
                    response = post_watch(False)
                if response.status_code == 403:
                    response = post_watch(False)
        response.raise_for_status()
        result = response.json()

        if result.get("gated"):
            gate_url = result.get("gate")
            if not gate_url:
                raise RuntimeError("Watch API returned gated response without gate URL")
            self._unlock_gate(gate_url, referer=referer)
            response = post_watch(True)
            if response.status_code in (401, 403):
                try:
                    self._refresh_nonce()
                    response = post_watch(True)
                except Exception:
                    response = post_watch(False)
                if response.status_code == 403:
                    response = post_watch(False)
            response.raise_for_status()
            result = response.json()
            if result.get("gated"):
                raise RuntimeError("Gate unlock succeeded but watch API is still gated")
        return result

    @staticmethod
    def visible_servers(watch_result: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Return embed servers in the same rank order the site displays."""
        sources = watch_result.get("sources", [])
        embeds = [
            source
            for source in sources
            if source.get("kind") == "embed" and source.get("show_embed", True)
        ]

        def rank(source: Dict[str, Any]) -> float:
            value = source.get("rank_embed")
            return float(value) if isinstance(value, (int, float)) else 9999.0

        embeds.sort(key=rank)
        return embeds

    # --------------------------------------------------------- stream resolver
    def _resolve_ravok(self, video_hash: str, embed_url: str) -> Dict[str, Any]:
        player_url = (
            f"https://ravok.buzz/player/index.php?data={video_hash}&do=getVideo"
        )
        response = self.session.post(
            player_url,
            headers={
                "User-Agent": self.user_agent,
                "Accept": "*/*",
                "Origin": "https://ravok.buzz",
                "Referer": f"https://ravok.buzz/video/{video_hash}",
                "X-Requested-With": "XMLHttpRequest",
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            },
            data={"hash": video_hash, "r": f"{self.base_url}/"},
            timeout=self.timeout,
        )
        response.raise_for_status()
        try:
            payload = response.json()
        except ValueError:
            payload = json.loads(response.text.strip())
        result = dict(payload)
        result["stream_url"] = result.get("securedLink") or result.get("videoSource")
        result["embed_url"] = embed_url
        result["player_iframe"] = f"https://ravok.buzz/video/{video_hash}"
        result["video_hash"] = video_hash
        return result

    def resolve_stream(self, embed_url: str, _depth: int = 0) -> Dict[str, Any]:
        """Resolve an embed URL (e.g. Vidstream /embed/...) to direct stream links."""
        url = urljoin(self.base_url + "/", embed_url)
        response = self._get_html(url)
        document = response.text

        video_match = re.search(
            r"(?:ravok\.buzz|as-cdn\d*\.top)/video/([a-f0-9]{16,})",
            document,
            re.I,
        )
        if video_match:
            return self._resolve_ravok(video_match.group(1), url)

        direct_match = re.search(
            r"""https?://[^\s"'<>]+\.(?:m3u8|mp4)(?:[^\s"'<>]*)""",
            document,
            re.I,
        )
        if direct_match:
            stream_url = html_lib.unescape(direct_match.group(0))
            return {
                "stream_url": stream_url,
                "securedLink": stream_url,
                "videoSource": stream_url,
                "embed_url": url,
            }

        if _depth < 2:
            for iframe_match in re.finditer(
                r"""<iframe\b[^>]*\bsrc=["']([^"']+)["']""", document, re.I
            ):
                src = html_lib.unescape(iframe_match.group(1)).strip()
                if not src or src.startswith(("about:", "data:", "javascript:")):
                    continue
                try:
                    return self.resolve_stream(urljoin(response.url, src), _depth + 1)
                except Exception:
                    continue
        raise RuntimeError(f"No stream could be resolved from embed URL: {url}")

    def close(self) -> None:
        """Close the underlying requests session."""
        self.session.close()


def main() -> None:
    client = AnimeDekhoClient()
    try:
        query = "naruto"
        results = client.search_titles(query)
        first_series = next(
            (item for item in results if item.get("type") == "series"), None
        )
        if not first_series:
            raise SystemExit(f"No series result found for {query!r}")

        series_info = client.get_series(first_series["url"])
        series_id = series_info["series_id"]
        seasons = series_info["seasons"]

        # Verify episode fetching across every season and keep season 1 details.
        season_episode_counts = {}
        first_season_episodes: List[Dict[str, Any]] = []
        for season in seasons:
            number = int(season["season"])
            episodes = client.get_episodes(series_id, number)
            season_episode_counts[str(number)] = len(episodes)
            if number == int(seasons[0]["season"]):
                first_season_episodes = episodes

        first_episode_meta = (
            first_season_episodes[0]
            if first_season_episodes
            else {
                "url": series_info.get("start_url"),
            }
        )
        episode_info = client.get_episode(first_episode_meta["url"])
        watch_info = client.get_watch_sources(
            episode_info["series_id"],
            episode_info["episode_id"],
            referer=episode_info["url"],
        )
        servers = client.visible_servers(watch_info)

        default_server = next(
            (
                srv
                for srv in servers
                if str(srv.get("server", "")).lower() == "vidstream"
            ),
            servers[0] if servers else None,
        )
        stream_info = None
        if default_server and default_server.get("embed"):
            try:
                stream_info = client.resolve_stream(default_server["embed"])
            except Exception as exc:  # keep the rest of the result usable
                stream_info = {"error": str(exc)}

        summary = {
            "query": query,
            "search_results": results,
            "first_series_result": first_series,
            "series": series_info["series"],
            "series_url": series_info["url"],
            "series_id": series_id,
            "seasons": seasons,
            "season_episode_counts": season_episode_counts,
            "first_episode": episode_info["episode"],
            "episode_page_url": episode_info["url"],
            "episode_page": {
                "series_id": episode_info["series_id"],
                "episode_id": episode_info["episode_id"],
                "season": episode_info["season"],
                "next_url": episode_info["next_url"],
                "prev_url": episode_info["prev_url"],
                "runtime": episode_info["runtime"],
                "still": episode_info["episode"].get("still"),
            },
            "servers": [
                {
                    "server": srv.get("server"),
                    "embed": srv.get("embed"),
                    "download": srv.get("download"),
                    "quality": srv.get("quality"),
                    "language": srv.get("language"),
                    "rank_embed": srv.get("rank_embed"),
                }
                for srv in servers
            ],
            "all_watch_sources": watch_info.get("sources", []),
            "batch": watch_info.get("batch"),
            "default_stream": stream_info,
        }
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    finally:
        client.close()


if __name__ == "__main__":
    main()
