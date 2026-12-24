import base64
import codecs
import json
from types import SimpleNamespace

import pytest

from api import _web_common as web_common
from api import deadtoons_client as deadtoons_module
from api.animedrive_client import AnimeDriveClient
from api.animedubhindi_client import AnimeDubHindiClient
from api.deadtoons_client import DeadToonsClient
from api.fourkhdhub_client import FourKHDHubClient
from api.rareanimes_client import RareAnimesClient
from api.toonanime_client import ToonAnimeClient
from api.toonflix_client import ToonFlixClient
from api.toono_client import ToonoClient
from api.toonworld4all_client import ToonWorld4AllClient


class _Raw:
    closed = True


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text="", headers=None, url="", content=b""):
        self.status_code = status_code
        self._payload = payload
        self.text = text if text else (json.dumps(payload) if payload is not None else "")
        self.headers = headers or {}
        self.url = url
        self.content = content
        self.raw = _Raw()

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_content(self, chunk_size=128):
        if self.content:
            yield self.content[:chunk_size]

    def close(self):
        pass


class FakeCookies:
    def __init__(self):
        self.values = {}

    def set(self, name, value, domain=None):
        self.values[name] = value

    def get(self, name, default=None):
        return self.values.get(name, default)


class FakeSession:
    def __init__(self, get_routes=None, post_routes=None):
        self.get_routes = list(get_routes or [])
        self.post_routes = list(post_routes or [])
        self.headers = {}
        self.cookies = FakeCookies()
        self.calls = []

    @staticmethod
    def _match(matcher, url):
        if callable(matcher):
            return matcher(url)
        return matcher in url

    def _pick(self, method, routes, url, kwargs):
        self.calls.append((method, url, kwargs))
        for matcher, resp in routes:
            if not self._match(matcher, url):
                continue
            if callable(resp):
                resp = resp(url, kwargs)
            elif isinstance(resp, list):
                resp = resp.pop(0) if len(resp) > 1 else resp[0]
            if resp.url == "":
                resp.url = url
            return resp
        raise AssertionError(f"Unmatched {method} {url}")

    def get(self, url, **kwargs):
        return self._pick("GET", self.get_routes, url, kwargs)

    def post(self, url, **kwargs):
        return self._pick("POST", self.post_routes, url, kwargs)

    def close(self):
        pass


def called_urls(session, method=None):
    return [u for m, u, _ in session.calls if method is None or m == method]


def b64(value):
    return base64.b64encode(value.encode()).decode()


def rev_b64(url):
    return b64(url[::-1])


def encode_mediator(target):
    inner = json.dumps({"o": b64(target)})
    step3 = b64(inner)
    step2 = codecs.encode(step3, "rot_13")
    step1 = b64(step2)
    payload = b64(step1)
    return f"s('o', '{payload}')"


def hubcloud_routes(hub_url, file_id, filename="episode.mkv", size=1288490188):
    gen = f"https://gamerxyt.com/hubcloud.php?host=hubcloud&id={file_id}"
    return [
        (hub_url, FakeResponse(
            text=f'<a href="{gen}">Download</a>',
            url=hub_url,
        )),
        (gen, FakeResponse(
            text=f'<script>var pxl = "https://pixeldrain.dev/u/{file_id}";</script>',
            url=gen,
        )),
        (f"/api/file/{file_id}/info", FakeResponse(payload={
            "name": filename, "size": size, "availability": "available",
        })),
        (f"/api/file/{file_id}?download", FakeResponse(
            status_code=206,
            headers={
                "Content-Type": "video/x-matroska",
                "Content-Range": "bytes 0-255/999",
            },
            content=b"\x1aE\xdf\xa3matroska",
            url=f"https://pixeldrain.dev/api/file/{file_id}?download",
        )),
    ]


def pad_html(body):
    return (
        "<html><head><title>ToonAnime</title></head><body>"
        + body
        + "<!--"
        + ("padding " * 200)
        + "--></body></html>"
    )


