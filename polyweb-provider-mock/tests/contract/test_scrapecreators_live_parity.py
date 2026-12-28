"""Live-shape parity contract and Polyweb dispatch/normalizer replay for ScrapeCreators mock."""

from __future__ import annotations

import json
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
from polyweb.models.contracts import FetchRequest
from polyweb.models.scrapecreators.inventory import ROUTE_BY_ID

from polyweb_provider_mock.store import MockStore

_HOST = {"Host": "api.scrapecreators.com"}
_NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
_PROJ = UUID("00000000-0000-4000-8000-000000000001")
_X, _TT, _FB = "2135014448427565210", "7722948757733592333", "1100573405668438"
_TS, _PIN = "117862664949740809", "244883298485537233"


def _hdr(store: MockStore) -> dict[str, str]:
    key = next(k.key for k in store.keys("scrapecreators") if k.label == "team-a-primary")
    return {**_HOST, "x-api-key": key}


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
    f"x.com/synth|posts|Full synthetic timeline note;;{_X}|",
    (
        f"x.com/synth_x/status/{_X}||Full synthetic X note tweet|"
        f'{{"id":"{_X}","author":"synth_x","views":4200}}'
    ),
    f"www.tiktok.com/@synth|videos|{_TT}|",
    (
        f"www.tiktok.com/@synth/video/{_TT}||Synthetic TikTok|"
        f'{{"id":"{_TT}","author":"Synth TT","likes":850}}'
    ),
    (
        f"www.tiktok.com/@synth/video/{_TT}|comments|**Synth TT**;;**Synth Reply**|"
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
        "www.youtube.com/watch?v=SYNTH01|sponsors|SynthVPN (https://synthvpn.example/promo)|"
        '{"has_sponsor":true,"sponsor_count":1}'
    ),
    f"www.facebook.com/acme|posts|facebook.com/acme/posts/{_FB}|",
    f"www.facebook.com/groups/acme|group_posts|facebook.com/groups/acme/posts/{_FB}|",
    f'www.facebook.com/acme/posts/1|comments|**Synth Reader**|{{"feedback_id":"{_FB}"}}',
    'www.reddit.com/r/python/comments/abc/x/||Synthetic python|{"subreddit":"python"}',
    (
        "www.reddit.com/r/python/comments/abc/x/|comments|  - **u_reply_1** (4 pts):|"
        '{"comment_count":2}'
    ),
    'www.reddit.com/user/synth_rd||Total Karma:** 2468|{"total_karma":2468}',
    'www.threads.net/@synth/post/TH1||Threads post;;**th_rep**|{"comments":6,"shares":4}',
    "www.threads.net/@synth|posts|Threads feed @synth|",
    "bsky.app/profile/synth.bsky.social|posts|bsky.app/profile/synth.bsky.social/post/3k|",
    (
        "bsky.app/profile/sky.bsky.social/post/3p1||Bluesky post;;"
        '**rep.bsky.social**: Inline reply.|{"shares":5}'
    ),
    f"truthsocial.com/@synth|posts|First paragraph. Second paragraph.;;Chart graphic;;{_TS}|",
    (
        "www.linkedin.com/in/synth-dev||## Experience;;## Education;;2016 - 2020;;"
        '## Recent Posts;;## Articles|{"handle":"synth-dev"}'
    ),
    "www.linkedin.com/posts/synth_1||Second line.;;**Jane Synth** (7 pts · 2026-12-15): Great!|",
    "www.linkedin.com/company/acme/posts/|company_posts|Line one acme p1 Line two;;2026-12-15|",
    (
        "www.linkedin.com/company/acme||PeerCo (Cloud Infra);;Alex Dev (CTO)|"
        '{"employee_count":240,"company_size":"201-500","founded":"2019",'
        '"company_type":"Private","slogan":"Build faster"}'
    ),
    "www.twitch.tv/synth/schedule|schedule|Code Jam [Software];;[Cancelled];;[Just Chatting]|",
    'clips.twitch.tv/BossClear||Boss Clear|{"author":"SynthPro","views":9876}',
    "www.twitch.tv/synth/videos|videos|VOD synth|",
    'rumble.com/v1-synth.html||Rumble|{"published_at":"2026-12-15T10:00:00Z"}',
    'kick.com/synthkick/videos/kv1||Kick VOD|{"author":"synthkick","views":900}',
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
    'www.snapchat.com/spotlight/sp1||Trick Shot|{"author":"SnapStar","views":5400}',
    (
        "www.snapchat.com/add/snapdev||https://snapdev.example.com|"
        '{"website":"https://snapdev.example.com"}'
    ),
    "github.com/synthdev|activity|Pushed 3 (p1) — fix synthetic parser; synthdev/synth-repo (3)|",
    (
        "github.com/synthdev|contributions|412 total contributions — 1 / 2 active days|"
        '{"total_contributions":412,"active_days":1}'
    ),
    'github.com/synth/poly-synth||Python|{"likes":320,"forks":45,"language":"Python"}',
    "github.com/synth?tab=repositories|repositories|Python · 120 stars · 15 forks|",
    f'www.pinterest.com/pin/{_PIN}/||Synth UI|{{"id":"{_PIN}","saves":240,"board":"Synth UI"}}',
    (
        f"www.pinterest.com/ideas/desk/123/||Search Count:** 12k;;## Pins;;## Refinements;;{_PIN}|"
        '{"search_count":"12k"}'
    ),
    (
        "open.spotify.com/artist/a1||Synthetic electronic duo.;;"
        'Midnight Synth (1,200,000 plays)|{"monthly_listeners":88000}'
    ),
    'open.spotify.com/track/t1||Synth Artist|{"author":"Synth Artist"}',
    "music.apple.com/us/artist/synth/1||Ambient.;;Dawn (4:00);;Horizons|",
    'music.apple.com/us/album/horizons/1||Pads.;;Track 1 (3:00)|{"author":"Synth Composer"}',
    'music.apple.com/us/song/dawn/2||Duration:** 4:00|{"duration_ms":239700}',
    'www.kwai.com/@kw_synth||Kw_Synth Kwai|{"handle":"kw_synth"}',
    "www.kwai.com/@kw_synth|posts|Kwai #1|",
    'www.kwai.com/@kw_synth/video/k1||Kwai|{"likes":90}',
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
    norm = normalize_scrapecreators_fetch_response(
        b1, descriptor=desc, requested_url=url, fetched_at=_NOW
    )
    assert "No items returned." not in norm.document.content
    for snippet in snippets:
        assert snippet in norm.document.content, f"{desc.route_id}: missing {snippet!r}"
    for key, val in meta_checks.items():
        assert norm.document.metadata.get(key) == val, f"{desc.route_id}.{key}"
    if desc.route_id == "youtube.channel":
        assert b1["handle"].startswith("@") and "@@" not in norm.document.content
    if desc.route_id == "linkme.link_in_bio":
        blob = norm.document.content + json.dumps(norm.document.metadata)
        assert "private-synth@example.invalid" not in blob and "infolinks" not in blob.lower()
    if desc.route_id == "twitch.videos":
        assert b1["pageInfo"]["hasNextPage"] is True and b1["pageInfo"]["endCursor"]
        r2 = await client.get(
            desc.path,
            params={**dict(wire.query_params), "cursor": b1["pageInfo"]["endCursor"]},
            headers=hdr,
        )
        assert r2.status_code == 200 and r2.json()["pageInfo"]["hasNextPage"] is False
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
        if desc.route_id in {"tiktok.videos", "tiktok.comments"}:
            assert b1["has_more"] == 1 and type(b1["has_more"]) is int
            assert b2["has_more"] == 0 and type(b2["has_more"]) is int
        norm2 = normalize_scrapecreators_fetch_response(
            b2, descriptor=desc, requested_url=url, fetched_at=_NOW
        )
        assert norm2.next_cursor is None, f"{desc.route_id}: page-2 should terminate"


