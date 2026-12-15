# Project admin and API keys

A project's overview summarizes its usage, provider order, recent activity, and setup checklist. Settings controls what the project stores for each call (trace retention and payload detail) and can copy settings from another project. Members shows who belongs to the project and what each person can do. API keys issues, rotates, and revokes the keys that scripts and services use to call search and fetch for the project.

## Sub-features

- `admin-overview` shows the project heading, role and status tags, `Open playground`, the `Usage summary` region, `Provider order`, and `Recent activity`.
- `admin-checklist` shows the project setup checklist while setup is incomplete.
- `admin-settings` edits settings such as the `Delete old traces` switch and the `Days` spinbutton, with the `Unsaved changes` bar (`Discard`, `Save changes`).
- `admin-settings-copy` copies settings from another project (`Copy from another project` → dialog `Copy settings`).
- `admin-members` lists table `Members` with per-member `Actions for <member>` (role, permissions, removal) and the `Add member` form (`Account email`, `Role`).
- `admin-ownership` transfers provider ownership (`Transfer provider ownership`).
- `admin-keys-list` lists table `API keys` with status Active, Expired, or Revoked.
- `admin-keys-issue` issues a key (`Label`, `Scopes`, `Expiration` → `Issue key` → dialog `Your API key is ready` → `Done`).
- `admin-keys-rotate` rotates a key (`Actions for <label>` → `Rotate key`).
- `admin-keys-revoke` revokes a key (`Actions for <label>` → `Revoke key` → dialog `Revoke <label>` → `Revoke key`). The row actions open an unnamed popover `dialog` (`aria-haspopup="dialog"`) holding plain `button "Rotate key"` and `button "Revoke key"`, not a `menu`/`menuitem`.
- `admin-gates` hides `API keys` (and its direct URL) from members without the `tokens` permission, and shows Settings read-only to members without `settings.write`.

## How to get to it (user POV)

- Choose a project in `/projects` or in the sidebar project selector. The overview is the project's `Overview` link.
- Choose `Settings`, `Members`, or `API keys` in the `Project` navigation.
- Open `/p/:id`, `/p/:id/settings`, `/p/:id/members`, or `/p/:id/api-keys` directly.

## Driving it with control-polyweb

Preconditions:

- `control-polyweb doctor` reports `doctor: healthy`.
- The admin is a project admin of Alpha. `user1@example.com` is an Alpha member without `tokens` or `settings.write`.
- No API key labelled `verify-{run}` exists (`{run}` is unique per invocation).

