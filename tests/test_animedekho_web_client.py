import json
from urllib.parse import parse_qs, urlparse
from unittest.mock import MagicMock

from api.animedekho_client import AnimeDekhoClient


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text="", headers=None, url=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text if text else (json.dumps(payload) if payload is not None else "")
        self.headers = headers or {}
        self.url = url

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def test_search_titles_uses_suggest_endpoint():
    client = AnimeDekhoClient(cookie="", nonce="")
    client.session = MagicMock()
    client.session.get.return_value = FakeResponse(
        payload={
            "items": [
                {"id": 1, "title": "Naruto", "type": "series", "url": "/series/naruto/"},
                {"id": 2, "title": "Naruto Movie", "type": "movie", "url": "/movie/naruto/"},
            ]
        }
    )

    results = client.search_titles("naruto", limit=1)

    assert len(results) == 1
    assert results[0]["id"] == 1
    url = client.session.get.call_args.args[0]
    assert url == "https://animedekho.tv/wp-json/dgt/v1/suggest"
    assert client.session.get.call_args.kwargs["params"] == {"q": "naruto"}


def test_get_series_parses_snapshot_and_seasons():
    snapshot = {"id": 4959, "title": "Naruto Shippuden", "type": "series"}
    html = (
        '<div id="dgt-title" data-series="4959" data-start="/episode/homecoming/" '
        f"data-snapshot='{json.dumps(snapshot)}'></div>"
        '<button data-season="1">Season 1 (32)</button>'
        '<button data-season="2">Season 2 (21)</button>'
    )
    client = AnimeDekhoClient(cookie="", nonce="")
    client.session = MagicMock()
    client.session.get.return_value = FakeResponse(text=html)

    info = client.get_series("/series/aruto-hippuden/")

    assert info["series_id"] == 4959
    assert info["series"]["title"] == "Naruto Shippuden"
    assert info["start_url"] == "/episode/homecoming/"
    assert [s["season"] for s in info["seasons"]] == [1, 2]
    assert info["seasons"][0]["episode_count"] == 32
    assert client.session.get.call_args.args[0] == "https://animedekho.tv/series/aruto-hippuden/"


def test_get_episodes_uses_series_and_season_params():
    client = AnimeDekhoClient(cookie="", nonce="")
    client.session = MagicMock()
    client.session.get.return_value = FakeResponse(
        payload={"series_id": 4959, "season": 1, "episodes": [{"id": 31910, "title": "Homecoming"}]}
    )

    episodes = client.get_episodes(4959, 1)

    assert episodes == [{"id": 31910, "title": "Homecoming"}]
    assert client.session.get.call_args.args[0] == "https://animedekho.tv/wp-json/dgt/v1/episodes"
    assert client.session.get.call_args.kwargs["params"] == {"series": 4959, "season": 1}


def test_get_episode_parses_watch_node():
    snapshot = {"id": 4959, "title": "Naruto Shippuden"}
    episode = {"id": 31910, "title": "Homecoming", "season": 1}
    tabs = [{"season": 1, "label": "Season 1 (32)"}]
    html = (
        "<html><head><title>Homecoming - AnimeDekho</title></head><body>"
        '<div id="dgt-watch" data-series="4959" data-term="31910" data-season="1" '
        'data-runtime="1400" data-unreleased="0" data-next="/episode/next/" '
        'data-prev="/episode/prev/" '
        f"data-tabs='{json.dumps(tabs)}' "
        f"data-snapshot='{json.dumps(snapshot)}' "
        f"data-episode='{json.dumps(episode)}'></div>"
        "</body></html>"
    )
    client = AnimeDekhoClient(cookie="", nonce="")
    client.session = MagicMock()
    client.session.get.return_value = FakeResponse(text=html)

    info = client.get_episode("/episode/homecoming/")

    assert info["series_id"] == 4959
    assert info["episode_id"] == 31910
    assert info["season"] == 1
    assert info["runtime"] == 1400
    assert info["unreleased"] is False
    assert info["next_url"] == "/episode/next/"
    assert info["prev_url"] == "/episode/prev/"
    assert info["episode"]["title"] == "Homecoming"
    assert info["seasons"][0]["episode_count"] == 32


