# Providers, vault and pools

A project's Providers page shows which providers serve Search and Fetch for that project, in dispatch order, and the pool that gives the project access to each one. The system Providers page is the installation catalog: global on/off and per-operation routing, the failure policy, and a connection test per provider. Keys and pools is where a user stores provider keys in the encrypted vault and creates pools from them for projects. Pools carry rate and budget limits and are assigned or copied to projects. Parallel keys can connect through OAuth.

## Sub-features

- `prov-order` lists `Search provider order` and `Fetch provider order` tables under tabs `Search N` and `Fetch N` (`?operation=`).
- `prov-order-change` reorders providers or changes `Order by`, with `Undo`.
- `prov-operation-toggle` turns a provider on for an operation (`Use <Provider> for Search|Fetch`).
- `prov-capacity` adds capacity for a provider without a pool (`Add capacity`, `Add capacity for <Provider>`, section `Without capacity`).
- `prov-owner` shows the provider owner line and lets an admin claim provider ownership.
- `sys-catalog` lists the provider catalog with `<Provider> global routing` and `<Provider> <operation> routing` controls.
- `sys-failover` sets the `When a provider fails` policy (`Fallback`, `Decrease max attempts` / `Increase max attempts`).
- `sys-test` tests one provider (`<Provider> test connection` → dialog `Test <Provider>` → `Test`).
- `vault-keys` lists the user's keys with `Pools of <label>` disclosure and `Actions for <label>` (Create pool, Rotate key, Edit key, Connect or Disconnect, Delete key).
- `vault-add-key` adds a key (`Add key` → dialog `Add key`).
- `vault-pools` manages pools (`Actions for <pool>`: Edit pool, Copy to another project, Assign to project or Remove from project, Delete pool), with the `Budget used for <pool>` meter.
- `vault-bulk` covers `Bulk create pools` and `Create keyless defaults`.
- `vault-oauth` connects a Parallel OAuth key (`Connect Parallel`).

## How to get to it (user POV)

- Choose `Providers` in the `Project` navigation, or open `/p/:id/providers`.
- Choose `Providers` in the `System` group of the `Primary` navigation, or open `/system/providers`.
- Choose `Keys and pools` in the `Primary` navigation, or open `/account/keys`.
- With no provider in the order, the empty state reads `No provider serves Search yet` and has no `Change pools` link.
- Open a legacy path: `/settings` and `/providers` go to `/system/providers`; `/system/keys`, `/system/credentials`, `/system/capacity`, and `?tab=keys` go to `/account/keys`; `/routing` and `/p/:id/settings?tab=keys` go to the project Providers page.

## Driving it with control-polyweb

Preconditions:

- `control-polyweb doctor` reports `doctor: healthy`.
- The vault of `admin1@example.com` holds the seeded keys `dev-<provider>` with their Alpha pools, and the Beta keyless pools `dev-keenable-keyless` and `dev-tavily-keyless`.
- No fault scenario is applied (a connection test against a downed provider fails by design).

