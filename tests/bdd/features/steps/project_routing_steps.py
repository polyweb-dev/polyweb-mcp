"""Offline acceptance flow for project provider ordering."""

from typing import Any
from uuid import UUID

from behave import given, then, when

import polyweb.services.execution as execution
from tests.bdd.features.steps.control_steps import (
    _build_app,
    _client,
    _ControlAdapter,
    step_given_control_api,
)
from tests.fixtures.execution import account_id_from_headers, bdd_project_id
from tests.fixtures.project_order import seed_order_pools


@given("an offline project with free and paid search providers")
def step_given_project(context: Any) -> None:
    step_given_control_api(context)
    context.adapters = [_ControlAdapter("exa"), _ControlAdapter("keenable")]
    _build_app(context)
    with _client(context) as client:
        enabled = client.patch(
            "/api/v1/providers/keenable",
            json={"enabled": True},
            headers=context.admin_headers,
        )
        assert enabled.status_code == 200, enabled.text
        context.routing_project_id = bdd_project_id(context, context.admin_headers)
        secrets: dict[str, str] = {}
        context.loop.run_until_complete(
            seed_order_pools(
                context.repository,
                project_id=UUID(context.routing_project_id),
                actor_id=account_id_from_headers(context.admin_headers),
                store=context.app.state.secret_store,
                providers=("exa",),
                secrets=secrets,
            )
        )
        # Free providers require an owned keyless pool just like paid providers.
        key = client.post(
            "/api/v1/account/vault/keys",
            headers=context.admin_headers,
            json={"provider_type": "keenable", "label": "Free search", "auth_mode": "keyless"},
        )
        assert key.status_code == 201, key.text
        assert key.json()["auth_mode"] == "keyless"
        pool = client.post(
            f"/api/v1/account/vault/keys/{key.json()['id']}/pools",
            headers=context.admin_headers,
            json={
                "label": "Free search",
                "project_id": context.routing_project_id,
                "operations": ["search"],
            },
        )
        assert pool.status_code == 201, pool.text
        assert pool.json()["credential_id"] == key.json()["id"]
        assert pool.json()["provider_type"] == "keenable"
        assert pool.json()["project_id"] == context.routing_project_id

    def factory(name: str) -> Any:
        adapter = next((item for item in context.adapters if item.name == name), None)
        if adapter is None:
            return None

        def build(client: Any, api_key: Any = None) -> Any:
            del client
            if name == "keenable":
                assert api_key is None
            else:
                assert api_key is not None and api_key.get_secret_value() == secrets[name]
            return adapter

        return build

    context._execution_patcher.setattr(execution, "adapter_factory", factory)


@when("the project admin chooses Free first for Search")
def step_choose_free_first(context: Any) -> None:
    with _client(context) as client:
        response = client.put(
            f"/api/v1/projects/{context.routing_project_id}/routing/order/search",
            json={"strategy": "free_first"},
            headers=context.admin_headers,
        )
    assert response.status_code == 200, response.text
    context.project_order = response.json()


@then("the Search order lists the free provider first")
def step_check_order(context: Any) -> None:
    providers = context.project_order["search"]["providers"]
    assert providers[0]["provider"] == "keenable", providers
    assert providers[0]["keyless"] is True, providers
    assert any(item["provider"] == "exa" for item in providers[1:]), providers


@when("the project admin submits a search")
def step_search(context: Any) -> None:
    with _client(context) as client:
        context.order_search_response = client.post(
            "/search",
            json={"project_id": context.routing_project_id, "query": "routing"},
            headers=context.admin_headers,
        )


@then("the search uses the free provider")
def step_check_search(context: Any) -> None:
    assert context.order_search_response.status_code == 200, context.order_search_response.text
    assert context.order_search_response.json()["provider"] == "keenable"


