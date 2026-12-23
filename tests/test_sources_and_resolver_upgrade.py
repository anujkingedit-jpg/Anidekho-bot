"""Unit tests for upgraded source APIs, CF-Bypass, domain resolver, player resolvers, and MultiSource failover."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def test_cf_bypass_caches_and_applies_user_agent(monkeypatch):
    import requests
    from utils.cf_bypass import (
        CFBypassSession,
        clear_cookie_cache,
        get_cached_clearance,
    )

    clear_cookie_cache()
    monkeypatch.setenv("CF_BYPASS_API_KEY", "cfb_key_test")

    challenge_resp = SimpleNamespace(
        status_code=403,
        url="https://cf.example/watch",
        text="<html><title>Just a moment...</title><div class='cf-browser-verification'></div></html>",
        headers={"cf-mitigated": "challenge"},
    )
    ok_resp = SimpleNamespace(
        status_code=200,
        url="https://cf.example/watch",
        text="<html>Solved</html>",
        headers={},
    )

    def fake_post(url, json=None, headers=None, timeout=None):
        return SimpleNamespace(
            status_code=200,
            content=b"{}",
            json=lambda: {
                "ok": True,
                "solved": True,
                "cookies": {"cf_clearance": "tok_ua_1"},
                "user_agent": "Mozilla/5.0 SolvedCustomUA/136.0",
                "elapsed": 0.8,
            },
        )

    sess = CFBypassSession()
    with (
        patch.object(requests.Session, "request", side_effect=[challenge_resp, ok_resp]),
        patch("utils.cf_bypass.requests.post", side_effect=fake_post),
    ):
        resp = sess.get("https://cf.example/watch")
        assert resp.status_code == 200
        assert sess.headers["User-Agent"] == "Mozilla/5.0 SolvedCustomUA/136.0"
        cookies, ua = get_cached_clearance("https://cf.example/other")
        assert cookies == {"cf_clearance": "tok_ua_1"}
        assert ua == "Mozilla/5.0 SolvedCustomUA/136.0"


def test_http_client_hostname_matching_and_cached_origins():
    from utils.http import HTTPClient
    from extractors import domains

    domains.reset_cache()
    client = HTTPClient()
    # Query param must not trigger CF domain match
    assert not client._is_cloudflare_domain("https://example.org/?next=animedekho.tv")
    assert client._is_cloudflare_domain("https://animedekho.tv/episode/1")

    # Dynamically resolved origin is automatically recognized
    domains._store("custom", "https://newmirror.example", 60.0)
    try:
        assert client._is_cloudflare_domain("https://newmirror.example/page")
    finally:
        domains.reset_cache()


@pytest.mark.anyio
async def test_domains_resolve_base_async_cf_fallback():
    from extractors import domains

    domains.reset_cache()

    class _FakeResp:
        def __init__(self, status, url, text, headers=None):
            self.status = status
            self.url = url
            self._text = text
            self.headers = headers or {}

        async def text(self, errors="ignore"):
            return self._text

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

    class _FakeSess:
        def __init__(self, *args, **kwargs):
            pass

        def get(self, url, **kwargs):
            return _FakeResp(
                403,
                url,
                "<html><title>Just a moment...</title></html>",
                {"cf-mitigated": "challenge"},
            )

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

    fake_scraper = MagicMock()
    fake_scraper.get = MagicMock(
        return_value=SimpleNamespace(
            status_code=200,
            url="https://moved.example/",
            text="<html><title>Anime Site</title></html>",
        )
    )

    with (
        patch("aiohttp.ClientSession", _FakeSess),
        patch("utils.proxy.create_scraper", return_value=fake_scraper),
    ):
        origin = await domains.resolve_base_async("testcf", candidates=["https://old.example"])
        assert origin == "https://moved.example"
    domains.reset_cache()


@pytest.mark.anyio
async def test_api_resolve_server_direct_relative_and_fallback():
    from api.client import AnimeDekhoAPI
    from api.models import VideoServer

    api = AnimeDekhoAPI()

    # 1. Direct stream short-circuits
    srv_direct = VideoServer(name="Direct", server_id=1, proxy_url="https://cdn.example/video.m3u8")
    await api.resolve_server(srv_direct)
    assert srv_direct.direct_url == "https://cdn.example/video.m3u8"
    assert srv_direct.video_type == "m3u8"

    # 2. External player URL from DGT Watch API short-circuits without crashing on GET
    srv_ext = VideoServer(name="VidStream", server_id=2, proxy_url="https://ravok.buzz/video/abc123")
    with patch("api.client.http_client.get_with_redirects", side_effect=AssertionError("should not fetch")):
        await api.resolve_server(srv_ext)
    assert srv_ext.player_url == "https://ravok.buzz/video/abc123"

    # 3. Relative iframe + fallback_url when primary fails
    srv_fb = VideoServer(
        name="Multi",
        server_id=3,
        proxy_url="https://animedekho.tv/?trdekho=1&trid=99&trtype=2",
        fallback_url="https://animedekho.tv/download.php?url=xyz",
    )

    async def fake_redir(url, **kwargs):
        if "trdekho" in url:
            raise RuntimeError("primary failed")
        return url, '<html><iframe src="/embed/99/1"></iframe></html>'

    with patch("api.client.http_client.get_with_redirects", side_effect=fake_redir):
        await api.resolve_server(srv_fb)
    assert srv_fb.player_url == "https://animedekho.tv/embed/99/1"


@pytest.mark.anyio
async def test_api_get_movie_gated_watch_uses_movie_url_without_attribute_error():
    from api.client import AnimeDekhoAPI

    api = AnimeDekhoAPI()
    movie_html = """
    <html>
      <head><title>Your Name | AnimeDekho</title></head>
      <body><div id="dgt-title" data-series="777"></div></body>
    </html>
    """
    gated_watch = {"gated": True, "sources": []}
    unlocked_watch = {
        "gated": False,
        "sources": [{"id": 1, "server": "VidStream", "embed": "https://ravok.buzz/video/mov1"}],
    }

    with (
        patch.object(api, "_fetch_with_path_fallback", AsyncMock(return_value=(movie_html, "https://animedekho.tv/movie/your-name/"))),
        patch.object(api, "_fetch_watch_data", AsyncMock(return_value=gated_watch)),
        patch("api.client._unlock_gated_watch", AsyncMock(return_value=unlocked_watch)) as mock_unlock,
        patch("utils.anilist.resolve_best_poster", AsyncMock(return_value=None)),
    ):
        movie = await api.get_movie("your-name")
    mock_unlock.assert_awaited_once()
    assert len(movie.servers) == 1
    assert movie.servers[0].proxy_url == "https://ravok.buzz/video/mov1"


def test_unpack_packed_js_handles_escaped_quotes_and_nested():
    from extractors.resolver import _unpack_packed_js

    # Escaped single quote inside payload
    inner_packed = (
        "eval(function(p,a,c,k,e,d){while(c--)if(k[c])p=p.replace(new RegExp('\\\\b'+c.toString(a)+'\\\\b','g'),k[c]);return p;}"
        "('0 1=\\'2://3.4/5.6\\';',7,7,'var|file|https|cdn|test|master|m3u8'.split('|'),0,{}))"
    )
    out = _unpack_packed_js(inner_packed)
    assert out is not None
    assert "https://cdn.test/master.m3u8" in out


def test_scan_for_stream_handles_json_slashes_hls4_and_atob():
    import base64
    from extractors.resolver import _scan_for_stream

    res1 = _scan_for_stream(r'var links = {"hls4": "https:\/\/cdn.example\/hls\/master.m3u8?tok=1"};')
    assert res1 is not None
    assert res1["url"] == "https://cdn.example/hls/master.m3u8?tok=1"
    assert res1["type"] == "m3u8"

    b64_url = base64.b64encode(b"https://stream.example/video/1080p.mp4").decode()
    res2 = _scan_for_stream(f"<script>var u = atob('{b64_url}');</script>")
    assert res2 is not None
    assert res2["url"] == "https://stream.example/video/1080p.mp4"
    assert res2["type"] == "mp4"


@pytest.mark.anyio
async def test_resolver_dood_streamtape_pixeldrain_and_vidmoly():
    from extractors.resolver import resolve_player_url

    # 1. Pixeldrain direct conversion
    pd = await resolve_player_url("https://pixeldrain.com/u/AbCdEf12")
    assert pd is not None
    assert pd["url"] == "https://pixeldrain.com/api/file/AbCdEf12"

    # 2. Dood /pass_md5/ resolver
    dood_html = """
    <script>
      $.get('/pass_md5/12345-abc/tok999', function(data){});
      var x = "?token=tok999&expiry=";
    </script>
    """
    with (
        patch("extractors.resolver.http_client.get_with_redirects", AsyncMock(return_value=("https://dood.yt/e/xyz", dood_html))),
        patch("extractors.resolver.http_client.get_no_cache", AsyncMock(return_value="https://cdn-dood.example/media/")),
    ):
        dood_res = await resolve_player_url("https://dood.yt/e/xyz")
    assert dood_res is not None
    assert dood_res["url"].startswith("https://cdn-dood.example/media/")
    assert "token=tok999" in dood_res["url"]

    # 3. Streamtape substring(N) resolver
    st_html = """
    <script>
      document.getElementById('norobotlink').innerHTML = '//streamtape.com/get_video?id=123' + ('XYZ&expires=999&token=abc').substring(3);
    </script>
    """
    with patch("extractors.resolver.http_client.get", AsyncMock(return_value=st_html)):
        st_res = await resolve_player_url("https://streamtape.com/e/123")
    assert st_res is not None
    assert st_res["url"] == "https://streamtape.com/get_video?id=123&expires=999&token=abc"

    # 4. Vidmoly resolver with referer
    vm_html = '<script>sources: [{file: "https://vm-cdn.example/master.m3u8"}]</script>'
    with (
        patch("extractors.resolver.http_client.get", AsyncMock(return_value=vm_html)),
        patch("extractors.resolver.get_m3u8_qualities", AsyncMock(return_value=[])),
    ):
        vm_res = await resolve_player_url("https://vidmoly.to/embed-abc.html")
    assert vm_res is not None
    assert vm_res["url"] == "https://vm-cdn.example/master.m3u8"
    assert vm_res["referer"] == "https://vidmoly.to/"


def test_hubcloud_js_redirect_and_drive_fallback():
    from extractors.animedrive import animedrive

    def fake_get(url, **kwargs):
        if "/video/abc" in url:
            return SimpleNamespace(status_code=404, url=url, text="")
        if "/drive/abc" in url:
            return SimpleNamespace(
                status_code=200,
                url="https://hubcloud.one/drive/abc",
                text="<script>var url = 'https://gamerxyt.com/hubcloud.php?host=s1';</script>",
            )
        if "hubcloud.php" in url:
            return SimpleNamespace(
                status_code=200,
                url=url,
                text='<a href="https://pub-123.r2.dev/ep1.mkv">Download</a>',
            )
        return SimpleNamespace(status_code=404, url=url, text="")

    fake_sess = MagicMock()
    fake_sess.get = MagicMock(side_effect=fake_get)
    stream = animedrive._resolve_hubcloud(fake_sess, "https://hubcloud.one/video/abc")
    assert stream == "https://pub-123.r2.dev/ep1.mkv"


@pytest.mark.anyio
async def test_multisource_fails_over_across_alternates():
    from extractors import reliability as rel
    from extractors.multisource import MultiSourceManager

    rel.reset()
    msm = MultiSourceManager()

    class MockExtractor:
        async def resolve_episode(self, *args, **kwargs):
            return {
                "url": "https://hubcloud.one/drive/dead1",
                "alternates": ["https://vidmoly.to/embed-good2.html"],
                "quality": "1080p",
                "poster": "https://example.com/p.jpg",
            }

    def fake_hubcloud(scraper, url):
        return None  # dead1 fails HubCloud

    with (
        patch("extractors.animedrive.animedrive._resolve_hubcloud", side_effect=fake_hubcloud),
        patch(
            "extractors.multisource.resolve_player_url",
            AsyncMock(return_value={
                "url": "https://cdn.example/good2.mp4",
                "type": "mp4",
                "quality": "1080p",
                "referer": "https://vidmoly.to/",
            }),
        ),
    ):
        entry, diag, kind = await msm._resolve_one_source(
            "MockSrc", MockExtractor(), "Solo Leveling", 1, 1, "1080p", "1080p"
        )

    assert kind == "exact"
    assert entry is not None
    assert entry["url"] == "https://cdn.example/good2.mp4"
    assert entry["referer"] == "https://vidmoly.to/"
    assert rel.is_url_parked("https://hubcloud.one/drive/dead1")
    rel.reset()


@pytest.mark.anyio
async def test_bypass_dispatches_4khdhub_and_animedrive():
    from extractors import bypass as bp

    html_4k = (
        "<html><head><title>Solo Leveling | 4KHDHub</title></head><body>"
        "<div class='content'>"
        + ("<!-- padding -->" * 20)
        + """
      <div class="episode-download-item">
        <div class="episode-file-title">Solo.Leveling.S01E01.1080p.WEB-DL.H.264</div>
        <div class="episode-file-info">1.4 GB</div>
        <a href="https://hubcloud.one/drive/xyz">HubCloud</a>
      </div>
    </div></body></html>
    """
    )
    with (
        patch.object(bp, "_fetch_public", AsyncMock(return_value=("https://4khdhub.one/solo-leveling-series-1/", html_4k))),
        patch("extractors.animedrive.animedrive._resolve_hubcloud", return_value="https://storage.googleapis.com/bucket/solo.mkv"),
    ):
        res = await bp.resolve_bypass_url("https://4khdhub.one/solo-leveling-series-1/")

    assert res["ok"] is True
    assert res["source"] == "4KHDHub"
    assert res["media_links"][0]["url"] == "https://storage.googleapis.com/bucket/solo.mkv"
    assert res["media_links"][0]["quality"] == "1080p"

    import base64
    rev_url = base64.b64encode("https://hubcloud.one/drive/ad1"[::-1].encode()).decode()
    html_ad = (
        "<html><head><title>Solo Leveling S01E01 | AnimeDrive</title></head><body>"
        + ("<!-- padding -->" * 25)
        + f'<a href="https://animedrive.in/dl/{rev_url}">1080p HubCloud</a>'
        + "</body></html>"
    )
    with (
        patch.object(bp, "_fetch_public", AsyncMock(return_value=("https://animedrive.in/solo-leveling-s1/", html_ad))),
        patch("extractors.animedrive.animedrive._resolve_hubcloud", return_value="https://storage.googleapis.com/bucket/solo_ad.mkv"),
    ):
        res_ad = await bp.resolve_bypass_url("https://animedrive.in/solo-leveling-s1/")

    assert res_ad["ok"] is True
    assert res_ad["source"] == "AnimeDrive"
    assert res_ad["media_links"][0]["url"] == "https://storage.googleapis.com/bucket/solo_ad.mkv"
    assert res_ad["media_links"][0]["quality"] == "1080p"


def test_hubcloud_uses_js_pixeldrain_skips_decoy_admin_and_rejects_403_worker():
    from extractors.animedrive import animedrive

    # Case 1: DMCA decoy href overwritten by JS `var pxl = ...` + navbar /drive/admin link
    hub_page = '<a href="https://gamerxyt.com/hubcloud.php?host=hubcloud&id=1">Gen</a>'
    gen_page = """
    <html><body>
      <a href="https://hubcloud.mov/drive/admin">Login</a>
      <a id="pxl-1" href="https://pixeldrain.dev/u/negn6f">Download [PixelServer : 2]</a>
      <script>
        var pxl = "https://pixeldrain.dev/u/REALID99";
        document.getElementById("pxl-1").href = pxl;
      </script>
    </body></html>
    """
    seen_urls = []

    def fake_get(url, **kwargs):
        seen_urls.append(url)
        if url.endswith("/drive/test1"):
            return SimpleNamespace(status_code=200, url=url, text=hub_page)
        if "hubcloud.php" in url:
            return SimpleNamespace(status_code=200, url=url, text=gen_page)
        if "pixeldrain.dev/api/file/REALID99" in url:
            r = MagicMock(status_code=206, url=url, headers={"Content-Type": "video/matroska"})
            return r
        return SimpleNamespace(status_code=404, url=url, text="", headers={"Content-Type": "text/html"})

    def fake_head(url, **kwargs):
        seen_urls.append(url)
        if "REALID99" in url:
            return SimpleNamespace(status_code=200, headers={"Content-Type": "video/matroska"})
        return SimpleNamespace(status_code=404, headers={"Content-Type": "text/html"})

    sess = MagicMock()
    sess.get = MagicMock(side_effect=fake_get)
    sess.head = MagicMock(side_effect=fake_head)
    out = animedrive._resolve_hubcloud(sess, "https://hubcloud.mov/drive/test1")
    assert out == "https://pixeldrain.dev/api/file/REALID99"
    assert not any("negn6f" in u for u in seen_urls)
    assert not any("/drive/admin" in u for u in seen_urls)

    # Case 2: Quota-exceeded 403 workers.dev link must return None, never the 403 URL
    gen_403 = '<a href="https://foo.workers.dev/ep1.mkv">Download File</a>'

    def fake_get_403(url, **kwargs):
        if url.endswith("/drive/quota"):
            return SimpleNamespace(status_code=200, url=url, text=hub_page)
        if "hubcloud.php" in url:
            return SimpleNamespace(status_code=200, url=url, text=gen_403)
        r = MagicMock(status_code=403, url=url, headers={"Content-Type": "text/html;charset=UTF-8"})
        return r

    sess2 = MagicMock()
    sess2.get = MagicMock(side_effect=fake_get_403)
    sess2.head = MagicMock(return_value=SimpleNamespace(status_code=403, headers={"Content-Type": "text/html"}))
    assert animedrive._resolve_hubcloud(sess2, "https://hubcloud.mov/drive/quota") is None


def test_fourkhdhub_domain_and_movie_download_item_parsing():
    from bs4 import BeautifulSoup
    from extractors.domains import KNOWN_ALTERNATES
    from extractors.fourkhdhub import fourkhdhub

    assert KNOWN_ALTERNATES["4khdhub"][0] == "https://4khdhub.lol"
    assert fourkhdhub._base_url == "https://4khdhub.lol"

    movie_html = """
    <div class="download-item">
      <div class="download-header">
        Evangelion 3.0+1.0 (1080p WEB-DL H264) <span class="badge">1.80 GB</span>
      </div>
      <div class="file-title">EVANGELION.3.0+1.01.1080p.WEB-DL.H.264.mkv</div>
      <a href="https://greenmotors.club/?id=evan1">Download HubCloud</a>
    </div>
    """
    picks = fourkhdhub._pick_mediators(BeautifulSoup(movie_html, "html.parser"), 1, 1, "4K", limit=2)
    assert len(picks) == 1
    assert picks[0][0] == "https://greenmotors.club/?id=evan1"
    assert picks[0][1] == "4K"

    # Series page with both .download-item zip packs and .episode-download-item single eps
    mixed_series_html = """
    <div class="download-item">
      <div class="download-header">Show S01 (1080p WEB-DL H264) <span class="badge">17.95 GB</span></div>
      <div class="file-title">Show.S01.1080p.REPACK.CR.WEB-DL.H.264.zip</div>
      <a href="https://greenmotors.club/?id=zip_pack">Download HubCloud</a>
    </div>
    <div class="episode-download-item">
      <div class="episode-file-title">Show.S01E01.1080p.REPACK.CR.WEB-DL.H.264.mkv</div>
      <div class="episode-file-info">Episode-01 1.38 GB</div>
      <a href="https://greenmotors.club/?id=single_ep1">Download HubCloud</a>
    </div>
    <div class="episode-download-item">
      <div class="episode-file-title">Show.S01E01.Complete.Season.Pack.1080p.H.264.zip</div>
      <div class="episode-file-info">1.20 GB</div>
      <a href="https://greenmotors.club/?id=ep_zip">Download HubCloud</a>
    </div>
    """
    picks_series = fourkhdhub._pick_mediators(BeautifulSoup(mixed_series_html, "html.parser"), 1, 1, "4K", limit=3)
    assert [p[0] for p in picks_series] == ["https://greenmotors.club/?id=single_ep1"]

    # Oversized-only (> 2000 MB) entries must be rejected instead of picking 8.67 GB
    oversized_html = """
    <div class="download-item">
      <div class="download-header">Big Movie (1080p WEB-DL H264) <span class="badge">8.67 GB</span></div>
      <div class="file-title">Big.Movie.2021.1080p.WEB-DL.H.264.mkv</div>
      <a href="https://greenmotors.club/?id=huge">Download HubCloud</a>
    </div>
    """
    assert fourkhdhub._pick_mediators(BeautifulSoup(oversized_html, "html.parser"), 1, 1, "4K", limit=2) == []


def test_animedekho_dgt_card_search_and_listing_parsing():
    from api.parser import parse_search_html, parse_listing_page, RE_SERIES_URL

    html = """
    <div class="dgt-grid">
      <a class="dgt-card" data-id="4198" href="https://animedekho.tv/series/solo-leveling-hindi/">
        <div class="dgt-card__poster">
          <img src="data:image/svg+xml;base64,PHN2Zz4=" data-src="https://image.tmdb.org/t/p/w342/sl.jpg" />
          <span class="dgt-badge dgt-badge--rating">★ 9.4</span>
          <span class="dgt-badge dgt-badge--ep">S2 E13</span>
        </div>
        <div class="dgt-card__title">Solo Leveling</div>
        <div class="dgt-card__meta">2024 · Series</div>
      </a>
      <a class="dgt-card" data-id="8555" href="/movie/solo-leveling-reawakening/">
        <div class="dgt-card__poster">
          <img src="https://image.tmdb.org/t/p/w342/mov.jpg" />
        </div>
        <div class="dgt-card__title">Solo Leveling ReAwakening</div>
      </a>
    </div>
    """
    results = parse_search_html(html)
    assert len(results) == 2
    assert results[0].title == "Solo Leveling"
    assert results[0].slug == "solo-leveling-hindi"
    assert results[0].content_type == "series"
    assert results[0].poster == "https://image.tmdb.org/t/p/w342/sl.jpg"
    assert results[1].title == "Solo Leveling ReAwakening"
    assert results[1].content_type == "movie"
    assert results[1].url.endswith("/movie/solo-leveling-reawakening/")

    listing = parse_listing_page(html, RE_SERIES_URL, "series")
    assert len(listing.items) == 1
    assert listing.items[0].title == "Solo Leveling"
    assert listing.items[0].poster == "https://image.tmdb.org/t/p/w342/sl.jpg"


def test_deadtoons_uses_deadbase_json_api_first():
    from extractors.deadtoons import DeadToonsExtractor

    ext = DeadToonsExtractor()
    fake_api_resp = SimpleNamespace(
        status_code=200,
        json=lambda: {
            "data": [
                {
                    "slug": "solo-leveling-s1",
                    "title": "Solo Leveling Season 01 Multi Audio",
                    "anime_slug": "solo-leveling",
                    "season_number": 1,
                    "type": "tv",
                    "backdrop_img": {"high": "https://media.deadbase.host/w1280/abc.webp"},
                }
            ]
        },
    )
    fake_scraper = MagicMock()
    fake_scraper.get = MagicMock(return_value=fake_api_resp)
    with (
        patch("extractors.deadtoons._get_scraper", return_value=fake_scraper),
        patch("extractors.domains.live_base", return_value="https://deadtoons.sbs"),
    ):
        res = ext._sync_search("Solo Leveling")
    assert len(res) == 1
    assert res[0]["url"] == "https://deadtoons.sbs/posts/solo-leveling-s1"
    assert res[0]["anime_slug"] == "solo-leveling"
    assert res[0]["season_number"] == 1
    assert res[0]["poster"] == "https://media.deadbase.host/w1280/abc.webp"


@pytest.mark.anyio
async def test_animetoonhindi_zipper_multistep_bypass_and_detection():
    from extractors.shortener import is_shortener, _bypass_codedew

    assert is_shortener("https://animetoonhindi.com/zipper/?url=abc123")

    step1 = SimpleNamespace(
        status_code=200,
        url="https://animetoonhindi.com/zipper/?url=abc123",
        text='<button id="goBtn" data-href="/zipper/?url=xyz&ad_step=2">Continue</button>',
    )
    step2 = SimpleNamespace(
        status_code=200,
        url="https://animetoonhindi.com/zipper/?url=xyz&ad_step=2",
        text='<button id="goBtn" data-href="https://hubcloud.mov/drive/uft03kgl668s6gf">Download</button>',
    )
    fake_scraper = MagicMock()
    fake_scraper.get = MagicMock(side_effect=[step1, step2])
    with patch("utils.proxy.create_scraper", return_value=fake_scraper):
        dest = await _bypass_codedew("https://animetoonhindi.com/zipper/?url=abc123", None)
    assert dest == "https://hubcloud.mov/drive/uft03kgl668s6gf"


@pytest.mark.anyio
async def test_juicycodes_razorshell_decoder_and_resolver():
    import base64
    from extractors.resolver import _decode_juicycodes, resolve_player_url, is_player_url

    assert is_player_url("https://argon.razorshell.space/embed/RrGrHXplrGiIibj")

    plain_js = 'var config = {"sources":{"type":"application\\/x-mpegURL","file":"https:\\/\\/cdn.example\\/stream\\/master.m3u8"}};'
    smap = ("`", "%", "-", "+", "*", "$", "!", "_", "^", "=")
    salt = 123
    encoded_digits = "".join(f"{ord(ch) + salt:04d}" for ch in plain_js)
    sym = "".join(smap[int(d)] for d in encoded_digits)
    b64 = base64.b64encode(sym.encode()).decode()
    salt_suffix = "".join(chr(int(d) + 100) for d in str(salt))
    fake_html = f'<script>_juicycodes("{b64[:12]}"+"{b64[12:]}"+"{salt_suffix}");</script>'

    assert _decode_juicycodes(fake_html) == plain_js

    with patch("extractors.resolver.http_client.get", AsyncMock(return_value=fake_html)):
        res = await resolve_player_url("https://argon.razorshell.space/embed/RrGrHXplrGiIibj")
    assert res is not None
    assert res["url"] == "https://cdn.example/stream/master.m3u8"
    assert res["type"] == "m3u8"
    assert res["referer"] == "https://argon.razorshell.space/"


def test_toonflix_drive_url_entity_normalization():
    import base64
    from extractors.toonflix import ToonflixExtractor

    ext = ToonflixExtractor()
    b64_data = base64.b64encode(b"anime=Test&s=01&ep=01").decode()
    season_html = f'''
    <a href="https://drive.toonflix.in/index.php?data={b64_data}&#038;expires=1999999999&%23038;token=deadbeef">Watch</a>
    '''
    drive_html = '''
    <div class="quality-card">4K 2160p <button onclick="handleLinkClick('go.php?abc=1&amp;def=2', 'download')">DL</button></div>
    '''
    seen_urls: list[str] = []

    class _FakeResp:
        def __init__(self, status_code=200, text="", headers=None):
            self.status_code = status_code
            self.text = text
            self.headers = headers or {}

    class _FakeScraper:
        def __init__(self):
            self.cookies = MagicMock()

        def get(self, url, **kwargs):
            seen_urls.append(url)
            if "toonflix.in/test-s1" in url:
                return _FakeResp(200, season_html)
            if "drive.toonflix.in/index.php" in url:
                return _FakeResp(200, drive_html)
            if "action=start" in url:
                return _FakeResp(302, "", {"Location": "https://cdn.example/file.mkv"})
            return _FakeResp(200, "action=start&token=tok123")

    with (
        patch("extractors.toonflix._get_scraper", return_value=_FakeScraper()),
        patch.object(ext, "_sync_search", return_value=[{"title": "Test Season 1", "url": "https://toonflix.in/test-s1/"}]),
    ):
        res = ext._sync_resolve("Test", 1, 1, "4K")
    assert res is not None
    assert res["url"] == "https://cdn.example/file.mkv"
    assert any("expires=1999999999&token=deadbeef" in u for u in seen_urls)
    assert not any("%23038" in u or "&#038;" in u for u in seen_urls)


def test_hubcloud_resolves_tbox_server_and_skips_multipart():
    from extractors.animedrive import animedrive

    hub_page = '<a href="https://gamerxyt.com/hubcloud.php?host=hubcloud&id=tb1">Gen</a>'
    gen_page = """
    <html><body>
      <a id="pxl-1" href="https://pixeldrain.dev/u/negn6f">Download [PixelServer : 2]</a>
      <a href="https://hubcloud.mov/drive/zd/TOK_READY">Download [TBOX Server]</a>
      <script>
        var pxl = "https://pixeldrain.dev/u/RATELIM1";
        document.getElementById("pxl-1").href = pxl;
      </script>
    </body></html>
    """
    tbox_ready_html = """
    <script>
      var T = "TOK_READY", S = {"name":"Ep1.mkv","state":"ready","link":"https:\\/\\/ddl2.example.workers.dev\\/Ep1.mkv.zip","links":["https:\\/\\/ddl2.example.workers.dev\\/Ep1.mkv.zip"]};
    </script>
    """
    tbox_multi_html = """
    <script>
      var T = "TOK_MULTI", S = {"name":"Pack.zip","state":"ready","links":["https:\\/\\/ddl2.example.workers.dev\\/p1.zip","https:\\/\\/ddl2.example.workers.dev\\/p2.zip"]};
    </script>
    """

    def make_sess(tbox_html: str):
        def fake_get(url, **kwargs):
            if url.endswith("/drive/tb1"):
                return SimpleNamespace(status_code=200, url=url, text=hub_page)
            if "hubcloud.php" in url:
                return SimpleNamespace(status_code=200, url=url, text=gen_page)
            if "pixeldrain.dev/api/file/RATELIM1" in url:
                r = MagicMock(status_code=403, url=url, headers={"Content-Type": "application/json"})
                return r
            if "/drive/zd/TOK_READY" in url:
                return SimpleNamespace(status_code=200, url=url, text=tbox_html)
            if "ddl2.example.workers.dev/Ep1.mkv.zip" in url:
                r = MagicMock(status_code=206, url=url, headers={"Content-Type": "application/x-zip"})
                return r
            return SimpleNamespace(status_code=404, url=url, text="", headers={"Content-Type": "text/html"})

        sess = MagicMock()
        sess.get = MagicMock(side_effect=fake_get)
        sess.head = MagicMock(return_value=SimpleNamespace(status_code=403, headers={"Content-Type": "application/json"}))
        return sess

    out = animedrive._resolve_hubcloud(make_sess(tbox_ready_html), "https://hubcloud.mov/drive/tb1")
    assert out == "https://ddl2.example.workers.dev/Ep1.mkv.zip"

    # Multi-part split ZIP must be skipped
    assert animedrive._resolve_hubcloud(make_sess(tbox_multi_html), "https://hubcloud.mov/drive/tb1") is None


def test_fourkhdhub_av1_fallback_backup_mirror_and_no_hubdrive_html_leak():
    from bs4 import BeautifulSoup
    from extractors.fourkhdhub import fourkhdhub

    # 1. AV1 1080p <= 2GB is accepted as lowest-priority 4K fallback when H264/H265 are oversized
    ev3_html = """
    <div class="download-item">
      <div class="download-header">Evangelion 3.0 (1080p WEB-DL H264) 5.44 GB</div>
      <div class="file-title">EVANGELION.3.0.1080p.H.264.mkv</div>
      <a href="https://greenmotors.club/?id=too_big">Download HubCloud</a>
    </div>
    <div class="download-item">
      <div class="download-header">Evangelion 3.0 (1080p WEB-DL AV1) 1.22 GB</div>
      <div class="file-title">EVANGELION.3.0.1080p.AV1.mkv</div>
      <a href="https://greenmotors.club/?id=av1_hc">Download HubCloud</a>
      <a href="https://greenmotors.club/?id=av1_hd">Download HubDrive</a>
    </div>
    """
    picks = fourkhdhub._pick_mediators(BeautifulSoup(ev3_html, "html.parser"), 1, 1, "4K", limit=3)
    assert [p[0] for p in picks] == [
        "https://greenmotors.club/?id=av1_hc",
        "https://greenmotors.club/?id=av1_hd",
    ]
    assert picks[0][1] == "4K"

    # 2. Un-unpacked hubdrive.blog HTML page must NEVER be returned as a stream URL
    ep_html = """
    <div class="episode-download-item">
      <div class="episode-file-title">Show.S01E01.1080p.H.264.mkv</div>
      <div class="episode-file-info">Episode-01 1.2 GB</div>
      <a href="https://hubdrive.blog/file/999999">Download HubDrive</a>
    </div>
    """
    fake_scraper = MagicMock()
    fake_scraper.get = MagicMock(side_effect=[
        SimpleNamespace(status_code=200, text=ep_html),
        SimpleNamespace(status_code=200, text="<html><body><a href='/sign'>Login</a></body></html>"),
    ])
    with (
        patch("extractors.fourkhdhub._get_scraper", return_value=fake_scraper),
        patch.object(fourkhdhub, "_sync_search", return_value=[{"title": "Show", "url": "https://4khdhub.lol/show-1/"}]),
        patch("extractors.domains.live_base", return_value="https://4khdhub.lol"),
    ):
        assert fourkhdhub._sync_resolve("Show", 1, 1, "1080p") is None


def test_issue38_unicode_folding_and_clean_title():
    from utils.anime_match import _fold_ascii, normalize_tokens, is_confident_match
    from utils.helpers import clean_title

    assert _fold_ascii("Naruto Shippūden") == "Naruto Shippuden"
    assert normalize_tokens("Naruto Shippūden") == {"naruto", "shippuden"}
    assert is_confident_match("Naruto Shippūden", "Naruto Shippuden Season 1")
    assert is_confident_match("Naruto Shippūden", "Naruto Shippuden Hindi Dubbed")

    assert clean_title("Watch Online Solo Leveling Hindi Season 1 Episode 1 in Hindi - Anime Dekho") == (
        "Solo Leveling Hindi Season 1 Episode 1 in Hindi"
    )
    assert clean_title("Watch Naruto Shippūden 1x1 in Hindi | AnimeDekho") == (
        "Naruto Shippūden 1x1 in Hindi"
    )
    assert clean_title("Download Dandadan Episode 1 - Anime Dekho") == "Dandadan Episode 1"


def test_issue38_parser_prefers_dgt_snapshot_title():
    import json
    from api.parser import parse_series_detail, parse_episode_page, parse_movie_page

    snap_series = json.dumps({"title": "Naruto Shippūden", "series": 4959})
    series_html = f"""
    <html>
      <head><title>Naruto Shippuden Episodes Hindi Dubbed - Anime Dekho</title></head>
      <body><div id="dgt-title" data-snapshot='{snap_series}'></div></body>
    </html>
    """
    series = parse_series_detail(series_html, "aruto-hippuden")
    assert series.title == "Naruto Shippūden"

    snap_ep = json.dumps({"title": "Solo Leveling", "pid": 4198, "eid": 45054})
    ep_html = f"""
    <html>
      <head><title>Watch Online Solo Leveling Hindi Season 1 Episode 1 in Hindi - Anime Dekho</title></head>
      <body><div id="dgt-watch" data-snapshot='{snap_ep}'></div></body>
    </html>
    """
    ep = parse_episode_page(ep_html, "solo-leveling-hindi-1x1")
    assert ep.title == "Solo Leveling"

    snap_mov = json.dumps({"title": "Suzume", "pid": 9001})
    mov_html = f"""
    <html>
      <head><title>Watch Online Suzume in Hindi - Anime Dekho</title></head>
      <body><div id="dgt-title" data-snapshot='{snap_mov}'></div></body>
    </html>
    """
    mov = parse_movie_page(mov_html, "suzume-hindi")
    assert mov.title == "Suzume"


@pytest.mark.anyio
async def test_issue38_multisource_strips_seo_titles_and_diacritics():
    import sys
    from extractors.multisource import MultiSourceManager

    mgr = MultiSourceManager()
    seen_queries: list[str] = []

    async def fake_resolve_one(name, extractor, search_title, season, episode, quality_pref, want_norm):
        seen_queries.append(search_title)
        return None, f"{name}: miss", "skip"

    fake_sc = SimpleNamespace(
        get_default_source=AsyncMock(return_value="AnimeDekho"),
        _key=lambda s: (s or "").strip().lower(),
        is_source=lambda a, b: (a or "").strip().lower() == (b or "").strip().lower(),
    )
    mgr.sources = [("FakeSrc", object())]
    with (
        patch.object(mgr, "_resolve_one_source", side_effect=fake_resolve_one),
        patch("extractors.reliability.is_source_benched", return_value=False),
        patch.dict(sys.modules, {"bot.source_config": fake_sc}),
    ):
        await mgr.resolve_episode_stream(
            "Watch Online Solo Leveling Hindi Season 1 Episode 1 in Hindi", 1, 1, "480p",
            series_slug="solo-leveling-hindi",
        )
        await mgr.resolve_episode_stream(
            "Watch Online Naruto Shippūden 1x1 in Hindi", 1, 1, "480p",
            series_slug="naruto-shippuden",
        )

    assert seen_queries == ["Solo Leveling", "Naruto Shippuden"]


@pytest.mark.anyio
async def test_issue38_animedekho_registry_prevents_obfuscated_slug_title():
    import sys
    from api.client import AnimeDekhoAPI
    from api.models import SearchResult
    from extractors.multisource import multi_source_manager

    api = AnimeDekhoAPI()
    slug = "aruto-hippuden-test"
    multi_source_manager._slug_registry.pop(slug, None)

    api._register_animedekho_results([
        SearchResult(
            title="Naruto Shippūden",
            slug=slug,
            url=f"https://animedekho.tv/series/{slug}/",
            content_type="series",
            poster="https://cdn.example/naruto.jpg",
            source="AnimeDekho",
        )
    ])
    fake_slug_store = SimpleNamespace(resolve_slug=lambda s: s)
    try:
        with (
            patch.dict(sys.modules, {"bot.slug_store": fake_slug_store}),
            patch("utils.anilist.get_anilist_metadata", AsyncMock(return_value=None)),
        ):
            fb = await multi_source_manager.get_fallback_series(slug)
        assert fb.title == "Naruto Shippūden"
        assert fb.poster == "https://cdn.example/naruto.jpg"
        assert fb.source == "AnimeDekho"
    finally:
        multi_source_manager._slug_registry.pop(slug, None)


def test_issue39_health_probe_and_downloader_send_accept_language():
    from pathlib import Path
    from extractors.health_probe import _PROBE_HEADERS

    assert _PROBE_HEADERS.get("Accept-Language")
    dl_src = Path("bot/downloader.py").read_text(encoding="utf-8")
    assert '"--header", "Accept-Language: en-US,en;q=0.9"' in dl_src
    assert '"Accept-Language: en-US,en;q=0.9\\r\\n"' in dl_src


@pytest.mark.anyio
async def test_issue39_dgt_watch_sends_referer_and_origin():
    from api.client import AnimeDekhoAPI

    api = AnimeDekhoAPI()
    captured: list[dict] = []

    async def fake_post(url, data=None, headers=None, **kwargs):
        captured.append({"url": url, "headers": headers or {}})
        return json.dumps({"gated": False, "sources": [{"id": 1, "server": "Vid", "embed": "https://ravok.buzz/v/1"}]})

    with patch("api.client.http_client.post", side_effect=fake_post):
        out = await api._fetch_watch_data(
            4959, 35182, referer="https://animedekho.tv/episode/naruto-shippuden-1x1/"
        )

    assert out["sources"]
    assert captured
    hdrs = captured[0]["headers"]
    assert hdrs["Referer"] == "https://animedekho.tv/episode/naruto-shippuden-1x1/"
    assert hdrs["Origin"] == "https://animedekho.tv"
    assert "application/json" in hdrs["Accept"]


def test_issue39_rareanimes_sibling_blocks_prefer_hindi_hubcloud():
    from extractors.rareanimes import rareanimes

    post_html = """
    <div class="entry-content">
      <p>Episode 01 – Homecoming</p>
      <p>Tamil – [ <a href="https://animetoonhindi.com/zipper/?url=ta_hc">HubCloud</a> ]</p>
      <p>Hindi Uncut – [ <a href="https://animetoonhindi.com/zipper/?url=hi_dl">DLBeta</a> ]
         [ <a href="https://animetoonhindi.com/zipper/?url=hi_hc">HubCloud</a> ]
         [ <a href="https://animetoonhindi.com/zipper/?url=hi_wn">WatchNow</a> ]</p>
      <p>Episode 02 – Next</p>
      <p>Hindi Uncut – [ <a href="https://animetoonhindi.com/zipper/?url=ep2_hc">HubCloud</a> ]</p>
    </div>
    """
    fake_scraper = MagicMock()
    fake_scraper.get = MagicMock(return_value=SimpleNamespace(status_code=200, text=post_html))

    with (
        patch("extractors.rareanimes._get_scraper", return_value=fake_scraper),
        patch.object(rareanimes, "_sync_search", return_value=[{
            "title": "Naruto Shippuden Season 01 – Episodes Hindi Dubbed Download HD",
            "url": "https://www.rareanimes.foo/naruto-shippuden-season-01/",
            "poster": "",
        }]),
        patch("extractors.reliability.is_available", return_value=True),
    ):
        res = rareanimes._sync_resolve("Naruto Shippuden", 1, 1, "480p")

    assert res is not None
    assert res["url"].endswith("url=hi_hc")
    assert res["servers_found"] == 4
    assert all("ep2_hc" not in u for u in [res["url"], *res["alternates"]])


def test_issue39_toonworld4all_multi_encode_collects_hubcloud_alternates():
    from extractors.toonworld4all import toonworld4all

    post_html = '<div class="entry-content"><a href="https://archive.toonworld4all.me/episode/demon-slayer-1x1">Episode 1</a></div>'
    arch_props = {
        "data": {
            "data": {
                "encodes": [
                    {
                        "resolution": "1080p",
                        "readable": {"size": "300 MB"},
                        "files": [{"host": "FilePress", "link": "/redirect/fp1"}],
                    },
                    {
                        "resolution": "1080p",
                        "readable": {"size": "350 MB"},
                        "files": [{"host": "HubCloud", "link": "/redirect/hc1"}],
                    },
                    {
                        "resolution": "1080p",
                        "readable": {"size": "360 MB"},
                        "files": [{"host": "HubCloud", "link": "/redirect/hc2"}],
                    },
                ]
            }
        }
    }
    arch_html = f"<script>window.__PROPS__ = {json.dumps(arch_props)};</script>"
    red_hc1 = f'<script>window.__PROPS__ = {json.dumps({"link": {"domain": "https://hubcloud.mov/video/", "hidden": "aaa"}})};</script>'
    red_hc2 = f'<script>window.__PROPS__ = {json.dumps({"link": {"domain": "https://hubcloud.mov/video/", "hidden": "bbb"}})};</script>'
    red_fp1 = f'<script>window.__PROPS__ = {json.dumps({"destination": "https://new6.filepress.lat/file/xyz"})};</script>'

    def fake_get(url, **kwargs):
        if "/episode/demon-slayer-1x1" in url:
            return SimpleNamespace(status_code=200, url=url, text=arch_html)
        if url.endswith("/redirect/hc1"):
            return SimpleNamespace(status_code=200, url=url, text=red_hc1)
        if url.endswith("/redirect/hc2"):
            return SimpleNamespace(status_code=200, url=url, text=red_hc2)
        if url.endswith("/redirect/fp1"):
            return SimpleNamespace(status_code=200, url=url, text=red_fp1)
        return SimpleNamespace(status_code=200, url=url, text=post_html)

    fake_scraper = MagicMock()
    fake_scraper.get = MagicMock(side_effect=fake_get)
    with (
        patch("extractors.toonworld4all._get_scraper", return_value=fake_scraper),
        patch.object(toonworld4all, "_sync_search", return_value=[{
            "title": "Demon Slayer Season 1",
            "url": "https://toonworld4all.me/demon-slayer-season-1/",
            "poster": "",
        }]),
    ):
        res = toonworld4all._sync_resolve("Demon Slayer", 1, 1, "1080p")

    assert res is not None
    assert res["url"] == "https://hubcloud.mov/drive/aaa"
    assert "https://hubcloud.mov/drive/bbb" in res["alternates"]


@pytest.mark.anyio
async def test_issue39_multisource_promotes_exact_hls_variant_and_skips_mismatch():
    from api.models import Quality
    from extractors.multisource import MultiSourceManager

    mgr = MultiSourceManager()
    fake_ext = MagicMock()
    fake_ext.resolve_episode = AsyncMock(return_value={
        "url": "https://argon.razorshell.space/embed/abc",
        "quality": "Unknown",
        "source": "TOONo",
        "alternates": [],
    })
    resolved_payload = {
        "url": "https://cdn.example/master.m3u8",
        "type": "m3u8",
        "referer": "https://argon.razorshell.space/",
        "qualities": [
            Quality(resolution="720p", url="https://cdn.example/720p.m3u8", label="720p"),
            Quality(resolution="360p", url="https://cdn.example/360p.m3u8", label="360p"),
        ],
    }

    with (
        patch("extractors.multisource.resolve_player_url", AsyncMock(return_value=resolved_payload)),
        patch("extractors.multisource.is_player_url", return_value=True),
        patch("extractors.multisource.is_valid_media_destination", return_value=True),
        patch("extractors.reliability.is_available", return_value=True),
    ):
        entry_720, _, kind_720 = await mgr._resolve_one_source(
            "TOONo", fake_ext, "Naruto Shippuden", 1, 1, "720p", "720p"
        )
        entry_480, diag_480, kind_480 = await mgr._resolve_one_source(
            "TOONo", fake_ext, "Naruto Shippuden", 1, 1, "480p", "480p"
        )

    assert kind_720 == "exact"
    assert entry_720["url"] == "https://cdn.example/720p.m3u8"
    assert entry_720["quality"] == "720p"
    assert entry_480 is None
    assert kind_480 == "skip"
    assert "720p" in diag_480




