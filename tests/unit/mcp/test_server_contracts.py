"""MCP startup, schema and trace failure contracts."""

from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Literal, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import SecretStr

import polyweb.mcp.server as mcp_server
from polyweb.infrastructure.observability import NO_OP_OBSERVABILITY
from polyweb.mcp.auth import MCP_AUTH_ERROR, McpAuthenticationError
from polyweb.mcp.tool_errors import McpToolError
from polyweb.models.contracts import FetchRequest, FetchResponse, SearchRequest, SearchResponse
from polyweb.models.execution_failures import ExecutionQueueSaturated
from polyweb.models.provider_limits import local_rate_denial
from polyweb.services.execution_forward import ExecutionForwardError


@pytest.mark.parametrize("transport", ["stdio", "streamable-http"])
@pytest.mark.parametrize(
    "authority,standalone", [(None, False), (None, True), ("http://authority", False)]
)
def test_main_requires_execution_backend(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    transport: str,
    authority: str | None,
    standalone: bool,
) -> None:
    settings = mcp_server.get_settings().model_copy(
        update={"execution_authority_url": authority, "execution_mcp_standalone": standalone}
    )
    monkeypatch.setattr(mcp_server, "get_settings", lambda: settings)
    reset_check = MagicMock()
    monkeypatch.setattr(mcp_server, "exit_if_database_reset_required", reset_check)
    monkeypatch.setattr(mcp_server, "resolve_database_path", lambda _: None)
    monkeypatch.setattr(mcp_server, "AuthService", lambda _: object())
    runner = AsyncMock()
    monkeypatch.setattr(mcp_server, "run_stdio_server", runner)
    monkeypatch.setattr(mcp_server, "run_http_server", runner)
    if authority is None and not standalone:
        with pytest.raises(SystemExit) as exited:
            mcp_server.main(["--transport", transport])
        assert exited.value.code == 1
        stderr = capsys.readouterr().err
        assert "POLYWEB_EXECUTION_AUTHORITY_URL" in stderr
        assert "POLYWEB_EXECUTION_MCP_STANDALONE" in stderr
        # A database needing a reset is reported before the execution config.
        reset_check.assert_called_once()
        runner.assert_not_awaited()
    else:
        mcp_server.main(["--transport", transport])
        runner.assert_awaited_once()


