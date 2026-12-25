"""Exact credit-unit (CRD) arithmetic, shared by the limit services.

One CRD is the approved ``CRDPriceProfile.reference_usd_per_crd`` amount of
priced native use. Every function here is pure: no persistence, no vendor I/O,
no routing input. Values stay exact ``Decimal`` values end to end, and an
unknown price stays unknown instead of becoming zero.

The conversion is uniform once the applicable USD price of one native unit is
known::

    price = 1 USD for a USD-denominated pool, else profile.native_usd_per_unit
    CRD   = native_units * price / reference_usd_per_crd
"""

from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from typing import Final

from polyweb.adapters._serper_support import (
    SERPER_SCRAPE_MAX_RESERVATION_CREDITS,
    estimate_serper_search_credits,
)
from polyweb.adapters._youcom_support import you_request_usd
from polyweb.adapters.exa import exa_request_usd
from polyweb.adapters.firecrawl import firecrawl_request_credits
from polyweb.adapters.scrapecreators import scrapecreators_request_credits
from polyweb.models.contracts import FetchRequest, SearchRequest, UnitKind
from polyweb.models.provider_limits import (
    CRDPriceProfile,
    CRDState,
    CRDView,
    NativeDebit,
    NativePool,
    ProviderLimitRecord,
)
from polyweb.models.tavily import (
    TavilyExtractParams,
    TavilySearchParams,
    tavily_extract_credits,
    tavily_extract_depth,
    tavily_search_depth,
)

ZERO: Final[Decimal] = Decimal("0")
_ONE: Final[Decimal] = Decimal("1")
# A Tavily advanced search bills twice the basic depth factor.
_ADVANCED_DEPTH_FACTOR: Final[Decimal] = Decimal("2")


def _unit_price(native_unit: UnitKind, profile: CRDPriceProfile) -> Decimal | None:
    """Return the USD price of one native unit, or ``None`` when unknown."""

    if native_unit is UnitKind.USD:
        return _ONE
    if native_unit is UnitKind.FREE:
        return ZERO
    return profile.native_usd_per_unit


def _to_crd(
    native: Decimal | None, native_unit: UnitKind, profile: CRDPriceProfile
) -> Decimal | None:
    """Convert an exact native amount to CRDs, preserving unknown prices."""

    price = _unit_price(native_unit, profile)
    if native is None or price is None:
        return None
    return native * price / profile.reference_usd_per_crd


def native_to_crd(pool: NativePool, profile: CRDPriceProfile) -> Decimal | None:
    """Return the exact CRD value of a native pool's remaining funds.

    ``None`` means the priced value is unknown: either the pool holds no known
    balance or the profile has no applicable source price. It never means zero.
    """

    return _to_crd(pool.remaining, pool.native_unit, profile)


def priced_crd_debit(debit: NativeDebit | NativePool, profile: CRDPriceProfile) -> Decimal | None:
    """Return the exact CRD debit of one finished operation.

    A definite failure with no charged native units records zero CRDs. A
    confirmed charge records its priced value even when the vendor returned an
    error, which keeps the Firecrawl returned-document exception exact.
    """

    if isinstance(debit, NativePool):
        return _to_crd(debit.remaining, debit.native_unit, profile)
    if debit.native_units == 0:
        return ZERO
    return _to_crd(debit.native_units, debit.native_unit, profile)


def _tavily_native_cost(request: SearchRequest | FetchRequest, cost: Decimal) -> Decimal | None:
    """Price a Tavily extract per URL by depth, and double an advanced search."""

    if isinstance(request, FetchRequest):
        fetch_options: TavilyExtractParams | None = (
            request.provider_options.tavily if request.provider_options is not None else None
        )
        return tavily_extract_credits(successful_urls=1, depth=tavily_extract_depth(fetch_options))
    search_options: TavilySearchParams | None = (
        request.provider_options.tavily if request.provider_options is not None else None
    )
    depth = _tavily_search_depth(request, search_options)
    if depth is None:
        # A conflict between an explicit depth and a basic or advanced
        # mode stays unpriced, so the funds gate takes the safe 422
        # configuration path instead of an invented reservation.
        return None
    if depth == "advanced":
        return cost * _ADVANCED_DEPTH_FACTOR
    return cost