@pytest.fixture(autouse=True)
def _disable_external_cf(monkeypatch):
    for name in ("CF_BYPASS_URL", "CF_BYPASS_API_KEY", "CF_BYPASS_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(web_common, "cf_bypass_enabled", lambda: False)


# ── shared helpers ──────────────────────────────────────────────────────

def test_parse_wordpress_articles_skips_sidebar_and_excluded_links():
    html = """
    <main>
      <article>
        <a href="/naruto-shippuden-season-1/">
          <img data-src="https://img.example/n.jpg">
          <h2>Naruto Shippuden Season 1</h2>
        </a>
      </article>
      <article>
        <a href="/how-to-download/"><h2>How To Download</h2></a>
      </article>
    </main>
    <aside>
      <article>
        <a href="/sidebar-show/"><h2>Sidebar Show</h2></a>
      </article>
    </aside>
    """
    results = web_common.parse_wordpress_articles(
        html,
        source_name="TestSource",
        base_url="https://example.test/",
        exclude_href_parts=("how-to-download",),
    )
    assert len(results) == 1
    assert results[0] == {
        "title": "Naruto Shippuden Season 1",
        "url": "https://example.test/naruto-shippuden-season-1/",
        "poster": "https://img.example/n.jpg",
        "source": "TestSource",
    }


def test_detect_gate_variants():
    assert web_common.detect_gate("<title>Just a moment...</title>") == "Cloudflare challenge"
    assert web_common.detect_gate(
        '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script>'
    ) == "Cloudflare Turnstile"
    assert web_common.detect_gate('<input name="rynguard" value="1">') == "RynGuard browser check"
    assert web_common.detect_gate(
        "<title>Bot Verification</title><p>Verifying that you are not a robot...</p>"
    ) == "Bot verification challenge"
    assert web_common.detect_gate(
        "<h1>Domain registration has expired</h1>"
    ) == "Expired/parked domain"
    assert web_common.detect_gate("<html><body>Episode list</body></html>") is None


def test_query_fallbacks_orders_and_dedupes():
    queries = web_common.query_fallbacks("Naruto Shippuden", 1)
    assert queries[0] == "Naruto Shippuden season 1"
    assert "Naruto Shippuden" in queries
    assert "Naruto" in queries
    assert len(queries) == len(set(queries))
    assert "season" not in web_common.clean_query("Naruto Shippuden season 1").lower()


def test_decode_reversed_base64_href():
    target = "https://hubcloud.mov/drive/abc123"
    href = f"https://link.animedrive.in/dl/{rev_b64(target)}?q=4K"
    assert web_common.decode_reversed_base64_href(href) == target
    assert web_common.decode_reversed_base64_href("https://example.test/dl/@@@") is None
    assert web_common.decode_reversed_base64_href("https://example.test/other") is None


def test_decode_mediator_payload_roundtrip():
    target = "https://hubcloud.mov/drive/abc123"
    html = encode_mediator(target)
    assert web_common.decode_mediator_payload(html) == target
    assert web_common.decode_mediator_payload("s('x', 'abc')") is None


def test_cf_bypass_config_and_cookie_application(monkeypatch):
    mapping = {
        "CF_BYPASS_URL": "https://cf-bypass.test/",
        "CF_BYPASS_API_KEY": "secret-key",
    }
    monkeypatch.setattr(web_common, "config_value", lambda name, default=None: mapping.get(name, default))
    assert web_common.cf_bypass_config() == ("https://cf-bypass.test", "secret-key")

    monkeypatch.setattr(web_common, "solve_clearance", lambda url, timeout=120: {
        "cookies": {"cf_clearance": "abc", "session": "xyz"},
        "user_agent": "SolvedUA/1.0",
    })
    session = FakeSession()
    assert web_common.apply_cf_cookies(session, "https://gated.example/page") is True
    assert session.headers["User-Agent"] == "SolvedUA/1.0"
    assert session.cookies.values["cf_clearance"] == "abc"
    assert session.cookies.values["session"] == "xyz"


def test_solve_clearance_and_turnstile_use_external_api(monkeypatch):
    monkeypatch.setattr(web_common, "cf_bypass_config", lambda: ("https://cf-bypass.test", "key123"))
    calls = []

    def fake_post(url, **kwargs):
        calls.append((url, kwargs))
        if url.endswith("/clearance/pass"):
            return FakeResponse(payload={"cookies": {"cf_clearance": "c1"}})
        return FakeResponse(payload={"token": "turn-token"})

    monkeypatch.setattr(web_common.requests, "post", fake_post)
    assert web_common.solve_clearance("https://gated.example/page") == {
        "cookies": {"cf_clearance": "c1"}
    }
    assert web_common.solve_turnstile("https://gated.example/page", sitekey="sk") == "turn-token"
    assert calls[0][0] == "https://cf-bypass.test/solve/clearance/pass"
    assert calls[0][1]["headers"]["X-Api-Key"] == "key123"
    assert calls[0][1]["json"]["url"] == "https://gated.example/page"
    assert calls[1][0] == "https://cf-bypass.test/solve/turnstile/pass"
    assert calls[1][1]["json"]["sitekey"] == "sk"


def test_fetch_with_optional_cf_bypass_disabled_and_enabled(monkeypatch):
    gated = FakeResponse(status_code=403, text="<title>Just a moment...</title>",
                         url="https://gated.example/page")
    session = FakeSession(get_routes=[("gated.example", [gated])])
    result = web_common.fetch_with_optional_cf_bypass(session, "https://gated.example/page")
    assert result.status_code == 403
    assert len(session.calls) == 1

    gated2 = FakeResponse(status_code=403, text="<title>Just a moment...</title>",
                          url="https://gated.example/page")
    ok = FakeResponse(status_code=200, text="<h1>ok</h1>", url="https://gated.example/page")
    session2 = FakeSession(get_routes=[("gated.example", [gated2, ok])])
    applied = []
    monkeypatch.setattr(web_common, "cf_bypass_enabled", lambda: True)
    monkeypatch.setattr(
        web_common, "apply_cf_cookies",
        lambda sess, url: applied.append(url) or True,
    )
    result2 = web_common.fetch_with_optional_cf_bypass(session2, "https://gated.example/page")
    assert result2.status_code == 200
    assert applied == ["https://gated.example/page"]
    assert len(session2.calls) == 2


def test_resolve_pixeldrain_reports_hotlink_captcha():
    fid = "fileid"
    session = FakeSession(get_routes=[
        (f"/api/file/{fid}/info", FakeResponse(payload={
            "name": "episode.mkv", "size": 1000, "availability": "available",
        })),
        (f"/api/file/{fid}?download", FakeResponse(
            status_code=403,
            text="captcha required",
            headers={"Content-Type": "text/html"},
            url=f"https://pixeldrain.dev/api/file/{fid}?download",
        )),
    ])
    result = web_common.resolve_pixeldrain(session, f"https://pixeldrain.dev/u/{fid}")
    assert result["url"] == f"https://pixeldrain.dev/api/file/{fid}?download"
    assert result["playable"] is False
    assert result["filename"] == "episode.mkv"
    assert result["availability"] == "available"


def test_bypass_shrinkme_sync_uses_form_and_counter(monkeypatch):
    responded = {}
    session = FakeSession(
        get_routes=[("mrproblogger.com/", FakeResponse(
            text=(
                '<form id="go-link" action="/links/go">'
                '<input type="hidden" name="newwpsafelink" value="alias">'
                "</form><script>counter_value: 5</script>"
            ),
            url="https://en.mrproblogger.com/alias",
        ))],
        post_routes=[("/links/go", FakeResponse(payload={"url": "https://final.example/file"}))],
    )
    sleeps = []
    monkeypatch.setattr(web_common, "make_session", lambda *a, **k: session)
    monkeypatch.setattr(web_common, "time", SimpleNamespace(sleep=lambda n: sleeps.append(n)))
    result = web_common.bypass_shrinkme_sync("https://shrinkme.click/alias")
    assert result == "https://final.example/file"
    assert sleeps == [5]
    assert "needs" not in responded


# ── 4KHDHub ─────────────────────────────────────────────────────────────

FOURK_SEARCH_HTML = """
<a class="movie-card" href="/category/anime/jujutsu-kaisen-season-3/">
  <img src="https://img.example/jjk.jpg">
  <span class="movie-card-title">Jujutsu Kaisen Season 3</span>
  <span class="movie-card-format">Anime</span>
</a>
<a class="movie-card" href="/movie/avatar-2025/">
  <span class="movie-card-title">Avatar</span>
  <span class="movie-card-format">Hollywood</span>
</a>
<a class="movie-card" href="/category/anime/one-piece/">
  <span class="movie-card-title">One Piece</span>
</a>
"""

FOURK_SERIES_HTML = """
<h1>Jujutsu Kaisen Season 3</h1>
<meta property="og:image" content="https://img.example/jjk.jpg">
<div class="episode-download-item">
  <div class="episode-file-title">Jujutsu.Kaisen.S03E48.1080p.WEB-DL.x265.mkv</div>
  <div class="episode-file-info">1080p | 1.2 GB | x265</div>
  <a href="https://greenmotors.club/?id=abc">HubCloud</a>
  <a href="https://hubdrive.space/file/1">HubDrive</a>
</div>
<div class="episode-download-item">
  <div class="episode-file-title">Jujutsu.Kaisen.Season.Pack.1080p.mkv</div>
  <div class="episode-file-info">1080p | 12 GB</div>
</div>
"""


def test_4khdhub_search_filters_anime_tiles_only():
    client = FourKHDHubClient()
    client.session = FakeSession(get_routes=[("?s=", FakeResponse(text=FOURK_SEARCH_HTML))])
    results = client.search("jujutsu kaisen")
    assert [r["title"] for r in results] == ["Jujutsu Kaisen Season 3", "One Piece"]
    assert results[0]["url"] == "https://4khdhub.lol/category/anime/jujutsu-kaisen-season-3/"
    assert results[0]["poster"] == "https://img.example/jjk.jpg"
    assert results[0]["source"] == "4KHDHub"
    assert results[0]["anime_only"] is True


def test_4khdhub_get_series_parses_episode_files_and_links():
    client = FourKHDHubClient()
    client.session = FakeSession(get_routes=[
        ("jujutsu-kaisen-season-3", FakeResponse(text=FOURK_SERIES_HTML)),
    ])
    info = client.get_series("https://4khdhub.lol/category/anime/jujutsu-kaisen-season-3/")
    assert info["title"] == "Jujutsu Kaisen Season 3"
    assert info["poster"] == "https://img.example/jjk.jpg"
    assert info["episode_files"] == 1
    item = info["episodes"][0]
    assert (item["season"], item["episode"]) == (3, 48)
    assert item["quality"] == "1080p"
    assert item["size_mb"] == 1228.8
    assert item["codec"] == "H.265/HEVC"
    assert item["links"][0]["host"] == "HubCloud"
    assert item["links"][0]["mediator"] is True
    assert item["links"][1]["host"] == "HubDrive"
    assert item["links"][1]["mediator"] is False


def test_4khdhub_resolve_episode_through_mediator_and_hubcloud():
    series_url = "https://4khdhub.lol/category/anime/jujutsu-kaisen-season-3/"
    hub = "https://hubcloud.mov/drive/abc"
    routes = [
        (series_url, FakeResponse(text=FOURK_SERIES_HTML)),
        ("greenmotors.club", FakeResponse(text=encode_mediator(hub))),
        *hubcloud_routes(
            hub, "fid1",
            filename="Jujutsu.Kaisen.S03E48.1080p.WEB-DL.x265.mkv",
            size=1288490188,
        ),
    ]
    client = FourKHDHubClient()
    client.session = FakeSession(get_routes=routes)
    result = client.resolve_episode(
        "Jujutsu Kaisen", season=3, episode=48, quality_pref="1080p",
        series_url=series_url,
    )
    assert result is not None
    assert result["url"] == "https://pixeldrain.dev/api/file/fid1?download"
    assert result["playable"] is True
    assert result["quality"] == "1080p"
    assert result["season"] == 3
    assert result["episode"] == 48
    assert result["host"] == "HubCloud"
    assert result["source"] == "4KHDHub"
    assert result["server"] == "HubCloud (Pixeldrain)"
    assert result["filename"] == "Jujutsu.Kaisen.S03E48.1080p.WEB-DL.x265.mkv"
    assert result["size"] == 1288490188
    assert result["mediate_url"] == "https://greenmotors.club/?id=abc"
    assert result["target_url"] == hub
    assert result["poster"] == "https://img.example/jjk.jpg"


# ── RareAnimes ──────────────────────────────────────────────────────────

RARE_POST_HTML = """
<h1 class="entry-title">Naruto Shippuden Season 1</h1>
<meta property="og:image" content="https://img.example/rare.jpg">
<div class="entry-content">
  <p>Episode 01 – Homecoming 1080p</p>
  <p>Hindi Uncut – <a href="https://animetoonhindi.com/zipper/?url=abc">WatchNow</a></p>
  <p>Tamil – <a href="https://animetoonhindi.com/zipper/?url=xyz">WatchNow</a></p>
  <p>Episode 02 – The Akatsuki</p>
  <p>Hindi – <a href="https://hubcloud.mov/drive/ep2">HubCloud</a></p>
</div>
"""


def test_rareanimes_search_and_post_parsing():
    client = RareAnimesClient()
    client.session = FakeSession(get_routes=[
        ("?s=", FakeResponse(text="""
            <article class="post">
              <h2 class="entry-title">
                <a href="https://www.rareanimes.foo/naruto-shippuden-season-1/">Naruto Shippuden Season 1</a>
              </h2>
              <img data-src="https://img.example/n.jpg">
            </article>
        """)),
        ("naruto-shippuden-season-1", FakeResponse(text=RARE_POST_HTML)),
    ])
    results = client.search("naruto shippuden")
    assert len(results) == 1
    assert results[0]["title"] == "Naruto Shippuden Season 1"
    assert results[0]["poster"] == "https://img.example/n.jpg"
    assert results[0]["source"] == "RareAnimes"

    post = client.get_post(results[0]["url"])
    assert post["title"] == "Naruto Shippuden Season 1"
    assert post["poster"] == "https://img.example/rare.jpg"
    assert post["season"] == 1
    assert len(post["episodes"]) == 2
    ep1 = post["episodes"][0]
    assert ep1["episode"] == 1
    assert ep1["title"] == "Homecoming 1080p"
    assert ep1["links"][0]["language"] == "Hindi"
    assert ep1["links"][0]["provider"] == "WatchNow"
    assert ep1["links"][0]["zipper"] is True
    assert ep1["links"][1]["language"] == "Tamil"


def test_rareanimes_zipper_two_step_gate():
    client = RareAnimesClient()
    zipper = "https://animetoonhindi.com/zipper/?url=abc"
    step2 = "https://animetoonhindi.com/zipper/step2?id=1"
    hub = "https://hubcloud.mov/drive/xyz"
    client.session = FakeSession(get_routes=[
        (zipper, FakeResponse(
            text='<button id="goBtn" data-href="/zipper/step2?id=1">Go</button>',
            url=zipper,
        )),
        (step2, FakeResponse(
            text='<meta http-equiv="refresh" content="0;url=https://hubcloud.mov/drive/xyz">',
            url=step2,
        )),
        (hub, FakeResponse(text="ok", url=hub)),
    ])
    result = client.resolve_zipper(zipper)
    assert result["url"] == hub
    assert len(result["steps"]) == 3


def test_rareanimes_resolve_episode_through_zipper_and_hubcloud():
    post_url = "https://www.rareanimes.foo/naruto-shippuden-season-1/"
    zipper = "https://animetoonhindi.com/zipper/?url=abc"
    step2 = "https://animetoonhindi.com/zipper/step2?id=1"
    hub = "https://hubcloud.mov/drive/xyz"
    routes = [
        ("?s=", FakeResponse(text="""
            <article><h2 class="entry-title">
              <a href="https://www.rareanimes.foo/naruto-shippuden-season-1/">Naruto Shippuden Season 1</a>
            </h2></article>
        """)),
        (post_url, FakeResponse(text=RARE_POST_HTML)),
        (zipper, FakeResponse(
            text='<button id="goBtn" data-href="/zipper/step2?id=1">Go</button>',
            url=zipper,
        )),
        (step2, FakeResponse(
            text=f'<meta http-equiv="refresh" content="0;url={hub}">',
            url=step2,
        )),
        *hubcloud_routes(hub, "rarefid", filename="Naruto.S01E01.1080p.mkv"),
    ]
    client = RareAnimesClient()
    client.session = FakeSession(get_routes=routes)
    result = client.resolve_episode("naruto shippuden", 1, 1, "1080p")
    assert result is not None
    assert result["url"] == "https://pixeldrain.dev/api/file/rarefid?download"
    assert result["quality"] == "1080p"
    assert result["language"] == "Hindi"
    assert result["provider"] == "WatchNow"
    assert result["season"] == 1
    assert result["episode"] == 1
    assert result["zipper_url"] == zipper
    assert result["post_url"] == post_url
    assert result["poster"] == "https://img.example/rare.jpg"
    assert result["source"] == "RareAnimes"


# ── AnimeDubHindi ───────────────────────────────────────────────────────

ADH_DIRECTORY_HTML = """
<div class="pro-ep-card">
  <h4 class="pro-ep-title">Episode: 001</h4>
  <div class="pro-quality-wrapper">
    <span class="pro-ep-quality">1080p</span>
    <span class="pro-ep-size">840 MB</span>
    <a href="https://hubcloud.mov/drive/abc">HubCloud</a>
    <a href="https://gdflix.example/f/1">GDFlix</a>
  </div>
  <div class="pro-quality-wrapper">
    <span class="pro-ep-quality">720p</span>
    <span class="pro-ep-size">320 MB</span>
    <a href="https://hubcloud.mov/drive/720">HubCloud</a>
  </div>
</div>
"""

ADH_POST_HTML = """
<h1 class="entry-title">Naruto Shippuden Season 1 Hindi</h1>
<meta property="og:image" content="https://img.example/adh.jpg">
<div class="entry-content">
  <a href="https://new.adhlinks.com/episode/naruto-shippuden-season-1/">Episode Directory</a>
</div>
"""


def test_animedubhindi_search_rest_and_html_fallback():
    client = AnimeDubHindiClient()
    client.session = FakeSession(get_routes=[
        ("/wp-json/wp/v2/search", FakeResponse(payload=[{
            "id": 11,
            "title": "Naruto Shippuden Season 1 &#8211; Hindi",
            "url": "https://www.animedubhindi.link/naruto-shippuden-season-1/",
        }])),
    ])
    results = client.search("naruto shippuden")
    assert len(results) == 1
    assert results[0]["title"] == "Naruto Shippuden Season 1 – Hindi"
    assert results[0]["id"] == 11
    call = client.session.calls[0]
    assert call[1] == "https://www.animedubhindi.link/wp-json/wp/v2/search"
    assert call[2]["params"] == {"search": "naruto shippuden", "per_page": 100}

    fallback_client = AnimeDubHindiClient()
    fallback_client.session = FakeSession(get_routes=[
        ("/wp-json/wp/v2/search", FakeResponse(status_code=500)),
        ("?s=", FakeResponse(text="""
            <article>
              <img data-src="https://img.example/adh2.jpg">
              <h2><a href="/naruto-shippuden-season-1/">Naruto Shippuden Season 1</a></h2>
            </article>
        """)),
    ])
    results2 = fallback_client.search("naruto shippuden")
    assert len(results2) == 1
    assert results2[0]["url"] == "https://www.animedubhindi.link/naruto-shippuden-season-1/"
    assert results2[0]["poster"] == "https://img.example/adh2.jpg"


def test_animedubhindi_directory_and_post_parsing():
    directory = "https://new.adhlinks.com/episode/naruto-shippuden-season-1/"
    post_url = "https://www.animedubhindi.link/naruto-shippuden-season-1/"
    client = AnimeDubHindiClient()
    client.session = FakeSession(get_routes=[
        (post_url, FakeResponse(text=ADH_POST_HTML)),
        (directory, FakeResponse(text=ADH_DIRECTORY_HTML, url=directory)),
    ])
    episodes = client.get_directory_episodes(directory, default_season=1)
    assert len(episodes) == 1
    ep = episodes[0]
    assert (ep["season"], ep["episode"]) == (1, 1)
    assert [q["quality"] for q in ep["qualities"]] == ["1080p", "720p"]
    assert ep["qualities"][0]["size_mb"] == 840.0
    assert [l["host"] for l in ep["qualities"][0]["links"]] == ["HubCloud", "GDFlix"]
    assert len(ep["links"]) == 3

    post = client.get_post(post_url)
    assert post["title"] == "Naruto Shippuden Season 1 Hindi"
    assert post["poster"] == "https://img.example/adh.jpg"
    assert post["directory_url"] == directory
    assert post["season"] == 1
    assert post["episodes"][0]["episode"] == 1


def test_animedubhindi_resolve_url_decodes_re_php():
    dest = "https://cdn.example/video.mkv"
    page = f'<script>var redirectUrl = "{b64(dest)}";</script>'
    client = AnimeDubHindiClient()
    client.session = FakeSession(get_routes=[("re.php", FakeResponse(text=page))])
    result = client.resolve_url("https://new.adhlinks.com/re.php?data=x")
    assert result["url"] == dest
    assert result["playable"] is True
    assert result["server"] == "Direct"


def test_animedubhindi_resolve_episode_flow():
    post_url = "https://www.animedubhindi.link/naruto-shippuden-season-1/"
    directory = "https://new.adhlinks.com/episode/naruto-shippuden-season-1/"
    hub = "https://hubcloud.mov/drive/abc"
    routes = [
        ("/wp-json/wp/v2/search", FakeResponse(payload=[{
            "id": 1,
            "title": "Naruto Shippuden Season 1 Hindi",
            "url": post_url,
        }])),
        (post_url, FakeResponse(text=ADH_POST_HTML)),
        (directory, FakeResponse(text=ADH_DIRECTORY_HTML, url=directory)),
        *hubcloud_routes(hub, "adhfid", filename="Naruto.S01E01.1080p.Hindi.mkv"),
    ]
    client = AnimeDubHindiClient()
    client.session = FakeSession(get_routes=routes)
    result = client.resolve_episode("naruto shippuden", 1, 1, "1080p")
    assert result is not None
    assert result["url"] == "https://pixeldrain.dev/api/file/adhfid?download"
    assert result["quality"] == "1080p"
    assert result["size_mb"] == 840.0
    assert result["source"] == "AnimeDubHindi"
    assert result["server"] == "AnimeDubHindi (HubCloud (Pixeldrain))"
    assert result["host"] == "HubCloud"
    assert result["post_url"] == post_url
    assert result["directory_url"] == directory
    assert result["episode_title"] == "Episode: 001"
    assert result["raw_url"] == hub
    assert result["filename"] == "Naruto.S01E01.1080p.Hindi.mkv"


# ── DeadToons ───────────────────────────────────────────────────────────

DEADTOONS_POST_HTML = """
<h1>Naruto Shippuden Season 1</h1>
<meta property="og:image" content="https://img.example/dt.jpg">
<a href="https://archive.deadtoons.sbs/episode/naruto-shipp-den/1x2">Episode 2</a>
<a href="https://archive.deadtoons.sbs/episode/naruto-shipp-den/1x1">Episode 1</a>
"""


def test_deadtoons_search_and_post_parsing():
    client = DeadToonsClient()
    client.session = FakeSession(get_routes=[
        ("/search", FakeResponse(text="""
            <ul>
              <li><h2><a href="/posts/naruto-shippuden-season-1">
                Naruto Shippuden Season 1
              </a></h2><img src="https://img.example/dt-search.jpg"></li>
            </ul>
        """)),
        ("naruto-shippuden-season-1", FakeResponse(text=DEADTOONS_POST_HTML)),
    ])
    results = client.search("naruto shippuden")
    assert len(results) == 1
    assert results[0]["url"] == "https://deadtoons.sbs/posts/naruto-shippuden-season-1"
    assert results[0]["poster"] == "https://img.example/dt-search.jpg"
    assert results[0]["source"] == "DeadToons"

    post = client.get_post(results[0]["url"])
    assert post["title"] == "Naruto Shippuden Season 1"
    assert post["poster"] == "https://img.example/dt.jpg"
    assert post["slug"] == "naruto-shipp-den"
    assert [(e["season"], e["episode"]) for e in post["episodes"]] == [(1, 1), (1, 2)]


def test_deadtoons_quality_selection_prefers_x265_10bit_for_720p():
    links = [
        {"quality": "1080p x265 10bit", "size": "500 MB"},
        {"quality": "720p x264", "size": "120 MB"},
        {"quality": "720p x265 10bit", "size": "125 MB"},
    ]
    chosen = DeadToonsClient.select_quality_link(links, "720p")
    assert chosen["quality"] == "720p x265 10bit"

    chosen1080 = DeadToonsClient.select_quality_link(links, "1080p")
    assert chosen1080["quality"] == "1080p x265 10bit"


def test_deadtoons_quality_selection_4k_and_enhanced_1080p():
    links = [
        {"quality": "1080p x264", "size": "1.0 GB"},
        {"quality": "1080p HEVC 10bit", "size": "1.4 GB"},
        {"quality": "2160p HEVC", "size": "4.0 GB"},
    ]
    assert DeadToonsClient.select_quality_link(links, "4K")["quality"] == "2160p HEVC"
    only_enhanced = [links[1], links[0]]
    assert DeadToonsClient.select_quality_link(only_enhanced, "4K")["quality"] == "1080p HEVC 10bit"
    not_4k = [{"quality": "1080p x264", "size": "1.4 GB"}]
    assert DeadToonsClient.select_quality_link(not_4k, "4K") is None


def make_deadtoons_unlock_session():
    return FakeSession(
        get_routes=[
            ("/unlock/123", FakeResponse(payload={"unlocked": False})),
        ],
        post_routes=[
            ("/unlock/123/start", FakeResponse(payload={
                "redirect_url": "https://short.example/go/token123",
            })),
            ("/gate/token123/continue", FakeResponse(payload={
                "done": True,
                "continue_url": "https://short.example/cb/cb123",
            })),
            ("/gate/token123", FakeResponse(payload={
                "done": False,
                "remaining_seconds": 5,
            })),
            ("/unlock/callback/cb123", FakeResponse(payload={
                "url": "https://hubcloud.mov/drive/unlocked",
            })),
        ],
    )


def test_deadtoons_unlock_own_shortener_flow(monkeypatch):
    sleeps = []
    monkeypatch.setattr(deadtoons_module, "time", SimpleNamespace(sleep=lambda n: sleeps.append(n)))
    client = DeadToonsClient()
    session = make_deadtoons_unlock_session()
    client.session = session
    url = client.unlock_server(123)
    assert url == "https://hubcloud.mov/drive/unlocked"
    assert sleeps == [6]
    post_urls = called_urls(session, "POST")
    assert post_urls == [
        "https://api.deadbase.host/api/v1/public/unlock/123/start",
        "https://api.deadbase.host/api/v1/public/own-shortener/gate/token123",
        "https://api.deadbase.host/api/v1/public/own-shortener/gate/token123/continue",
        "https://api.deadbase.host/api/v1/public/unlock/callback/cb123",
    ]
    start_call = session.post_routes[0]
    assert start_call is not None
    start_posts = [c for c in session.calls if c[1].endswith("/unlock/123/start")]
    assert start_posts[0][2]["json"] == {"shortener_id": 7}


def test_deadtoons_unlock_already_unlocked_uses_claim():
    client = DeadToonsClient()
    session = FakeSession(
        get_routes=[("/unlock/55", FakeResponse(payload={"unlocked": True}))],
        post_routes=[("/unlock/55/claim", FakeResponse(payload={
            "url": "https://hubcloud.mov/drive/claimed",
        }))],
    )
    client.session = session
    assert client.unlock_server(55) == "https://hubcloud.mov/drive/claimed"
    assert called_urls(session, "POST") == [
        "https://api.deadbase.host/api/v1/public/unlock/55/claim"
    ]


def test_deadtoons_resolve_episode_full_flow(monkeypatch):
    sleeps = []
    monkeypatch.setattr(deadtoons_module, "time", SimpleNamespace(sleep=lambda n: sleeps.append(n)))
    post_url = "https://deadtoons.sbs/posts/naruto-shippuden-season-1"
    hub = "https://hubcloud.mov/drive/unlocked"
    routes = [
        ("/search", FakeResponse(text="""
            <h2><a href="/posts/naruto-shippuden-season-1">Naruto Shippuden Season 1</a></h2>
        """)),
        (post_url, FakeResponse(text=DEADTOONS_POST_HTML)),
        ("/anime/naruto-shipp-den/season/1/episode/1", FakeResponse(payload={
            "episode_name": "Homecoming",
            "img": {"high": "https://img.example/dt-ep.jpg"},
            "links": [{
                "quality": "720p x265 10bit",
                "size": "125 MB",
                "servers": [
                    {"name": "Telegram", "link_server_id": 1},
                    {"name": "HubCloud", "link_server_id": 123},
                ],
            }],
        })),
        ("/unlock/123", FakeResponse(payload={"unlocked": False})),
        *hubcloud_routes(hub, "dtfid", filename="Naruto Shippuden E001 720p x265 10bit.mkv"),
    ]
    client = DeadToonsClient()
    session = FakeSession(
        get_routes=routes,
        post_routes=[
            ("/unlock/123/start", FakeResponse(payload={
                "redirect_url": "https://short.example/go/token123",
            })),
            ("/gate/token123/continue", FakeResponse(payload={
                "done": True,
                "continue_url": "https://short.example/cb/cb123",
            })),
            ("/gate/token123", FakeResponse(payload={
                "done": False, "remaining_seconds": 5,
            })),
            ("/unlock/callback/cb123", FakeResponse(payload={"url": hub})),
        ],
    )
    client.session = session
    result = client.resolve_episode("naruto shippuden", 1, 1, "720p")
    assert result is not None
    assert result["url"] == "https://pixeldrain.dev/api/file/dtfid?download"
    assert result["quality"] == "720p"
    assert result["detected_quality"] == "720p x265 10bit"
    assert result["size_mb"] == 125.0
    assert result["source"] == "DeadToons"
    assert result["server"] == "DeadToons (HubCloud)"
    assert result["raw_url"] == hub
    assert result["slug"] == "naruto-shipp-den"
    assert result["episode_title"] == "Homecoming"
    assert result["filename"] == "Naruto Shippuden E001 720p x265 10bit.mkv"
    assert result["poster"] == "https://img.example/dt.jpg"
    assert sleeps == [6]


# ── ToonWorld4All ───────────────────────────────────────────────────────

def make_tw4all_archive_html(link="/redirect/abc"):
    props = {
        "data": {"data": {
            "metadata": {"title": "Naruto Shippuden"},
            "encodes": [
                {
                    "resolution": "1080p",
                    "codec": "x265",
                    "bit_depth": 10,
                    "size": 1503238553,
                    "is_hq": True,
                    "readable": {"codec": "x265 10bit", "size": "1.4 GB"},
                    "files": [{"host": "hubcloud", "link": "/redirect/hq"}],
                },
                {
                    "resolution": "720p",
                    "codec": "x265",
                    "bit_depth": 10,
                    "size": 629145600,
                    "readable": {"codec": "x265 10bit", "size": "600 MB"},
                    "files": [{"host": "hubcloud", "link": "/redirect/720"}],
                },
                {
                    "resolution": "1080p",
                    "codec": "x264",
                    "size": 1288490188,
                    "readable": {"codec": "x264", "size": "1.2 GB"},
                    "files": [{"host": "hubcloud", "link": link}],
                },
                {
                    "resolution": "1080p",
                    "codec": "hevc",
                    "size": 1610612736,
                    "is_hq": True,
                    "readable": {"codec": "1080p HEVC 10bit HQ", "size": "1.5 GB"},
                    "files": [{"host": "hubcloud", "link": "/redirect/4k"}],
                },
            ],
        }},
    }
    return f"<html><script>window.__PROPS__ = {json.dumps(props)};</script></html>"


def test_toonworld4all_search_and_post_parsing():
    post_url = "https://toonworld4all.me/naruto-shippuden-season-1/"
    client = ToonWorld4AllClient()
    client.session = FakeSession(get_routes=[
        ("?s=", FakeResponse(text=f"""
            <main>
              <article><a href="{post_url}">
                <img data-src="https://img.example/tw.jpg">
                <h2>Naruto Shippuden Season 1</h2>
              </a></article>
              <article><a href="https://toonworld4all.me/how-to-download/">
                <h2>How To Download</h2>
              </a></article>
            </main>
            <aside><article><a href="https://toonworld4all.me/sidebar/">
              <h2>Sidebar Item</h2>
            </a></article></aside>
        """)),
        (post_url, FakeResponse(text="""
            <h1>Naruto Shippuden Season 1</h1>
            <meta property="og:image" content="https://img.example/tw-post.jpg">
            <div class="entry-content">
              <a href="https://archive.toonworld4all.me/episode/naruto-shippuden-1x2">Watch/Download</a>
              <a href="https://archive.toonworld4all.me/episode/naruto-shippuden-1x1">Watch/Download</a>
            </div>
        """)),
    ])
    results = client.search("naruto shippuden")
    assert len(results) == 1
    assert results[0]["url"] == post_url
    assert results[0]["poster"] == "https://img.example/tw.jpg"
    assert results[0]["source"] == "ToonWorld4All"

    post = client.get_post(post_url)
    assert post["title"] == "Naruto Shippuden Season 1"
    assert post["poster"] == "https://img.example/tw-post.jpg"
    assert [(e["season"], e["episode"]) for e in post["episodes"]] == [(1, 1), (1, 2)]
    assert post["episodes"][0]["url"] == "https://archive.toonworld4all.me/episode/naruto-shippuden-1x1"


def test_toonworld4all_props_parsing_and_encode_selection():
    html = make_tw4all_archive_html()
    props = ToonWorld4AllClient.extract_props(html)
    assert props is not None
    parsed = ToonWorld4AllClient.parse_archive_props(props)
    assert parsed["metadata"] == {"title": "Naruto Shippuden"}
    encodes = parsed["encodes"]
    assert len(encodes) == 4
    assert encodes[0]["display_codec"] == "x265 10bit"
    assert encodes[0]["size_text"] == "1.4 GB"
    assert encodes[0]["files"][0]["host"] == "hubcloud"

    client = ToonWorld4AllClient()
    chosen1080 = client.select_encode(encodes, "1080p")
    assert chosen1080["codec"] == "x264"
    chosen720 = client.select_encode(encodes, "720p")
    assert chosen720["resolution"] == "720p"
    chosen4k = client.select_encode(encodes, "4K")
    assert chosen4k is not None
    assert chosen4k["codec"] in {"x265", "hevc"}
    assert chosen4k["is_hq"] is True


def test_toonworld4all_resolve_redirect_states():
    client = ToonWorld4AllClient()
    client.session = FakeSession(get_routes=[
        ("redirect-short", FakeResponse(
            status_code=302,
            headers={"Location": "https://shrinkme.click/OXwO0"},
        )),
        ("redirect-props", FakeResponse(text=(
            '<script>window.__PROPS__ = '
            + json.dumps({
                "destination": "https://direct.example/page",
                "link": {"domain": "https://hubcloud.mov/", "hidden": "video/xyz"},
            })
            + ";</script>"
        ))),
        ("redirect-turnstile", FakeResponse(text=(
            '<div class="cf-turnstile"></div>'
            '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script>'
            '<script>window.__PROPS__ = '
            + json.dumps({"destination": "https://gated.example/page"})
            + ";</script>"
        ))),
    ])
    short = client.resolve_redirect("https://archive.toonworld4all.me/redirect-short")
    assert short["gated"] is True
    assert short["destination"] == "https://shrinkme.click/OXwO0"
    assert short["gate_url"] == "https://shrinkme.click/OXwO0"
    assert short["gate"] == "shortener redirect"

    props = client.resolve_redirect("https://archive.toonworld4all.me/redirect-props")
    assert props["gated"] is False
    assert props["destination"] == "https://direct.example/page"
    assert props["url"] == "https://hubcloud.mov/drive/xyz"

    turnstile = client.resolve_redirect("https://archive.toonworld4all.me/redirect-turnstile")
    assert turnstile["gated"] is True
    assert turnstile["gate"] == "Cloudflare Turnstile"
    assert turnstile["gate_url"] == "https://gated.example/page"


def test_toonworld4all_resolve_episode_success_via_redirect_props():
    post_url = "https://toonworld4all.me/naruto-shippuden-season-1/"
    archive_url = "https://archive.toonworld4all.me/episode/naruto-shippuden-1x1"
    redirect_url = "https://archive.toonworld4all.me/redirect/abc"
    hub = "https://hubcloud.mov/drive/xyz"
    redirect_html = (
        '<script>window.__PROPS__ = '
        + json.dumps({
            "destination": "https://direct.example/page",
            "link": {"domain": "https://hubcloud.mov", "hidden": "/video/xyz"},
        })
        + ";</script>"
    )
    routes = [
        ("?s=", FakeResponse(text=f"""
            <article><a href="{post_url}">
              <img src="https://img.example/tw-search.jpg">
              <h2>Naruto Shippuden Season 1</h2>
            </a></article>
        """)),
        (post_url, FakeResponse(text=f"""
            <h1>Naruto Shippuden Season 1</h1>
            <meta property="og:image" content="https://img.example/tw-post.jpg">
            <div class="entry-content">
              <a href="{archive_url}">Watch/Download</a>
            </div>
        """)),
        (archive_url, FakeResponse(text=make_tw4all_archive_html(link="/redirect/abc"))),
        (redirect_url, FakeResponse(text=redirect_html)),
        *hubcloud_routes(hub, "twfid", filename="Naruto.S01E01.1080p.x264.mkv"),
    ]
    client = ToonWorld4AllClient()
    client.session = FakeSession(get_routes=routes)
    result = client.resolve_episode("naruto shippuden", 1, 1, "1080p")
    assert result is not None
    assert result["url"] == "https://pixeldrain.dev/api/file/twfid?download"
    assert result["playable"] is True
    assert result["quality"] == "1080p"
    assert result["source"] == "ToonWorld4All"
    assert result["host"] == "hubcloud"
    assert result["post_url"] == post_url
    assert result["archive_url"] == archive_url
    assert result["redirect_url"] == redirect_url
    assert result["hubcloud_url"] == hub
    assert result["size_mb"] == 1228.8
    assert result["filename"] == "Naruto.S01E01.1080p.x264.mkv"


def test_toonworld4all_resolve_episode_reports_gated_shortener():
    post_url = "https://toonworld4all.me/naruto-shippuden-season-1/"
    archive_url = "https://archive.toonworld4all.me/episode/naruto-shippuden-1x1"
    redirect_url = "https://archive.toonworld4all.me/redirect/abc"
    routes = [
        ("?s=", FakeResponse(text=f"""
            <article><a href="{post_url}"><h2>Naruto Shippuden Season 1</h2></a></article>
        """)),
        (post_url, FakeResponse(text=f"""
            <h1>Naruto Shippuden Season 1</h1>
            <div class="entry-content"><a href="{archive_url}">Watch</a></div>
        """)),
        (archive_url, FakeResponse(text=make_tw4all_archive_html(link="/redirect/abc"))),
        (redirect_url, FakeResponse(
            status_code=302,
            headers={"Location": "https://shrinkme.click/OXwO0"},
        )),
    ]
    client = ToonWorld4AllClient()
    client.session = FakeSession(get_routes=routes)
    result = client.resolve_episode("naruto shippuden", 1, 1, "1080p")
    assert result is not None
    assert result["url"] is None
    assert result["playable"] is False
    assert result["gated"] is True
    assert result["gate"] == "shortener redirect"
    assert result["gate_url"] == "https://shrinkme.click/OXwO0"
    assert result["quality"] == "1080p"
    assert result["source"] == "ToonWorld4All"
    assert "shortener" in result["error"]


# ── TOONo ───────────────────────────────────────────────────────────────

def test_toono_search_and_series_parsing():
    series_url = "https://toono.app/series/naruto-shippuden/"
    client = ToonoClient()
    client.session = FakeSession(get_routes=[
        ("?s=", FakeResponse(text=f"""
            <aside><article><a href="/series/sidebar-show/"><h2>Sidebar Show</h2></a></article></aside>
            <article>
              <a href="/series/naruto-shippuden/"><img src="https://img.example/toono.jpg"></a>
              <h2><a href="/series/naruto-shippuden/">Naruto Shippuden</a></h2>
            </article>
        """)),
        (series_url, FakeResponse(text="""
            <h1>Naruto Shippuden</h1>
            <meta property="og:image" content="https://img.example/toono-series.jpg">
            <a href="/episode/naruto-shippuden-1x2/">Episode 2</a>
            <a href="/episode/naruto-shippuden-1x1/">Episode 1</a>
            <a href="/series/other/">Other</a>
        """)),
    ])
    results = client.search("naruto shippuden")
    assert len(results) == 1
    assert results[0] == {
        "title": "Naruto Shippuden",
        "url": series_url,
        "poster": "https://img.example/toono.jpg",
        "source": "TOONo",
    }

    series = client.get_series(series_url)
    assert series["title"] == "Naruto Shippuden"
    assert series["poster"] == "https://img.example/toono-series.jpg"
    assert [(e["season"], e["episode"]) for e in series["episodes"]] == [(1, 1), (1, 2)]
    assert series["episodes"][0]["url"] == "https://toono.app/episode/naruto-shippuden-1x1/"


def test_toono_episode_embed_and_base64_alternates():
    episode_url = "https://toono.app/episode/naruto-shippuden-1x1/"
    trembed = "https://toono.app/?trembed=1&trid=50997&trtype=2"
    player = "https://argon.razorshell.space/embed/DhoEdmq0mSPiFIj"
    youtube = "https://www.youtube.com/embed/v8OhPW-Yb0k"
    client = ToonoClient()
    client.session = FakeSession(get_routes=[
        (episode_url, FakeResponse(text=f"""
            <iframe src="{trembed}"></iframe>
            <ul class="bx-lst">
              <li><a data-src="{b64(youtube)}">YouTube</a></li>
            </ul>
        """, url=episode_url)),
        ("trembed=1&trid=50997", FakeResponse(
            text=f'<iframe src="{player}"></iframe>',
            url=trembed,
        )),
    ])
    info = client.get_episode(episode_url)
    assert info["url"] == episode_url
    assert info["embed_url"] == trembed
    assert info["embeds"] == [trembed]
    assert info["player_url"] == player
    assert info["sources"] == [player, youtube]


def test_toono_resolve_episode_full_flow():
    series_url = "https://toono.app/series/naruto-shippuden/"
    episode_url = "https://toono.app/episode/naruto-shippuden-1x1/"
    trembed = "https://toono.app/?trembed=1&trid=50997&trtype=2"
    player = "https://argon.razorshell.space/embed/DhoEdmq0mSPiFIj"
    youtube = "https://www.youtube.com/embed/v8OhPW-Yb0k"
    routes = [
        ("?s=", FakeResponse(text="""
            <article>
              <a href="/series/naruto-shippuden/"><img src="https://img.example/toono-search.jpg"></a>
              <h2><a href="/series/naruto-shippuden/">Naruto Shippuden</a></h2>
            </article>
        """)),
        (series_url, FakeResponse(text=f"""
            <h1>Naruto Shippuden</h1>
            <meta property="og:image" content="https://img.example/toono-series.jpg">
            <a href="{episode_url}">Episode 1</a>
        """)),
        (episode_url, FakeResponse(text=f"""
            <iframe src="{trembed}"></iframe>
            <ul class="bx-lst"><li><a data-src="{b64(youtube)}">YouTube</a></li></ul>
        """, url=episode_url)),
        ("trembed=1&trid=50997", FakeResponse(
            text=f'<iframe src="{player}"></iframe>', url=trembed,
        )),
    ]
    client = ToonoClient()
    client.session = FakeSession(get_routes=routes)
    result = client.resolve_episode("naruto shippuden", 1, 1)
    assert result is not None
    assert result["url"] == player
    assert result["playable"] is False
    assert result["embed_type"] == "player-embed"
    assert result["quality"] == "Unknown"
    assert result["requested_quality"] == "1080p"
    assert result["source"] == "TOONo"
    assert result["server"] == "TOONo (embed player)"
    assert result["poster"] == "https://img.example/toono-search.jpg"
    assert result["series_url"] == series_url
    assert result["episode_url"] == episode_url
    assert result["embed_url"] == trembed
    assert result["alternates"] == [youtube]


# ── AnimeDrive ──────────────────────────────────────────────────────────

def test_animedrive_search_tries_raw_query_first():
    post_url = "https://animedrive.in/naruto-shippuden-season-1-episodes-multi-audio-hindi/"
    client = AnimeDriveClient()
    client.session = FakeSession(get_routes=[
        ("season+1", FakeResponse(text=f"""
            <article><a href="{post_url}">
              <img data-src="https://img.example/ad.jpg">
              <h2>Naruto Shippuden Season 1 [Hindi-Eng-Jap] 4K</h2>
            </a></article>
        """)),
    ])
    results = client.search("naruto shippuden season 1")
    assert len(results) == 1
    assert results[0]["url"] == post_url
    assert results[0]["source"] == "AnimeDrive"
    assert len(client.session.calls) == 1
    assert "season+1" in client.session.calls[0][1]


def test_animedrive_post_and_link_page_parsing():
    post_url = "https://animedrive.in/naruto-shippuden-season-1-episodes-multi-audio-hindi/"
    link_page = "https://link.animedrive.in/2026/06/30/naruto-shippuden-season-1/"
    hub4k = "https://hubcloud.mov/drive/4k"
    hub1080 = "https://hubcloud.mov/drive/1080"
    hub720 = "https://hubcloud.mov/drive/720"
    link_html = f"""
    <div class="adc-ep zip">
      <div class="adc-hdr">Episode 01</div>
      <a href="/dl/{rev_b64('https://zip.example/all.zip')}">1080p Zip</a>
    </div>
    <div class="adc-ep">
      <div class="adc-hdr">Episode 01</div>
      <a href="/dl/{rev_b64(hub1080)}">1080p HQ x265</a>
      <a href="/dl/{rev_b64(hub4k)}">4K 2160p 2.4GB</a>
    </div>
    <div class="adc-ep">
      <div class="adc-hdr">Episode 02</div>
      <a href="/dl/{rev_b64(hub720)}">720p HQ 500MB</a>
    </div>
    """
    client = AnimeDriveClient()
    client.session = FakeSession(get_routes=[
        (post_url, FakeResponse(text=f"""
            <h1>Naruto Shippuden Season 1</h1>
            <meta property="og:image" content="https://img.example/ad-post.jpg">
            <a href="{link_page}">Download Links</a>
        """)),
        (link_page, FakeResponse(text=link_html, url=link_page)),
    ])
    post = client.get_post(post_url)
    assert post["title"] == "Naruto Shippuden Season 1"
    assert post["poster"] == "https://img.example/ad-post.jpg"
    assert post["link_page"] == link_page
    assert post["gate"] is None

    info = client.get_link_page(link_page, referer=post_url)
    assert info["gated"] is False
    assert len(info["episodes"]) == 2
    ep1, ep2 = info["episodes"]
    assert ep1["episode"] == 1
    assert [l["quality"] for l in ep1["links"]] == ["4K", "1080p HQ x265"]
    assert ep1["links"][0]["destination"] == hub4k
    assert ep1["links"][0]["size_mb"] == 2457.6
    assert ep2["episode"] == 2
    assert ep2["links"][0]["quality"] == "720p HQ"
    assert ep2["links"][0]["size_mb"] == 500.0


def test_animedrive_link_page_reports_cloudflare_gate():
    link_page = "https://link.animedrive.in/2026/06/30/naruto-shippuden-season-1/"
    client = AnimeDriveClient()
    client.session = FakeSession(get_routes=[
        (link_page, FakeResponse(
            status_code=403,
            text="<html><head><title>Just a moment...</title></head></html>",
            url=link_page,
        )),
    ])
    info = client.get_link_page(link_page)
    assert info["gated"] is True
    assert info["gate"] == "Cloudflare challenge"
    assert info["status"] == 403
    assert info["episodes"] == []


def test_animedrive_resolve_episode_skips_non_4k_and_reports_gate():
    client = AnimeDriveClient()
    client.session = FakeSession()
    assert client.resolve_episode("naruto shippuden", 1, 1, "1080p") is None
    assert client.session.calls == []

    post_url = "https://animedrive.in/naruto-shippuden-season-1-episodes-multi-audio-hindi/"
    link_page = "https://link.animedrive.in/2026/06/30/naruto-shippuden-season-1/"
    routes = [
        ("?s=", FakeResponse(text=f"""
            <article><a href="{post_url}">
              <h2>Naruto Shippuden Season 1 [Hindi-Eng-Jap] 4K</h2>
            </a></article>
        """)),
        (post_url, FakeResponse(text=f"""
            <h1>Naruto Shippuden Season 1</h1>
            <a href="{link_page}">Download Links</a>
        """)),
        (link_page, FakeResponse(
            status_code=403,
            text="<title>Just a moment...</title>",
            url=link_page,
        )),
    ]
    gated_client = AnimeDriveClient()
    gated_client.session = FakeSession(get_routes=routes)
    result = gated_client.resolve_episode("naruto shippuden", 1, 1, "4K")
    assert result is not None
    assert result["url"] is None
    assert result["gated"] is True
    assert result["gate"] == "Cloudflare challenge"
    assert result["gate_url"] == link_page
    assert result["status"] == 403
    assert result["post_url"] == post_url
    assert result["link_page"] == link_page
    assert "CF_BYPASS_URL" in result["error"]


def test_animedrive_resolve_episode_success_via_hubcloud():
    post_url = "https://animedrive.in/naruto-shippuden-season-1-episodes-multi-audio-hindi/"
    link_page = "https://link.animedrive.in/2026/06/30/naruto-shippuden-season-1/"
    hub = "https://hubcloud.mov/drive/abc"
    link_html = f"""
    <div class="adc-ep">
      <div class="adc-hdr">Episode 01</div>
      <a href="/dl/{rev_b64(hub)}">4K 2160p 2.4GB</a>
    </div>
    """
    routes = [
        ("?s=", FakeResponse(text=f"""
            <article><a href="{post_url}">
              <h2>Naruto Shippuden Season 1 [Hindi-Eng-Jap] 4K</h2>
            </a></article>
        """)),
        (post_url, FakeResponse(text=f"""
            <h1>Naruto Shippuden Season 1</h1>
            <meta property="og:image" content="https://img.example/ad-post.jpg">
            <a href="{link_page}">Download Links</a>
        """)),
        (link_page, FakeResponse(text=link_html, url=link_page)),
        *hubcloud_routes(hub, "adfid", filename="Naruto.S01E01.2160p.mkv"),
    ]
    client = AnimeDriveClient()
    client.session = FakeSession(get_routes=routes)
    result = client.resolve_episode("naruto shippuden", 1, 1, "4K")
    assert result is not None
    assert result["url"] == "https://pixeldrain.dev/api/file/adfid?download"
    assert result["playable"] is True
    assert result["quality"] == "4K"
    assert result["detected_quality"] == "4K"
    assert result["size_mb"] == 2457.6
    assert result["source"] == "AnimeDrive"
    assert result["server"] == "AnimeDrive (HubCloud (Pixeldrain))"
    assert result["host"] == "hubcloud.mov"
    assert result["post_url"] == post_url
    assert result["link_page"] == link_page
    assert result["decoded_url"] == hub
    assert result["filename"] == "Naruto.S01E01.2160p.mkv"


# ── ToonFlix ────────────────────────────────────────────────────────────

def test_toonflix_decode_drive_payload():
    payload = b64("ep=3&q=4K")
    assert ToonFlixClient.decode_drive_payload(f"https://drive.toonflix.in/d?data={payload}&x=1") == "ep=3&q=4K"
    assert ToonFlixClient.decode_drive_payload("https://drive.toonflix.in/d?x=1") is None


def test_toonflix_post_gated_and_success_parsing():
    post_url = "https://toonflix.in/naruto-shippuden-season-1/"
    gated_client = ToonFlixClient()
    gated_client.session = FakeSession(get_routes=[
        (post_url, FakeResponse(
            text='<html><body><input name="rynguard" value="1"></body></html>',
            url=post_url,
        )),
    ])
    gated = gated_client.get_post(post_url)
    assert gated["gated"] is True
    assert gated["gate"] == "RynGuard browser check"
    assert gated["episodes"] == []
    assert gated["url"] == post_url

    epic = b64("ep=1&q=4K")
    ep2 = b64("ep=2&q=1080")
    client = ToonFlixClient()
    client.session = FakeSession(get_routes=[
        (post_url, FakeResponse(text=f"""
            <h1>Naruto Shippuden Season 1</h1>
            <meta property="og:image" content="https://img.example/tf.jpg">
            <a href="https://drive.toonflix.in/d?data={ep2}">Episode 2</a>
            <a href="https://drive.toonflix.in/d?data={epic}">Episode 1</a>
        """)),
    ])
    post = client.get_post(post_url)
    assert post["gated"] is False
    assert post["title"] == "Naruto Shippuden Season 1"
    assert post["poster"] == "https://img.example/tf.jpg"
    assert [(e["season"], e["episode"]) for e in post["episodes"]] == [(1, 1), (1, 2)]
    assert post["episodes"][0]["decoded_data"] == "ep=1&q=4K"
    assert post["episodes"][0]["url"] == f"https://drive.toonflix.in/d?data={epic}"


def test_toonflix_drive_cards_and_go_redirect():
    drive_url = "https://drive.toonflix.in/d?data=abc"
    client = ToonFlixClient()
    client.session = FakeSession(get_routes=[
        (drive_url, FakeResponse(text="""
            <div class="quality-card s2160">
              <span>4K 2160p 2.4GB</span>
              <button onclick="handleLinkClick('/go.php?data=abc&amp;q=4K','download')">Download</button>
            </div>
            <div class="quality-card s1080hq">
              <span>1080p HQ x265 1.4GB</span>
              <button onclick="handleLinkClick('/go.php?data=xyz&amp;q=1080','download')">Download</button>
            </div>
        """, url=drive_url)),
        ("go.php?data=abc", FakeResponse(
            text='<button data-url="/go.php?action=start&token=Tok123">Start</button>',
        )),
        ("action=start&token=Tok123", FakeResponse(
            status_code=302,
            headers={"Location": "https://cdn.example/stream.mkv"},
        )),
    ])
    info = client.get_drive(drive_url)
    assert info["gated"] is False
    assert len(info["cards"]) == 2
    assert [c["quality"] for c in info["cards"]] == ["4K", "1080p HQ x265"]
    assert info["cards"][0]["size_mb"] == 2457.6
    assert info["cards"][0]["go_path"] == "/go.php?data=abc&q=4K"
    assert client.session.cookies.values["toon_short_count"] == "3"
    assert client.session.cookies.values["tf_sys_pref"] == "12h"

    go = client.resolve_go(drive_url, info["cards"][0]["go_path"])
    assert go["url"] == "https://cdn.example/stream.mkv"
    assert go["playable"] is True
    assert go["token"] == "Tok123"
    assert go["go_url"].endswith("sys=12h")
    assert go["start_url"] == "https://drive.toonflix.in/go.php?action=start&token=Tok123"


def test_toonflix_card_scoring_and_non_4k_guard():
    cards = [
        {"quality": "4K", "size_mb": 2457.6},
        {"quality": "1080p HQ x265", "size_mb": 1433.6},
        {"quality": "1080p HQ x265", "size_mb": 500.0},
        {"quality": "1080p", "size_mb": 1200.0},
    ]
    assert ToonFlixClient._card_score(cards[0], "4K", False) == 1000
    assert ToonFlixClient._card_score(cards[1], "4K", False) == 950
    assert ToonFlixClient._card_score(cards[2], "4K", False) == -1
    assert ToonFlixClient._card_score(cards[3], "4K", False) == -1
    assert ToonFlixClient._card_score(cards[3], "4K", True) == -1
    assert ToonFlixClient._card_score(cards[3], "1080p", False) == -1
    assert ToonFlixClient._card_score(cards[1], "1080p", True) == 990
    assert ToonFlixClient._card_score(cards[3], "1080p", True) == 900

    client = ToonFlixClient()
    client.session = FakeSession()
    assert client.resolve_episode("naruto", 1, 1, "1080p") is None
    assert client.session.calls == []


def test_toonflix_resolve_episode_full_flow_and_gate():
    post_url = "https://toonflix.in/naruto-shippuden-season-1/"
    drive_url = "https://drive.toonflix.in/d?data=" + b64("ep=1&q=4K")
    go_url = "https://drive.toonflix.in/go.php?data=abc&q=4K"
    start_url = "https://drive.toonflix.in/go.php?action=start&token=Tok123"
    routes = [
        ("?s=", FakeResponse(text=f"""
            <article><a href="{post_url}">
              <img src="https://img.example/tf-search.jpg">
              <h2>Naruto Shippuden Season 1</h2>
            </a></article>
        """)),
        (post_url, FakeResponse(text=f"""
            <h1>Naruto Shippuden Season 1</h1>
            <meta property="og:image" content="https://img.example/tf-post.jpg">
            <a href="{drive_url}">Episode 1</a>
        """)),
        (drive_url, FakeResponse(text=f"""
            <div class="quality-card s2160">
              <span>4K 2160p 2.4GB</span>
              <button onclick="handleLinkClick('{go_url}&amp;sys=12h','download')">Download</button>
            </div>
        """, url=drive_url)),
        ("go.php?data=abc", FakeResponse(
            text=f'<button data-url="{start_url}">Start</button>',
        )),
        ("action=start&token=Tok123", FakeResponse(
            status_code=302,
            headers={"Location": "https://cdn.example/stream.mkv"},
        )),
    ]
    client = ToonFlixClient()
    client.session = FakeSession(get_routes=routes)
    result = client.resolve_episode("naruto shippuden", 1, 1, "4K")
    assert result is not None
    assert result["url"] == "https://cdn.example/stream.mkv"
    assert result["playable"] is True
    assert result["gated"] is False
    assert result["quality"] == "4K"
    assert result["requested_quality"] == "4K"
    assert result["size_mb"] == 2457.6
    assert result["source"] == "ToonFlix"
    assert result["post_url"] == post_url
    assert result["drive_url"] == drive_url
    assert result["go_url"].endswith("sys=12h")
    assert result["start_url"] == start_url
    assert result["token"] == "Tok123"
    assert result["decoded_data"] == "ep=1&q=4K"
    assert result["poster"] == "https://img.example/tf-post.jpg"

    gated_routes = [
        ("?s=", FakeResponse(text=f"""
            <article><a href="{post_url}"><h2>Naruto Shippuden Season 1</h2></a></article>
        """)),
        (post_url, FakeResponse(
            text='<input name="rynguard">',
            url=post_url,
        )),
    ]
    gated_client = ToonFlixClient()
    gated_client.session = FakeSession(get_routes=gated_routes)
    gated = gated_client.resolve_episode("naruto shippuden", 1, 1, "4K")
    assert gated is not None
    assert gated["gated"] is True
    assert gated["gate"] == "RynGuard browser check"
    assert gated["gate_url"] == post_url
    assert "RynGuard" in gated["error"]

    search_gated_client = ToonFlixClient()
    search_gated_url = "https://toonflix.in/browser-check/index.html?u=/?s=naruto"
    search_gated_client.session = FakeSession(get_routes=[
        ("?s=", FakeResponse(
            text=(
                '<input name="rynguard" value="challenge">'
                "<h1>RynGuard Protection</h1>"
            ),
            url=search_gated_url,
        )),
    ])
    search_gated = search_gated_client.resolve_episode("naruto shippuden", 1, 1, "4K")
    assert search_gated is not None
    assert search_gated["gated"] is True
    assert search_gated["gate"] == "RynGuard browser check"
    assert search_gated["gate_url"] == search_gated_url
    assert search_gated["url"] is None
    assert "RynGuard" in search_gated["error"]


# ── ToonAnime ───────────────────────────────────────────────────────────

def test_toonanime_dead_challenge_detection():
    assert ToonAnimeClient._is_dead_challenge_page(
        "<script>window.location.replace('https://ww547.toonanime.tv/?tkn=1')</script>"
    ) is True
    assert ToonAnimeClient._is_dead_challenge_page("<p>This domain is parked</p>") is True
    assert ToonAnimeClient._is_dead_challenge_page(
        "", "https://ww80.toonanime.tv/x"
    ) is True
    assert ToonAnimeClient._is_dead_challenge_page(
        pad_html("<article>Anime episode list</article>"),
        "https://toonanime.cc/?s=naruto",
    ) is False


def test_toonanime_availability_probe_and_search_skips_dead_mirror():
    cc = "https://toonanime.cc"
    biz = "https://toonanime.biz"
    listing = pad_html(
        "<article class='post'><a href='/naruto-shippuden/'>"
        "<h2>Naruto Shippuden</h2></a></article>"
    )
    client = ToonAnimeClient(base_urls=[cc, biz])
    session = FakeSession(get_routes=[
        (lambda u: u.startswith(cc + "/"), FakeResponse(
            text="<html><head><title>Just a moment...</title></head></html>",
        )),
        (lambda u: u.startswith(biz + "/"), FakeResponse(text=listing)),
    ])
    client.session = session
    report = client.check_availability("naruto")
    assert len(report) == 2
    assert report[0]["base"] == cc
    assert report[0]["live"] is False
    assert report[0]["gate"] == "Cloudflare challenge"
    assert report[1]["base"] == biz
    assert report[1]["live"] is True
    assert report[1]["title"] == "ToonAnime"
    assert client.base_url == biz
    assert client._mirror_dead[cc] > 0

    calls_before = len(session.calls)
    results = client.search("naruto")
    assert len(results) == 1
    assert results[0]["url"] == f"{biz}/naruto-shippuden/"
    assert results[0]["title"] == "Naruto Shippuden"
    new_calls = session.calls[calls_before:]
    assert all(c[1].startswith(biz) for c in new_calls)


def test_toonanime_get_post_reports_js_parked_gate():
    base = "https://toonanime.live"
    post_url = f"{base}/naruto-shippuden/"
    client = ToonAnimeClient(base_url=base)
    client.session = FakeSession(get_routes=[
        (post_url, FakeResponse(
            text="<script>window.location.replace('https://ww547.toonanime.tv/?tkn=1')</script>",
            url=post_url,
        )),
        ("ww547.toonanime.tv", FakeResponse(
            text="<html><body>This domain is parked</body></html>",
        )),
    ])
    post = client.get_post(post_url)
    assert post["gated"] is True
    assert post["gate"] == "JS/parked challenge page"
    assert post["url"].startswith("https://ww547.toonanime.tv/")
    assert post["episodes"] == []
    assert post["source"] == "ToonAnime"


def test_toonanime_episode_sources_and_resolve():
    base = "https://toonanime.live"
    series_url = f"{base}/naruto-shippuden/"
    episode_url = f"{base}/episode/naruto-shippuden-1x1/"
    listing = pad_html(
        "<article class='post'><a href='/naruto-shippuden/'>"
        "<h2>Naruto Shippuden</h2></a></article>"
    )
    series_html = pad_html(f"""
        <h1>Naruto Shippuden</h1>
        <meta property="og:image" content="https://img.example/ta-series.jpg">
        <a href="{episode_url}">Episode 1</a>
    """)
    episode_html = pad_html("""
        <div>
          <iframe src="https://player.example/embed/1080"></iframe>
          <p>1080p</p>
        </div>
        <a href="https://pixeldrain.dev/u/abc">1080p Download</a>
        <a href="https://cdn.example/video.mp4">720p</a>
    """)
    routes = [
        ("?s=", FakeResponse(text=listing)),
        (series_url, FakeResponse(text=series_html, url=series_url)),
        (episode_url, FakeResponse(text=episode_html, url=episode_url)),
    ]
    client = ToonAnimeClient(base_url=base)
    client.session = FakeSession(get_routes=routes)
    sources = client.get_episode_sources(episode_url, "1080p")
    assert sources["gated"] is False
    assert len(sources["all_sources"]) == 3
    assert [s["quality"] for s in sources["sources"]] == ["1080p", "1080p"]
    assert sources["sources"][0]["kind"] == "iframe"
    assert sources["sources"][1]["kind"] == "link"

    result = client.resolve_episode("naruto shippuden", 1, 1, "1080p")
    assert result is not None
    assert result["url"] == "https://player.example/embed/1080"
    assert result["playable"] is False
    assert result["quality"] == "1080p"
    assert result["requested_quality"] == "1080p"
    assert result["source"] == "ToonAnime"
    assert result["server"] == "ToonAnime"
    assert result["poster"] == "https://img.example/ta-series.jpg"
    assert result["season"] == 1
    assert result["episode"] == 1
    assert result["series_url"] == series_url
    assert result["episode_url"] == episode_url
