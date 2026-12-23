"""High-level async API client for AnimeDekho."""

from __future__ import annotations
import asyncio
import html as html_lib
import json
import logging
import os
import re
from urllib.parse import quote, urljoin

from config.settings import settings
from utils.http import http_client
from .models import (
    SearchResult, Series, Movie, Episode, Season, Category,
    PaginatedResult, VideoServer,
)
from .parser import (
    parse_nonce, parse_search_html, parse_listing_page,
    parse_series_detail, parse_episode_page, parse_movie_page,
    parse_categories, parse_categories_html,
    RE_SERIES_URL, RE_MOVIE_URL,
)

log = logging.getLogger(__name__)
cfg = settings.site


async def _unlock_gated_watch(base_url: str, page_url: str, post_id, episode_id) -> dict | None:
    """2026-10: unlock the site's ad-verification gate in a real browser.

    Returns watch JSON with ``sources`` when the gate is cleared, else ``None``.
    Imports lazily so a deployment without Playwright/Xvfb keeps working (the
    helper simply returns None and the caller keeps the gated response).
    """
    try:
        from extractors.browser_gate import fetch_watch_unlocked, browser_available
    except Exception as e:  # pragma: no cover - import guard
        log.debug("browser_gate unavailable: %s", e)
        return None
    if not browser_available():
        log.info(
            "DGT watch gated for %s but browser unlock is unavailable "
            "(set DGT_GATE_BROWSER=on and install playwright chromium)",
            page_url,
        )
        return None
    log.info("DGT watch gated for %s — attempting browser unlock", page_url)
    return await fetch_watch_unlocked(base_url, page_url, post_id, episode_id)


