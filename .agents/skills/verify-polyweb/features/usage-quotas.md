# Usage and quotas

Usage is one dashboard of what a project's calls cost and what the cache answered instead, over one shared time window (`?window=24h|7d|30d|90d|all`, default `30d`), and links to Activity for individual calls. Quotas is the installation-wide page for system administrators. It shows each provider's allowance left, the balance of each vault key, credit details, budgets, and limit history across all projects.

## Sub-features

- `use-hero` shows the window's headline figure, the ranked `Usage by provider` list and the hourly (24h) or daily timeline; `Cost | Calls | Credits` switches the metric and `Provider filter` narrows the usage read.
- `use-totals` shows the `Totals` KPI strip and section `Breakdown` with views `Provider` (table `Usage totals`: Provider, Operation, Share, Calls, metered units), `Operation` and `Day` (table `Usage breakdown`), each ranked by the active metric.
- `use-cache` shows cache KPIs in `Totals`, section `Spend and traffic` (cost against cache savings, L1/L2/live traffic, tier breakdown), and the cache block `#usage-cache` (`Cache volatility categories`, `Cached entries`); a legacy `?tab=cache` link scrolls to that block. With a provider selected (or without cache figures) cache KPIs read `—` and `Spend and traffic` is left out.
- `use-activity-link` opens Activity from `See every call in Activity`.
- `use-error` shows `Usage is unavailable: …` with `Retry` when the read fails.
- `quota-allowance` shows the `Allowance left` cards for measurable providers, each with `Refresh limits for <Provider>`.
- `quota-key-balances` shows table `Key balances` (Provider, Key, Balance, Last refresh) with per-provider `Actions for <Provider>`.
- `quota-credit-details` opens `Credit details for <Provider>`.
- `quota-budget` sets a budget (`Set budget`) and views limit history from the provider card menu.
- `quota-tavily-tier` chooses the Tavily rate tier.
- `quota-usage-totals` shows the installation-wide `Usage totals`.
- `quota-gate` keeps Quotas hidden and redirects it for users without `system.settings.read`.

## How to get to it (user POV)

- Choose `Usage` in the `Project` navigation, or open `/p/:id/usage`.
- Choose `Quotas` in the `System` group of the `Primary` navigation (system admins), or open `/system/quotas`.
- Open the former global path `/usage`, which redirects to `/system/quotas`.

## Driving it with control-polyweb

Preconditions:

- `control-polyweb doctor` reports `doctor: healthy`.
- Alpha has recorded calls. Run the Playground recipes first so that the totals are not empty.
- The admin is a system admin (seeded `admin1@example.com`). The member has `usage` permission in Alpha.

- **Project totals.** Open project usage. Run `control-polyweb run '[{"goto":"/p/{alpha}/usage"},{"expect":{"role":"heading","name":"Usage"}},{"expect":{"role":"heading","name":"Breakdown"}},{"expect":{"role":"table","name":"Usage totals"}},{"capture":"project-usage"}]'`. The `Provider` breakdown table lists each provider and operation that Alpha used, with call counts that grow after each Playground search.
- **Second view after a call.** Compare before and after one search. Run `control-polyweb run '[{"goto":"/p/{alpha}/usage"},{"capture":"usage-before"},{"goto":"/p/{alpha}/playground"},{"fill":{"role":"textbox","name":"Search query","value":"usage delta {run}"}},{"select":{"combobox":"Provider","option":"Tavily"}},{"click":{"role":"button","name":"Search","within":{"testId":"search-composer"}}},{"expect":{"role":"region","name":"Returned results"},"timeout":20000},{"goto":"/p/{alpha}/usage"},{"expect":{"role":"table","name":"Usage totals"}},{"capture":"usage-after"}]'`. In `usage-after.aria.yml`, the Tavily search `Calls` is one higher than in `usage-before.aria.yml`.
- **Activity link.** Follow the header link. Run `control-polyweb run '[{"goto":"/p/{alpha}/usage"},{"click":{"role":"link","name":"See every call in Activity"}},{"expectUrl":"/p/{alpha}/activity"},{"expect":{"role":"heading","name":"Activity"}}]'`. Activity opens for the same project.
- **Member usage.** Open usage as the member. Run `control-polyweb visit '/p/{alpha}/usage' --auth member`. The same `Usage totals` table renders without HTTP errors.
- **Quotas page.** Open the system page. Run `control-polyweb run '[{"goto":"/system/quotas"},{"expect":{"role":"heading","name":"Quotas"}},{"expect":{"role":"heading","name":"Allowance left"}},{"capture":"quotas"}]'`. Cards show the remaining allowance per measurable provider, and the `Key balances` table lists the `dev-<provider>` keys.
- **Legacy path.** Open `/usage`. Run `control-polyweb run '[{"goto":"/usage"},{"expectUrl":"/system/quotas"},{"expect":{"role":"heading","name":"Quotas"}}]'`. The redirect lands on Quotas.
- **Credit details.** Open the first credit popover. Run `control-polyweb run '[{"goto":"/system/quotas"},{"click":{"role":"button","name":"/^Credit details for /","nth":0}},{"capture":"credit-details"},{"press":"Escape"}]'`. A popover explains that provider's credits. Escape closes it.
- **Refresh limits.** Sync one provider's limits from its card. Run `control-polyweb run '[{"goto":"/system/quotas"},{"click":{"role":"button","name":"/^Refresh limits for /","nth":0}},{"capture":"limits-refreshed"}]'`. The card's `Updated …` status changes and no HTTP error is reported.
- **Card menu.** Open a provider's actions. Run `control-polyweb run '[{"goto":"/system/quotas"},{"click":{"role":"button","name":"/^Actions for /","nth":0}},{"expect":{"role":"button","name":"/^(Set budget|View )/","within":{"role":"dialog"},"nth":0}},{"capture":"quota-menu"},{"press":"Escape"}]'`. The actions open an unnamed popover `dialog` (`aria-haspopup="dialog"`, not a `menu`) whose buttons are `Set budget` and/or `View balance history` for that provider.
- **Gate.** Open Quotas as the member. Run `control-polyweb run '[{"goto":"/system/quotas"},{"expectNotUrl":"/system/quotas"},{"expectHidden":{"role":"link","name":"Quotas","within":{"role":"navigation","name":"Primary"}}}]' --auth member`. The member is redirected, and no `Quotas` link shows.

## Gotchas

- Project totals count calls in the selected window (default `30d`; `All time` via `?window=all`) for that project only. Another project's Playground runs do not change Alpha's table. Quotas aggregates every project.
- The mock reports synthetic credits and limits. After `stack.sh dev cli credits set <provider> 0` or the `credits-exhausted` scenario, the cards change on the next `Refresh limits`, not by themselves.
- `Allowance left` uses a fixed two-column grid. At `1024x768` the cards are narrow. Check the overflow and clipping findings at that viewport, not only at `1440x900`.
- `Credit details for` and `Actions for` exist only for providers that report those details. Match them with a regex and `nth`, and do not hard-code one provider.
- The Parallel card shows `Connect in Keys and pools` only when a Parallel OAuth key exists. The seeded mock key is an API key, so this action is absent by default.
- `Set budget` and the Tavily tier change stored control-plane values. Record the old value from the ARIA snapshot and restore it in the same run.
