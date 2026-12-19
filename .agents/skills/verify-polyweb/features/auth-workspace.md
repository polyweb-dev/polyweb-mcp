# Auth and workspace

A visitor signs in or creates an account, then lands in a protected workspace. The workspace lists the projects the user belongs to, remembers the last project, redirects the former global paths to their new pages, and hides or rejects every page that the user's permissions do not open.

## Sub-features

- `auth-login` signs in with email and password on `/login` and returns to the requested page.
- `auth-login-error` shows `The email address or the password is not correct.` for wrong credentials (API `400 LOGIN_BAD_CREDENTIALS`, mapped in `polyweb-ui/src/domains/auth/model/authErrorText.ts`). `Sign-in failed. Check your email address and password.` is only the fallback for an unmapped failure.
- `auth-register` shows the `Create an account` form on `/register`.
- `auth-protected-redirect` sends an anonymous visitor on a protected path to `/login?returnTo=<path>`.
- `workspace-entry` resolves `/` and unknown paths to the last valid project, else to `/projects`.
- `workspace-projects` lists the user's projects in table `Projects` and opens one.
- `workspace-project-create` creates a project from the `Create project` form (system admins only).
- `workspace-project-switch` switches projects from the sidebar project selector and keeps the current section.
- `workspace-account` shows the account on `/account` and in the `Open user menu` popover with `Sign out`.
- `workspace-legacy-redirects` redirects `/settings`, `/providers`, `/usage`, `/system/cache`, `/system/credentials`, `/system/capacity`, `/system/keys`, `/system/accounts`, `/admin/users`, `/playground`, `/activity`, `/routing`, `/system/routing`, and the `?tab=keys|credentials` variants.
- `workspace-permission-gates` hides the navigation links that the user cannot open and redirects direct URLs to them.

## How to get to it (user POV)

- Open any dashboard URL while signed out, or open `/login`.
- Choose `Create an account` under the Sign in form, or open `/register`.
- Choose `Projects` in the `Primary` navigation, or open `/projects`.
- Choose the project selector at the top of the sidebar (`Select project (current: <name>)`), then a project or `All projects`.
- Choose `Open user menu` at the foot of the sidebar, then `Account` or `Sign out`. Or choose `Account` in the `Primary` navigation.
- Open a bookmarked legacy path such as `/settings` or `/playground`.

## Driving it with control-polyweb

Preconditions:

- `control-polyweb doctor` reports `doctor: healthy`.
- `admin1@example.com` and `user1@example.com` exist with the seed password, and the login rate limit has not tripped (no `429` from `/auth/jwt/login` in a recent report).
- No project named `Verify {run}` exists (`{run}` is unique per invocation).

