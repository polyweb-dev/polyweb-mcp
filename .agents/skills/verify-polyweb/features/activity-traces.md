# Activity and traces

Activity lists every search and fetch that the project ran, newest first, without query or result payloads. The user filters the list by operation and outcome, expands a fan-out row into its provider attempts, and opens a `Trace detail` dialog. The dialog shows the query, a summary strip, the fused or per-provider results with an inspector, and a `Timeline` of request spans on one time axis.

## Sub-features

- `act-list` shows table `Activity` with columns Time, Operation, Provider, Initiated by, Status, Latency, Results, and a `View details` button per row.
- `act-filter-operation` filters by `Operation` = All, Search, or Fetch (`?operation=`).
- `act-filter-outcome` filters by `Outcome` = All, Success, Partial, or Error (`?outcome=`).
- `act-empty` shows `No traces recorded yet` or `No traces match these filters`.
- `act-error-rows` lists failed calls under `Outcome: Error`, and their detail explains the failure.
- `act-provider-rows` expands `Show provider responses for <time>` into nested provider rows, each with its own `View details`.
- `act-detail-results` opens `dialog "Trace detail"` on the Results view, with a result inspector and the ranking explanation.
- `act-detail-timeline` switches to `Timeline`: span rows (`Search request`, `<Provider> request`, `Response to caller`) with latency bars and a span inspector.
- `act-detail-copy` copies the trace as JSON (`Copy JSON` → `Copied`).
- `act-refresh` reloads the list with `Refresh`. `act-load-more` pages older traces.

## How to get to it (user POV)

