"""AnimeDrive extractor — secondary high-speed source with HubCloud / direct Google stream resolution."""

from __future__ import annotations
import asyncio
import base64
import html as html_mod
import json
import logging
import re
import urllib.parse
from urllib.parse import quote_plus, urljoin
from bs4 import BeautifulSoup
import requests

from utils.proxy import aiohttp_proxy_kwargs, create_scraper
from extractors._base import (
    clean_search_query,
    get_shared_scraper,
    parse_wordpress_articles,
)

log = logging.getLogger(__name__)


def _get_scraper() -> requests.Session:
    return get_shared_scraper()


def is_playable_media_url(url: str) -> bool:
    """Return True if URL is likely a playable direct video stream or file, not an ad shortener or landing page."""
    if not url or not url.startswith("http"):
        return False
    u = url.lower()
    # Ad shorteners or file lockers with interactive captchas/landing pages
    unplayable_domains = [
        "exe.io", "cuty.io", "cutt.ly", "gplinks", "vshort", "droplink",
        "filepress", "ouo.io", "linkvertise", "shrinkme", "shareus", "gofile.io"
    ]
    if any(bad in u for bad in unplayable_domains):
        return False
    # Known video stream / direct file patterns
    if any(ext in u for ext in (".m3u8", ".mpd", ".mp4", ".mkv", ".webm", ".ts", ".zip")):
        return True
    if any(dom in u for dom in (
        "googleusercontent.com", "drive.google.com", "mega.nz", "workers.dev",
        "storage.googleapis.com", "cloudflarestorage.com", "r2.dev", "pixeldrain",
    )):
        return True
    return False


def _decode_animedrive_dl(href: str) -> str | None:
    """Decode reversed base64 URL from /dl/<base64>."""
    try:
        if "/dl/" not in href:
            return None
        raw = href.split("/dl/")[1].split("?")[0]
        padded = raw + "=" * (-len(raw) % 4)
        dec = base64.b64decode(padded).decode("utf-8", errors="ignore")
        return dec[::-1]
    except Exception as e:
        log.debug("Failed to decode AnimeDrive dl link '%s': %s", href, e)
        return None