- **Project order.** Open the project page. Run `control-polyweb run '[{"goto":"/p/{alpha}/providers"},{"expect":{"role":"heading","name":"Providers"}},{"expect":{"role":"table","name":"Search provider order"}},{"capture":"order-search"}]'`. Rows list Alpha's search providers top to bottom with their pool, and the text reads `Calls use providers from top to bottom. Providers that are down are skipped, and degraded ones move later`.
- **Fetch tab.** Switch operation. Run `control-polyweb run '[{"goto":"/p/{alpha}/providers"},{"click":{"role":"tab","name":"/^Fetch/","within":{"role":"tablist","name":"Provider order operations"}}},{"expectUrl":"/p/{alpha}/providers?operation=fetch"},{"expect":{"role":"table","name":"Fetch provider order"}},{"capture":"order-fetch"}]'`. The fetch table replaces the search table, and the URL carries `operation=fetch`.
- **Order by.** Inspect the strategy control. Run `control-polyweb run '[{"goto":"/p/{alpha}/providers"},{"click":{"role":"combobox","name":"Order by"}},{"expect":{"role":"listbox"}},{"capture":"order-by"},{"press":"Escape"}]'`. The listbox shows the ordering strategies. Changing one persists, so restore it with `Undo` in the same run and confirm with a fresh `goto`.
- **Member view.** Open the page as the member. Run `control-polyweb visit '/p/{alpha}/providers' --auth member`. The tables render read-only, without `Use … for …` switches.
- **System catalog.** Open the catalog. Run `control-polyweb run '[{"goto":"/system/providers"},{"expect":{"role":"heading","name":"Providers"}},{"expect":{"role":"button","name":"Tavily test connection"}},{"expect":{"text":"When a provider fails"}},{"capture":"system-providers"}]'`. Each provider row has routing controls and a test button, and the failure policy section is visible.
- **Connection test.** Test Tavily against the mock. Run `control-polyweb run '[{"goto":"/system/providers"},{"click":{"role":"button","name":"Tavily test connection"}},{"expect":{"role":"dialog","name":"/Test Tavily/"}},{"click":{"role":"button","name":"Test","within":{"role":"dialog","name":"/Test Tavily/"}}},{"expect":{"role":"button","name":"Test","within":{"role":"dialog","name":"/Test Tavily/"},"enabled":true},"timeout":20000},{"capture":"provider-test"},{"press":"Escape"}]'`. The dialog shows the test result after `Testing...` returns to `Test`.
- **Keys and pools.** Open the vault and expand one key. Run `control-polyweb run '[{"goto":"/account/keys"},{"expect":{"role":"heading","name":"Keys and pools"}},{"click":{"role":"button","name":"Pools of dev-tavily"}},{"expect":{"role":"button","name":"Pools of dev-tavily","expanded":true}},{"expect":{"role":"progressbar","name":"Budget used for Alpha - Shared team","nth":0}},{"capture":"keys-pools"}]'`. The `dev-tavily` row expands to its `Alpha - Shared team` pool with a budget meter.
- **Key actions.** Open the key menu. Run `control-polyweb run '[{"goto":"/account/keys"},{"click":{"role":"button","name":"Actions for dev-tavily"}},{"expect":{"role":"button","name":"Create pool"}},{"expect":{"role":"button","name":"Rotate key"}},{"expect":{"role":"button","name":"Delete key"}},{"capture":"key-menu"},{"press":"Escape"}]'`. The actions open an unnamed popover `dialog` (`aria-haspopup="dialog"`, not a `menu`) with the buttons Create pool, Rotate key, Edit key, and Delete key. A keyless key (`dev-tavily-keyless`) has no `Rotate key`.
- **Add key dialog.** Open it and close it without saving. Run `control-polyweb run '[{"goto":"/account/keys"},{"click":{"role":"button","name":"Add key","nth":0}},{"expect":{"role":"dialog","name":"Add key"}},{"capture":"add-key"},{"press":"Escape"},{"expectHidden":{"role":"dialog","name":"Add key"}}]'`. The dialog asks for the provider, the label, and the `API key`. Nothing is saved.
- **Bulk dialogs.** Open and close the two bulk flows. Run `control-polyweb run '[{"goto":"/account/keys"},{"click":{"role":"button","name":"Bulk create pools"}},{"expect":{"role":"dialog","name":"Bulk create pools"}},{"capture":"bulk-pools"},{"press":"Escape"},{"click":{"role":"button","name":"Create keyless defaults"}},{"expect":{"role":"dialog","name":"Keyless defaults"}},{"capture":"keyless-defaults"},{"press":"Escape"}]'`. Both dialogs open and close cleanly.
- **Legacy key paths.** Run `control-polyweb run '[{"goto":"/system/capacity"},{"expectUrl":"/account/keys"},{"goto":"/settings?tab=credentials"},{"expectUrl":"/account/keys"}]'`. Both land on Keys and pools.

## Gotchas

- Two links are named `Providers`: the system one in `navigation "Primary"` and the project one in `navigation "Project"`. Always scope them with `within`.
- The tab names include the provider count (`Search 7`, `Fetch 3`). Match them with `"/^Fetch/"`.
- The provider-order table is at least 1080 px wide inside a horizontally scrollable panel. At `1024x768` the panel scrolls by design, and the document must not overflow.
- `Order by`, switches, drag-reorder, `Add capacity`, and pool edits persist in the mock-dev DB. Use `Undo` or the reverse action in the same run, and prove the restore with a fresh `goto`.
- `Test` calls the mock provider and spends mock credits. Under `<provider>-down` or `credits-exhausted`, a failed test is the expected result.
- Vault keys are per user. Only system admins and admins of an active project get `vault.manage`. `user1@example.com` is only a member, so the `Keys and pools` link is hidden and `/account/keys` redirects away.
- `vault-oauth` is unreachable with the default seed. The seeded Parallel credential uses `api_key`, so no key offers `Connect`. To verify it, add a Parallel OAuth key in `Add key`, choose `Connect`, then approve the shown user code with `scripts/linux/stack.sh dev cli parallel oauth approve <CODE>`. Report it as `verified-unreachable` otherwise.
- `Delete key` also deletes that key's pools in every project. Never run it on a `dev-*` key, because that breaks the Playground recipes until `down -v`.