- Choose `Activity` in the `Project` navigation.
- Choose `See every call in Activity` on the project Usage page.
- Open the former global path `/activity` (the last chosen project's Activity).
- Open a filtered URL such as `/p/:id/activity?operation=search&outcome=error`.
- From the Playground, choose `View details` after a search, which opens the same `Trace detail` dialog.

## Driving it with control-polyweb

Preconditions:

- `control-polyweb doctor` reports `doctor: healthy`.
- Project Alpha has at least one search and one fetch trace. Run the Playground **Suggestion and Auto search** and **Fetch** recipes first, or `control-polyweb journey --only playground --viewports 1440x900`.
- For `act-error-rows`: the provider mock admin API is reachable (`doctor` check `provider-mock ok`).

- **List.** Open the page. Run `control-polyweb run '[{"goto":"/p/{alpha}/activity"},{"expect":{"role":"heading","name":"Activity"}},{"expect":{"role":"table","name":"Activity"}},{"expect":{"role":"button","name":"View details","within":{"role":"table","name":"Activity"},"nth":0}},{"capture":"activity-list"}]'`. Rows show relative time, operation, provider, initiator, status pill, latency, and result count. No query text or result URL appears in the table.
- **Operation filter.** Choose `Search`. Run `control-polyweb run '[{"goto":"/p/{alpha}/activity"},{"click":{"role":"button","name":"Search","within":{"role":"group","name":"Operation"}}},{"expectUrl":"/p/{alpha}/activity?operation=search"},{"expect":{"role":"button","name":"Search","pressed":true,"within":{"role":"group","name":"Operation"}}},{"capture":"filter-search"}]'`. Only Search rows remain, and the URL carries `operation=search`.
- **Outcome filter and reset.** Combine filters, then go back to All. Run `control-polyweb run '[{"goto":"/p/{alpha}/activity?operation=search"},{"click":{"role":"button","name":"Success","within":{"role":"group","name":"Outcome"}}},{"expectUrl":"/p/{alpha}/activity?operation=search&outcome=success"},{"capture":"filter-success"},{"click":{"role":"button","name":"All","within":{"role":"group","name":"Operation"}}},{"click":{"role":"button","name":"All","within":{"role":"group","name":"Outcome"}}},{"expectUrl":"/p/{alpha}/activity"}]'`. Each choice rewrites the query string, and `All` removes the parameter.
- **Empty filter.** Filter to an outcome with no rows. Run `control-polyweb run '[{"goto":"/p/{alpha}/activity?operation=fetch&outcome=partial"},{"expect":{"text":"No traces match these filters"}},{"capture":"filter-empty"}]'`. The empty state reads `No traces match these filters` with `Choose All to see every trace`. If a partial fetch exists, the table shows it instead. Record which one you saw.
- **Provider rows.** Expand the newest fan-out row. Run `control-polyweb run '[{"goto":"/p/{alpha}/activity"},{"click":{"role":"button","name":"/^Show provider responses for /","nth":0}},{"expect":{"role":"button","name":"/^Hide provider responses for /","expanded":true,"nth":0}},{"capture":"provider-rows"}]'`. Nested rows list each provider with logo, name, latency, results, and their own `View details`.
- **Trace detail, Results view.** Open the newest trace. Run `control-polyweb run '[{"goto":"/p/{alpha}/activity"},{"click":{"role":"button","name":"View details","within":{"role":"table","name":"Activity"},"nth":0}},{"expect":{"role":"dialog","name":"Trace detail"},"timeout":15000},{"capture":"trace-results"}]'`. The dialog shows the `Query` or `URL` section, the summary strip, the result rows, and one ranking explanation. It stays within the viewport with no horizontal overflow.
- **Trace detail, Timeline view.** Switch views. Run `control-polyweb run '[{"goto":"/p/{alpha}/activity"},{"click":{"role":"button","name":"View details","within":{"role":"table","name":"Activity"},"nth":0}},{"click":{"role":"button","name":"Timeline","within":{"role":"group","name":"Trace detail views"}}},{"expect":{"role":"list","name":"Trace trajectory"}},{"capture":"trace-timeline"},{"click":{"role":"button","name":"Results","within":{"role":"group","name":"Trace detail views"}}},{"press":"Escape"},{"expectHidden":{"role":"dialog","name":"Trace detail"}}]'`. Timeline rows have a label, a bar, and a duration that do not overlap (the `waterfall-overlap` invariant passes). Escape closes the dialog and keeps the loaded rows.
- **Copy JSON.** Copy the trace. Run `control-polyweb run '[{"goto":"/p/{alpha}/activity"},{"click":{"role":"button","name":"View details","within":{"role":"table","name":"Activity"},"nth":0}},{"click":{"role":"button","name":"Copy JSON","within":{"role":"dialog","name":"Trace detail"}}},{"expect":{"role":"button","name":"Copied"}}]'`. The label changes to `Copied`.
- **Error rows.** Record a failing call, then inspect it. Run `control-polyweb run '[{"mock":{"apply":"all-providers-down"}},{"goto":"/p/{alpha}/playground"},{"fill":{"role":"textbox","name":"Search query","value":"error row {run}"}},{"click":{"role":"button","name":"Search","within":{"testId":"search-composer"}},"allowHttp":["5xx","4xx"]},{"mock":{"clear":"all-providers-down"},"always":true},{"goto":"/p/{alpha}/activity?outcome=error"},{"expect":{"role":"table","name":"Activity"}},{"capture":"error-rows"},{"click":{"role":"button","name":"View details","within":{"role":"table","name":"Activity"},"nth":0}},{"expect":{"role":"dialog","name":"Trace detail"}},{"capture":"error-detail"}]'`. The newest row has the error status, and the detail shows the failure reason in words, without a raw exception name.
- **Refresh.** Reload the list. Run `control-polyweb run '[{"goto":"/p/{alpha}/activity"},{"click":{"role":"button","name":"Refresh"}},{"expect":{"role":"table","name":"Activity"}}]'`. The list reloads without duplicate POSTs or console errors.

## Gotchas

- Filters live only in the URL. `{"goto":".../activity"}` after a filtered run resets them, and `expectUrl` must include the exact query order the UI writes (`operation` before `outcome`).
- The `Operation` and `Outcome` controls are `group`s of toggle buttons (`aria-pressed`), not tabs. `Search` and `Fetch` also exist elsewhere on the page, so scope them `within` the group.
- `Show provider responses for <time>` exists only on fan-out rows (`All providers`). Run the Playground **All providers** recipe first, or the step fails.
- A brand-new trace can take a moment to appear. Choose `Refresh` or re-`goto` instead of a fixed sleep.
- The mock outage leaves provider health state behind (see the Playground gotchas). Clear the scenario before you drive other features.
- The member `user1@example.com` has `traces` permission in Alpha and Beta. A user without it gets no `Activity` link, and the direct URL redirects to the overview.
- The dialog is a Base UI modal without `aria-modal="true"`. The invariants treat any visible `role="dialog"` as the active layer and skip controls behind it.
