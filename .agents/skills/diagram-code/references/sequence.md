# Sequence: who calls whom, in order

Use for request/response chains, handshakes (OAuth, payments), polling, retries.

- **Nodes = participants**, left to right in the order you list them. Put the initiator
  first (`kind: actor`), then the parts it talks to in the order they are first reached.
  3–6 participants. `kind`: `actor`, `service`, `store`, `external`. No `layer`: columns
  already show who is who.
- **Edges = messages.** Set `order` 1, 2, 3… on every edge. `kind`: `sync` (call that waits),
  `async` (fire and forget, events), `return` (the answer; draw only answers that matter).
- **Code grounding (required):** every code-backed participant (`service`, `store` — everything
  except `actor` and `external`) MUST have a real `code_ref`, and every key message edge
  involving code MUST have a `code_ref` pointing to the callee/handler/endpoint code:
  - Source service node → orchestrating/caller function or module (e.g., `s:src/cli/login.py::run_login` or `f:src/cli/login.py`).
  - Message edge → the callee/handler function or call site (e.g., `s:src/auth/credentials.py::resolve_credential`).
  - Target service/store node → target module, handler, or store (e.g., `f:src/auth/credentials.py`).
- **Conditions:** `guard: "[token expired]"` on the message that only happens then.
- **Loops/polling:** draw one round, then say "repeats every 5 s until approved" in its `detail`.
- 6–14 messages. More → split into two diagrams (e.g. "Login" and "Refresh").
- `replay_steps`: one step per phase (2–4 messages each), not one per message.
- **What-if:** preserve base participant `id`s for unchanged, `modified`, and `removed`
  participants, and mark `change: added|modified|removed` on **both nodes and message edges**
  so the scenario reads like a PR git diff.

```json
{"kind": "sequence", "title": "Device login",
 "nodes": [
  {"id": "user", "label": "User", "kind": "actor"},
  {"id": "cli", "label": "CLI", "kind": "service", "code_ref": "s:src/cli/login.py::run_login"},
  {"id": "auth", "label": "Credential service", "kind": "service", "code_ref": "f:src/auth/credentials.py"},
  {"id": "idp", "label": "Identity provider", "kind": "external"}],
 "edges": [
  {"id": "m1", "source": "user", "target": "cli", "label": "run login", "order": 1,
   "code_ref": "s:src/cli/login.py::run_login"},
  {"id": "m2", "source": "cli", "target": "auth", "label": "resolve credential", "order": 2,
   "code_ref": "s:src/auth/credentials.py::resolve_credential"},
  {"id": "m3", "source": "auth", "target": "idp", "label": "request device code", "order": 3,
   "code_ref": "s:src/auth/credentials.py::request_device_code"},
  {"id": "m4", "source": "idp", "target": "auth", "label": "code + URL", "kind": "return", "order": 4},
  {"id": "m5", "source": "auth", "target": "idp", "label": "poll for token", "order": 5,
   "guard": "[until approved]", "code_ref": "s:src/auth/credentials.py::poll_token"}],
 "replay_steps": [
  {"title": "Start", "narrative": "The CLI asks the credential service for a device code.", "active_nodes": ["user", "cli", "auth", "idp"], "active_edges": ["m1", "m2", "m3", "m4"]},
  {"title": "Wait", "narrative": "The credential service polls until the user approves.", "active_nodes": ["auth", "idp"], "active_edges": ["m5"]}]}
```