def _firecrawl_native_cost(request: SearchRequest | FetchRequest, cost: Decimal) -> Decimal | None:
    """Price a Firecrawl search (bundles + scrape add-ons) or scrape with its modifiers."""

    del cost
    return firecrawl_request_credits(request)


def _exa_native_cost(request: SearchRequest | FetchRequest, cost: Decimal) -> Decimal | None:
    """Price an Exa search by tier/limit/contents and a contents fetch per URL/type."""

    del cost
    return exa_request_usd(request)


def _you_native_cost(request: SearchRequest | FetchRequest, cost: Decimal) -> Decimal | None:
    """Price a You.com search (including livecrawl pages) and a contents fetch per URL."""

    del cost
    return you_request_usd(request)


def _serper_native_cost(request: SearchRequest | FetchRequest, cost: Decimal) -> Decimal | None:
    """Reserve Serper.dev search credits by vertical/limit and scrape worst-case credits."""

    if isinstance(request, SearchRequest):
        options = request.provider_options.serper if request.provider_options is not None else None
        search_type = options.search_type if options is not None else "search"
        return Decimal(estimate_serper_search_credits(request.limit, search_type))
    if isinstance(request, FetchRequest):
        return Decimal(SERPER_SCRAPE_MAX_RESERVATION_CREDITS)
    return cost


def _scrapecreators_native_cost(
    request: SearchRequest | FetchRequest, cost: Decimal
) -> Decimal | None:
    """Derive ScrapeCreators pre-dispatch credit reservation from pure wire dispatch rules."""

    del cost
    return scrapecreators_request_credits(request)


#: Per-provider request pricing applied on top of the record's standard cost.
#: A provider without an entry is charged its standard cost for every request.
_NativeCostRule = Callable[[SearchRequest | FetchRequest, Decimal], Decimal | None]
_PROVIDER_NATIVE_COST: Final[Mapping[str, _NativeCostRule]] = {
    "tavily": _tavily_native_cost,
    "firecrawl": _firecrawl_native_cost,
    "exa": _exa_native_cost,
    "scrapecreators": _scrapecreators_native_cost,
    "serper": _serper_native_cost,
    "you": _you_native_cost,
}


def request_native_cost(
    record: ProviderLimitRecord,
    request: SearchRequest | FetchRequest | None = None,
) -> Decimal | None:
    """Return the exact native cost one request is expected to consume.

    The standard cost comes from the record's budget block. A Tavily advanced
    search doubles that cost, and a Tavily advanced extract costs
    per-URL ``0.4`` Credits through the same depth rule the adapter applies.
    The other provider add-ons arrive with their own slices.
    """

    if record.budget is None or record.native_unit is None:
        return None
    cost = record.budget.standard_native_cost
    if request is None:
        return cost
    rule = _PROVIDER_NATIVE_COST.get(record.provider)
    if rule is None:
        return cost
    return rule(request, cost)


def _tavily_search_depth(
    request: SearchRequest,
    params: TavilySearchParams | None = None,
) -> str | None:
    """Return the resolved Tavily search depth, or ``None`` on a conflict."""

    try:
        return tavily_search_depth(request.mode, params)
    except ValueError:
        return None


def request_cost_crd(
    record: ProviderLimitRecord,
    request: SearchRequest | FetchRequest | None = None,
) -> Decimal | None:
    """Return the exact CRD cost of one request under the record's profile."""

    native = request_native_cost(record, request)
    if native is None or record.native_unit is None:
        return None
    return _to_crd(native, record.native_unit, record.conversion_profile)


def possible_standard_calls(record: ProviderLimitRecord, pool: NativePool | None) -> Decimal | None:
    """Return whole standard calls the pool can cover, or ``None`` when unknown."""

    if pool is None or pool.remaining is None or record.budget is None:
        return None
    standard = record.budget.standard_native_cost
    if standard <= 0:
        return None
    return (pool.remaining / standard).to_integral_value(rounding="ROUND_FLOOR")