@given("an offline project with ScrapeCreators and Exa pools")
def step_given_sc_and_exa_project(context: Any) -> None:
    step_given_control_api(context)
    context.adapters = [_ControlAdapter("scrapecreators"), _ControlAdapter("exa")]
    _build_app(context)
    with _client(context):
        context.routing_project_id = bdd_project_id(context, context.admin_headers)
        secrets: dict[str, str] = {}
        context.loop.run_until_complete(
            seed_order_pools(
                context.repository,
                project_id=UUID(context.routing_project_id),
                actor_id=account_id_from_headers(context.admin_headers),
                store=context.app.state.secret_store,
                providers=("scrapecreators", "exa"),
                secrets=secrets,
            )
        )

    def factory(name: str) -> Any:
        adapter = next((item for item in context.adapters if item.name == name), None)
        if adapter is None:
            return None

        def build(client: Any, api_key: Any = None) -> Any:
            del client, api_key
            return adapter

        return build

    context._execution_patcher.setattr(execution, "adapter_factory", factory)


@then(
    'ScrapeCreators defaults to globally enabled and appears in project order as "{display_name}"'
)
def step_check_sc_default_and_name(context: Any, display_name: str) -> None:
    with _client(context) as client:
        prov = client.get("/api/v1/providers/scrapecreators", headers=context.admin_headers)
        assert prov.status_code == 200, prov.text
        assert prov.json()["enabled"] is True and prov.json()["enable_mask"] == 7
        order = client.get(
            f"/api/v1/projects/{context.routing_project_id}/routing/order",
            headers=context.admin_headers,
        )
        assert order.status_code == 200, order.text
        items = order.json()["search"]["providers"]
        sc_item = next(item for item in items if item["provider"] == "scrapecreators")
        assert sc_item["name"] == display_name


@when('the project admin saves custom Search order "{order_csv}"')
def step_save_custom_search_order(context: Any, order_csv: str) -> None:
    providers = [item.strip() for item in order_csv.split(",") if item.strip()]
    with _client(context) as client:
        response = client.put(
            f"/api/v1/projects/{context.routing_project_id}/routing/order/search",
            json={"strategy": "custom", "order": providers},
            headers=context.admin_headers,
        )
    assert response.status_code == 200, response.text
    context.project_order = response.json()


@when('the system admin globally disables "{provider}"')
def step_globally_disable_provider(context: Any, provider: str) -> None:
    with _client(context) as client:
        response = client.patch(
            f"/api/v1/providers/{provider}",
            json={"enabled": False},
            headers=context.admin_headers,
        )
    assert response.status_code == 200, response.text
    assert response.json()["enabled"] is False
    assert response.json()["enable_mask"] == 6


@when('the system admin globally enables "{provider}"')
def step_globally_enable_provider(context: Any, provider: str) -> None:
    with _client(context) as client:
        response = client.patch(
            f"/api/v1/providers/{provider}",
            json={"enabled": True},
            headers=context.admin_headers,
        )
    assert response.status_code == 200, response.text
    assert response.json()["enabled"] is True
    assert response.json()["enable_mask"] == 7


@then('the project Search order still includes "{provider}" in custom order "{order_csv}"')
def step_check_order_includes_disabled(context: Any, provider: str, order_csv: str) -> None:
    expected = [item.strip() for item in order_csv.split(",") if item.strip()]
    with _client(context) as client:
        order = client.get(
            f"/api/v1/projects/{context.routing_project_id}/routing/order",
            headers=context.admin_headers,
        )
    assert order.status_code == 200, order.text
    actual = [item["provider"] for item in order.json()["search"]["providers"]]
    assert provider in actual
    assert actual == expected


@then('requiring "{provider}" for Search returns 503 with zero ScrapeCreators upstream calls')
def step_check_disabled_provider_blocks_search(context: Any, provider: str) -> None:
    sc_adapter = next(item for item in context.adapters if item.name == provider)
    before_calls = sc_adapter.search_calls
    with _client(context) as client:
        response = client.post(
            "/search",
            json={
                "project_id": context.routing_project_id,
                "query": "disabled probe",
                "routing": {"mode": "require", "providers": [provider]},
            },
            headers=context.admin_headers,
        )
    assert response.status_code == 503, response.text
    assert sc_adapter.search_calls == before_calls


@then('the project Search order still preserves custom order "{order_csv}"')
def step_check_preserved_order(context: Any, order_csv: str) -> None:
    expected = [item.strip() for item in order_csv.split(",") if item.strip()]
    with _client(context) as client:
        order = client.get(
            f"/api/v1/projects/{context.routing_project_id}/routing/order",
            headers=context.admin_headers,
        )
    assert order.status_code == 200, order.text
    actual = [item["provider"] for item in order.json()["search"]["providers"]]
    assert actual == expected