- **Overview.** Open Alpha. Run `control-polyweb run '[{"goto":"/p/{alpha}"},{"expect":{"role":"heading","name":"Alpha - Shared team"}},{"expect":{"role":"region","name":"Usage summary","nth":0}},{"expect":{"text":"Recent activity"}},{"capture":"overview"}]'`. The page shows calls, the provider order (top three plus a `+N more` link), and recent activity rows or `No searches or fetches yet`.
- **Settings draft and discard.** Toggle a setting, then discard it. Run `control-polyweb run '[{"goto":"/p/{alpha}/settings"},{"expect":{"role":"heading","name":"Settings"}},{"capture":"settings-before"},{"click":{"role":"switch","name":"Delete old traces"}},{"expect":{"role":"region","name":"Unsaved changes"}},{"capture":"settings-draft"},{"click":{"role":"button","name":"Discard"}},{"expectHidden":{"role":"region","name":"Unsaved changes"}}]'`. The save bar appears with `Discard` and `Save changes`, and disappears after `Discard`. The switch returns to its old state.
- **Settings save and restore.** Save one change, prove it, then restore it. Run `control-polyweb run '[{"goto":"/p/{alpha}/settings"},{"click":{"role":"switch","name":"Delete old traces"}},{"click":{"role":"button","name":"Save changes"}},{"expectHidden":{"role":"region","name":"Unsaved changes"},"timeout":15000},{"goto":"/p/{alpha}/settings"},{"capture":"settings-saved"},{"click":{"role":"switch","name":"Delete old traces"}},{"click":{"role":"button","name":"Save changes"}},{"expectHidden":{"role":"region","name":"Unsaved changes"},"timeout":15000}]'`. After the fresh `goto`, `settings-saved.aria.yml` shows the flipped switch. The last save restores it.
- **Copy settings dialog.** Open and close it. Run `control-polyweb run '[{"goto":"/p/{alpha}/settings"},{"click":{"role":"button","name":"Copy from another project"}},{"expect":{"role":"dialog","name":"Copy settings"}},{"capture":"copy-settings"},{"press":"Escape"},{"expectHidden":{"role":"dialog","name":"Copy settings"}}]'`. The dialog lists the source projects and a preview. Nothing is applied.
- **Members.** Open the list. Run `control-polyweb run '[{"goto":"/p/{alpha}/members"},{"expect":{"role":"heading","name":"Members"}},{"expect":{"role":"table","name":"Members"}},{"expect":{"text":"user1@example.com","within":{"role":"table","name":"Members"}}},{"expect":{"role":"form","name":"Add member"}},{"capture":"members"}]'`. The table lists `admin1`, `admin2`, `user1`, and `user2` with their roles, and the `Add member` form is visible.
- **Member actions.** Open one member's menu. Run `control-polyweb run '[{"goto":"/p/{alpha}/members"},{"click":{"role":"button","name":"/^Actions for .*user1/","nth":0}},{"capture":"member-menu"},{"press":"Escape"}]'`. The menu offers role and permission changes for `user1@example.com`.
- **Issue, reveal, revoke.** Run the whole key lifecycle. Run `control-polyweb run '[{"goto":"/p/{alpha}/api-keys"},{"expect":{"role":"heading","name":"API keys"}},{"fill":{"label":"Label","value":"verify-{run}"}},{"click":{"role":"button","name":"Issue key"}},{"expect":{"role":"dialog","name":"Your API key is ready"},"timeout":15000},{"capture":{"name":"key-reveal","aria":false,"mask":[{"label":"API key"},{"label":"Claude Code setup"}]}},{"click":{"role":"button","name":"Done"}},{"expect":{"role":"row","name":"/verify-{run}/"}},{"capture":"key-active"},{"click":{"role":"button","name":"Actions for verify-{run}"}},{"click":{"role":"button","name":"Revoke key"}},{"expect":{"role":"dialog","name":"Revoke verify-{run}"}},{"click":{"role":"button","name":"Revoke key","within":{"role":"dialog","name":"Revoke verify-{run}"}}},{"expect":{"text":"Revoked","within":{"role":"row","name":"/verify-{run}/"}}},{"capture":"key-revoked"}]'`. The reveal dialog warns `This key is shown only once.` (the key field and the agent setup are masked in the screenshot). The row shows `Active`, then `Revoked`.
- **Revocation persists.** Reopen the page. Run `control-polyweb visit '/p/{alpha}/api-keys'`. In the `.aria.yml`, every `verify-…` row from earlier runs is `Revoked`.
- **Rotate.** Issue a key, rotate it, and revoke both versions. Run `control-polyweb run '[{"goto":"/p/{alpha}/api-keys"},{"fill":{"label":"Label","value":"rotate-{run}"}},{"click":{"role":"button","name":"Issue key"}},{"click":{"role":"button","name":"Done"}},{"click":{"role":"button","name":"Actions for rotate-{run}"}},{"click":{"role":"button","name":"Rotate key"}},{"expect":{"role":"dialog","name":"/Rotate/"}},{"capture":{"name":"rotate-dialog","aria":false,"mask":[{"label":"API key"},{"label":"Claude Code setup"}]}},{"press":"Escape"}]'`. The rotate dialog opens for `rotate-<run>`. Revoke `rotate-<run>` with the revoke steps above before you finish.
- **Member gates.** Drive as the member. Run `control-polyweb run '[{"goto":"/p/{alpha}/settings"},{"expect":{"role":"heading","name":"Settings"}},{"capture":"member-settings"},{"goto":"/p/{alpha}/api-keys"},{"expectUrl":"/p/{alpha}"}]' --auth member`. Settings renders with the read-only note and no save bar. The API keys URL redirects to the overview.

## Gotchas

- The reveal dialog shows the raw `fs_live_…` key once. Capture it only with `"aria":false` and a `mask` on the `API key` field. `control-polyweb` also redacts `fs_live_…` strings from every ARIA snapshot.
- Revoked keys stay in the table, and the UI cannot delete them. Each run adds one `verify-<run>` row until `scripts/linux/stack.sh dev down -v`.
- `Issue key` keeps every scope checked by default and expiry `90 days`. A run that unchecks every scope gets a validation alert instead of a dialog.
- The `Settings` switch and spinbutton names come from the field labels (`Delete old traces`, `Days`). Other settings fields appear only when the backend reports them. Read `settings-before.aria.yml` before you drive a different field.
- `Save changes` persists for everyone in the project. Restore the value in the same run, and prove the restore with a fresh `goto`.
- A settings conflict (another writer saved first) shows an alert with `Reload settings`. That is expected behavior, not a flake.
- The ConfirmDialog for revoke focuses `Cancel` first, so pressing `Enter` cancels. Click the named `Revoke key` button inside the dialog.
- The member names in `Actions for <member>` come from the display name, else the username, else the email. Match them with a regex on the email.