def crd_state(record: ProviderLimitRecord, pool: NativePool | None) -> CRDState:
    """Return the availability state of one record under the plan's order.

    ``unavailable`` takes precedence over the null-budget rule, an eligible null
    budget is ``unmetered``, and an absent or unpriced balance is ``unknown``.
    """

    if not record.supported or not record.transport_available:
        return CRDState.UNAVAILABLE
    if record.budget is None:
        return CRDState.UNMETERED
    if not record.budget.priced:
        return CRDState.UNKNOWN
    if pool is None or pool.remaining is None:
        return CRDState.UNKNOWN
    return CRDState.FINITE


def crd_view(
    record: ProviderLimitRecord,
    pool: NativePool | None = None,
    *,
    grant_remaining: Decimal | None = None,
    request: SearchRequest | FetchRequest | None = None,
) -> CRDView:
    """Build the exact credit-unit view of one catalog record.

    The view reports the projectable remaining funds, the request cost, the
    shared pool identity, and the whole-call volume detail. A local grant
    ceiling stays separate in ``local_remaining_crd``.
    """

    state = crd_state(record, pool)
    remaining = native_to_crd(pool, record.conversion_profile) if pool is not None else None
    if remaining is not None and remaining < 0:
        remaining = ZERO
    view = CRDView(
        state=state,
        operation=record.operation,
        remaining_crd=remaining if state is CRDState.FINITE else None,
        local_remaining_crd=grant_remaining,
        request_cost_crd=request_cost_crd(record, request) if record.supported else None,
        shared_pool_id=pool.pool_id if pool is not None else None,
        possible_standard_calls=possible_standard_calls(record, pool),
        price_version=record.conversion_profile.price_version,
        priced=record.budget.priced if record.budget is not None else False,
    )
    return effective_crd(view, grant_remaining)


def project_shared_crd_views(
    pool: NativePool, records: Sequence[ProviderLimitRecord]
) -> list[CRDView]:
    """Project one native pool into the CRD views of its operation records.

    Both shared operation views come from the same native balance, so they
    deplete together and contribute their funds once. Records that do not
    reference ``pool`` are ignored.
    """

    return [
        crd_view(record, pool)
        for record in records
        if record.native_pool_id is not None and record.native_pool_id == pool.pool_id
    ]


def shared_pool_funds(pool: NativePool, records: Sequence[ProviderLimitRecord]) -> Decimal | None:
    """Return the shared pool's funds counted once, or ``None`` when unknown.

    Both shared operation views project from the same native balance, so the
    funds contribute once. An empty record list or no record referencing
    ``pool`` yields ``None``. An unknown price stays ``None``, never zero.
    """

    if not records:
        return None
    for record in records:
        if record.native_pool_id is not None and record.native_pool_id == pool.pool_id:
            return native_to_crd(pool, record.conversion_profile)
    return None


def effective_crd(view: CRDView, grant_remaining: Decimal | None) -> CRDView:
    """Combine a CRD view with an optional local grant ceiling.

    The result keeps the exact projectable funds and the separate local
    ceiling. Neither value is rounded, and a zero local grant never rewrites
    known native funds.
    """

    if grant_remaining is None:
        return view
    ceiling = grant_remaining if grant_remaining > 0 else ZERO
    return view.model_copy(update={"local_remaining_crd": ceiling})


def spendable_crd(view: CRDView) -> Decimal | None:
    """Return the exact spendable CRD capacity, or ``None`` when unmetered.

    ``None`` means an unmetered rail has no finite funds gate. A finite rail
    with no known balance is not spendable and yields ``None`` as well, so the
    funds precheck safely denies admission without an invented balance.
    """

    if view.state is CRDState.UNMETERED:
        return None
    remaining = view.remaining_crd
    if remaining is None:
        return None
    local = view.local_remaining_crd
    if local is not None:
        return min(remaining, local)
    return remaining
