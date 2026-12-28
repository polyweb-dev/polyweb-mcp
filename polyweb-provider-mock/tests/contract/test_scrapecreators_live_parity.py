"""Live-shape parity contract and Polyweb dispatch/normalizer replay for ScrapeCreators mock."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import httpx
import pytest
from polyweb.adapters._scrapecreators_fetch_dispatch import build_scrapecreators_fetch_request
from polyweb.adapters._scrapecreators_fetch_normalize import normalize_scrapecreators_fetch_response
from polyweb.adapters._scrapecreators_search_normalize import (
    normalize_scrapecreators_search_response,
)
from polyweb.infrastructure.cache_scrubber import _passes_luhn, detect_sensitive_url
from polyweb.models.contracts import FetchRequest
from polyweb.models.scrapecreators.inventory import ROUTE_BY_ID

from polyweb_provider_mock.store import MockStore

_HOST = {"Host": "api.scrapecreators.com"}
_NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
_PROJ = UUID("00000000-0000-4000-8000-000000000001")
_SYNTH_X = "9900000000000001018"
_SYNTH_TT = "9900000000000002024"
_SYNTH_PIN = "990000000000005050"
_URL_RE = re.compile(r"https?://[^\s'\"<>`]+")


def _hdr(store: MockStore) -> dict[str, str]:
    key = next(k.key for k in store.keys("scrapecreators") if k.label == "team-a-primary")
    return {**_HOST, "x-api-key": key}


def _assert_synth_luhn(val: Any, length: int) -> str:
    assert isinstance(val, str) and len(val) == length and val.startswith("99") and val.isdigit()
    assert _passes_luhn(val), f"expected Luhn-passing synthetic ID, got {val!r}"
    return val


def _assert_no_flagged_urls(payload: Any, label: str) -> None:
    stack: list[Any] = [payload]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)
        elif isinstance(cur, str) and "http" in cur:
            for url in _URL_RE.findall(cur):
                assert detect_sensitive_url(url) is None, f"{label}: flagged URL {url!r}"


def _row(spec: str) -> tuple[str, str | None, tuple[str, ...], dict[str, Any]]:
    host_path, res, snips_s, meta_s = spec.split("|")
    snips = tuple(s for s in snips_s.split(";;") if s)
    return f"https://{host_path}", (res or None), snips, (json.loads(meta_s) if meta_s else {})


_FETCH_ROWS: tuple[str, ...] = (
    "www.instagram.com/synth/reels/|reels|IG reel @synth;;/reel/|",
    "www.instagram.com/synth/|posts|IG post @synth|",
    (
        "www.instagram.com/p/SYNTH01/||IG post|"
        '{"likes":321,"views":9000,"comments":18,"author":"Synth IG"}'
    ),
    'www.instagram.com/synth/||@synth|{"posts_count":88,"followers":15400}',
    "x.com/synth|posts|Full synthetic timeline note;;x.com/synth/status/99|",
    (
        f"x.com/synth_x/status/{_SYNTH_X}||Full synthetic X note tweet|"
        '{"author":"synth_x","views":4200}'
    ),
    "www.tiktok.com/@synth|videos|tiktok.com/@synth/video/99|",
    (
        f"www.tiktok.com/@synth/video/{_SYNTH_TT}||Synthetic TikTok|"
        '{"author":"Synth TT","likes":850}'
    ),
    (
        f"www.tiktok.com/@synth/video/{_SYNTH_TT}|comments|**Synth TT**;;**Synth Reply**|"
        '{"comment_count":1}'
    ),
    'www.youtube.com/@GoogleDev||- **Handle:** @GoogleDev|{"handle":"GoogleDev"}',
    "www.youtube.com/@synth/shorts|shorts|Short 1|",
    "www.youtube.com/@synth/playlists|playlists|Playlist 1;;playlist?list=|",
    "www.youtube.com/@synth/streams|lives|Live 1|",
    (
        "www.youtube.com/watch?v=SYNTH01|comments|@SynthViewer;;Total Comments:** 42|"
        '{"comment_count":1,"total_comments":42}'
    ),
    (
        "www.youtube.com/watch?v=SYNTH01|sponsors|"
        'SynthVPN (https://synthvpn.example/promo) — high|{"has_sponsor":true,"sponsor_count":1}'
    ),
    "www.facebook.com/acme|posts|facebook.com/acme/posts/99|",
    "www.facebook.com/groups/acme|group_posts|facebook.com/groups/acme/posts/99|",
    "www.facebook.com/acme/posts/1|comments|**Synth Reader**|",
    'www.reddit.com/r/python/comments/abc/x/||Synthetic python|{"subreddit":"python"}',
    (
        "www.reddit.com/r/python/comments/abc/x/|comments|  - **u_reply_1** (4 pts):|"
        '{"comment_count":2}'
    ),
    'www.reddit.com/user/synth_rd||Total Karma:** 2468|{"total_karma":2468}',
    'www.threads.net/@synth/post/TH1||Threads post;;**th_rep**|{"comments":6,"shares":4}',
    "www.threads.net/@synth|posts|Threads feed @synth|",
    (
        "bsky.app/profile/synth.bsky.social|posts|"
        "Bluesky feed #1.;;bsky.app/profile/synth.bsky.social/post/3k|"
    ),
    (
        "bsky.app/profile/sky.bsky.social/post/3p1||Bluesky post;;"
        '**rep.bsky.social**: Inline reply.|{"shares":5}'
    ),
    (
        "truthsocial.com/@synth|posts|"
        "First paragraph. Second paragraph.;;Chart graphic;;"
        "[1 video attachment];;truthsocial.com/@synth/posts/99|"
    ),
    (
        "www.linkedin.com/in/synth-dev||## Experience;;- SynthCorp (2023);;"
        "## Education;;- State Tech (2016 - 2020);;## Recent Posts;;Update by synth-dev.;;"
        '## Articles;;Scaling Systems (2026-11-20T12:00:00Z)|{"handle":"synth-dev"}'
    ),
    "www.linkedin.com/posts/synth_1||Second line.;;**Jane Synth** (7 pts · 2026-12-15): Great!|",
    "www.linkedin.com/company/acme/posts/|company_posts|Line one acme p1 Line two;;2026-12-15|",
    (
        "www.linkedin.com/company/acme||- PeerCo;;Alex Dev (CTO)|"
        '{"employee_count":240,"company_size":"201-500","founded":"2019",'
        '"company_type":"Private","slogan":"Build faster"}'
    ),
    "www.twitch.tv/synth/schedule|schedule|Code Jam [Software];;[Cancelled];;[Just Chatting]|",
    'clips.twitch.tv/BossClear||Boss Clear|{"author":"SynthPro","views":9876}',
    "www.twitch.tv/synth/videos|videos|VOD synth #1|",
    'rumble.com/v1-synth.html||Rumble|{"published_at":"2026-12-15T10:00:00Z"}',
    (
        "kick.com/synthkick/videos/kv1||Archived gameplay replay|"
        '{"author":"synthkick","views":900,"published_at":"2026-12-15T10:00:00Z"}'
    ),
    'kick.com/synthkick/clips/kc1||Kick Clutch|{"author":"synthkick","likes":55}',
    'kick.com/synthlive|live|Rank synthlive|{"is_live":true,"status":"Live","category":"Chess"}',
    (
        "kick.com/offline-ch|live|offline-ch is currently offline.|"
        '{"is_live":false,"status":"Offline"}'
    ),
    (
        "www.snapchat.com/spotlight/sp1|comments|**SynthSnapper** (840 pts · 4 replies):|"
        '{"comment_count":1}'
    ),
    (
        "www.snapchat.com/spotlight/sp1||Synthetic spotlight|"
        '{"author":"SnapStar","views":5400,"published_at":"2026-12-15T02:00:00Z"}'
    ),
    (
        "www.snapchat.com/add/snapdev||https://snapdev.example.com|"
        '{"website":"https://snapdev.example.com"}'
    ),
    ("github.com/synthdev|activity|Created 3 commits (p1) — synthdev/synth-repo 3 commits (p1)|"),
    (
        "github.com/synthdev|contributions|412 total contributions — 1 / 2 active days|"
        '{"total_contributions":412,"active_days":1}'
    ),
    'github.com/synth/poly-synth||Python|{"likes":320,"forks":45,"language":"Python"}',
    "github.com/synth?tab=repositories|repositories|Python · 120 stars · 15 forks|",
    f'www.pinterest.com/pin/{_SYNTH_PIN}/||Synth UI|{{"saves":240,"board":"Synth UI"}}',
    (
        "www.pinterest.com/ideas/desk/123/||"
        'Search Count:** 12000;;## Refinements;;Minimal Desk|{"search_count":12000}'
    ),
    (
        "open.spotify.com/artist/a1||Synthetic electronic duo.;;"
        "Midnight Synth (1,200,000 plays);;"
        '## Albums;;Neon Horizons;;2024-01-01 · 12 tracks|{"monthly_listeners":88000}'
    ),
    'open.spotify.com/track/t1||Synth Artist|{"author":"Synth Artist"}',
    "music.apple.com/us/artist/synth/1||Ambient.;;Dawn (4:00);;Horizons|",
    'music.apple.com/us/album/horizons/1||Track 1 (3:00)|{"author":"Synth Composer"}',
    'music.apple.com/us/song/dawn/2||Duration:** 4:00|{"duration_ms":239700}',
    (
        "www.kwai.com/@kw_synth||Kwai @kw_synth.|"
        '{"handle":"kw_synth","followers":3400,"likes":85000,"verified":true}'
    ),
    "www.kwai.com/@kw_synth|posts|Kwai #1;;Kw_Synth Kwai|",
    (
        "www.kwai.com/@kw_synth/video/k1||Kwai|"
        '{"likes":90,"views":1200,"comments":5,"author":"Kw_Synth Kwai"}'
    ),
    (
        "link.me/synthcreator||[Work](https://synthcreator.example.com/w);;"
        '[Blog](https://synthcreator.example.com/b)|{"username":"synthcreator","link_count":2}'
    ),
    (
        "www.amazon.com/shop/synth||## Videos;;## Lists;;## Curations;;## Trending Picks|"
        '{"item_count":4}'
    ),
    'soundcloud.com/synth/beat||Beat beat|{"likes":88,"views":4321}',
    'soundcloud.com/synthdj||Synthdj DJ|{"likes":210,"posts_count":14}',
    "soundcloud.com/synthdj/tracks|artist_tracks|1,500 plays|",
)
_FETCH_CASES = tuple(_row(r) for r in _FETCH_ROWS)


def _assert_real_wire_shape(rid: str, b1: dict[str, Any], norm: Any) -> None:
    meta = norm.document.metadata
    if rid == "youtube.channel":
        assert b1["handle"].startswith("@") and "@@" not in norm.document.content
    elif rid == "linkme.link_in_bio":
        assert "webLinks" not in b1 and "infoLinks" not in b1
        assert b1["profile"]["webLinks"] and b1["profile"]["infoLinks"]
        inner0 = b1["profile"]["webLinks"][0]["links"][0]
        assert "faceValue" in inner0 and "title" not in inner0
        blob = norm.document.content + json.dumps(meta)
        assert "private-synth@example.invalid" not in blob and "+1-555-0199" not in blob
        assert "infolinks" not in blob.lower()
    elif rid == "kwai.profile":
        assert "handle" in b1["data"] and "kwai_id" not in b1["data"]
    elif rid == "kwai.posts":
        assert "posts" in b1["data"] and "feeds" not in b1["data"]
        assert b1["data"]["has_more"] is True and meta["items"][0]["score"] == 90
    elif rid == "kwai.post":
        assert "like_count" in b1["data"] and "likes_count" not in b1["data"]
    elif rid == "snapchat.comments":
        assert "comments" in b1 and "replies" not in b1 and b1["hasMore"] is True
        assert meta["comments"][0]["score"] == 840
    elif rid == "bluesky.posts":
        assert "post" not in b1["feed"][0] and "record" in b1["feed"][0]
        assert meta["items"][0]["score"] == 22
    elif rid == "threads.posts":
        assert "post" not in b1["posts"][0] and "caption" in b1["posts"][0]
        assert meta["items"][0]["score"] == 48 and meta["items"][0]["author"] == "synth"
    elif rid == "linkedin.profile":
        assert "title" not in b1["experience"][0] and "company" not in b1["experience"][0]
        assert "headline" in b1["articles"][0] and "datePublished" in b1["articles"][0]
        assert meta["experience"] == [{"company": "SynthCorp", "dates": "2023"}]
    elif rid == "linkedin.company":
        assert type(b1["founded"]) is int
        assert "name" in b1["employees"][0] and "title" in b1["employees"][0]
        assert "fullName" not in b1["employees"][0]
    elif rid == "kick.video":
        assert "title" in b1["video"] and "view_count" in b1["video"]
        assert "session_title" not in b1["video"]
        assert norm.document.title and norm.document.title.startswith("Boss Run ")
        assert "Boss Run" not in b1["video"]["description"]
    elif rid == "snapchat.spotlight":
        sp = b1["spotlight"]
        assert {"snapId", "llmTitle", "description", "durationMs"} <= set(sp)
        assert not ({"id", "title", "url"} & set(sp))
        assert norm.document.title == sp["llmTitle"]
        assert norm.document.title and norm.document.title.startswith("Trick Shot ")
        assert meta["id"] == sp["snapId"]
    elif rid == "apple_music.album":
        d = b1["data"]
        assert "release_info" in d and "title" in d["tracks"][0] and "name" not in d["tracks"][0]
        assert not ({"editorial_notes", "release_date"} & set(d))
        assert meta["tracks"] == [{"title": "Track 1", "duration_ms": 180000}]
    elif rid == "apple_music.track":
        assert b1["data"]["album"] == "Horizons" and "album_name" not in b1["data"]
        assert meta["album"] == "Horizons"
    elif rid == "pinterest.topic":
        assert "pins" not in b1 and {"id", "name", "url", "search_count", "updated_at"} <= set(b1)
        assert {"label", "name", "url"} <= set(b1["refinements"][0])
        _assert_synth_luhn(b1["id"], 18)
        assert meta["items"][0]["title"] == "Minimal Desk"
    elif rid == "linkedin.post":
        assert "description" in b1 and "text" not in b1
        assert "datePublished" in b1["comments"][0] and "date" not in b1["comments"][0]
    elif rid == "youtube.sponsors":
        assert {"id", "url", "title", "channel", "isPaidPromotion"} <= set(b1["video"])
        assert {"name", "website", "confidence", "evidence"} <= set(b1["suspectedSponsors"][0])
        assert {"status", "methods", "transcriptAvailable", "note"} <= set(b1["sponsorDetection"])
        assert not ({"hasSponsor", "summary"} & set(b1["sponsorDetection"]))
        assert "reason" not in b1["suspectedSponsors"][0]
    elif rid == "github.activity":
        d0 = b1["activity"][0]["details"][0]
        assert isinstance(d0, dict) and {"text", "url"} <= set(d0["repository"])
        assert isinstance(d0["links"], list) and {"text", "url"} <= set(d0["links"][0])
    elif rid in {"twitter.post", "tiktok.video"}:
        _assert_synth_luhn(meta["id"], 19)
    elif rid == "pinterest.pin":
        _assert_synth_luhn(meta["id"], 18)
    elif rid == "facebook.comments":
        _assert_synth_luhn(meta["feedback_id"], 16)
    elif rid == "truthsocial.posts":
        assert any(p.get("signature") == "WyJhbm9uOnN5bnRoIiwxLDBd" for p in b1["posts"])
        assert "WyJhbm9u" not in norm.document.content + json.dumps(meta)
    elif rid == "spotify.artist":
        assert b1["discography"]["albums"]
        albs = meta["albums"]
        assert len(albs) == 1 and albs[0]["name"] == "Neon Horizons"
        assert albs[0]["release_date"] == "2024-01-01" and albs[0]["track_count"] == 12
        assert albs[0]["url"].startswith("https://open.spotify.com/album/spa_")
    elif rid == "reddit.profile":
        assert "username" in b1 and "name" not in b1 and meta["handle"] == "synth_rd"
    elif rid == "github.repository":
        assert type(b1["repository"]["id"]) is int and "url" in b1["repository"]
        assert meta["id"] == str(b1["repository"]["id"])
    elif rid == "github.repositories":
        assert type(b1["repositories"][0]["id"]) is int
        assert meta["items"][0]["id"] == str(b1["repositories"][0]["id"])
    elif rid == "soundcloud.track":
        assert type(b1["id"]) is int and "permalink_url" in b1 and "url" not in b1
        assert meta["id"] == str(b1["id"])
    elif rid == "soundcloud.artist_tracks":
        t0 = b1["tracks"][0]
        assert type(t0["id"]) is int and "permalink_url" in t0 and "url" not in t0
        assert meta["items"][0]["id"] == str(t0["id"])
        assert meta["items"][0]["url"] == t0["permalink_url"]


@pytest.mark.parametrize(
    ("url", "resource", "snippets", "meta_checks"),
    _FETCH_CASES,
    ids=[f"{urlsplit(c[0]).hostname}-{c[1] or 'default'}-{i}" for i, c in enumerate(_FETCH_CASES)],
)
async def test_fetch_live_parity_and_normalizer_replay(
    client: httpx.AsyncClient,
    store: MockStore,
    url: str,
    resource: str | None,
    snippets: tuple[str, ...],
    meta_checks: dict[str, Any],
) -> None:
    hdr = _hdr(store)
    sc_opts: dict[str, Any] = {"resource": resource} if resource else {}
    opts = {"scrapecreators": sc_opts} if sc_opts else None
    wire = build_scrapecreators_fetch_request(
        FetchRequest(project_id=_PROJ, url=url, provider_options=opts)
    )
    desc = wire.descriptor
    r1 = await client.request(wire.method, desc.path, params=dict(wire.query_params), headers=hdr)
    assert r1.status_code == 200, f"{desc.route_id}: {r1.text}"
    b1 = r1.json()
    _assert_no_flagged_urls(b1, desc.route_id)
    norm = normalize_scrapecreators_fetch_response(
        b1, descriptor=desc, requested_url=url, fetched_at=_NOW
    )
    assert "No items returned." not in norm.document.content
    for snippet in snippets:
        assert snippet in norm.document.content, f"{desc.route_id}: missing {snippet!r}"
    for key, val in meta_checks.items():
        assert norm.document.metadata.get(key) == val, f"{desc.route_id}.{key}"
    _assert_real_wire_shape(desc.route_id, b1, norm)
    if desc.route_id == "twitch.videos":
        assert "videos" in b1 and "allVideos" not in b1 and b1["cursor"]
        assert b1["pageInfo"]["hasNextPage"] is True and b1["pageInfo"]["endCursor"]
        r2 = await client.get(
            desc.path,
            params={**dict(wire.query_params), "cursor": b1["pageInfo"]["endCursor"]},
            headers=hdr,
        )
        b2 = r2.json()
        _assert_no_flagged_urls(b2, f"{desc.route_id}:p2")
        assert r2.status_code == 200 and b2["cursor"] is None
        assert b2["pageInfo"]["hasNextPage"] is False
        assert b2["videos"][0]["id"] != b1["videos"][0]["id"]
    if desc.cursor is not None:
        assert norm.next_cursor is not None, f"{desc.route_id}: missing page-1 next_cursor"
        cur_opt = (
            {"page": int(norm.next_cursor)}
            if desc.cursor.accepts_page_option
            else {"cursor": norm.next_cursor}
        )
        w2 = build_scrapecreators_fetch_request(
            FetchRequest(
                project_id=_PROJ,
                url=url,
                provider_options={"scrapecreators": {**sc_opts, **cur_opt}},
            )
        )
        r2 = await client.request(
            w2.method, w2.descriptor.path, params=dict(w2.query_params), headers=hdr
        )
        assert r2.status_code == 200
        b2 = r2.json()
        _assert_no_flagged_urls(b2, f"{desc.route_id}:p2")
        if desc.route_id in {"tiktok.videos", "tiktok.comments"}:
            assert b1["has_more"] == 1 and type(b1["has_more"]) is int
            assert b2["has_more"] == 0 and type(b2["has_more"]) is int
        elif desc.route_id == "kwai.posts":
            assert b2["data"]["has_more"] is False
        elif desc.route_id == "snapchat.comments":
            assert b2["hasMore"] is False
        norm2 = normalize_scrapecreators_fetch_response(
            b2, descriptor=desc, requested_url=url, fetched_at=_NOW
        )
        assert norm2.next_cursor is None, f"{desc.route_id}: page-2 should terminate"
        for key in ("items", "comments"):
            m1, m2 = norm.document.metadata.get(key), norm2.document.metadata.get(key)
            if isinstance(m1, list) and isinstance(m2, list) and m1 and m2:
                assert m1[0] != m2[0], f"{desc.route_id}: page 2 repeated page 1 {key}[0]"
                if "id" in m1[0] and "id" in m2[0]:
                    assert m1[0]["id"] != m2[0]["id"], f"{desc.route_id}: duplicate {key}[0].id"
                if "url" in m1[0] and "url" in m2[0]:
                    assert m1[0]["url"] != m2[0]["url"], f"{desc.route_id}: duplicate {key}[0].url"


async def test_search_live_parity_luhn_ids_placeholders_and_reddit_sentinel(
    client: httpx.AsyncClient, store: MockStore
) -> None:
    hdr = _hdr(store)
    checks = (
        (
            "twitter.search.posts",
            "/v1/twitter/search/posts",
            {"query": "polyweb"},
            "x.com/synth_x/status/99",
            "synth_x",
            "Full synthetic X search note",
            19,
        ),
        (
            "tiktok.search.keyword",
            "/v1/tiktok/search/keyword",
            {"query": "coffee"},
            "tiktok.com/@synth_tt/video/99",
            "synth_tt",
            "Synthetic TikTok",
            19,
        ),
        (
            "tiktok.search.users",
            "/v1/tiktok/search/users",
            {"query": "chef"},
            "tiktok.com/@tt_",
            None,
            "Verified Creator",
            None,
        ),
        (
            "facebook.search.ad_library",
            "/v1/facebook/adLibrary/search/ads",
            {"query": "acme"},
            "facebook.com/ads/library/?id=99",
            "Acme Advertiser 1",
            "Save 20%.",
            16,
        ),
        (
            "reddit.search.subreddit",
            "/v1/reddit/subreddit/search",
            {"subreddit": "python", "query": "async"},
            "reddit.com/r/python/",
            "dev_1",
            "Body",
            None,
        ),
        (
            "pinterest.search.search",
            "/v1/pinterest/search",
            {"query": "desk"},
            "pinterest.com/pin/99",
            "Synth Pinner 1",
            "Synthetic pin",
            18,
        ),
        (
            "spotify.search.search",
            "/v1/spotify/search",
            {"query": "synth"},
            "open.spotify.com/track/top_",
            "Synth Band",
            "Synth Band · Neon · 4:00",
            None,
        ),
    )
    for rid, path, params, url_part, exp_author, exp_snip, luhn_len in checks:
        r1 = await client.get(path, params=params, headers=hdr)
        assert r1.status_code == 200, f"{rid}: {r1.text}"
        b1 = r1.json()
        _assert_no_flagged_urls(b1, rid)
        norm = normalize_scrapecreators_search_response(
            b1, descriptor=ROUTE_BY_ID[rid], query=params["query"], now=_NOW
        )
        assert norm.parse_errors == (), f"{rid}: {norm.parse_errors}"
        assert norm.results and url_part in str(norm.results[0].url)
        assert exp_snip in norm.results[0].snippet
        if luhn_len is not None:
            _assert_synth_luhn(norm.results[0].metadata.get("id"), luhn_len)
        if exp_author is not None:
            assert norm.results[0].metadata.get("author") == exp_author
        if rid == "facebook.search.ad_library":
            assert "{{" not in norm.results[0].title and "{{" not in norm.results[0].snippet
            assert norm.results[0].title == "Synth Kit 1"
        if rid == "pinterest.search.search":
            assert norm.results[0].source == "Synth Pinner 1"
        if rid == "reddit.search.subreddit":
            assert norm.results[0].source == "r/python"
        if rid == "spotify.search.search":
            assert "item" not in b1["topResultsV2"][0]
            assert b1["topResultsV2"][0]["__typename"] == "Track"
            assert b1["topResultsV2"][1]["sectionType"] == "PLAYLISTS"
            pl_hits = [r for r in norm.results if "/playlist/pl_" in str(r.url)]
            assert len(pl_hits) == 1
            assert pl_hits[0].source == "Synth Curator" and pl_hits[0].snippet == "Synth Curator"
        if norm.next_cursor is not None:
            r2 = await client.get(path, params={**params, "cursor": norm.next_cursor}, headers=hdr)
            b2 = r2.json()
            _assert_no_flagged_urls(b2, f"{rid}:p2")
            if rid in {"tiktok.search.keyword", "tiktok.search.users"}:
                assert b1["has_more"] == 1 and type(b1["has_more"]) is int
                assert b2["has_more"] == 0 and type(b2["has_more"]) is int
            norm2 = normalize_scrapecreators_search_response(
                b2, descriptor=ROUTE_BY_ID[rid], query=params["query"], now=_NOW
            )
            assert norm2.next_cursor is None
            assert norm.results and norm2.results
            assert str(norm.results[0].url) != str(norm2.results[0].url), (
                f"{rid}: page 1 and page 2 returned duplicate URL {norm.results[0].url}"
            )
            id1 = norm.results[0].metadata.get("id")
            id2 = norm2.results[0].metadata.get("id")
            assert id1 is not None and id2 is not None and id1 != id2, (
                f"{rid}: page 1 and page 2 returned duplicate ID {id1!r}"
            )
            if luhn_len is not None:
                _assert_synth_luhn(id1, luhn_len)
                _assert_synth_luhn(id2, luhn_len)

    # Distinct requests produce distinct synthetic Luhn-passing IDs (B1 + N1)
    for path, p_a, p_b, id_fn, length in (
        (
            "/v1/twitter/tweet",
            {"url": "https://x.com/alice/status/1111"},
            {"url": "https://x.com/bob/status/2222"},
            lambda b: b["rest_id"],
            19,
        ),
        (
            "/v2/tiktok/video",
            {"url": "https://www.tiktok.com/@alice/video/1111"},
            {"url": "https://www.tiktok.com/@bob/video/2222"},
            lambda b: b["aweme_detail"]["aweme_id"],
            19,
        ),
        (
            "/v1/pinterest/pin",
            {"url": "https://www.pinterest.com/pin/1111/"},
            {"url": "https://www.pinterest.com/pin/2222/"},
            lambda b: b["entityId"],
            18,
        ),
        (
            "/v1/truthsocial/post",
            {"url": "https://truthsocial.com/@alice/posts/1111"},
            {"url": "https://truthsocial.com/@bob/posts/2222"},
            lambda b: b["id"],
            18,
        ),
    ):
        ra = await client.get(path, params=p_a, headers=hdr)
        rb = await client.get(path, params=p_b, headers=hdr)
        assert ra.status_code == 200 and rb.status_code == 200
        ba, bb = ra.json(), rb.json()
        _assert_no_flagged_urls(ba, path)
        _assert_no_flagged_urls(bb, path)
        assert _assert_synth_luhn(id_fn(ba), length) != _assert_synth_luhn(id_fn(bb), length)

    for url, code in (
        ("https://www.reddit.com/r/python/comments/abc/x", 200),
        ("https://www.reddit.com/r/python/comments/abc/x/", 200),
        ("https://www.reddit.com/r/python/comments/missing/x/", 404),
        ("https://www.reddit.com/r/python/comments/notfound/x", 404),
    ):
        resp = await client.get("/v1/reddit/post", params={"url": url}, headers=hdr)
        assert resp.status_code == code
        assert resp.json()["credits_charged"] == (1 if code == 200 else 0)
