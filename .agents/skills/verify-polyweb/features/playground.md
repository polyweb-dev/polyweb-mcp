# Playground

The Playground lets a project member run a web search or a page fetch through the project's provider pools on their own session. They pick the routing (Auto, All providers fused, or one pinned provider) and the result count, inspect each result, read the execution waterfall, and open the recorded trace of the call in a `Trace detail` popup.

## Sub-features

- `pg-open` opens `/p/:id/playground` with the `Playground` heading and the `Search` tab selected.
- `pg-suggestion` fills the `Search query` box from a suggestion chip.
- `pg-search-auto` runs a search with Provider `Auto` and shows `Returned results (N)`.
- `pg-search-all` fans out to `All providers` and shows `All providers (N fused)` with the `Provider latency waterfall`.
- `pg-search-pinned` pins one provider (for example `Tavily`) and shows that provider under `Resolved by`.
- `pg-result-count` limits results with the `Number of results` field.
- `pg-inspector` selects a result card into the `Result inspector and execution waterfall` region.
- `pg-view-details` opens the call's trace in `dialog "Trace detail"` (Results and Timeline views, `Copy JSON`).
- `pg-fetch` fetches a URL on the `Fetch` tab and shows `Document metadata`, `Source URL`, and `Parsed markdown`.
- `pg-result-fetch` fetches a search result from its card (`Fetch <title>`).
- `pg-no-provider` shows a setup notice when no pool serves the operation.
- `pg-persistence` keeps the draft and the last results per account and project across reloads.
- `pg-outage` shows an error (no stale results) when every provider fails.

## How to get to it (user POV)

- Choose `Playground` in the `Project` navigation of an open project.
- Choose `Open playground` on a project overview.
- Open the former global path `/playground`, which goes to the last chosen project's playground, or to `/projects` when no project was chosen.
- Choose `Search` or `Fetch` in the `Playground view` tabs inside the composer.

## Driving it with control-polyweb

Preconditions:

- `control-polyweb doctor` reports `doctor: healthy`, with the provider mock seeded and no fault scenario applied.
- Project Alpha has its seeded keyed pools (`dev-<provider>`), so `Auto`, `All providers`, and each mock provider are eligible.
- The admin (or `user1@example.com` with STANDARD permissions) can open `/p/{alpha}/playground`.

