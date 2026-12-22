"""Unit tests for shared CLI I/O helpers and the polyweb execution CLI."""

import io
import json
import os
import shlex
import sys
import time
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from polyweb.cli import _io
from polyweb.cli.client import _run, main
from polyweb.infrastructure import client_credentials as creds
from polyweb.models.client import ClientErrorCode as E
from polyweb.models.client import ClientErrorPayload, ProfileConfig, StoredSession
from polyweb.services.api_client import PolywebClientError

_NOW = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)


def _stdin(text="", tty=False):
    s = io.StringIO(text)
    s.isatty = lambda: tty
    return s


def _bad(fn, *, match=None):
    with pytest.raises(_io.CliUsageError, match=match) as ei:
        fn()
    return ei.value


async def _cli(cmd, store, capsys, tx=None):
    return await _run(shlex.split(cmd), store=store, transport=tx), *capsys.readouterr()


def test_exit_codes_output_formats_and_error_rendering(capsys):
    X, r_of, sn = _io.ExitCode, _io.resolve_output_format, _io.sniff_output_format
    retry = (E.RATE_LIMITED, E.PAYMENT_REQUIRED, E.UPSTREAM_UNAVAILABLE, E.SERVICE_UNAVAILABLE)
    groups = (
        (X.USAGE, (E.VALIDATION_ERROR, E.CONFIRMATION_REQUIRED)),
        (X.AUTH, (E.UNAUTHENTICATED, E.FORBIDDEN, E.POLICY_DENIED)),
        (X.NOT_FOUND, (E.NOT_FOUND,)),
        (X.RETRYABLE, retry),
        (X.ERROR, (E.CONFLICT, E.TRANSPORT_ERROR, E.INVALID_RESPONSE, E.SERVER_ERROR)),
    )
    for exp, codes in groups:
        for c in codes:
            assert (
                _io.exit_code_for_error(PolywebClientError(ClientErrorPayload(code=c, detail="x")))
                == exp
            )
    assert _io.exit_code_for_error(_io.CliUsageError("bad")) == X.USAGE
    assert r_of(None, is_tty=True) == "text" and r_of(None, is_tty=False) == "json"
    assert r_of("compact") == "compact" and sn(["--json", "s"], is_tty=True) == "json"
    assert sn(["--", "--json"], is_tty=True) == "text"
    assert sn(["--output", "compact"], is_tty=True) == "compact"
    assert sn(["--output=text"], is_tty=False) == "text"
    _bad(lambda: r_of("yaml"))
    _io.emit_json(ProfileConfig(name="p1", api_url="https://a.test"), compact=True)
    got = capsys.readouterr().out
    assert got == '{"allow_insecure_http":false,"api_url":"https://a.test","name":"p1"}\n'
    _io.emit_json({"b": 1, "a": 2}, compact=False)
    assert "\n" in capsys.readouterr().out.strip()
    kw = {"detail": "bad Bearer sec_tok1 fs_live_lk", "provider": "exa", "retry_after_s": 7}
    p = ClientErrorPayload(code=E.RATE_LIMITED, trace_id="t1", **kw)
    assert _io.emit_error(PolywebClientError(p), output_format="text") == X.RETRYABLE
    et = capsys.readouterr().err
    assert all(k in et for k in ("error [rate_limited]:", "provider=exa", "retry_after=7s"))
    assert "trace_id=t1" in et and "sec_tok1" not in et and "fs_live_lk" not in et
    assert _io.emit_error(_io.CliUsageError("bad Bearer tok2"), output_format="json") == 2
    ej = json.loads(capsys.readouterr().err)
    assert ej["code"] == "validation_error" and "tok2" not in ej["detail"]
    with pytest.raises(SystemExit) as se:
        main(["--help"])
    assert se.value.code == 0 and capsys.readouterr().out