def _contains_ref(value: Any) -> bool:
    if isinstance(value, dict):
        return "$ref" in value or any(_contains_ref(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_ref(item) for item in value)
    return False


async def test_advertised_tool_schemas_are_fully_inlined() -> None:
    server = mcp_server.create_server([])
    tools = {tool.name: tool for tool in await server.list_tools()}
    assert set(tools) == {"search", "fetch", "get_result", "describe_provider_options"}
    schema_budgets = {"search": 65_536, "fetch": 49_152, "get_result": 2_048}
    for name, field in (("search", "query"), ("fetch", "url")):
        schema = tools[name].inputSchema
        serialized = json.dumps(schema)
        assert not _contains_ref(schema)
        assert len(json.dumps(schema)) <= schema_budgets[name]
        assert '"title"' not in serialized
        assert '"default": null' not in serialized
        assert tools[name].outputSchema is None
        request = schema["properties"]["request"]
        assert {field, "routing", "providerOptions"} <= request["properties"].keys()
        assert request["additionalProperties"] is False
        # providerOptions is advertised compactly for progressive discovery instead of inlined.
        po_schema = request["properties"]["providerOptions"]
        assert po_schema["type"] == "object" and "properties" not in po_schema
        assert "describe_provider_options" in po_schema["description"]
        # Descriptions are dedented so clients do not see docstring indentation.
        description = tools[name].description or ""
        assert len(description) <= 1_000
        assert not any(line.startswith(" ") for line in description.splitlines())
    gr = tools["get_result"]
    assert not _contains_ref(gr.inputSchema)
    assert gr.outputSchema is None
    assert len(json.dumps(gr.inputSchema)) <= schema_budgets["get_result"]
    assert len(gr.description or "") <= 1_000
    assert gr.inputSchema["required"] == ["request_id"]
    assert gr.inputSchema["properties"]["view"]["default"] == "summary"
    assert set(gr.inputSchema["properties"]["view"]["enum"]) == {"full", "summary"}
    assert not any(line.startswith(" ") for line in (gr.description or "").splitlines())
    dpo = tools["describe_provider_options"]
    assert not _contains_ref(dpo.inputSchema)
    assert dpo.outputSchema is None
    assert dpo.inputSchema["required"] == ["operation"]
    assert set(dpo.inputSchema["properties"]["operation"]["enum"]) == {"search", "fetch"}
    with pytest.raises(ToolError):
        await server.call_tool("get_result", {"request_id": "abc", "view": "bogus"})
    # FastMCP's argument validator remains strict and emits actionable, secret-safe hints.
    for name, invalid, expected_hint in (
        ("search", {"query": "x", "provider": "keenable"}, 'routing={"mode":"require"|"prefer"'),
        ("fetch", {"url": "https://example.com", "recency": "day"}, "providerOptions"),
        (
            "fetch",
            {
                "url": "https://example.com",
                "providerOptions": {"firecrawl": {"onlyMainContent": True}},
            },
            "did you mean 'only_main_content'?",
        ),
    ):
        with pytest.raises(ToolError, match=r"extra_forbidden|Extra inputs") as raised:
            await server.call_tool(name, {"request": invalid})
        assert expected_hint in str(raised.value)
        assert "errors.pydantic.dev" not in str(raised.value)
    # Omitting the top-level "request" wrapper yields a crisp self-correcting hint.
    with pytest.raises(ToolError, match=r"required wrapper missing.*\{\"request\":"):
        await server.call_tool("search", {"query": "weather"})
    # Secrets passed as unexpected keys in MCP arguments are redacted from validation errors.
    secret_key = "fs_live_SUPERSECRET_999"
    jwt_key = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1MSJ9.sig_abc123"
    with pytest.raises(ToolError) as leaked:
        await server.call_tool(
            "search", {"request": {"query": "x", "providerOptions": {secret_key: {}}, jwt_key: 1}}
        )
    assert secret_key not in str(leaked.value) and jwt_key not in str(leaked.value)
    assert "[REDACTED]" in str(leaked.value)
    # Unauthenticated discovery calls are rejected just like execution tools.
    with pytest.raises(ToolError, match=MCP_AUTH_ERROR):
        await server.call_tool("describe_provider_options", {"operation": "search"})
    # REST / Pydantic models retain full strict typed schemas independent of MCP compaction.
    assert "firecrawl" in json.dumps(SearchRequest.model_json_schema())
    assert "firecrawl" in json.dumps(FetchRequest.model_json_schema())


async def test_tool_description_examples_validate() -> None:
    server = mcp_server.create_server([])
    tools = {tool.name: tool.description or "" for tool in await server.list_tools()}
    SearchRequest.model_validate({"query": "weather"})
    SearchRequest.model_validate(
        {"query": "weather", "routing": {"mode": "require", "providers": ["keenable"]}}
    )
    SearchRequest.model_validate(
        {"query": "weather", "providerOptions": {"tavily": {"time_range": "week"}}}
    )
    SearchRequest.model_validate(
        {"query": "weather", "providerOptions": {"tinyfish": {"recency_minutes": 60}}}
    )
    SearchRequest.model_validate(
        {
            "query": "infrastructure",
            "routing": {"mode": "require", "providers": ["scrapecreators"]},
            "providerOptions": {"scrapecreators": {"platform": "linkedin", "resource": "jobs"}},
        }
    )
    FetchRequest.model_validate({"url": "https://example.com"})
    FetchRequest.model_validate(
        {
            "url": "https://x.com/example",
            "routing": {"mode": "require", "providers": ["scrapecreators"]},
            "providerOptions": {"scrapecreators": {"resource": "profile"}},
        }
    )
    # The examples validated above are the ones the descriptions advertise.
    assert '"time_range": "week"' in tools["search"]
    assert '"recency_minutes": 60' in tools["search"]
    assert '"providers": ["keenable"]' in tools["search"]
    assert '"platform": "linkedin", "resource": "jobs"' in tools["search"]
    assert '{"url": "https://example.com"}' in tools["fetch"]
    assert '"resource": "profile"' in tools["fetch"]
    assert "ScrapeCreators" in tools["get_result"]


async def test_tool_root_flushes_after_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    flush = AsyncMock()
    monkeypatch.setattr(mcp_server, "flush_traces", flush)
    monkeypatch.setattr(mcp_server, "bind_execution_attribution", lambda _: None)
    monkeypatch.setattr(mcp_server, "bind_trace_capture", lambda _: None)
    error = ValueError("tool failure")
    with pytest.raises(ValueError) as caught:
        async with mcp_server._tool_root(
            NO_OP_OBSERVABILITY,
            "test",
            {},
            attribution=cast(Any, None),
            trace_policy=cast(Any, None),
        ):
            raise error
    assert caught.value is error
    flush.assert_awaited_once_with(NO_OP_OBSERVABILITY)


async def test_tool_root_flushes_after_success(monkeypatch: pytest.MonkeyPatch) -> None:
    flush = AsyncMock()
    monkeypatch.setattr(mcp_server, "flush_traces", flush)
    monkeypatch.setattr(mcp_server, "bind_execution_attribution", lambda _: None)
    monkeypatch.setattr(mcp_server, "bind_trace_capture", lambda _: None)
    async with mcp_server._tool_root(
        NO_OP_OBSERVABILITY,
        "test",
        {},
        attribution=cast(Any, None),
        trace_policy=cast(Any, None),
    ):
        pass
    flush.assert_awaited_once_with(NO_OP_OBSERVABILITY)


_CREDENTIAL = SecretStr("pw_secret_value")
_SEARCH = SearchRequest(query="weather")
_FETCH = FetchRequest(url="https://example.com/a")
_USAGE = {
    "provider": "brave",
    "operation": "search",
    "units": "1",
    "observed_at": "2026-12-01T00:00:00Z",
    "request_id": "4bf92f3577b34da6a3ce929d0e0e4736",
    "latency_ms": 42,
}
_SEARCH_RESPONSE = SearchResponse.model_validate(
    {"query": "weather", "results": [], "provider": "brave", "usage": _USAGE}
)
_FETCH_RESPONSE = FetchResponse.model_validate(
    {
        "provider": "brave",
        "document": {
            "url": "https://example.com/a",
            "content": "body",
            "fetched_at": "2026-12-01T00:00:00Z",
        },
        "usage": {**_USAGE, "operation": "fetch"},
    }
)


@dataclass
class _Body:
    """A tool body's collaborators: a forwarder, a local execution, a trace root."""

    forwarder: MagicMock
    execution: MagicMock
    observability: MagicMock
    annotated: list[tuple[Any, Any, Any]]
    context: Any
    attribution: Any

    def state(self, *, forwarded: bool) -> Any:
        return cast(
            Any,
            {
                "forwarder": self.forwarder if forwarded else None,
                "execution": None if forwarded else self.execution,
                "observability": self.observability,
            },
        )

    async def call(
        self,
        operation: Literal["search", "fetch"],
        *,
        forwarded: bool,
        credential: SecretStr | None = _CREDENTIAL,
        deadline_ms: int | None = None,
    ) -> dict[str, Any]:
        request = _SEARCH if operation == "search" else _FETCH
        return await mcp_server._tool_body(
            self.state(forwarded=forwarded),
            request,
            root_name="test",
            attribution=self.attribution,
            trace_policy=cast(Any, None),
            context=self.context,
            operation=operation,
            credential=credential,
            deadline_ms=deadline_ms,
        )


@pytest.fixture
def body(monkeypatch: pytest.MonkeyPatch) -> _Body:
    annotated: list[tuple[Any, Any, Any]] = []

    @asynccontextmanager
    async def root(*_args: Any, **_kwargs: Any) -> AsyncIterator[None]:
        yield

    monkeypatch.setattr(mcp_server, "_tool_root", root)
    monkeypatch.setattr(mcp_server, "_annotate_root", lambda *args: annotated.append(args))
    forwarder = MagicMock()
    forwarder.search = AsyncMock(return_value=_SEARCH_RESPONSE)
    forwarder.fetch = AsyncMock(return_value=_FETCH_RESPONSE)
    execution = MagicMock()
    execution.search = AsyncMock(return_value=_SEARCH_RESPONSE)
    execution.fetch = AsyncMock(return_value=_FETCH_RESPONSE)
    observability = MagicMock()
    observability.current_trace_id.return_value = "4bf92f3577b34da6a3ce929d0e0e4736"
    observability.current_span_id.return_value = "00f067aa0ba902b7"
    return _Body(
        forwarder=forwarder,
        execution=execution,
        observability=observability,
        annotated=annotated,
        context=MagicMock(project_id=uuid4()),
        attribution=MagicMock(name="attribution"),
    )


@pytest.mark.parametrize("operation", ["search", "fetch"])
async def test_forwarded_call_carries_credential_project_trace_and_deadline(
    body: _Body, operation: Literal["search", "fetch"]
) -> None:
    result = await body.call(operation, forwarded=True, deadline_ms=1_900_000_000_000)

    forward = getattr(body.forwarder, operation)
    forward.assert_awaited_once_with(
        _SEARCH if operation == "search" else _FETCH,
        credential=_CREDENTIAL,
        project_id=body.context.project_id,
        trace_id="4bf92f3577b34da6a3ce929d0e0e4736",
        parent_span_id="00f067aa0ba902b7",
        deadline_ms=1_900_000_000_000,
    )
    body.execution.search.assert_not_awaited()
    expected = _SEARCH_RESPONSE if operation == "search" else _FETCH_RESPONSE
    assert result == expected.model_dump(mode="json")
    assert body.annotated == [(body.observability, forward.await_args.args[0], expected)]


async def test_forwarded_call_without_deadline_uses_the_configured_timeout(
    monkeypatch: pytest.MonkeyPatch, body: _Body
) -> None:
    settings = mcp_server.get_settings().model_copy(
        update={"execution_forward_timeout_seconds": 12.0}
    )
    monkeypatch.setattr(mcp_server, "get_settings", lambda: settings)
    before = int(time.time() * 1000)

    await body.call("search", forwarded=True)

    deadline_ms = body.forwarder.search.await_args.kwargs["deadline_ms"]
    assert before + 12_000 <= deadline_ms <= int(time.time() * 1000) + 12_000


async def test_forwarded_call_without_credential_is_rejected_before_forwarding(
    body: _Body,
) -> None:
    with pytest.raises(McpAuthenticationError, match=f"^{MCP_AUTH_ERROR}$"):
        await body.call("search", forwarded=True, credential=None)

    body.forwarder.search.assert_not_awaited()


@pytest.mark.parametrize("operation", ["search", "fetch"])
async def test_local_call_runs_the_execution_service_with_a_monotonic_deadline(
    body: _Body, operation: Literal["search", "fetch"]
) -> None:
    deadline_ms = int(time.time() * 1000) + 5_000
    before = time.monotonic()

    result = await body.call(operation, forwarded=False, deadline_ms=deadline_ms)

    run = getattr(body.execution, operation)
    run.assert_awaited_once()
    assert run.await_args.args == (_SEARCH if operation == "search" else _FETCH,)
    kwargs = run.await_args.kwargs
    assert kwargs["attribution"] is body.attribution
    assert kwargs["context"] is body.context
    # Five seconds of epoch budget become five seconds of monotonic budget.
    assert before + 4.9 <= kwargs["deadline"] <= time.monotonic() + 5.0
    body.forwarder.search.assert_not_awaited()
    expected = _SEARCH_RESPONSE if operation == "search" else _FETCH_RESPONSE
    assert result == expected.model_dump(mode="json")


async def test_local_call_without_deadline_runs_unbounded(body: _Body) -> None:
    await body.call("search", forwarded=False)

    assert body.execution.search.await_args.kwargs["deadline"] is None


@pytest.mark.parametrize(
    ("snippet_chars", "expected_chars", "truncated"),
    [(9_000, 4_000, True), (10, 10, False)],
)
async def test_local_call_caps_its_own_response(
    body: _Body, snippet_chars: int, expected_chars: int, truncated: bool
) -> None:
    """The in-process MCP path has no REST boundary in front of it, so it caps its own result.

    Only the forwarded path goes through the API's ``/search``; a local call
    would hand an agent the provider's full payload if ``_local_call`` did not
    apply the caps itself. The under-cap row is what keeps the over-cap row
    meaningful: it shows the cut is the cap working, not capping that always fires.
    """

    body.execution.search = AsyncMock(
        return_value=SearchResponse.model_validate(
            {
                "query": "weather",
                "provider": "brave",
                "usage": _USAGE,
                "results": [
                    {
                        "title": "a",
                        "url": "https://example.com/a",
                        "snippet": "x" * snippet_chars,
                    }
                ],
            }
        )
    )

    out = await mcp_server._tool_body(
        body.state(forwarded=False),
        SearchRequest(query="weather", max_chars_total=4_000),
        root_name="test",
        attribution=body.attribution,
        trace_policy=cast(Any, None),
        context=body.context,
        operation="search",
        credential=_CREDENTIAL,
        deadline_ms=None,
    )

    assert out.get("truncated", False) is truncated
    assert len(out["results"][0]["snippet"]) == expected_chars
    # The result stays identifiable after a cut.
    assert out["results"][0]["url"] == "https://example.com/a"


async def test_local_call_past_its_deadline_keeps_a_minimal_positive_budget(
    body: _Body,
) -> None:
    before = time.monotonic()

    await body.call("search", forwarded=False, deadline_ms=int(time.time() * 1000) - 60_000)

    deadline = body.execution.search.await_args.kwargs["deadline"]
    assert before < deadline <= time.monotonic() + 0.001


@pytest.mark.parametrize("forwarded", [True, False], ids=["forwarded", "local"])
async def test_tool_result_keeps_usage_request_id_and_latency(body: _Body, forwarded: bool) -> None:
    result = await body.call("search", forwarded=forwarded)

    assert result["usage"]["request_id"] == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert result["usage"]["latency_ms"] == 42
    assert result["usage"]["units"] == "1"


def _tool_failure(caught: pytest.ExceptionInfo[BaseException]) -> dict[str, Any]:
    assert isinstance(caught.value, McpToolError)
    return json.loads(str(caught.value))


async def test_forwarded_spend_exhaustion_reaches_the_client_structured(
    body: _Body, caplog: pytest.LogCaptureFixture
) -> None:
    failure = ExecutionForwardError("provider spend is exhausted", category="spend_exhausted")
    failure.__cause__ = httpx.ConnectError("connection refused")
    body.forwarder.search.side_effect = failure

    with caplog.at_level("WARNING"), pytest.raises(McpToolError) as caught:
        await body.call("search", forwarded=True)

    assert _tool_failure(caught) == {
        "code": "spend_exhausted",
        "detail": "provider spend is exhausted",
        "provider": None,
        "retryable": False,
        "retry_after_s": None,
        "billed": False,
        "request_id": body.observability.current_trace_id(),
    }
    assert "category=spend_exhausted" in caplog.text
    assert "cause=ConnectError" in caplog.text
    assert "pw_secret_value" not in caplog.text
    assert "pw_secret_value" not in str(caught.value)


async def test_forwarded_rate_limit_keeps_its_retry_after(body: _Body) -> None:
    body.forwarder.fetch.side_effect = ExecutionForwardError(
        "execution capacity is rate limited or its queue is full; retry after 9 seconds",
        category="rate_limited",
        retry_after_seconds=9,
    )

    with pytest.raises(McpToolError) as caught:
        await body.call("fetch", forwarded=True)

    payload = _tool_failure(caught)
    assert payload["code"] == "rate_limited"
    assert payload["retryable"] is True
    assert payload["retry_after_s"] == 9


async def test_local_queue_saturation_keeps_its_retry_after(body: _Body) -> None:
    body.execution.search.side_effect = ExecutionQueueSaturated(
        "the execution queue count bound is full", retry_after_seconds=6
    )

    with pytest.raises(McpToolError) as caught:
        await body.call("search", forwarded=False)

    assert _tool_failure(caught)["retry_after_s"] == 6
    assert _tool_failure(caught)["code"] == "queue_saturated"


async def test_local_provider_rate_limit_names_its_provider(body: _Body) -> None:
    body.execution.search.side_effect = local_rate_denial("brave", retry_after_seconds=12)

    with pytest.raises(McpToolError) as caught:
        await body.call("search", forwarded=False)

    payload = _tool_failure(caught)
    assert (payload["code"], payload["provider"], payload["retry_after_s"]) == (
        "rate_limited",
        "brave",
        12,
    )


async def test_missing_backend_is_a_structured_unavailable_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    state = cast(Any, {"forwarder": None, "execution": None})
    with caplog.at_level("ERROR"), pytest.raises(McpToolError) as caught:
        await mcp_server._tool_body(
            state,
            SearchRequest(query="test"),
            root_name="test",
            attribution=cast(Any, None),
            trace_policy=cast(Any, None),
            context=cast(Any, None),
            operation="search",
            credential=None,
        )
    assert _tool_failure(caught) == {
        "code": "execution_unavailable",
        "detail": "execution is temporarily unavailable",
        "provider": None,
        "retryable": True,
        "retry_after_s": None,
        "billed": False,
        "request_id": None,
    }
    assert "no forwarder or local execution backend" in caplog.text


async def test_trace_root_records_the_original_failure_not_its_projection(
    monkeypatch: pytest.MonkeyPatch, body: _Body
) -> None:
    seen: list[BaseException] = []

    @asynccontextmanager
    async def root(*_args: Any, **_kwargs: Any) -> AsyncIterator[None]:
        try:
            yield
        except BaseException as error:
            seen.append(error)
            raise

    monkeypatch.setattr(mcp_server, "_tool_root", root)
    failure = local_rate_denial("brave", retry_after_seconds=1)
    body.execution.search.side_effect = failure

    with pytest.raises(McpToolError) as caught:
        await body.call("search", forwarded=False)

    # The root span keeps the provider code as its error type.
    assert seen == [failure]
    assert caught.value.__cause__ is failure


async def test_describe_provider_options_authenticated_tool_and_resource(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcp.shared.memory import create_connected_server_and_client_session

    from polyweb.models.projects import PermissionAction, ProjectApiKeyPrincipal
    from polyweb.services.execution_scope import ExecutionForbidden

    principal = ProjectApiKeyPrincipal(
        api_key_id=uuid4(), project_id=uuid4(), scopes=frozenset({"search.execute"})
    )
    monkeypatch.setattr(mcp_server, "resolve_tool_principal", AsyncMock(return_value=principal))

    # Fail closed when repository is None (even if resolve_tool_principal returned a principal).
    no_repo_server = mcp_server.create_server([])
    async with create_connected_server_and_client_session(no_repo_server) as session:
        await session.initialize()
        denied = await session.call_tool("describe_provider_options", {"operation": "search"})
        assert denied.isError is True
        assert "execution is temporarily unavailable" in denied.content[0].text

    seen_actions: list[PermissionAction] = []

    async def _boundary(_repo: Any, _pr: Any, *, project_id: Any, action: PermissionAction) -> Any:
        del project_id
        seen_actions.append(action)
        if action is PermissionAction.FETCH_EXECUTE and "fetch.execute" not in _pr.scopes:
            raise ExecutionForbidden()
        return MagicMock()

    monkeypatch.setattr(mcp_server, "resolve_execution_boundary", _boundary)
    stub_repo = MagicMock(database_path="stub-unit.db")
    server = mcp_server.create_server([], repository=cast(Any, stub_repo))

    async with create_connected_server_and_client_session(server) as session:
        await session.initialize()
        res = await session.call_tool(
            "describe_provider_options", {"operation": "search", "provider": "tavily"}
        )
        assert res.isError is not True
        payload = json.loads(res.content[0].text)
        assert payload["provider"] == "tavily" and "time_range" in payload["schema"]["properties"]
        assert res.structuredContent == payload

        # search.execute-only key cannot inspect fetch providerOptions.
        forbidden = await session.call_tool(
            "describe_provider_options", {"operation": "fetch", "provider": "tavily"}
        )
        assert forbidden.isError is True
        assert "execution is not permitted" in forbidden.content[0].text

        # Grant both scopes and verify error handling, mime_type, and fetch resource reads.
        full_principal = ProjectApiKeyPrincipal(
            api_key_id=uuid4(),
            project_id=uuid4(),
            scopes=frozenset({"search.execute", "fetch.execute"}),
        )
        monkeypatch.setattr(
            mcp_server, "resolve_tool_principal", AsyncMock(return_value=full_principal)
        )
        bad = await session.call_tool(
            "describe_provider_options", {"operation": "fetch", "provider": "brave"}
        )
        assert bad.isError is True
        assert "supports 'search', not 'fetch'" in bad.content[0].text

        tpls = await session.list_resource_templates()
        uris = {t.uriTemplate for t in tpls.resourceTemplates}
        assert "polyweb://provider-options/{operation}" in uris
        assert "polyweb://provider-options/{operation}/{provider}" in uris
        read = await session.read_resource("polyweb://provider-options/fetch/tavily")
        assert read.contents[0].mimeType == "application/json"
        rpayload = json.loads(read.contents[0].text)
        assert (
            rpayload["provider"] == "tavily" and "extract_depth" in rpayload["schema"]["properties"]
        )
    assert PermissionAction.SEARCH_EXECUTE in seen_actions
    assert PermissionAction.FETCH_EXECUTE in seen_actions


async def test_mcp_initialize_handshake_reports_polyweb_version() -> None:
    import importlib.metadata

    from mcp.shared.memory import create_connected_server_and_client_session

    from polyweb.configuration.version import current_package_version
    from polyweb.mcp.admin_server import create_admin_server

    expected = current_package_version()
    assert expected == "0.1.0"
    assert expected != importlib.metadata.version("mcp")
    for server in (mcp_server.create_server([]), create_admin_server()):
        async with create_connected_server_and_client_session(server) as session:
            init = await session.initialize()
            assert init.serverInfo.version == expected


async def test_get_result_body_local_and_forwarded_contracts() -> None:
    from polyweb.models.projects import (
        DEFAULT_INSTALLATION_ACCOUNT_ID,
        PermissionAction,
        ProjectApiKeyPrincipal,
        ProjectContext,
    )
    from polyweb.services.result_replay import ResultReplayStore

    pid = uuid4()
    rid = "4bf92f3577b34da6a3ce929d0e0e4736"
    ctx = ProjectContext(
        account_id=DEFAULT_INSTALLATION_ACCOUNT_ID,
        project_id=pid,
        principal=ProjectApiKeyPrincipal(
            api_key_id=uuid4(), project_id=pid, scopes=frozenset({"search.execute"})
        ),
        effective_permissions=frozenset({PermissionAction.SEARCH_EXECUTE}),
    )
    store = ResultReplayStore()
    store.record(project_id=pid, request_id=rid, response=_SEARCH_RESPONSE)
    local_state = cast(Any, {"forwarder": None, "execution": MagicMock(), "result_replay": store})
    summary_out = await mcp_server._get_result_body(local_state, rid, "summary", ctx, _CREDENTIAL)
    assert summary_out["request_id"] == rid and summary_out["result"] is None
    assert summary_out["summary"]["kind"] == "search"
    full_out = await mcp_server._get_result_body(local_state, rid, "full", ctx, _CREDENTIAL)
    assert full_out["result"] == _SEARCH_RESPONSE.model_dump(mode="json")

    with pytest.raises(McpToolError) as miss:
        await mcp_server._get_result_body(local_state, "missing_id", "summary", ctx, _CREDENTIAL)
    assert json.loads(str(miss.value))["code"] == "not_found"
    assert json.loads(str(miss.value))["billed"] is False
    assert json.loads(str(miss.value))["retryable"] is False

    with pytest.raises(McpToolError) as bad:
        await mcp_server._get_result_body(local_state, "../etc", "summary", ctx, _CREDENTIAL)
    assert json.loads(str(bad.value))["code"] == "request_rejected"

    fwd = MagicMock()
    replayed = store.get(pid, rid, view="summary")
    assert replayed is not None
    fwd.get_result = AsyncMock(return_value=replayed)
    fwd_state = cast(Any, {"forwarder": fwd, "execution": None})
    assert await mcp_server._get_result_body(
        fwd_state, rid, "summary", ctx, _CREDENTIAL, 9_999_999_999_999
    ) == replayed.model_dump(mode="json")
    fwd.get_result.side_effect = ExecutionForwardError(
        "result not found", category="not_found", status_code=404, retryable=False, billed=False
    )
    with pytest.raises(McpToolError) as fwd_miss:
        await mcp_server._get_result_body(fwd_state, rid, "summary", ctx, _CREDENTIAL)
    assert json.loads(str(fwd_miss.value)) == {
        "code": "not_found",
        "detail": "result not found",
        "provider": None,
        "retryable": False,
        "retry_after_s": None,
        "billed": False,
        "request_id": None,
    }