- **Open.** Open the page. Run `control-polyweb run '[{"goto":"/p/{alpha}/playground"},{"expect":{"role":"heading","name":"Playground"}},{"click":{"role":"tab","name":"Search"}},{"expect":{"role":"tab","name":"Search","selected":true}},{"expect":{"role":"textbox","name":"Search query"}},{"capture":"playground"}]'`. The Search | Fetch mode is persisted project state (Redux, `usePlaygroundController`), so the page reopens on the last mode; always click `tab "Search"` (or `"Fetch"`) before driving a composer. Each composer renders its own copy of the mode tabs, and the inactive copy stays in the DOM hidden, which is why locators match visible elements by default. The composer shows the `Search query` box, the `Suggestions` chips, the `Provider` combobox showing `Auto`, and `Number of results`.
- **Suggestion and Auto search.** Fill from a chip and submit. Run `control-polyweb run '[{"goto":"/p/{alpha}/playground"},{"click":{"role":"button","name":"circuit breaker resilience patterns"}},{"expect":{"role":"textbox","name":"Search query","value":"circuit breaker resilience patterns"}},{"select":{"combobox":"Provider","option":"Auto"}},{"click":{"role":"button","name":"Search","within":{"testId":"search-composer"}}},{"expect":{"role":"region","name":"Returned results"},"timeout":20000},{"expect":{"text":"/Returned results \\(\\d+\\)/"}},{"capture":"search-auto"}]'`. The telemetry bar shows `Latency`, a usage figure, and `Resolved by <provider>`. The `Returned results` region lists cards with title, URL, snippet, and score.
- **All providers.** Fan out. Run `control-polyweb run '[{"goto":"/p/{alpha}/playground"},{"fill":{"role":"textbox","name":"Search query","value":"polyweb fan-out {run}"}},{"select":{"combobox":"Provider","option":"All providers"}},{"click":{"role":"button","name":"Search","within":{"testId":"search-composer"}}},{"expect":{"text":"/All providers \\(\\d+ fused\\)/"},"timeout":20000},{"expect":{"role":"list","name":"Provider latency waterfall"}},{"capture":"search-all"}]'`. `Resolved by` reads `All providers (N fused)`, and the `Execution waterfall` lists one row per provider with duration and result count. The waterfall overlap invariant passes.
- **Pinned provider.** Pin Tavily. Run `control-polyweb run '[{"goto":"/p/{alpha}/playground"},{"fill":{"role":"textbox","name":"Search query","value":"tavily pinned {run}"}},{"select":{"combobox":"Provider","option":"Tavily"}},{"click":{"role":"button","name":"Search","within":{"testId":"search-composer"}}},{"expect":{"role":"region","name":"Returned results"},"timeout":20000},{"capture":"search-tavily"}]'`. `Resolved by` shows the Tavily badge.
- **Result count.** Ask for 2 results. Run `control-polyweb run '[{"goto":"/p/{alpha}/playground"},{"fill":{"role":"textbox","name":"Search query","value":"limit probe {run}"}},{"fill":{"role":"spinbutton","name":"Number of results","value":"2"}},{"click":{"role":"button","name":"Search","within":{"testId":"search-composer"}}},{"expect":{"text":"/Returned results \\([12]\\)/"},"timeout":20000},{"capture":"search-limit"}]'`. At most two cards are listed.
- **View details popup.** Open the trace of the last search. Run `control-polyweb run '[{"goto":"/p/{alpha}/playground"},{"fill":{"role":"textbox","name":"Search query","value":"trace popup {run}"}},{"click":{"role":"button","name":"Search","within":{"testId":"search-composer"}}},{"expect":{"role":"region","name":"Returned results"},"timeout":20000},{"click":{"role":"button","name":"View details"}},{"expect":{"role":"dialog","name":"Trace detail"},"timeout":15000},{"capture":"trace-results"},{"click":{"role":"button","name":"Timeline","within":{"role":"group","name":"Trace detail views"}}},{"expect":{"role":"list","name":"Trace trajectory"}},{"capture":"trace-timeline"},{"press":"Escape"},{"expectHidden":{"role":"dialog","name":"Trace detail"}},{"expect":{"role":"region","name":"Returned results"}}]'`. The dialog shows the query and the summary strip. Timeline lists `Search request`, the provider request rows, and `Response to caller` with aligned bars. After Escape, the results are still on the page.
- **Copy trace JSON.** In the popup, choose `Copy JSON`. Run `control-polyweb run '[{"goto":"/p/{alpha}/playground"},{"fill":{"role":"textbox","name":"Search query","value":"copy json {run}"}},{"click":{"role":"button","name":"Search","within":{"testId":"search-composer"}}},{"expect":{"role":"region","name":"Returned results"},"timeout":20000},{"click":{"role":"button","name":"View details"}},{"click":{"role":"button","name":"Copy JSON","within":{"role":"dialog","name":"Trace detail"}}},{"expect":{"role":"button","name":"Copied"}}]'`. The button label changes to `Copied`.
- **Fetch.** Switch to Fetch and fetch a page. Run `control-polyweb run '[{"goto":"/p/{alpha}/playground"},{"click":{"role":"tab","name":"Fetch"}},{"fill":{"role":"textbox","name":"URL to fetch","value":"https://example.com/"}},{"click":{"role":"button","name":"Fetch"}},{"expect":{"text":"Parsed markdown"},"timeout":20000},{"capture":"fetch"}]'`. The result shows `Document metadata`, `Source URL` `https://example.com/`, a provider badge, and `Parsed markdown`.
- **Second view.** Confirm that the calls were recorded. Run `control-polyweb run '[{"goto":"/p/{alpha}/activity?operation=fetch"},{"expect":{"role":"table","name":"Activity"}},{"capture":"activity-after-playground"}]'`. The newest row is a `Fetch` with status Success.
- **Keyless project.** Search in Beta as the member. Run `control-polyweb run '[{"goto":"/p/{beta}/playground"},{"fill":{"role":"textbox","name":"Search query","value":"keyless probe {run}"}},{"click":{"role":"button","name":"Search","within":{"testId":"search-composer"}}},{"expect":{"role":"region","name":"Returned results"},"timeout":20000},{"capture":"beta-keyless"}]' --auth member`. Results come from Keenable or Tavily keyless pools.
- **Outage.** Make every provider fail, search, then restore. Run `control-polyweb run '[{"mock":{"apply":"all-providers-down"}},{"goto":"/p/{alpha}/playground"},{"fill":{"role":"textbox","name":"Search query","value":"outage probe {run}"}},{"click":{"role":"button","name":"Search","within":{"testId":"search-composer"}},"allowHttp":["5xx","4xx"]},{"capture":"outage"},{"mock":{"clear":"all-providers-down"},"always":true}]'`. A red error line replaces the results, and no unexpected HTTP or console error is reported. `control-polyweb doctor` then shows `mock-faults ok`.

## Gotchas

- `Search` is both the `tab` (mode switch) and the submit `button`. Always scope the submit as `{"role":"button","name":"Search","within":{"testId":"search-composer"}}`. `Fetch` is the same: a `tab` and the fetch composer's `button`. Result cards also carry `Fetch <title>` buttons.
- Drafts and results persist per account and project in browser storage. A reused session can show the previous run's results right after `goto`. Use a unique `{run}` query and assert on it, not only on the `Returned results` region.
- A project switch cancels the in-flight search and clears the draft. Do not switch projects between submitting and asserting.
- `View details` reads the project trace. If the trace detail opens with `Loading trace detail...` and then `Trace detail unavailable: …`, the trace was not written yet. Record that, because it is a product bug candidate.
- `All providers` fuses whatever answers. With a fault applied to one provider, the count of fused providers drops instead of the search failing.
- `all-providers-down` leaves provider health and circuit state behind. Unhealthy providers move to the end of the order. Clear the scenario, and expect the first searches afterwards to be slower or to fail over. The step `{"mock":{"clear":...},"always":true}` and `control-polyweb cleanup` both clear it.
- The `Provider` options list only the providers with an eligible pool in this project. Gamma has none, so it shows the provider setup notice (`role="status"`) and a disabled submit.
- Mock latencies are synthetic. `slow-response` warnings above 2000 ms under `slow-network` or `latency set` faults are expected.
