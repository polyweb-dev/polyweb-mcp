# State: a lifecycle

Use when one thing (job, grant, order, connection) changes status over time.

- **Nodes = states**, all `kind: state`. Label with the status as the code names it
  ("pending", "active", "revoked"). List the initial state first and put "Initial state." in
  its `summary`; put "Final state." on terminal ones. 3–8 states.
- **Edges = transitions.** `label` = the event that causes it ("approve", "expires").
  Conditions go in `guard: "[generation matches]"`. Side effects go in the edge `detail`
  ("writes token, bumps generation").
- Several events with the same source and target → ONE edge with a short umbrella label
  ("flow ends") and the events listed in its `detail`.
- Edge `kind`: leave the default (`sync`). Do not use `branch` in a state diagram.
- **Code grounding (required):** every state node MUST have a real `code_ref` pointing to
  that state's enum member, status class, or handler (`s:src/grants.py::GrantStatus.PENDING`
  or `s:src/grants.py::GrantStatus`), and every transition edge MUST carry a `code_ref`
  pointing to the function or method that performs that transition
  (`s:src/grants.py::approve_grant`).
- A self-transition (retry, refresh) is an edge whose `source` equals its `target`.
- Do not add the actors or services that cause transitions. That is a `sequence`.
- `replay_steps`: walk the happy path, then one step for the main failure path.
- **What-if:** preserve base state `id`s for unchanged, `modified`, and `removed` states, and
  mark `change: added|modified|removed` on **both states and transition edges** so the
  scenario reads like a PR git diff.

```json
{"kind": "state", "title": "Grant lifecycle",
 "nodes": [
  {"id": "pending", "label": "pending", "kind": "state", "summary": "Initial state.",
   "code_ref": "s:src/grants.py::GrantStatus.PENDING"},
  {"id": "active", "label": "active", "kind": "state",
   "code_ref": "s:src/grants.py::GrantStatus.ACTIVE"},
  {"id": "revoked", "label": "revoked", "kind": "state", "summary": "Final state.",
   "code_ref": "s:src/grants.py::GrantStatus.REVOKED"}],
 "edges": [
  {"id": "t1", "source": "pending", "target": "active", "label": "approve",
   "guard": "[generation matches]", "code_ref": "s:src/grants.py::approve_grant"},
  {"id": "t2", "source": "active", "target": "active", "label": "refresh",
   "code_ref": "s:src/grants.py::refresh_grant"},
  {"id": "t3", "source": "active", "target": "revoked", "label": "revoke",
   "code_ref": "s:src/grants.py::revoke_grant"}]}
```
