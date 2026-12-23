"""ToonWorld4All extractor — fallback source for high quality anime & multi-audio series."""

from __future__ import annotations
import asyncio
import logging
import re
from urllib.parse import quote_plus, urljoin
from bs4 import BeautifulSoup
import requests

from utils.proxy import create_scraper
from utils.anilist import is_valid_poster_url

log = logging.getLogger(__name__)


def _get_scraper() -> requests.Session:
    from extractors._base import get_shared_scraper
    return get_shared_scraper()


class ToonWorld4AllExtractor:
    """Extracts anime and cartoons from ToonWorld4All (toonworld4all.me)."""

    def __init__(self):
        self._base_url = "https://toonworld4all.me"

    def _get_scraper(self) -> requests.Session:
        return _get_scraper()


    async def search(self, query: str) -> list[dict]:
        """Search ToonWorld4All catalog."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._sync_search, query)

    def _sync_search(self, query: str) -> list[dict]:
        s = _get_scraper()
        from extractors import domains
        from extractors._base import clean_search_query, parse_wordpress_articles
        domains.live_base(self, "toonworld4all")
        search_query = clean_search_query(query)
        url = f"{self._base_url}/?s={quote_plus(search_query)}"

        try:
            r = s.get(url, timeout=12)
            if r.status_code != 200:
                return []
            return parse_wordpress_articles(
                r.text,
                source_name="ToonWorld4All",
                base_url=self._base_url,
                exclude_href_parts=("how-to-download", "anime-shows-list"),
            )
        except Exception as e:
            log.warning("ToonWorld4All search failed for '%s': %s", query, e)
            return []

    async def get_recent(self, page: int = 1) -> list[dict]:
        """Fetch recently released anime from ToonWorld4All."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._sync_get_recent, page)

    def _sync_get_recent(self, page: int = 1) -> list[dict]:
        s = _get_scraper()
        from extractors import domains
        from extractors._base import parse_wordpress_articles
        domains.live_base(self, "toonworld4all")
        url = f"{self._base_url}/page/{page}/" if page > 1 else self._base_url
        try:
            r = s.get(url, timeout=12)
            if r.status_code != 200:
                return []
            return parse_wordpress_articles(
                r.text,
                source_name="ToonWorld4All",
                base_url=self._base_url,
                exclude_href_parts=("how-to-download", "anime-shows-list"),
            )
        except Exception as e:
            log.warning("ToonWorld4All get_recent failed (page %d): %s", page, e)
            return []


    async def resolve_episode(
        self,
        anime_title: str,
        season: int = 1,
        episode: int = 1,
        quality_pref: str = "1080p",
    ) -> dict | None:
        """Resolve episode stream/download link from ToonWorld4All."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, self._sync_resolve, anime_title, season, episode, quality_pref
        )

    def _sync_resolve(
        self,
        anime_title: str,
        season: int,
        episode: int,
        quality_pref: str,
    ) -> dict | None:
        s = _get_scraper()
        search_results = self._sync_search(anime_title)
        if not search_results:
            return None

        # V3 #5: confident title match (no single-keyword guess).
        from extractors._base import pick_confident_post
        target_post = pick_confident_post(search_results, anime_title, season)

        if not target_post:
            log.info("ToonWorld4All: No verified season %d post for '%s'", season, anime_title)
            return None

        post_url = target_post["url"]
        try:
            r = s.get(post_url, timeout=12)
            if r.status_code != 200:
                return None
            soup = BeautifulSoup(r.text, "html.parser")
            content = soup.find("div", class_=lambda c: c and ("entry-content" in c or "post-content" in c))
            if not content:
                content = soup

            # Match episode in archive link or redirect link
            ep_patterns = [
                re.compile(rf"-{season}x0*{episode}\b", re.I),
                re.compile(rf"episode.*{season}x0*{episode}\b", re.I),
                re.compile(rf"(?:ep|episode)\s*0*{episode}\b", re.I),
            ]

            fallback_res: dict | None = None
            for a in content.find_all("a", href=True):
                href = urljoin(post_url, a["href"].strip())
                txt = a.get_text(" ", strip=True).lower()
                if not any(pat.search(href) or pat.search(txt) for pat in ep_patterns):
                    continue

                resolved_url = href
                detected_q = "Unknown"
                alternates: list[str] = []
                size_mb = None
                unpacked_ok = False

                # Unpack archive.toonworld4all episode page via window.__PROPS__
                if "archive.toonworld4all" in href or "redirect" in href:
                    try:
                        import json
                        from utils.anime_match import normalize_quality, parse_size_mb, qualities_match

                        r_arch = s.get(href, headers={"Referer": post_url}, timeout=12)
                        if r_arch.status_code == 200:
                            m_arch_props = re.search(r"window\.__PROPS__\s*=\s*(\{.*?\});", r_arch.text, re.S)
                            redirect_candidates: list[str] = []
                            if m_arch_props:
                                props_outer = json.loads(m_arch_props.group(1))
                                inner = (props_outer.get("data") or {})
                                if isinstance(inner.get("data"), dict):
                                    inner = inner["data"]
                                encodes = inner.get("encodes") or []
                                if isinstance(encodes, list) and encodes:
                                    # Rank encodes matching quality_pref (or closest) and preferred hosts
                                    _host_rank = {"hubcloud": 0, "gdflix": 1, "filepress": 2, "mega": 3}
                                    scored_encodes = []
                                    for enc in encodes:
                                        res_str = normalize_quality(enc.get("resolution") or "")
                                        enc_size = parse_size_mb((enc.get("readable") or {}).get("size", ""))
                                        q_exact = qualities_match(quality_pref, res_str, size=enc_size) if quality_pref else True
                                        files = sorted(
                                            [f for f in (enc.get("files") or []) if f.get("link")],
                                            key=lambda f: _host_rank.get(str(f.get("host", "")).lower(), 9),
                                        )
                                        if files:
                                            best_hr = _host_rank.get(str(files[0].get("host", "")).lower(), 9)
                                            scored_encodes.append((0 if q_exact else 1, best_hr, res_str, enc_size, files))
                                    scored_encodes.sort(key=lambda x: (x[0], x[1]))
                                    if scored_encodes:
                                        _, _, detected_q, size_mb, _ = scored_encodes[0]
                                        # Gather top preferred links across up to 3 matching encodes
                                        # so a dead/shrinkme-redirected first encode falls over cleanly.
                                        want_exact = scored_encodes[0][0] == 0
                                        for q_flag, _, _, _, enc_files in scored_encodes[:3]:
                                            if want_exact and q_flag != 0:
                                                continue
                                            for f in enc_files[:2]:
                                                full_l = urljoin(r_arch.url, f["link"])
                                                if full_l not in redirect_candidates:
                                                    redirect_candidates.append(full_l)

                            if not redirect_candidates:
                                soup_arch = BeautifulSoup(r_arch.text, "html.parser")
                                redirect_candidates = [
                                    urljoin(r_arch.url, a_arch["href"])
                                    for a_arch in soup_arch.find_all("a", href=True)
                                    if "redirect" in a_arch["href"]
                                ]

                            extracted_urls: list[str] = []
                            for redir_full in redirect_candidates[:6]:
                                try:
                                    r_red = s.get(redir_full, headers={"Referer": r_arch.url}, timeout=10)
                                    m_props = re.search(r"window\.__PROPS__\s*=\s*(\{.*?\});", r_red.text, re.S)
                                    if m_props:
                                        props = json.loads(m_props.group(1))
                                        link_info = props.get("link") or {}
                                        dom = link_info.get("domain", "")
                                        hid = link_info.get("hidden", "")
                                        cand = ""
                                        if dom and hid:
                                            root_dl = dom.rstrip("/") + "/" + hid
                                            cand = root_dl.replace("/video/", "/drive/")
                                        elif props.get("destination"):
                                            cand = props["destination"]
                                        if cand and cand not in extracted_urls:
                                            extracted_urls.append(cand)
                                except Exception as re_err:
                                    log.debug("ToonWorld4All redirect step failed: %s", re_err)

                            if extracted_urls:
                                resolved_url = extracted_urls[0]
                                alternates = extracted_urls[1:]
                                unpacked_ok = True
                                log.info("ToonWorld4All: Extracted %d mirror(s) [%s]: %s",
                                         len(extracted_urls), detected_q, resolved_url[:80])
                    except Exception as arch_err:
                        log.warning("ToonWorld4All archive unpack note: %s", arch_err)

                candidate_res = {
                    "url": resolved_url,
                    "quality": detected_q,
                    "requested_quality": quality_pref,
                    "detected_quality": detected_q,
                    "verified_quality": detected_q,
                    "size_mb": size_mb,
                    "source": "ToonWorld4All",
                    "poster": target_post.get("poster"),
                    "alternates": alternates,
                }
                if unpacked_ok or ("archive.toonworld4all" not in resolved_url and "redirect" not in resolved_url):
                    return candidate_res
                if fallback_res is None:
                    fallback_res = candidate_res

            if fallback_res is not None:
                return fallback_res
        except Exception as e:
            log.warning("ToonWorld4All resolve error for %s: %s", post_url, e)

        return None


toonworld4all = ToonWorld4AllExtractor()