def test_get_watch_sources_unlocks_gate_when_needed():
    gate_html = (
        '<form><input type="hidden" name="shortlink" '
        'value="https://animedekho.tv/?dgt_verify=1&amp;e=1&amp;i=2&amp;t=abc"></form>'
    )
    client = AnimeDekhoClient(cookie="", nonce="test-nonce")
    client.session = MagicMock()
    client.session.post.side_effect = [
        FakeResponse(payload={"gated": True, "gate": "https://animedekho.tv/?dgt_gate=1&next=x"}),
        FakeResponse(payload={"gated": False, "sources": [
            {"kind": "embed", "server": "Vidstream", "embed": "https://animedekho.tv/embed/1/1-1", "rank_embed": 0}
        ]}),
    ]
    client.session.get.side_effect = [
        FakeResponse(text=gate_html),
        FakeResponse(status_code=302, headers={"location": "https://animedekho.tv/episode/homecoming/"}),
    ]
    client.session.cookies.get.return_value = "1"

    result = client.get_watch_sources(4959, 31910, referer="https://animedekho.tv/episode/homecoming/")

    assert result["gated"] is False
    assert result["sources"][0]["server"] == "Vidstream"
    watch_call = client.session.post.call_args_list[0]
    assert watch_call.args[0] == "https://animedekho.tv/wp-json/dgt/v1/watch"
    assert watch_call.kwargs["json"] == {"post_id": 4959, "episode_id": 31910}
    assert watch_call.kwargs["headers"]["X-WP-Nonce"] == "test-nonce"

    gate_url = client.session.get.call_args_list[0].args[0]
    assert gate_url == "https://animedekho.tv/?dgt_gate=1&next=x"
    verify_url = client.session.get.call_args_list[1].args[0]
    assert "dgt_verify=1" in verify_url


def test_visible_servers_filters_and_sorts_by_rank():
    watch = {
        "sources": [
            {"kind": "embed", "server": "B", "show_embed": True, "rank_embed": 5},
            {"kind": "download", "server": "D", "show_embed": True, "rank_embed": 0},
            {"kind": "embed", "server": "Hidden", "show_embed": False, "rank_embed": 0},
            {"kind": "embed", "server": "A", "show_embed": True, "rank_embed": 1},
        ]
    }

    servers = AnimeDekhoClient.visible_servers(watch)

    assert [s["server"] for s in servers] == ["A", "B"]


def test_resolve_stream_ravok_embed():
    embed_html = '<iframe src="https://ravok.buzz/video/8581ed371a08bd79d5ca0c9c2fcb1f48"></iframe>'
    player_payload = {
        "videoSource": "https://cdn.example/master.m3u8?token=1",
        "securedLink": "https://cdn.example/master.m3u8?md5=x&expires=1",
    }
    client = AnimeDekhoClient(cookie="", nonce="")
    client.session = MagicMock()
    client.session.get.return_value = FakeResponse(text=embed_html)
    client.session.post.return_value = FakeResponse(payload=player_payload)

    result = client.resolve_stream("https://animedekho.tv/embed/31910/1-1")

    assert result["stream_url"] == player_payload["securedLink"]
    assert result["video_hash"] == "8581ed371a08bd79d5ca0c9c2fcb1f48"
    player_url = client.session.post.call_args.args[0]
    assert player_url.startswith("https://ravok.buzz/player/index.php?data=8581ed371a08bd79d5ca0c9c2fcb1f48")
    assert parse_qs(urlparse(player_url).query)["do"] == ["getVideo"]
    assert client.session.post.call_args.kwargs["data"]["hash"] == "8581ed371a08bd79d5ca0c9c2fcb1f48"
