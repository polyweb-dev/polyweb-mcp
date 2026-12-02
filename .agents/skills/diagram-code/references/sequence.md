# Sequence: who calls whom, in order

Use for request/response chains, handshakes (OAuth, payments), polling, retries.

- **Nodes = participants**, left to right in the order you list them. Put the initiator
  first (`kind: actor`), then the parts it talks to in the order they are first reached.
  3–6 participants. `kind`: `actor`, `service`, `store`, `external`. No `layer`: columns
  already show who is who.
- **Edges = messages.** Set `order` 1, 2, 3… on every edge. `kind`: `sync` (call that waits),
  `async` (fire and forget, events), `return` (the answer; draw only answers that matter).
- **Conditions:** `guard: "[token expired]"` on the message that only happens then.
- **Loops/polling:** draw one round, then say "repeats every 5 s until approved" in its `detail`.
- 6–14 messages. More → split into two diagrams (e.g. "Login" and "Refresh").
- `replay_steps`: one step per phase (2–4 messages each), not one per message.

```json
{"kind": "sequence", "title": "Device login",
 "nodes": [
  {"id": "user", "label": "User", "kind": "actor"},
  {"id": "cli", "label": "CLI", "kind": "service", "code_ref": "f:src/cli/login.py"},
  {"id": "idp", "label": "Identity provider", "kind": "external"}],
 "edges": [
  {"id": "m1", "source": "user", "target": "cli", "label": "run login", "order": 1},
  {"id": "m2", "source": "cli", "target": "idp", "label": "request device code", "order": 2},
  {"id": "m3", "source": "idp", "target": "cli", "label": "code + URL", "kind": "return", "order": 3},
  {"id": "m4", "source": "cli", "target": "idp", "label": "poll for token", "order": 4,
   "guard": "[until approved]"}],
 "replay_steps": [
  {"title": "Start", "narrative": "The CLI asks for a device code.", "active_nodes": ["user", "cli", "idp"], "active_edges": ["m1", "m2", "m3"]},
  {"title": "Wait", "narrative": "The CLI polls until the user approves.", "active_nodes": ["cli", "idp"], "active_edges": ["m4"]}]}
```