def test_secret_flags_inputs_confirmations_and_json_args(tmp_path, monkeypatch, capsys):
    rs, rc, pj = _io.read_secret_input, _io.require_confirmation, _io.parse_json_arg
    b1 = ("-p x", "-pfoo", "-qp", "--password=x", "--passphrase=x", "--secret x", "--secret-key=x")
    b2 = ("--token=x", "--access-token=t", "--refresh-token=t", "--admin-token=t", "--auth-token=t")
    for bad in (*b1, *b2, "--bearer-token=t", "--api-key=fs_live_1", "--api_key=fs_live_1"):
        _bad(lambda b=bad: _io.reject_secret_flags(shlex.split(b)), match="--api-key-stdin")
    _io.reject_secret_flags(shlex.split("--password-stdin --api-key-stdin -h -- --token -qp"))
    p = _io.SecretSafeParser()
    _io.add_common_client_flags(p)
    for raw_arg in ("--x=S_VAL", "--api=fs_live_1", "--j"):
        assert "fs_live_1" not in str(_bad(lambda a=raw_arg: p.parse_args([a])))
    monkeypatch.setenv("T_SEC", "from-env")
    monkeypatch.setattr(sys, "stdin", _stdin("from-stdin\n"))
    assert rs(label="K", from_stdin=True, env_var="T_SEC") == "from-stdin"
    assert rs(label="K", from_stdin=False, env_var="T_SEC") == "from-env"
    monkeypatch.setattr(sys, "stdin", _stdin("  pw  \r\n"))
    assert rs(label="K", from_stdin=True, strip_whitespace=False) == "  pw  "
    monkeypatch.setattr(sys, "stdin", _stdin("\r\n"))
    _bad(lambda: rs(label="K", from_stdin=True, strip_whitespace=False))
    monkeypatch.setenv("T_SEC", "  ")
    _bad(lambda: rs(label="K", from_stdin=False, env_var="T_SEC"))
    monkeypatch.delenv("T_SEC")
    closed = io.StringIO("x")
    closed.close()
    for bad_in in (_stdin(""), closed, None):
        monkeypatch.setattr(sys, "stdin", bad_in)
        _bad(lambda: rs(label="K", from_stdin=True))
        _bad(lambda: rs(label="K", from_stdin=False))
    monkeypatch.setattr(sys, "stdin", _stdin("", tty=True))
    monkeypatch.setattr(_io.getpass, "getpass", lambda _p: "from-tty")
    assert rs(label="K", from_stdin=False) == "from-tty"
    monkeypatch.setattr(_io.getpass, "getpass", lambda _p: (_ for _ in ()).throw(EOFError()))
    _bad(lambda: rs(label="K", from_stdin=False), match="cancelled")
    rc("Del", yes=True)
    monkeypatch.setattr(sys, "stdin", _stdin("", tty=False))
    assert _bad(lambda: rc("Del", yes=False)).payload.code is E.CONFIRMATION_REQUIRED
    monkeypatch.setattr(sys, "stdin", _stdin("yes\n", tty=True))
    rc("Del", yes=False)
    assert "[y/N]:" in capsys.readouterr().err
    monkeypatch.setattr(sys, "stdin", _stdin("n\n", tty=True))
    _bad(lambda: rc("Del", yes=False), match="aborted")
    f, bad_utf = tmp_path / "o.json", tmp_path / "bad.bin"
    f.write_text('{"exa": {"type": "fast"}}', encoding="utf-8")
    bad_utf.write_bytes(b"\xff\xfe")
    assert pj('{"a": 1}', flag="--f") == {"a": 1}
    assert pj(f"@{f}", flag="--f") == {"exa": {"type": "fast"}}
    monkeypatch.setattr(sys, "stdin", _stdin('{"stdin": true}'))
    assert pj("@-", flag="--f") == {"stdin": True} and _io.positive_int("42") == 42
    for raw in ("", "@", f"@{tmp_path / 'nope.json'}", f"@{bad_utf}", "{bad", "[1,2]"):
        _bad(lambda r=raw: pj(r, flag="--f"))
    for bad_in in (closed, None):
        monkeypatch.setattr(sys, "stdin", bad_in)
        _bad(lambda: pj("@-", flag="--f"))
    for bad_to in ("0", "-1", "nan", "inf", "abc"):
        _bad(lambda t=bad_to: p.parse_args(["--timeout", t]))