class AnimeDriveExtractor:
    """Extracts 4K, 1080p, 720p, 480p anime streams & movies from AnimeDrive (animedrive.in)."""

    def __init__(self):
        self._base_url = "https://animedrive.in"
        self._fallback_url = "https://animedrive.cc"

    def _get_scraper(self) -> requests.Session:
        return _get_scraper()

    async def search(self, query: str) -> list[dict]:
        """Search AnimeDrive catalog for anime series or movies."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._sync_search, query)

    def _sync_search(self, query: str) -> list[dict]:
        s = _get_scraper()
        from extractors import domains
        domains.live_base(self, "animedrive")
        search_query = clean_search_query(query)

        queries_to_try = [search_query]
        if ":" in search_query:
            queries_to_try.append(search_query.split(":")[0].strip())
        if " - " in search_query:
            queries_to_try.append(search_query.split(" - ")[0].strip())

        bases = list(dict.fromkeys([self._base_url, self._fallback_url]))
        for q_attempt in queries_to_try:
            for base in bases:
                url = f"{base}/?s={quote_plus(q_attempt)}"
                try:
                    r = s.get(url, timeout=25)
                    if r.status_code != 200 or domains._is_parked(getattr(r, "url", url), r.text):
                        continue
                    results = parse_wordpress_articles(
                        r.text, source_name="AnimeDrive", base_url=base,
                    )
                    if results:
                        return results
                except Exception as e:
                    log.warning("AnimeDrive search failed on %s for '%s': %s", base, q_attempt, e)
                    continue
        return []

    async def get_recent(self, page: int = 1) -> list[dict]:
        """Fetch recently released anime from AnimeDrive."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._sync_get_recent, page)

    def _sync_get_recent(self, page: int = 1) -> list[dict]:
        s = self._get_scraper()
        from extractors import domains
        domains.live_base(self, "animedrive")
        for base in dict.fromkeys([self._base_url, self._fallback_url]):
            url = f"{base}/page/{page}/" if page > 1 else base
            try:
                r = s.get(url, timeout=25)
                if r.status_code != 200 or domains._is_parked(getattr(r, "url", url), r.text):
                    continue
                results = parse_wordpress_articles(
                    r.text, source_name="AnimeDrive", base_url=base,
                )
                if results:
                    return results
            except Exception as e:
                log.warning("AnimeDrive get_recent failed on %s (page %d): %s", base, page, e)
                continue
        return []


    async def get_series_episodes(self, page_url: str) -> list[dict]:
        """Fetch an AnimeDrive series page and extract available episodes."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._sync_get_episodes, page_url)

    def _sync_get_episodes(self, page_url: str) -> list[dict]:
        s = _get_scraper()
        try:
            r = s.get(page_url, timeout=15)
            if r.status_code != 200:
                return []
            soup = BeautifulSoup(r.text, "html.parser")

            # Look for link to link.animedrive.cc or link.animedrive.me
            link_page = None
            for a in soup.find_all("a", href=True):
                if re.search(r"link\.animedrive\.[a-z]+", a["href"]):
                    link_page = a["href"]
                    break

            target_soup = soup
            if link_page:
                r_link = s.get(link_page, timeout=15)
                if r_link.status_code == 200:
                    target_soup = BeautifulSoup(r_link.text, "html.parser")

            episodes = []
            seen_eps = set()

            for elem in target_soup.find_all(re.compile(r"^(h[1-6]|p|div)$")):
                txt = elem.get_text(" ", strip=True)
                m = re.search(r"(?:EP|Episode)\s*0*(\d+)", txt, re.I)
                if m and any(q in txt.lower() for q in ["hubcloud", "filepress", "480p", "720p", "1080p", "4k", "▼", "download"]):
                    ep_num = int(m.group(1))
                    if ep_num not in seen_eps:
                        seen_eps.add(ep_num)
                        episodes.append({
                            "season": 1,
                            "episode": ep_num,
                            "title": f"Episode {ep_num}",
                            "summary": txt[:80],
                        })

            return episodes
        except Exception as e:
            log.warning("AnimeDrive get_episodes error for %s: %s", page_url, e)
            return []

    async def resolve_episode(
        self,
        anime_title: str,
        season: int = 1,
        episode: int = 1,
        quality_pref: str = "4K",
    ) -> dict | None:
        """Resolve direct stream/download link for an anime episode matching quality preference.
        AnimeDrive is designated as a 4K-only provider to preserve strict quality accuracy.
        """
        is_4k = (quality_pref or "").lower() in ("4k", "2160p", "2160", "uhd")
        if quality_pref and not is_4k:
            log.info("AnimeDrive is 4K-only — skipping for non-4K request '%s'", quality_pref)
            return None
        loop = asyncio.get_running_loop()
        res = await loop.run_in_executor(
            None, self._sync_resolve, anime_title, season, episode, quality_pref
        )
        if res:
            return res

        # AI-powered fallback when standard heuristic parsing cannot resolve the stream
        log.info("AnimeDrive heuristic resolution failed for '%s' S%dE%d. Invoking AI Resolver...", anime_title, season, episode)
        return await self._ai_resolve_fallback(anime_title, season, episode, quality_pref)

    def _sync_resolve(
        self,
        anime_title: str,
        season: int,
        episode: int,
        quality_pref: str,
    ) -> dict | None:
        s = _get_scraper()
        from extractors import domains
        domains.live_base(self, "animedrive")

        # Step 1: Search catalog
        search_results = self._sync_search(anime_title)
        if not search_results:
            log.info("AnimeDrive: No search results for '%s'", anime_title)
            return None

        # Step 2: Choose best matching series page for anime title and season
        from utils.anime_match import rank_series_candidates
        ranked = rank_series_candidates(search_results, anime_title, season)
        if not ranked:
            log.info("AnimeDrive: No strictly matching series page for '%s' Season %d", anime_title, season)
            return None
        target_page_url = ranked[0]["url"]
        target_poster = ranked[0].get("poster")

        log.info("AnimeDrive: Inspecting series page: %s", target_page_url)

        # Step 3: Fetch series page and locate link.animedrive.me
        try:
            r_page = s.get(target_page_url, timeout=25)
            if r_page.status_code != 200:
                return None
            soup_page = BeautifulSoup(r_page.text, "html.parser")
        except Exception as e:
            log.warning("AnimeDrive: Failed to fetch series page: %s", e)
            return None

        link_page = None
        for a in soup_page.find_all("a", href=True):
            if re.search(r"link\.animedrive\.[a-z]+", a["href"]):
                link_page = a["href"]
                break

        target_soup = soup_page
        if link_page:
            try:
                log.info("AnimeDrive: Inspecting link page: %s", link_page)
                r_link = s.get(link_page, timeout=25)
                if r_link.status_code == 200:
                    target_soup = BeautifulSoup(r_link.text, "html.parser")
            except Exception as e:
                log.warning("AnimeDrive: Failed to fetch link page: %s", e)

        # Step 4: Locate episode block
        target_block = None
        ep_blocks_found = 0

        # Primary: match exact adc-ep card containers on link.animedrive
        ep_cards = target_soup.find_all(class_=re.compile(r"\badc-ep\b"))
        for card in ep_cards:
            card_classes = card.get("class", [])
            if any("zip" in c.lower() for c in card_classes):
                continue
            hdr = card.find(class_=re.compile(r"adc-hdr|title|header")) or card
            txt = hdr.get_text(" ", strip=True)
            m = re.search(r"\b(?:EP|Episode)\s*0*(\d+)\b", txt, re.I)
            if m:
                ep_blocks_found += 1
                if int(m.group(1)) == episode and target_block is None:
                    target_block = card

        if not target_block:
            # Fallback for pages without adc-ep class
            for elem in target_soup.find_all(re.compile(r"^(h[1-6]|p|div)$")):
                if len(elem.find_all(re.compile(r"^(h[1-6]|p|div)$"))) > 5:
                    continue
                txt = elem.get_text(" ", strip=True)
                m = re.search(r"\b(?:EP|Episode)\s*0*(\d+)\b", txt, re.I)
                if m and any(
                    q in txt.lower() for q in ["hubcloud", "filepress", "480p", "720p", "1080p", "4k", "▼", "download"]
                ):
                    ep_blocks_found += 1
                    if int(m.group(1)) == episode and target_block is None:
                        target_block = elem

        # Collect download buttons
        buttons = []
        if target_block:
            buttons = target_block.find_all("a", href=True)

        if not buttons:
            if ep_blocks_found:
                # Issue #35: episode blocks exist on this page, but none for
                # the requested episode. Grabbing an arbitrary /dl/ button in
                # that case delivered a 2.3 GB season pack when the user asked
                # for one episode — refuse and let the next source try.
                log.warning(
                    "AnimeDrive: %d episode block(s) on page but none for episode %d — no fallback",
                    ep_blocks_found, episode,
                )
                return None
            # No episode structure at all (movie/OVA pages): any /dl/ button.
            all_dl = [a for a in target_soup.find_all("a", href=True) if "/dl/" in a["href"]]
            buttons = all_dl

        if not buttons:
            log.warning("AnimeDrive: No download buttons found on %s", link_page or target_page_url)
            return None

        # Step 5: Score and rank candidate download buttons
        is_4k = quality_pref.lower() in ("4k", "2160p", "2160")

        def _detect_btn_resolution(b_elem, href: str) -> str:
            """Detect exact resolution tier from the button itself or query params, avoiding parent contamination."""
            btn_txt = b_elem.get_text(" ", strip=True).lower()
            if "?" in href:
                try:
                    import urllib.parse
                    qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
                    q_val = qs.get("q", [""])[0].lower()
                    btn_txt = f"{btn_txt} {q_val}"
                except Exception:
                    pass

            # Primary: button's own text or query param
            if any(k in btn_txt for k in ("4k", "2160", "uhd")):
                return "4K"
            if "1080" in btn_txt and "hq" in btn_txt and any(k in btn_txt for k in ("x265", "hevc", "10bit", "10-bit", "10 bit")):
                return "1080p HQ x265"
            if "1080" in btn_txt and ("x265" in btn_txt or "hevc" in btn_txt or "10bit" in btn_txt or "10-bit" in btn_txt):
                return "1080p HQ x265"
            from utils.anime_match import parse_size_mb, is_around_1_to_2_gb
            btn_sz = parse_size_mb(btn_txt)
            if "1080" in btn_txt and btn_sz is not None and is_around_1_to_2_gb(btn_sz):
                return "1080p HQ x265"
            if "1080" in btn_txt and "hq" in btn_txt:
                return "1080p HQ"
            if "1080" in btn_txt:
                return "1080p"
            if "720" in btn_txt and ("hq" in btn_txt or "x265" in btn_txt or "10bit" in btn_txt or "10-bit" in btn_txt):
                return "720p HQ"
            if "720" in btn_txt:
                return "720p"
            if "480" in btn_txt:
                return "480p"
            if "360" in btn_txt:
                return "360p"

            # Fallback to parent element only if button itself was devoid of quality info
            parent = b_elem.find_parent(["p", "div", "li", "tr", "h4", "h3", "h2"])
            parent_txt = parent.get_text(" ", strip=True).lower() if parent else ""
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

        def _detect_btn_size(b_elem) -> float | None:
            """Extract file size in MB from button text or parent container text."""
            from utils.anime_match import parse_size_mb
            btn_txt = b_elem.get_text(" ", strip=True)
            sz = parse_size_mb(btn_txt)
            if sz is not None:
                return sz
            parent = b_elem.find_parent(["p", "div", "li", "tr", "h4", "h3", "h2"])
            if parent:
                parent_txt = parent.get_text(" ", strip=True)
                sz = parse_size_mb(parent_txt)
                if sz is not None:
                    return sz
            return None

        def _score_candidate(q_detected: str, dest_url: str, size_mb: float | None = None) -> tuple[int, str]:
            if not is_4k:
                return (-1, q_detected)
            is_hub = "hubcloud" in dest_url.lower()
            h_bonus = 20 if is_hub else 0
            if q_detected == "4K":
                return (1000 + h_bonus, q_detected)
            # AnimeDrive is our 4K source: 1080p HQ x265 / HEVC 10-bit is the 4K tier
            if q_detected in ("1080p HQ x265", "1080p HQ") or (q_detected == "1080p" and is_4k):
                return (950 + h_bonus, q_detected)
            from utils.anime_match import qualities_match
            if qualities_match(quality_pref, q_detected, size=size_mb):
                return (1000 + h_bonus, q_detected)
            return (-1, q_detected)

        candidates: list[tuple[int, str, str, float | None]] = []
        for b in buttons:
            href = b["href"]
            if "/dl/" not in href:
                continue

            dest = _decode_animedrive_dl(href)
            if not dest:
                continue

            q_detected = _detect_btn_resolution(b, href)
            size_mb = _detect_btn_size(b)
            sc, q_match = _score_candidate(q_detected, dest, size_mb=size_mb)
            if sc < 0:
                continue  # V3 #2: non-exact quality discarded
            candidates.append((sc, dest, q_match, size_mb))

        # Sort candidates descending by quality score
        candidates.sort(key=lambda x: -x[0])

        # Step 6: Resolve candidates to direct playable stream
        # V3 #4: explicit detected/requested/verified quality fields.
        for sc, dest, q_label, cand_size in candidates:
            if "hubcloud" in dest:
                stream_url = self._resolve_hubcloud(s, dest)
                if stream_url and is_playable_media_url(stream_url):
                    log.info("AnimeDrive: Successfully resolved HubCloud direct stream [%s, score=%d]: %s", q_label, sc, stream_url[:80])
                    return {
                        "url": stream_url,
                        "quality": "4K" if is_4k else q_label,
                        "requested_quality": quality_pref,
                        "detected_quality": q_label,
                        "verified_quality": "4K" if is_4k else q_label,
                        "size_mb": cand_size,
                        "server": "AnimeDrive (HubCloud)",
                        "referer": "https://hubcloud.ist/",
                        "poster": target_poster,
                    }
            elif is_playable_media_url(dest):
                log.info("AnimeDrive: Direct playable link [%s, score=%d]: %s", q_label, sc, dest[:80])
                return {
                    "url": dest,
                    "quality": "4K" if is_4k else q_label,
                    "requested_quality": quality_pref,
                    "detected_quality": q_label,
                    "verified_quality": "4K" if is_4k else q_label,
                    "size_mb": cand_size,
                    "server": "AnimeDrive",
                    "referer": urljoin(link_page or self._base_url, "/"),
                    "poster": target_poster,
                }

        log.warning("AnimeDrive: Could not resolve playable stream for '%s' S%dE%d", anime_title, season, episode)
        return None

    def _resolve_hubcloud(self, s: requests.Session, hubcloud_url: str) -> str | None:
        """Resolve a HubCloud link to direct Google Cloud Storage (ZipDisk), R2, Pixeldrain, or fast stream URL."""
        try:
            r = s.get(hubcloud_url, timeout=15)
            if r.status_code != 200 and "/video/" in hubcloud_url:
                alt = hubcloud_url.replace("/video/", "/drive/")
                r = s.get(alt, timeout=15)
                if r.status_code == 200:
                    hubcloud_url = alt
            if r.status_code != 200:
                return None

            page_url = getattr(r, "url", None) or hubcloud_url
            soup = BeautifulSoup(r.text, "html.parser")

            gen_url = None
            for a in soup.find_all("a", href=True):
                h = a["href"].strip()
                if "hubcloud.php" in h or "gamerxyt" in h:
                    gen_url = urljoin(page_url, h)
                    break

            # Modern HubCloud pages often put the generator URL in a JS variable
            if not gen_url:
                m_js = re.search(
                    r"""(?:var\s+url|window\.location(?:\.href)?)\s*=\s*['"]([^'"]*(?:hubcloud\.php|gamerxyt)[^'"]*)['"]""",
                    r.text,
                    re.I,
                )
                if m_js:
                    gen_url = urljoin(page_url, html_mod.unescape(m_js.group(1).strip()))

            if not gen_url:
                log.debug("AnimeDrive: No hubcloud.php found on %s", hubcloud_url)
                return None

            r2 = s.get(gen_url, headers={"Referer": page_url}, timeout=15)
            if r2.status_code != 200:
                return None
            r2_text = r2.text or ""
            soup2 = BeautifulSoup(r2_text, "html.parser")

            # Fast-path: Pre-signed direct cloud storage links (Cloudflare R2, Google Cloud Storage)
            for a in soup2.find_all("a", href=True):
                h = a["href"].strip()
                if not h.startswith("http"):
                    continue
                if any(x in h for x in (
                    "cloudflarestorage.com", "storage.googleapis.com",
                    "googleusercontent.com", ".r2.dev/",
                )):
                    log.info("AnimeDrive: Resolved direct HubCloud cloud storage link: %s", h[:80])
                    return h

            # Extract JS-overridden download URLs (HubCloud hides real Pixeldrain links
            # in `var pxl = "https://pixeldrain.dev/u/..."` while putting a fake 404
            # decoy like `.../u/negn6f` in the static `<a id="pxl-1" href="...">`!).
            js_vars: dict[str, str] = {}
            for m_var in re.finditer(
                r"""(?:var|let|const)\s+(\w+)\s*=\s*['"](https?://[^'"]+)['"]""",
                r2_text,
            ):
                js_vars[m_var.group(1)] = html_mod.unescape(m_var.group(2).strip())

            overridden_ids: set[str] = set()
            js_candidates: list[str] = []
            for m_set in re.finditer(
                r"""getElementById\s*\(\s*['"]([^'"]+)['"]\s*\)\.href\s*=\s*(?:(['"])(https?://[^'"]+)\2|(\w+))""",
                r2_text,
            ):
                el_id = m_set.group(1)
                direct_val = m_set.group(3)
                var_name = m_set.group(4)
                resolved_js = direct_val or (js_vars.get(var_name) if var_name else None)
                if resolved_js:
                    overridden_ids.add(el_id)
                    if "pixeldrain" in resolved_js.lower() and "/u/" in resolved_js:
                        js_candidates.append(resolved_js.replace("/u/", "/api/file/"))
                    else:
                        js_candidates.append(resolved_js)

            # Also pick up standalone `var pxl = "https://pixeldrain..."` if not bound via getElementById
            for vname, vurl in js_vars.items():
                if "pixeldrain" in vurl.lower() and "/u/" in vurl:
                    api_u = vurl.replace("/u/", "/api/file/")
                    if api_u not in js_candidates:
                        js_candidates.append(api_u)

            _BAD_HUBCLOUD_PARTS = (
                "/drive/admin", "/adminv2", "/login", "/tg/", "t.me/",
                "tinyurl.com", "snvhost.com", "hdhub4u", "one.one.one.one",
                "google.com/search", "bonuscaf.com",
            )

            def _is_bad_link(u: str) -> bool:
                lu = u.lower()
                return any(b in lu for b in _BAD_HUBCLOUD_PARTS)

            tbox_candidates: list[str] = []
            candidates: list[str] = []
            for jc in js_candidates:
                if jc.startswith("http") and not _is_bad_link(jc):
                    if "/drive/zd/" in jc.lower():
                        if jc not in tbox_candidates:
                            tbox_candidates.append(jc)
                    elif jc not in candidates:
                        candidates.append(jc)

            for a in soup2.find_all("a", href=True):
                el_id = a.get("id") or ""
                if el_id and el_id in overridden_ids:
                    continue  # Skip static DMCA decoy overwritten by JS
                h = a["href"].strip()
                if not h.startswith("http") or _is_bad_link(h):
                    continue
                if "/drive/zd/" in h.lower():
                    if h not in tbox_candidates:
                        tbox_candidates.append(h)
                elif "pixeldrain.dev/u/" in h or "pixeldrain.com/u/" in h:
                    cand = h.replace("/u/", "/api/file/")
                    if cand not in candidates:
                        candidates.append(cand)
                elif any(x in h for x in (
                    "workers.dev", "dl.php", "gpdl.hubcloud", "pixel.",
                    "hubcloud", "hubcdn.", "fsl",
                )):
                    if h not in candidates:
                        candidates.append(h)

            # Test direct candidates to find verified live working download
            for cand in candidates:
                definitive_dead = False
                try:
                    head = s.head(cand, allow_redirects=True, timeout=8)
                    if head.status_code in (200, 206):
                        ctype = head.headers.get("Content-Type", "").lower()
                        if not any(bad in ctype for bad in ("text/html", "application/json")):
                            log.info("AnimeDrive: Verified working HubCloud stream: %s", cand[:80])
                            return cand
                        definitive_dead = True
                    elif head.status_code in (403, 404, 410, 451):
                        definitive_dead = True
                except Exception:
                    pass

                # Some hosts (like Pixeldrain) or quota-limited workers need a tiny ranged GET check
                if not definitive_dead or "pixeldrain" in cand.lower():
                    try:
                        rg = s.get(cand, headers={"Range": "bytes=0-127"}, stream=True, allow_redirects=True, timeout=8)
                        try:
                            ctype = (rg.headers.get("Content-Type") or "").lower()
                            if rg.status_code in (200, 206) and not any(bad in ctype for bad in ("text/html", "application/json")):
                                log.info("AnimeDrive: Verified working HubCloud stream via GET: %s", cand[:80])
                                return str(getattr(rg, "url", None) or cand)
                            if rg.status_code in (403, 404, 410, 451) or any(bad in ctype for bad in ("text/html", "application/json")):
                                definitive_dead = True
                        finally:
                            rg.close()
                    except Exception:
                        pass

                if definitive_dead:
                    log.debug("AnimeDrive: Skipping dead/gated HubCloud candidate: %s", cand[:80])
                    continue

                curr = cand
                step_dead = False
                for _ in range(6):
                    try:
                        r_step = s.get(curr, allow_redirects=False, timeout=8)
                        if r_step.status_code in (403, 404, 410, 451):
                            step_dead = True
                            break
                        loc = r_step.headers.get("Location")
                        if not loc:
                            if "link=" in curr:
                                direct = urllib.parse.unquote(curr.split("link=")[1].split("&")[0])
                                if is_playable_media_url(direct) and not _is_bad_link(direct):
                                    return direct
                            break
                        if not loc.startswith("http"):
                            loc = urljoin(curr, loc)
                        if _is_bad_link(loc):
                            step_dead = True
                            break
                        if "link=" in loc:
                            direct = urllib.parse.unquote(loc.split("link=")[1].split("&")[0])
                            if is_playable_media_url(direct) and not _is_bad_link(direct):
                                return direct
                        curr = loc
                    except Exception:
                        break
                if not step_dead and not _is_bad_link(curr) and is_playable_media_url(curr):
                    return curr

            # Fallback: HubCloud TBOX server (/drive/zd/<token>) -> direct worker ZIP/MKV
            for tbox_url in tbox_candidates:
                tbox_stream = self._resolve_tbox(s, tbox_url, referer=gen_url)
                if tbox_stream:
                    return tbox_stream

            return None
        except Exception as e:
            log.warning("AnimeDrive: resolve_hubcloud failed: %s", e)
            return None

    def _resolve_tbox(self, s: requests.Session, tbox_url: str, *, referer: str = "") -> str | None:
        """Resolve HubCloud ``/drive/zd/<token>`` (TBOX Server) to a verified worker URL."""
        try:
            headers = {"Referer": referer} if referer else {}
            r = s.get(tbox_url, headers=headers, timeout=15)
            if r.status_code != 200 or not r.text:
                return None

            m_tok = re.search(r'\bvar\s+T\s*=\s*["\']([^"\']+)["\']', r.text)
            m_state = re.search(r'\bS\s*=\s*(\{.*?\});', r.text, re.S)
            if not m_state:
                return None

            state_data = json.loads(m_state.group(1))
            token = m_tok.group(1) if m_tok else ""

            # If still preparing on the server, poll briefly (bounded so resolution stays snappy)
            if isinstance(state_data, dict) and state_data.get("state") == "working" and token:
                import time as _time
                api_url = urljoin(getattr(r, "url", None) or tbox_url, f"/drive/zd/api.php?t={urllib.parse.quote(token)}")
                for _ in range(2):
                    _time.sleep(2.5)
                    try:
                        rp = s.get(api_url, headers={"Referer": tbox_url}, timeout=10)
                        if rp.status_code == 200:
                            nxt = rp.json()
                            if isinstance(nxt, dict) and nxt.get("state"):
                                state_data = nxt
                                if state_data.get("state") != "working":
                                    break
                    except Exception:
                        break

            if not isinstance(state_data, dict) or state_data.get("state") != "ready":
                log.debug("AnimeDrive: TBOX state not ready (%s) for %s", state_data.get("state") if isinstance(state_data, dict) else "?", tbox_url[:70])
                return None

            links = state_data.get("links") or []
            if isinstance(links, list) and len(links) > 1:
                log.info("AnimeDrive: Skipping multi-part TBOX archive (%d parts) for %s", len(links), tbox_url[:70])
                return None

            direct_url = (links[0] if isinstance(links, list) and links else state_data.get("link") or "").strip()
            if not direct_url or not direct_url.startswith("http"):
                return None

            # Verify worker URL serves real media/archive bytes (not HTML/403 error)
            try:
                rg = s.get(direct_url, headers={"Range": "bytes=0-127"}, stream=True, allow_redirects=True, timeout=10)
                try:
                    ctype = (rg.headers.get("Content-Type") or "").lower()
                    if rg.status_code in (200, 206) and not any(bad in ctype for bad in ("text/html", "application/json")):
                        log.info("AnimeDrive: Verified working TBOX stream [%s]: %s", ctype, direct_url[:80])
                        return str(getattr(rg, "url", None) or direct_url)
                    log.debug("AnimeDrive: TBOX worker rejected (HTTP %d, ctype=%s)", rg.status_code, ctype)
                finally:
                    rg.close()
            except Exception as ve:
                log.debug("AnimeDrive: TBOX worker verify error for %s: %s", direct_url[:70], ve)
        except Exception as e:
            log.debug("AnimeDrive: TBOX resolve error for %s: %s", tbox_url[:70], e)
        return None

    async def _ai_resolve_fallback(
        self,
        anime_title: str,
        season: int,
        episode: int,
        quality_pref: str,
    ) -> dict | None:
        """Use autonomous AI LLM reasoning to navigate and resolve AnimeDrive when normal scripts fail."""
        from bot.ai.config import ai_config
        if not ai_config.enabled or not ai_config.api_key:
            log.warning("AI is not enabled/configured; skipping AI resolution fallback.")
            return None

        prompt = (
            f"Command: Locate and resolve the stream/download link for anime '{anime_title}' "
            f"Season {season} Episode {episode} with quality preference '{quality_pref}' on AnimeDrive ({self._base_url}).\n"
            f"1. Search AnimeDrive catalog.\n"
            f"2. Inspect the series page and episode download buttons.\n"
            f"3. Return the direct video/file URL or stream URL.\n"
            f"Output strictly valid JSON with keys 'url' and 'quality'."
        )

        try:
            import aiohttp
            endpoint = f"{ai_config.base_url}/chat/completions"
            headers = {
                "Authorization": f"Bearer {ai_config.api_key}",
                "Content-Type": "application/json",
            }
            payload = {
                "model": ai_config.model,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "You are an expert anime URL extractor for AnimeDrive. "
                            "You parse page layouts and extract direct stream and download links. "
                            "Respond ONLY with valid JSON: {\"url\": \"...\", \"quality\": \"...\"}"
                        ),
                    },
                    {"role": "user", "content": prompt},
                ],
                "temperature": 0.2,
            }
            timeout = aiohttp.ClientTimeout(total=45)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(endpoint, json=payload, headers=headers, **aiohttp_proxy_kwargs(endpoint)) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        choices = data.get("choices", [])
                        if choices:
                            raw_text = choices[0].get("message", {}).get("content", "").strip()
                            raw_text = re.sub(r"^```(json)?", "", raw_text).strip("` \n")
                            j = json.loads(raw_text)
                            u = j.get("url")
                            if u and is_playable_media_url(u):
                                return {
                                    "url": u,
                                    "quality": j.get("quality", quality_pref),
                                    "server": "AnimeDrive (AI Resolved)",
                                    "referer": f"{self._base_url.rstrip('/')}/",
                                }
        except Exception as e:
            log.warning("AnimeDrive AI fallback resolution failed: %s", e)

        return None


animedrive = AnimeDriveExtractor()