async def test_search_live_parity_luhn_ids_placeholders_and_reddit_sentinel(
    client: httpx.AsyncClient, store: MockStore
) -> None:
    hdr = _hdr(store)
    checks = (
        (
            "twitter.search.posts",
            "/v1/twitter/search/posts",
            {"query": "polyweb"},
            _X,
            "synth_x",
            "Full synthetic X search note",
        ),
        (
            "tiktok.search.keyword",
            "/v1/tiktok/search/keyword",
            {"query": "coffee"},
            _TT,
            "synth_tt",
            "Synthetic TikTok",
        ),
        (
            "tiktok.search.users",
            "/v1/tiktok/search/users",
            {"query": "chef"},
            "tiktok.com/@tt_",
            None,
            "Verified Creator",
        ),
        (
            "facebook.search.ad_library",
            "/v1/facebook/adLibrary/search/ads",
            {"query": "acme"},
            _FB,
            "Acme Advertiser 1",
            "Save 20%.",
        ),
        (
            "reddit.search.subreddit",
            "/v1/reddit/subreddit/search",
            {"subreddit": "python", "query": "async"},
            "reddit.com/r/python/",
            "dev_1",
            "Body",
        ),
        (
            "pinterest.search.search",
            "/v1/pinterest/search",
            {"query": "desk"},
            _PIN,
            "Synth Pinner 1",
            "Synthetic pin",
        ),
        (
            "spotify.search.search",
            "/v1/spotify/search",
            {"query": "synth"},
            "open.spotify.com/track/top_",
            "Synth Band",
            "Synth Band · Neon · 4:00",
        ),
    )
    for rid, path, params, url_part, exp_author, exp_snip in checks:
        r1 = await client.get(path, params=params, headers=hdr)
        assert r1.status_code == 200, f"{rid}: {r1.text}"
        b1 = r1.json()
        norm = normalize_scrapecreators_search_response(
            b1, descriptor=ROUTE_BY_ID[rid], query=params["query"], now=_NOW
        )
        assert norm.parse_errors == (), f"{rid}: {norm.parse_errors}"
        assert norm.results and url_part in str(norm.results[0].url)
        assert exp_snip in norm.results[0].snippet
        if exp_author is not None:
            assert norm.results[0].metadata.get("author") == exp_author
        if rid == "facebook.search.ad_library":
            assert "{{" not in norm.results[0].title and "{{" not in norm.results[0].snippet
            assert norm.results[0].title == "Synth Kit 1"
        if rid == "pinterest.search.search":
            assert norm.results[0].source == "Synth Pinner 1"
        if rid == "reddit.search.subreddit":
            assert norm.results[0].source == "r/python"
        if rid in {"tiktok.search.keyword", "tiktok.search.users"}:
            assert b1["has_more"] == 1 and type(b1["has_more"]) is int
            assert norm.next_cursor is not None
            r2 = await client.get(path, params={**params, "cursor": norm.next_cursor}, headers=hdr)
            b2 = r2.json()
            assert b2["has_more"] == 0 and type(b2["has_more"]) is int
            norm2 = normalize_scrapecreators_search_response(
                b2, descriptor=ROUTE_BY_ID[rid], query=params["query"], now=_NOW
            )
            assert norm2.next_cursor is None

    for url, code in (
        ("https://www.reddit.com/r/python/comments/abc/x", 200),
        ("https://www.reddit.com/r/python/comments/abc/x/", 200),
        ("https://www.reddit.com/r/python/comments/missing/x/", 404),
        ("https://www.reddit.com/r/python/comments/notfound/x", 404),
    ):
        resp = await client.get("/v1/reddit/post", params={"url": url}, headers=hdr)
        assert resp.status_code == code
        assert resp.json()["credits_charged"] == (1 if code == 200 else 0)