async def test_config_and_execution_cli_flows(tmp_path, monkeypatch, capsys):
    for k in [k for k in os.environ if k.startswith("POLYWEB_")]:
        monkeypatch.delenv(k, raising=False)
    st, pid, sec = creds.FileCredentialStore(tmp_path / "cfg"), str(uuid4()), "fs_live_unit_999"
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        b = json.loads(req.content.decode()) if req.content else None
        h = (req.headers.get("authorization"), req.headers.get("x-polyweb-deadline-ms"))
        seen.append((req.url.path, *h, b))
        if req.url.path.startswith("/health"):
            st_s = "ready" if "ready" in req.url.path else "ok"
            return httpx.Response(200, json={"status": st_s})
        if req.url.path == "/search":
            r = [{"title": "Py Doc", "url": "https://docs.python.org/", "snippet": "hi"}]
            u = {
                "provider": "exa",
                "operation": "search",
                "units": "1",
                "observed_at": _NOW.isoformat(),
                "request_id": "4bf92f3577b34da6a3ce929d0e0e4736",
            }
            wf = [{"provider": "exa", "latency_ms": 12, "status": "success", "results_count": 1}]
            p = {"query": b["query"], "provider": "exa", "total_results": 1, "results": r}
            return httpx.Response(
                200,
                json={
                    **p,
                    "usage": u,
                    "waterfall": wf,
                    "provider_metadata": {"raw": True},
                    "cache": {"cached": True, "tier": "exact"},
                },
            )
        if req.url.path.startswith("/results/"):
            rid = req.url.path.rsplit("/", 1)[-1]
            body = {
                "request_id": rid,
                "operation": "search",
                "stored_at": _NOW.isoformat(),
                "expires_at": _NOW.isoformat(),
                "summary": {
                    "kind": "search",
                    "provider": "exa",
                    "query": "py",
                    "result_count": 1,
                    "total_bytes": 120,
                },
            }
            return httpx.Response(200, json=body)
        d = {"url": b["url"], "title": "Pg", "content": "RAW_BODY", "content_type": "text/plain"}
        d["fetched_at"] = _NOW.isoformat()
        c = {"cached": True, "tier": "url"}
        return httpx.Response(
            200,
            json={
                "provider": "firecrawl",
                "document": d,
                "waterfall": [{"provider": "firecrawl", "latency_ms": 20, "status": "success"}],
                "cache": c,
            },
        )

    tx = httpx.MockTransport(handler)

    async def go(c, t=None):
        return await _cli(c, st, capsys, t)

    assert (await go("--help"))[0] == 0 and (await go("health"))[0] == 2
    assert "no profiles configured" in (await go("config profiles --output text"))[1]
    assert (await go("config set"))[0] == 2 and (await go("config set --api-url http://r"))[0] == 2
    set_c = (
        f"config set --profile work --api-url http://r.test:8201 "
        f"--allow-insecure-http --default-project {pid} --activate --output text"
    )
    assert "saved profile 'work'" in (await go(set_c))[1]
    assert (await go("health --profile work --json", tx))[0] == 0
    st.save_session("work", StoredSession(access_token=SecretStr("jwt_keep_me")))
    for bad_k in ("sk-wrong", "fs_live_", "fs_live_a\nb", "fs_live_é"):
        monkeypatch.setattr(sys, "stdin", _stdin(f"{bad_k}\n"))
        rc, _, err = await go("config set-api-key --api-key-stdin")
        assert rc == 2 and (bad_k == "fs_live_" or bad_k not in err)
    monkeypatch.setattr(sys, "stdin", _stdin("", tty=True))
    monkeypatch.setattr(_io.getpass, "getpass", lambda _p: (_ for _ in ()).throw(AssertionError()))
    assert (await go("config set-api-key --profile ../bad"))[0] == 2
    monkeypatch.setattr(sys, "stdin", _stdin(f"{sec}\n"))
    rc, out, err = await go("config set-api-key --api-key-stdin --json")
    assert rc == 0 and json.loads(out) == {"has_api_key": True, "profile": "work"}
    assert sec not in out + err
    rc, out, _ = await go("config --json show")
    sh = json.loads(out)
    assert rc == 0 and sh["has_api_key"] and sh["has_session"]
    assert sec not in out and "jwt_keep_me" not in out
    assert "has_api_key: true" in (await go("config show --output text"))[1]

    opts, bid = tmp_path / "po.json", str(uuid4())
    opts.write_text('{"exa": {"type": "deep-lite"}}', encoding="utf-8")
    assert (await go("health --output text", tx))[1].strip() == "status: ok"
    assert json.loads((await go("--json health --ready", tx))[1]) == {"status": "ready"}
    s_cmd = (
        f"--json search python --limit 5 --mode fast --language en --country US "
        f"--domain docs.python.org --routing-mode require --provider exa --no-fallback "
        f"--binding-id {bid} --fanout --cache-mode live --extra-bundles 2 "
        f"--provider-options @{opts} --project {pid} --deadline-ms 5000 --output text"
    )
    t0 = int(time.time() * 1000)
    rc, out, _ = await go(s_cmd, tx)
    t1 = int(time.time() * 1000)
    assert rc == 0 and "provider=exa results=1 total=1 cache=exact" in out and "[1] Py Doc" in out
    rb = seen[-1][3]
    assert seen[-1][1] == f"Bearer {sec}" and t0 + 5000 <= int(seen[-1][2]) <= t1 + 5000
    assert rb["country_code"] == "US" and rb["providerOptions"] == {"exa": {"type": "deep-lite"}}
    assert rb["routing"]["mode"] == "require" and rb["routing"]["binding_id"] == bid
    assert rb["routing"]["allow_fallback"] is False
    rc, out, _ = await go("--output text search python --json", tx)
    assert rc == 0 and json.loads(out)["provider"] == "exa"
    rc, out, _ = await go("search python --compact", tx)
    assert rc == 0 and "\n" not in out.strip() and json.loads(out)["provider"] == "exa"
    assert (await go("search python --profile ''", tx))[0] == 2
    f_cmd = (
        "fetch https://example.com/p --max-chars 500 --pdf-pages 2 --json-extract "
        "--enhanced --zero-data-retention --cache-mode cached --raw"
    )
    assert (await go(f_cmd, tx))[:2] == (0, "RAW_BODY")
    rc, out, _ = await go("fetch https://example.com/p --output text", tx)
    assert rc == 0 and "title: Pg" in out and "cache: url" in out and "RAW_BODY" in out
    assert (await go("search q --limit 0"))[0] == 2 and (await go("fetch bad-url"))[0] == 2
    rc, _, err = await go("search q --api-key=fs_live_leak99")
    assert rc == 2 and "fs_live_leak99" not in err
    for code, exp in ((401, 3), (404, 4), (429, 5), (500, 1)):
        etx = httpx.MockTransport(lambda _r, s=code: httpx.Response(s, json={"detail": f"e{s}"}))
        rc, _, err = await go("search q --json", etx)
        assert rc == exp and json.loads(err)["status_code"] == code

    assert (await go("config clear-api-key --json"))[0] == 0
    s = st.load_session("work")
    assert s and s.api_key is None and s.access_token == SecretStr("jwt_keep_me")
    monkeypatch.setenv(creds.ENV_PROFILE, "envp")
    assert (await go("config set --api-url https://env.test --json"))[0] == 0
    monkeypatch.setattr(sys, "stdin", _stdin(f"{sec}\n"))
    assert (await go("config set-api-key --api-key-stdin --json"))[0] == 0
    sh_env = json.loads((await go("config show --json"))[1])
    assert sh_env["profile"] == "envp" and sh_env["has_api_key"] is True
    assert (await go("config clear-api-key --json"))[0] == 0 and st.load_session("envp") is None
    monkeypatch.delenv(creds.ENV_PROFILE)
    assert "* work  http://r.test:8201" in (await go("config profiles --output text"))[1]
    assert (await go("config use missing"))[0] == _io.ExitCode.NOT_FOUND
    assert (await go("config use ../bad"))[0] == _io.ExitCode.USAGE
    assert json.loads((await go("config use work --json"))[1]) == {"active_profile": "work"}
    monkeypatch.setattr(st, "list_profiles", lambda: (_ for _ in ()).throw(PermissionError("ro")))
    rc, _, err = await go("config profiles --json")
    assert rc == 2 and json.loads(err)["code"] == "validation_error"