class AnimeDekhoAPI:
    """All site interactions go through here."""

    def __init__(self):
        self._nonce: str | None = None

    def _live_base(self) -> str:
        """Return live AnimeDekho origin (cached rotation → env → cfg.base_url)."""
        try:
            from extractors.domains import cached_origins
            cached = cached_origins().get("animedekho")
            if cached:
                return cached.rstrip("/")
        except Exception:
            pass
        env_url = (os.environ.get("ANIMEDEKHO_BASE_URL") or os.environ.get("ANIME_SITE_URL") or "").strip()
        if env_url:
            return env_url.rstrip("/")
        return cfg.base_url.rstrip("/")

    # ── Nonce management ──────────────────────────────────────────

    async def _ensure_nonce(self, force_refresh: bool = False) -> str:
        if self._nonce and not force_refresh:
            return self._nonce
        self._nonce = None
        base = self._live_base()
        urls_to_try = [
            f"{base}/home/",
            f"{base}{cfg.series_path}/",
            f"{base}{cfg.movies_path}/",
            f"{base}/",
        ]
        last_error = None
        for url in urls_to_try:
            try:
                if force_refresh:
                    html = await http_client.get_no_cache(url)
                else:
                    html = await http_client.get(url, ttl=300)
                nonce = parse_nonce(html)
                if nonce:
                    self._nonce = nonce
                    log.info("Nonce acquired from %s: %s...", url, self._nonce[:6])
                    return self._nonce
            except Exception as e:
                last_error = e
                log.warning("Nonce fetch failed for %s: %s", url, e)
                continue
        raise RuntimeError(f"Failed to extract nonce from site: {last_error}")

    def _invalidate_nonce(self):
        self._nonce = None

    # ── Search ────────────────────────────────────────────────────

    def _register_animedekho_results(self, results: list[SearchResult]) -> None:
        """Cache AnimeDekho search titles/posters so fallback handlers avoid mangling DMCA slugs."""
        try:
            from extractors.multisource import multi_source_manager
            from utils.helpers import short_slug
            for res in results:
                meta = {
                    "source": "AnimeDekho",
                    "title": res.title,
                    "url": res.url,
                    "poster": res.poster,
                    "content_type": res.content_type,
                }
                multi_source_manager._slug_registry[res.slug] = meta
                multi_source_manager._slug_registry[short_slug(res.slug)] = meta
        except Exception:
            pass

    async def _search_animedekho(self, query: str, page: int = 1) -> list[SearchResult]:
        """Internal search against AnimeDekho DGT REST, AJAX, and GET ?s= endpoints."""
        base = self._live_base()
        # Strategy 1: Modern AnimeDekho DGT REST API search endpoint (page 1 only)
        if page == 1:
            try:
                from urllib.parse import quote_plus
                from utils.anilist import is_valid_poster_url
                queries_to_try = [query]
                clean_q = re.sub(
                    r"(?i)\s*(?:season\s*\d+|s\d+|part\s*\d+|cour\s*\d+|hindi|dubbed|subbed|multi-audio|tamil|telugu).*$",
                    "",
                    query,
                ).strip()
                if clean_q and clean_q.lower() != query.lower():
                    queries_to_try.append(clean_q)

                for q_term in queries_to_try:
                    suggest_url = f"{base}/wp-json/dgt/v1/suggest?q={quote_plus(q_term)}"
                    resp = await http_client.get(suggest_url, ttl=settings.cache.search_ttl)
                    if resp:
                        data = json.loads(resp)
                        items = data.get("items", []) if isinstance(data, dict) else []
                        if items:
                            results: list[SearchResult] = []
                            for it in items:
                                item_url = it.get("url", "")
                                if item_url.startswith("/"):
                                    item_url = urljoin(base + "/", item_url)
                                title = it.get("title", "")
                                raw_poster = it.get("poster", "")
                                poster = raw_poster if is_valid_poster_url(raw_poster) else ""
                                c_type = "movie" if it.get("type") == "movie" else "series"
                                m = (RE_MOVIE_URL if c_type == "movie" else RE_SERIES_URL).search(item_url)
                                slug = m.group(1) if m else item_url.rstrip("/").split("/")[-1]
                                results.append(SearchResult(
                                    title=title,
                                    slug=slug,
                                    url=item_url,
                                    content_type=c_type,
                                    poster=poster,
                                    source="AnimeDekho",
                                ))
                            if results:
                                self._register_animedekho_results(results)
                                log.info("AnimeDekho DGT REST search returned %d result(s) for '%s' (term: '%s')",
                                         len(results), query, q_term)
                                return results
            except Exception as e:
                log.warning("AnimeDekho DGT REST search failed for '%s': %s", query, e)

        # Strategy 2: Legacy AJAX search with nonce
        ajax_url = f"{base}/wp-admin/admin-ajax.php" if base != cfg.base_url.rstrip("/") else cfg.ajax_url
        for attempt in range(2):
            try:
                nonce = await self._ensure_nonce(force_refresh=(attempt > 0))
                vars_data = json.dumps({
                    "_wpsearch": nonce,
                    "search": query,
                    "page": page,
                })
                resp = await http_client.post(
                    ajax_url,
                    data={"action": "action_search", "vars": vars_data},
                    ttl=settings.cache.search_ttl if attempt == 0 else 0,
                )
                if resp:
                    try:
                        data = json.loads(resp)
                    except (json.JSONDecodeError, AttributeError):
                        data = None

                    if isinstance(data, dict):
                        if data.get("status") == 400 or "error" in data:
                            log.warning("AJAX search returned status 400 on attempt %d", attempt + 1)
                            self._invalidate_nonce()
                            continue
                        html = data.get("html", "")
                    else:
                        html = resp

                    if html:
                        results = parse_search_html(html)
                        if results:
                            self._register_animedekho_results(results)
                            return results
            except Exception as e:
                log.warning("AJAX search failed on attempt %d: %s", attempt + 1, e)
                self._invalidate_nonce()

        # Strategy 3: Direct WordPress GET search fallback (no nonce required!)
        log.info("Falling back to direct GET search for: %s", query)
        try:
            from urllib.parse import quote_plus
            if page > 1:
                fallback_url = f"{base}/page/{page}/?s={quote_plus(query)}"
            else:
                fallback_url = f"{base}/?s={quote_plus(query)}"
            html = await http_client.get(fallback_url, ttl=settings.cache.search_ttl)
            if html:
                results = parse_search_html(html)
                if results:
                    self._register_animedekho_results(results)
                    return results
        except Exception as e:
            log.warning("Direct GET search fallback failed for '%s': %s", query, e)

        return []

    async def search(self, query: str, page: int = 1) -> list[SearchResult]:
        """Search anime/movies prioritizing configured default source, with multi-source fallback."""
        query = query.strip()
        if not query:
            return []

        from bot.source_config import get_default_source, is_source
        default_src = await get_default_source()
        is_ad_default = is_source(default_src, "AnimeDekho")

        clean_q = re.sub(
            r"(?i)\s*(?:season\s*\d+|s\d+|part\s*\d+|cour\s*\d+|hindi|dubbed|subbed|multi-audio|tamil|telugu).*$",
            "",
            query,
        ).strip()
        has_clean = bool(clean_q and clean_q.lower() != query.lower())

        if is_ad_default:
            # 1. Primary search on AnimeDekho (default source)
            results = await self._search_animedekho(query, page=page)
            if results:
                return results

            # 2. Clean query search on AnimeDekho (strip Season/Dub suffixes)
            if has_clean:
                log.info("AnimeDekho 0 results for '%s'. Trying clean query: '%s'", query, clean_q)
                results = await self._search_animedekho(clean_q, page=page)
                if results:
                    return results

            # 3. Multi-source fallback search (AnimeDrive, ToonFlix, ToonWorld4All, RareAnimes, DeadToons, TOONo)
            log.info("AnimeDekho returned 0 results for '%s'. Querying multi-source fallback scrapers...", query)
            from extractors.multisource import multi_source_manager
            fallback_results = await multi_source_manager.search_fallback(query)
            if fallback_results:
                return fallback_results
            if has_clean:
                fallback_results = await multi_source_manager.search_fallback(clean_q)
                if fallback_results:
                    return fallback_results

            return []

        # Default source is an extractor (e.g. DeadToons, AnimeDubHindi, ToonWorld4All, etc.)
        from extractors.multisource import multi_source_manager
        log.info("Searching default source '%s' for '%s'...", default_src, query)
        results = await multi_source_manager.search_by_source(default_src, query)
        if results:
            return results

        if has_clean:
            log.info("Default source '%s' 0 results for '%s'. Trying clean query: '%s'", default_src, query, clean_q)
            results = await multi_source_manager.search_by_source(default_src, clean_q)
            if results:
                return results

        # Fallback 1: AnimeDekho
        log.info("Default source '%s' returned 0 results for '%s'. Falling back to AnimeDekho...", default_src, query)
        results = await self._search_animedekho(query, page=page)
        if results:
            return results
        if has_clean:
            results = await self._search_animedekho(clean_q, page=page)
            if results:
                return results

        # Fallback 2: Remaining multi-source scrapers
        log.info("AnimeDekho returned 0 results for '%s'. Querying remaining fallback scrapers...", query)
        fallback_results = await multi_source_manager.search_fallback(query, exclude_source=default_src)
        if fallback_results:
            return fallback_results
        if has_clean:
            fallback_results = await multi_source_manager.search_fallback(clean_q, exclude_source=default_src)
            if fallback_results:
                return fallback_results

        return []

    # ── Listings ──────────────────────────────────────────────────

    async def get_recent_series(self, page: int = 1) -> PaginatedResult:
        base = self._live_base()
        url = f"{base}{cfg.series_path}/"
        if page > 1:
            url = f"{base}{cfg.series_path}/page/{page}/"
        html = await http_client.get(url, ttl=settings.cache.listing_ttl)
        result = parse_listing_page(html, RE_SERIES_URL, "series")
        result.current_page = page
        return result

    async def get_recent_movies(self, page: int = 1) -> PaginatedResult:
        base = self._live_base()
        url = f"{base}{cfg.movies_path}/"
        if page > 1:
            url = f"{base}{cfg.movies_path}/page/{page}/"
        html = await http_client.get(url, ttl=settings.cache.listing_ttl)
        result = parse_listing_page(html, RE_MOVIE_URL, "movie")
        result.current_page = page
        return result

    # ── Detail pages ──────────────────────────────────────────────

    def _candidate_bases(self) -> list[str]:
        bases: list[str] = []
        try:
            from extractors.domains import cached_origins
            cached = cached_origins().get("animedekho")
            if cached:
                bases.append(cached.rstrip("/"))
        except Exception:
            pass
        for b in (cfg.base_url, getattr(cfg, "fallback_base_url", "")):
            b = (b or "").rstrip("/")
            if b and b not in bases:
                bases.append(b)
        return bases or ["https://animedekho.tv"]

    async def _fetch_with_domain_fallback_meta(self, path: str, *, no_cache: bool = False) -> tuple[str, str]:
        """Try live domain first, fall back to alternate domain; return ``(html, base_used)``."""
        from extractors import reliability as _rel
        last_err: Exception | None = None
        for base in self._candidate_bases():
            u = f"{base}{path}"
            if _rel.is_host_benched(u):
                continue
            try:
                html = await (http_client.get_no_cache(u) if no_cache else http_client.get(u))
                return html, base
            except Exception as e:
                last_err = e
                status = getattr(getattr(e, "response", None), "status_code", 0) or getattr(e, "status", 0)
                msg = str(e)
                if status == 404 or "404" in msg:
                    # Page does not exist on the live site — fallback domains won't help.
                    raise
                is_403 = status == 403 or "403" in msg or "forbidden" in msg.lower()
                log.warning("AnimeDekho fetch %s for %s (%s), trying next domain...",
                            "403 Forbidden" if is_403 else "failed", u, e)
                continue
        raise last_err or RuntimeError(f"AnimeDekho fetch failed for {path}")

    async def _fetch_with_domain_fallback(self, path: str) -> str:
        """V2 #7-#10 + V3 #9: try live .tv domain first, fall back to legacy .app.

        Raises the last error if both fail so callers can use the
        multi-source fallback instead of showing a bare 403. A 403 is never
        treated as success — it is logged distinctly with full diagnostics.
        """
        html, _ = await self._fetch_with_domain_fallback_meta(path)
        return html

    async def _fetch_with_path_fallback(self, paths: list[str]) -> tuple[str, str]:
        """Try each path (e.g. ``/episode/<slug>/`` then legacy ``/epi/<slug>/``) on live domain."""
        last_err: Exception | None = None
        for idx, path in enumerate(paths):
            try:
                html, base = await self._fetch_with_domain_fallback_meta(path)
                return html, f"{base.rstrip('/')}{path}"
            except Exception as e:
                last_err = e
                msg = str(e)
                status = getattr(getattr(e, "response", None), "status_code", 0) or getattr(e, "status", 0)
                if (status == 404 or "404" in msg) and idx + 1 < len(paths):
                    continue
                raise
        raise last_err or RuntimeError("AnimeDekho fetch failed")

    async def get_series(self, slug: str) -> Series:
        series_paths = list(dict.fromkeys([f"{cfg.series_path}/{slug}/", f"/series-hindi/{slug}/"]))
        try:
            html, _ = await self._fetch_with_path_fallback(series_paths)
            series = parse_series_detail(html, slug)
        except Exception as e:
            # V2 #7-#10: log 403 distinctly, then retry base slug.
            log.warning("get_series 403/fetch failed for '%s' (%s)", slug, e)
            clean_s = re.sub(r'-(?:season-\d+|s\d+|part-\d+|cour-\d+|hindi|dubbed|subbed)$', '', slug)
            if clean_s != slug:
                log.info("get_series failed for '%s', retrying base slug '%s'", slug, clean_s)
                clean_paths = list(dict.fromkeys([f"{cfg.series_path}/{clean_s}/", f"/series-hindi/{clean_s}/"]))
                html, _ = await self._fetch_with_path_fallback(clean_paths)
                series = parse_series_detail(html, clean_s)
            else:
                raise e

        # If DGT series ID and season tabs are present, fetch dynamic episodes for all seasons
        if series.dgt_series_id and series.dgt_seasons:
            try:
                base = self._live_base()
                async def _fetch_dgt_season(s_num: int):
                    ep_url = f"{base}/wp-json/dgt/v1/episodes?series={series.dgt_series_id}&season={s_num}"
                    try:
                        raw = await http_client.get(ep_url, ttl=settings.cache.listing_ttl)
                        if raw:
                            data = json.loads(raw)
                            return s_num, data.get("episodes", [])
                    except Exception as ex:
                        log.warning("Failed to fetch DGT episodes for series %s S%s: %s", series.slug, s_num, ex)
                    return s_num, []

                season_results = await asyncio.gather(
                    *[_fetch_dgt_season(s_num) for s_num in series.dgt_seasons],
                    return_exceptions=True
                )

                has_dgt_episodes = False
                for item in season_results:
                    if isinstance(item, tuple):
                        s_num, ep_list = item
                        if ep_list:
                            has_dgt_episodes = True
                            dgt_season = Season(number=s_num)
                            for it in ep_list:
                                ep_num = int(it.get("episode") or 0)
                                ep_page_url = it.get("url", "")
                                m_slug = re.search(r"/(?:episode|epi)/([^/?#]+)/?", ep_page_url)
                                it_slug = m_slug.group(1) if m_slug else f"{series.slug}-{s_num}x{ep_num}"
                                ep_title = it.get("name") or it.get("label") or f"Episode {ep_num}"
                                dgt_season.episodes.append(Episode(
                                    number=ep_num,
                                    slug=it_slug,
                                    season=s_num,
                                    title=ep_title,
                                    page_url=ep_page_url,
                                    post_id=int(it.get("id") or 0),
                                    dgt_post_id=series.dgt_series_id,
                                    dgt_episode_id=int(it.get("id") or 0),
                                ))
                            dgt_season.episodes.sort(key=lambda x: x.number)
                            series.seasons[s_num] = dgt_season

                if has_dgt_episodes:
                    log.info("Populated %d season(s) with %d episodes from DGT REST for series '%s'",
                             len(series.seasons), series.total_episodes, series.slug)
            except Exception as e:
                log.warning("DGT REST season fetch error for series %s: %s", series.slug, e)

        try:
            from utils.anilist import resolve_best_poster
            best = await resolve_best_poster(series.title, series.poster, is_movie=False)
            if best:
                series.poster = best
        except Exception as e:
            log.debug("AniList poster resolution error for series %s: %s", slug, e)
        return series

    async def get_episode(self, ep_slug: str) -> Episode:
        ep_paths = list(dict.fromkeys([f"{cfg.episode_path}/{ep_slug}/", f"/epi/{ep_slug}/"]))
        try:
            html, url = await self._fetch_with_path_fallback(ep_paths)
        except Exception as e:
            log.warning("get_episode fetch failed for '%s' (%s)", ep_slug, e)
            raise

        # The site requires visiting a verification shortlink before
        # server data is shown. Extract and visit it, then re-fetch.
        shortlink_match = re.search(
            r'name=["\']shortlink["\'][^>]*value=["\']([^"\']+)["\']',
            html,
        )
        if shortlink_match:
            shortlink = html_lib.unescape(shortlink_match.group(1).strip())
            if shortlink.startswith("/"):
                shortlink = urljoin(url, shortlink)
            log.debug("Visiting verification shortlink: %s", shortlink)
            try:
                # Visit the shortlink — this sets the verification cookie
                await http_client.get_no_cache(shortlink)
                # Re-fetch the episode page — servers are now visible
                html = await http_client.get_no_cache(url)
            except Exception as e:
                log.warning("Verification shortlink failed: %s", e)

        episode = parse_episode_page(html, ep_slug)

        # DGT Watch API for dynamic servers
        dgt_pid = episode.dgt_post_id or episode.post_id
        if dgt_pid and episode.dgt_episode_id:
            try:
                base = self._live_base()
                ep_page_url = episode.page_url or f"{base}{cfg.episode_path}/{ep_slug}/"
                watch_data = await self._fetch_watch_data(dgt_pid, episode.dgt_episode_id, referer=ep_page_url)
                # 2026-10: the site gated /watch behind an ad-verification step.
                # When the plain path comes back gated, unlock it in a real
                # browser context (non-headless under Xvfb) and retry.
                if watch_data.get("gated") and not watch_data.get("sources"):
                    unlocked = await _unlock_gated_watch(
                        base, ep_page_url,
                        dgt_pid, episode.dgt_episode_id,
                    )
                    if unlocked:
                        watch_data = unlocked
                dgt_sources = watch_data.get("sources", [])
                dgt_servers = self._parse_dgt_sources(dgt_sources)
                if dgt_servers:
                    episode.servers = dgt_servers
                    log.info("DGT Watch API returned %d server(s) for episode '%s'", len(dgt_servers), ep_slug)
            except Exception as e:
                log.warning("DGT Watch API failed for episode '%s': %s", ep_slug, e)

        return episode

    def _parse_dgt_sources(self, sources: list[dict]) -> list[VideoServer]:
        dgt_servers: list[VideoServer] = []
        base = self._live_base()
        for idx, src in enumerate(sources):
            server_name = src.get("server") or f"Server {idx+1}"
            embed_url = (src.get("embed") or "").strip()
            dl_url = (src.get("download") or "").strip()
            if embed_url.startswith("/"):
                embed_url = urljoin(base + "/", embed_url)
            if dl_url.startswith("/"):
                dl_url = urljoin(base + "/", dl_url)
            sid = int(src.get("id")) if str(src.get("id")).isdigit() else idx
            show_embed = src.get("show_embed", True)
            preferred_url = embed_url if (embed_url and show_embed) else (dl_url or embed_url)
            alt_url = dl_url if preferred_url == embed_url and dl_url and dl_url != embed_url else (
                embed_url if preferred_url == dl_url and embed_url and embed_url != dl_url else ""
            )
            if preferred_url:
                dgt_servers.append(VideoServer(
                    name=server_name,
                    server_id=sid,
                    proxy_url=preferred_url,
                    fallback_url=alt_url,
                ))
            elif dl_url:
                dgt_servers.append(VideoServer(
                    name=f"{server_name} (DL)",
                    server_id=sid,
                    proxy_url=dl_url,
                ))
        return dgt_servers

    async def _fetch_watch_data(self, post_id: int | str, episode_id: int | str, referer: str = "") -> dict:
        base = self._live_base()
        watch_url = f"{base}/wp-json/dgt/v1/watch"
        post_body = json.dumps({
            "post_id": post_id,
            "episode_id": episode_id,
        })
        watch_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
            "Origin": base.rstrip("/"),
            "Referer": referer or f"{base}/",
        }
        watch_resp = await http_client.post(
            watch_url,
            data=post_body,
            headers=watch_headers,
        )
        if not watch_resp:
            return {}
        try:
            watch_data = json.loads(watch_resp)
        except Exception:
            return {}

        # Handle DGT Gate if present
        if watch_data.get("gated") and watch_data.get("gate"):
            gate_url = watch_data.get("gate")
            if gate_url.startswith("/"):
                gate_url = urljoin(base, gate_url)
            log.info("DGT watch endpoint gated; unlocking via gate URL: %s", gate_url)
            try:
                gate_html = await http_client.get_no_cache(gate_url, headers={"Referer": watch_headers["Referer"]})
                verify_url = None
                shortlink_match = re.search(
                    r'name=["\']shortlink["\'][^>]*value=["\']([^"\']+)["\']',
                    gate_html or "",
                )
                if shortlink_match:
                    verify_url = shortlink_match.group(1)
                else:
                    verify_match = re.search(
                        r'(https?://[^\s"\'<>]+\?dgt_verify=[^\s"\'<>]+)',
                        gate_html or "",
                    )
                    if verify_match:
                        verify_url = verify_match.group(1)

                if verify_url:
                    verify_url = html_lib.unescape(verify_url)
                    if verify_url.startswith("/"):
                        verify_url = urljoin(base, verify_url)
                    log.info("Visiting DGT verification URL: %s", verify_url)
                    await http_client.get_no_cache(verify_url, headers={"Referer": gate_url})
                    # Re-fetch watch data now that verification cookie is set
                    watch_resp = await http_client.post(
                        watch_url,
                        data=post_body,
                        headers=watch_headers,
                    )
                    if watch_resp:
                        watch_data = json.loads(watch_resp)
            except Exception as e:
                log.warning("Failed to unlock DGT gate: %s", e)

        return watch_data

    async def get_movie(self, slug: str) -> Movie:
        movie_paths = list(dict.fromkeys([f"{cfg.movies_path}/{slug}/", f"/movie-hindi/{slug}/"]))
        try:
            html, url = await self._fetch_with_path_fallback(movie_paths)
        except Exception as e:
            log.warning("get_movie fetch failed for '%s' (%s)", slug, e)
            raise

        # Same verification shortlink flow as episodes
        shortlink_match = re.search(
            r'name=["\']shortlink["\'][^>]*value=["\']([^"\']+)["\']',
            html,
        )
        if shortlink_match:
            shortlink = html_lib.unescape(shortlink_match.group(1).strip())
            if shortlink.startswith("/"):
                shortlink = urljoin(url, shortlink)
            log.debug("Visiting verification shortlink: %s", shortlink)
            try:
                await http_client.get_no_cache(shortlink)
                html = await http_client.get_no_cache(url)
            except Exception as e:
                log.warning("Verification shortlink failed: %s", e)

        movie = parse_movie_page(html, slug)

        # DGT Watch API for dynamic movie servers
        movie_post_id = movie.dgt_post_id or movie.post_id
        if movie_post_id:
            try:
                base = self._live_base()
                movie_page_url = getattr(movie, "page_url", None) or movie.url or f"{base}{cfg.movies_path}/{slug}/"
                watch_data = await self._fetch_watch_data(movie_post_id, 0, referer=movie_page_url)
                if watch_data.get("gated") and not watch_data.get("sources"):
                    unlocked = await _unlock_gated_watch(
                        base, movie_page_url,
                        movie_post_id, 0,
                    )
                    if unlocked:
                        watch_data = unlocked
                dgt_sources = watch_data.get("sources", [])
                dgt_servers = self._parse_dgt_sources(dgt_sources)
                if dgt_servers:
                    movie.servers = dgt_servers
                    log.info("DGT Watch API returned %d server(s) for movie '%s'", len(dgt_servers), slug)
            except Exception as e:
                log.warning("DGT Watch API failed for movie '%s': %s", slug, e)

        try:
            from utils.anilist import resolve_best_poster
            best = await resolve_best_poster(movie.title, movie.poster, is_movie=True)
            if best:
                movie.poster = best
        except Exception as e:
            log.debug("AniList poster resolution error for movie %s: %s", slug, e)
        return movie

    # ── Video server resolution ───────────────────────────────────

    async def _resolve_single_target(self, target_url: str, server: VideoServer) -> bool:
        """Resolve a single proxy/embed/download URL into *server*. Returns True if resolved."""
        from extractors.shortener import detect_and_bypass, is_shortener
        from extractors.resolver import is_player_url

        base = self._live_base()
        low = target_url.lower()

        # Direct media stream — no intermediate fetch needed
        if re.search(r"\.(?:m3u8|mp4|mkv|webm)(?:[?#]|$)", low):
            server.direct_url = target_url
            server.video_type = "m3u8" if ".m3u8" in low else "mp4"
            return True

        # External direct player / CDN / locker URL (already unwrapped from ?trdekho=)
        is_site_wrapper = (
            "trdekho=" in low
            or "trembed=" in low
            or "/player.php" in low
            or "/download.php" in low
            or "/download2.php" in low
            or "/embed/" in low
            or "/aaa/" in low
        )
        if not is_site_wrapper and (is_player_url(target_url) or any(
            h in low for h in ("hubcloud", "gamerxyt", "hubdrive", "gdflix", "pixeldrain")
        )):
            if is_shortener(target_url):
                target_url = await detect_and_bypass(target_url)
            server.player_url = target_url
            return True

        # Step 1: Fetch the proxy page (may be a redirect itself)
        final_url, html = await http_client.get_with_redirects(
            target_url,
            headers={"Referer": base + "/"},
        )
        html_clean = html_lib.unescape((html or "").replace("\\/", "/"))

        # Step 2: If the whole page landed on a shortener, bypass it
        if is_shortener(final_url):
            bypassed = await detect_and_bypass(final_url)
            if bypassed and bypassed != final_url:
                final_url, html = await http_client.get_with_redirects(bypassed)
                html_clean = html_lib.unescape((html or "").replace("\\/", "/"))

        # Step 3: Look for <iframe src="..."> in the page
        iframe_match = re.search(
            r'<iframe[^>]+(?:src|data-src)\s*=\s*["\']([^"\']+)["\']',
            html_clean,
            re.IGNORECASE,
        )
        if iframe_match:
            iframe_src = urljoin(final_url or base + "/", iframe_match.group(1).strip())
            if not is_player_url(iframe_src) and is_shortener(iframe_src):
                iframe_src = await detect_and_bypass(iframe_src)
            server.player_url = iframe_src
            return True

        # Step 4: Check for shortener / locker / player links in the page body
        for href_cand in re.findall(
            r'href\s*=\s*["\']?(https?://[^\s"\'<>]+)["\']?',
            html_clean,
        ):
            if is_shortener(href_cand):
                bypassed = await detect_and_bypass(href_cand)
                if bypassed:
                    server.player_url = bypassed
                    return True
            if any(h in href_cand.lower() for h in ("hubcloud", "gamerxyt", "hubdrive", "gdflix", "pixeldrain")):
                server.player_url = href_cand
                return True

        # Step 5: Scan for direct video URLs in HTML / <source> / inline JS
        m2 = re.search(
            r'(?:src|url|file)\s*[=:]\s*["\']?(https?://[^\s"\'<>"]+\.(?:m3u8|mp4)(?:[^\s"\'<>"]*))',
            html_clean,
            re.IGNORECASE,
        )
        if m2:
            server.direct_url = m2.group(1)
            server.video_type = "m3u8" if ".m3u8" in m2.group(1).lower() else "mp4"
            return True

        return False

    async def resolve_server(self, server: VideoServer) -> VideoServer:
        """
        Fetch proxy URL, bypass shorteners if needed, and extract the
        real player/stream URL.
        """
        if not server.proxy_url and not server.fallback_url:
            return server
        for cand_url in [u for u in (server.proxy_url, server.fallback_url) if u]:
            try:
                if await self._resolve_single_target(cand_url, server):
                    return server
            except Exception as e:
                log.warning("Failed to resolve server %s (%s): %s", server.name, cand_url[:60], e)
        # Fallback: if server still has no player_url or direct_url, keep proxy_url
        if not server.player_url and not server.direct_url and server.proxy_url:
            server.player_url = server.proxy_url
        return server

    async def resolve_all_servers(self, servers: list[VideoServer]) -> list[VideoServer]:
        """Resolve all servers with bounded concurrency, returning available ones in priority order."""
        from config.settings import settings
        preferred = settings.site.preferred_servers

        def _server_priority(srv):
            name_lower = srv.name.lower()
            for i, pref in enumerate(preferred):
                if pref.lower() in name_lower:
                    return i
            return len(preferred)

        sorted_servers = sorted(servers, key=_server_priority)
        sem = asyncio.Semaphore(5)

        async def _bounded_resolve(srv: VideoServer) -> VideoServer:
            async with sem:
                return await asyncio.wait_for(self.resolve_server(srv), timeout=20.0)

        tasks = [_bounded_resolve(s) for s in sorted_servers]
        resolved = await asyncio.gather(*tasks, return_exceptions=True)
        available = [s for s in resolved if isinstance(s, VideoServer) and s.is_available]

        available.sort(key=_server_priority)
        return available

    # ── Categories ────────────────────────────────────────────────

    async def get_categories(self) -> list[Category]:
        base = self._live_base()
        # Primary: WP REST API (fast, includes item counts)
        cat_api = f"{base}/wp-json/wp/v2/categories" if base != cfg.base_url.rstrip("/") else cfg.category_api
        url = f"{cat_api}?per_page=50&orderby=count&order=desc&_fields=id,name,slug,count"
        try:
            data = await http_client.get_json(url, ttl=settings.cache.categories_ttl)
            cats = parse_categories(data)
            if cats:
                return cats
        except Exception as e:
            # wp-json is often Cloudflare-blocked and returns HTML instead
            log.warning("Category API failed (%s), falling back to HTML scraping", e)

        # Fallback: scrape /category/<slug>/ links from the site pages
        for page_url in (f"{base}/", f"{base}{cfg.series_path}/"):
            try:
                html = await http_client.get(page_url, ttl=settings.cache.categories_ttl)
                cats = parse_categories_html(html)
                if cats:
                    return cats
            except Exception as e:
                log.warning("Category scrape failed for %s: %s", page_url, e)

        return []

    async def get_category_items(self, cat_slug: str, page: int = 1) -> PaginatedResult:
        base = self._live_base()
        url = f"{base}/category/{cat_slug}/"
        if page > 1:
            url = f"{base}/category/{cat_slug}/page/{page}/"
        html = await http_client.get(url, ttl=settings.cache.listing_ttl)
        # Category pages can have both series and movies
        series_res = parse_listing_page(html, RE_SERIES_URL, "series")
        movie_res = parse_listing_page(html, RE_MOVIE_URL, "movie")
        seen_slugs = {it.slug for it in series_res.items}
        merged = list(series_res.items)
        for mv in movie_res.items:
            if mv.slug not in seen_slugs:
                seen_slugs.add(mv.slug)
                merged.append(mv)
        return PaginatedResult(
            items=merged,
            current_page=page,
            max_page=max(series_res.max_page, movie_res.max_page, 1),
        )


# Singleton
api = AnimeDekhoAPI()
api_client = api