- **Login page.** Open `/login` signed out. Run `control-polyweb run '[{"goto":"/login"},{"expect":{"role":"heading","name":"Sign in"}},{"expect":{"label":"Email"}},{"capture":"login"}]' --auth none`. The heading `Sign in`, the `Email` and `Password` fields, and the `Sign in` button are visible. `401` responses from `/auth/jwt/refresh` are allowed for `--auth none`.
- **Wrong credentials.** Submit an unknown account. Run `control-polyweb run '[{"goto":"/login"},{"fill":{"label":"Email","value":"nobody@example.com"}},{"fill":{"label":"Password","value":"not-the-password"}},{"click":{"role":"button","name":"Sign in"},"allowHttp":[{"status":400,"url":"/auth/jwt/login"}]},{"expect":{"role":"alert","hasText":"The email address or the password is not correct."}},{"capture":"login-failed"}]' --auth none`. An alert reads `The email address or the password is not correct.` and the URL stays `/login`.
- **Successful login.** Sign in as the admin through the form. Run `control-polyweb visit /projects --auth admin`. The report shows the `Projects` heading. A fresh session is created through the `Sign in` form and cached in `/tmp/polyweb-verify-state/<VITE_PORT>/admin.storage.json`.
- **Register form.** Open the registration page from the login link. Run `control-polyweb run '[{"goto":"/login"},{"click":{"role":"link","name":"Create an account"}},{"expectUrl":"/register"},{"expect":{"role":"heading","name":"Create an account"}},{"expect":{"label":"Confirm password"}},{"capture":"register"}]' --auth none`. The form shows `Email`, `Username`, `First name`, `Last name`, `Password`, and `Confirm password`.
- **Protected redirect.** Open a protected page signed out. Run `control-polyweb run '[{"goto":"/account/keys"},{"expectUrl":"^/login\\?returnTo="},{"capture":"redirected"}]' --auth none`. The URL becomes `/login?returnTo=%2Faccount%2Fkeys` and the `Sign in` heading is visible.
- **Projects list.** Open the list. Run `control-polyweb run '[{"goto":"/projects"},{"expect":{"role":"table","name":"Projects"}},{"expect":{"role":"link","name":"Alpha - Shared team","within":{"role":"table","name":"Projects"}}},{"expect":{"role":"form","name":"Create project"}},{"capture":"projects"}]'`. Table `Projects` lists `Alpha - Shared team` (slug `alpha`) and every other project the admin belongs to, and the `Create project` form is visible.
- **Open a project.** Choose Alpha in the table. Run `control-polyweb run '[{"goto":"/projects"},{"click":{"role":"link","name":"Alpha - Shared team","within":{"role":"table","name":"Projects"}}},{"expectUrl":"/p/{alpha}"},{"expect":{"role":"heading","name":"Alpha - Shared team"}},{"expect":{"role":"link","name":"Open playground"}},{"capture":"overview"}]'`. The overview heading reads `Alpha - Shared team`, and the `Project` navigation lists Overview through API keys.
- **Switch project.** Use the sidebar selector from a section page. Run `control-polyweb run '[{"goto":"/p/{alpha}/activity"},{"click":{"role":"button","name":"/^Select project/"}},{"click":{"role":"menuitem","name":"/Gamma - Admins only/"}},{"expectUrl":"/p/{gamma}/activity"},{"expect":{"role":"heading","name":"Activity"}},{"capture":"switched"}]'`. The URL keeps the `activity` section under Gamma's id.
- **Workspace entry.** Open `/` after you opened Alpha. Run `control-polyweb run '[{"goto":"/p/{alpha}"},{"goto":"/"},{"expectUrl":"/p/{alpha}"},{"goto":"/no-such-page"},{"expectUrl":"/p/{alpha}"}]'`. Both land on Alpha's overview.
- **Legacy redirects.** Open each former path. Run `control-polyweb run '[{"goto":"/p/{alpha}"},{"goto":"/settings"},{"expectUrl":"/system/providers"},{"goto":"/usage"},{"expectUrl":"/system/quotas"},{"goto":"/system/cache"},{"expectUrl":"/system/storage?migrated=cache"},{"goto":"/system/keys"},{"expectUrl":"/account/keys"},{"goto":"/system/credentials"},{"expectUrl":"/account/keys"},{"goto":"/admin/users"},{"expectUrl":"/projects"},{"goto":"/providers?tab=keys"},{"expectUrl":"/account/keys"},{"goto":"/p/{alpha}/settings?tab=credentials"},{"expectUrl":"/p/{alpha}/providers"},{"goto":"/playground"},{"expectUrl":"/p/{alpha}/playground"},{"goto":"/routing"},{"expectUrl":"/p/{alpha}/providers"}]'`. Every `expectUrl` step passes; the retired `/system/cache` lands on Storage with the `Cache settings moved` notice.
- **Account menu.** Open the popover and close it. Run `control-polyweb run '[{"goto":"/account"},{"expect":{"role":"heading","name":"Account"}},{"click":{"role":"button","name":"Open user menu"}},{"expect":{"role":"button","name":"Sign out"}},{"capture":"account-menu"},{"press":"Escape"},{"expectHidden":{"role":"button","name":"Sign out"}}]'`. The popover shows the `Account` link and the `Sign out` button, and Escape closes it.
- **Create project.** Create a disposable project. Run `control-polyweb run '[{"goto":"/projects"},{"fill":{"label":"Project name","value":"Verify {run}"}},{"click":{"role":"button","name":"Create project"}},{"expect":{"role":"link","name":"Verify {run}","within":{"role":"table","name":"Projects"}},"timeout":15000},{"capture":"project-created"}]'`. A fresh `control-polyweb visit /projects` still lists `Verify <run>`.
- **Member gates.** Drive as the member. Run `control-polyweb run '[{"goto":"/p/{alpha}"},{"expect":{"role":"link","name":"Members","within":{"role":"navigation","name":"Project"}}},{"expectHidden":{"role":"link","name":"API keys","within":{"role":"navigation","name":"Project"}}},{"expectHidden":{"role":"link","name":"Quotas","within":{"role":"navigation","name":"Primary"}}},{"capture":"member-nav"},{"goto":"/p/{alpha}/api-keys"},{"expectUrl":"/p/{alpha}"},{"goto":"/system/quotas"},{"expectNotUrl":"/system/quotas"},{"goto":"/account/keys"},{"expectNotUrl":"/account/keys"}]' --auth member`. The member never reaches API keys, Quotas, or Keys and pools, and the `Primary` navigation shows only `Projects` and `Account`.
- **Sign out.** End the session (run this last, because it invalidates the cached admin state). Run `control-polyweb run '[{"goto":"/account"},{"click":{"role":"button","name":"Open user menu"}},{"click":{"role":"button","name":"Sign out"}},{"expectUrl":"^/login"},{"capture":"signed-out"}]'`. The `Sign in` heading returns. The next run signs in again through the form.

## Gotchas

- Vite may bind only `[::1]`. Use `http://localhost:<VITE_PORT>`. `127.0.0.1` gets `ECONNREFUSED` while the UI is up.
- Login is rate limited per account and peer. Reuse the cached session (the default) and do not loop login recipes. A `429` with `too many authentication attempts` means wait out `Retry-After`.
- The refresh cookie rotates on each session restore. Two `control-polyweb` processes for the same UI port would replay one cookie, so the driver lock refuses the second one. Never copy `*.storage.json` between runs by hand.
- Navigation links that depend on permissions stay hidden until the access descriptor loads. An `expectHidden` passes trivially before then. Assert a positive link (`Members`) first, as the recipes do.
- Forbidden direct URLs redirect without an error page. A system route goes to `/`, then to the last project or `/projects`. A project section goes to that project's overview. Assert the URL, not a message.
- `/` depends on the per-account last project, which every project visit updates. Open the intended project first.
- `admin1@example.com` is not a member of Beta, so `{beta}` resolves only if the admin's Projects table lists it. Use `--auth member` (or a Beta admin) for Beta recipes.
- Projects cannot be deleted from the UI. `Verify <run>` projects stay until `scripts/linux/stack.sh dev down -v`.
- `Sign out` revokes the cached admin session. Run it last, or expect the next run to sign in again (one more login toward the rate limit).
- The register form is shown but not submitted by the recipes. A submit creates a real account in the dev DB.