async def test_cli_options_discovery_slim_output_replay_and_actionable_errors(
    tmp_path, monkeypatch, capsys
):
    for k in [k for k in os.environ if k.startswith("POLYWEB_")]:
        monkeypatch.delenv(k, raising=False)
    st = creds.FileCredentialStore(tmp_path / "cfg")

    async def go(c, t=None):
        return await _cli(c, st, capsys, t)

    # Offline progressive discovery needs no API URL or key and defaults to compact text.
    rc, out, _ = await go("options search")
    assert rc == 0 and "search providerOptions providers:" in out and "tavily:" in out
    rc, out, _ = await go("options search tavily")
    assert rc == 0 and "time_range:" in out and "topic:" in out
    # Multi-word unquoted --query and --schema conflict/formatting checks.
    rc, out, _ = await go("options search tavily --query time range")
    assert rc == 0 and "time_range:" in out
    rc, out, _ = await go("options fetch firecrawl --query actions --compact")
    parsed = json.loads(out)
    assert rc == 0 and parsed["matched_options"] == ["actions"]
    rc, out, _ = await go("options search tavily --schema")
    assert rc == 0 and "\n" not in out.strip() and json.loads(out)["provider"] == "tavily"
    rc, out, _ = await go("options search tavily --schema --json")
    assert rc == 0 and "\n" in out.strip() and json.loads(out)["provider"] == "tavily"
    rc, _, err = await go("options search tavily --schema --text")
    assert rc == 2 and "--schema cannot be combined with --text" in err
    rc, _, err = await go("options fetch brave --text")
    assert rc == 2 and "supports 'search', not 'fetch'" in err

    # Actionable validation errors suggest close matches and discovery commands without leaking.
    bad_fc = (
        'fetch https://example.com --provider-options \'{"firecrawl":{"onlyMainContent":true}}\''
    )
    rc, _, err = await go(f"{bad_fc} --text")
    assert rc == 2 and "did you mean 'only_main_content'?" in err
    assert "polyweb options fetch firecrawl" in err
    # Secret-safe subparser errors & clean subparser .prog (H2 & H3).
    secret = "MY_RAW_PASSWORD_SECRET_42"
    for cmd in (
        "search weather --unknown-flag=fs_live_secret_xyz --text",
        f"search weather --mode {secret} --text",
        f"search weather --unknown-flag {secret} --text",
        f"search weather extra_pos_{secret} --text",
        "search weather --limit bad --text",
    ):
        rc, _, err = await go(cmd)
        assert rc == 2 and secret not in err and "fs_live_secret_xyz" not in err
        assert "polyweb search --help" in err and "[options]" not in err
    rc, out, _ = await go("config set --help")
    assert rc == 0 and out.startswith("usage: polyweb config set ") and "[options] set" not in out

    # --slim, --text, --max-chars-*, and result replay work against the API transport.
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        b = json.loads(req.content.decode()) if req.content else None
        seen.append((req.method, req.url.path, dict(req.url.params), b))
        if req.url.path == "/search":
            return httpx.Response(
                200,
                json={
                    "query": b["query"],
                    "provider": "exa",
                    "results": [{"title": "T", "url": "https://a.test", "snippet": "S"}],
                    "usage": {
                        "provider": "exa",
                        "operation": "search",
                        "units": "1",
                        "observed_at": _NOW.isoformat(),
                        "request_id": "4bf92f3577b34da6a3ce929d0e0e4736",
                    },
                    "waterfall": [{"provider": "exa", "latency_ms": 10, "status": "success"}],
                    "provider_metadata": {"raw": 1},
                },
            )
        if req.url.path == "/fetch":
            return httpx.Response(
                200,
                json={
                    "provider": "firecrawl",
                    "document": {
                        "url": b["url"],
                        "title": "Doc",
                        "content": "Body",
                        "fetched_at": _NOW.isoformat(),
                    },
                    "waterfall": [{"provider": "firecrawl", "latency_ms": 15, "status": "success"}],
                },
            )
        return httpx.Response(
            200,
            json={
                "request_id": "4bf92f3577b34da6a3ce929d0e0e4736",
                "operation": "search",
                "stored_at": _NOW.isoformat(),
                "expires_at": _NOW.isoformat(),
                "summary": {
                    "kind": "search",
                    "provider": "exa",
                    "query": "py",
                    "result_count": 1,
                    "total_bytes": 120,
                },
            },
        )

    tx = httpx.MockTransport(handler)
    st.upsert_profile(
        ProfileConfig(name="p", api_url="http://127.0.0.1:8201", allow_insecure_http=True),
        activate=True,
    )
    st.save_session("p", StoredSession(api_key=SecretStr("fs_live_test_123")))

    rc, out, _ = await go(
        "search py --max-chars-per-result 200 --max-chars-total 800 --slim --compact", tx
    )
    assert rc == 0 and "\n" not in out.strip()
    slim = json.loads(out)
    assert "waterfall" not in slim and "provider_metadata" not in slim
    assert slim["request_id"] == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert seen[-1][3]["max_chars_per_result"] == 200 and seen[-1][3]["max_chars_total"] == 800

    rc, out, _ = await go("search py --text", tx)
    assert rc == 0 and "request_id=4bf92f3577b34da6a3ce929d0e0e4736" in out

    rc, out, _ = await go("fetch https://a.test --slim --compact", tx)
    fslim = json.loads(out)
    assert rc == 0 and "waterfall" not in fslim and fslim["document"]["content"] == "Body"

    rc, out, _ = await go("result 4bf92f3577b34da6a3ce929d0e0e4736 --view summary --text", tx)
    assert rc == 0 and "request_id=4bf92f3577b34da6a3ce929d0e0e4736" in out and "results=1" in out
