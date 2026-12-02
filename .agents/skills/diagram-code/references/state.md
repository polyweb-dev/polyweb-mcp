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
- `code_ref`: the status enum goes on the first state only; transitions carry the function
  that performs them. Never repeat one ref on every node.
- A self-transition (retry, refresh) is an edge whose `source` equals its `target`.
- Do not add the actors or services that cause transitions. That is a `sequence`.
- `replay_steps`: walk the happy path, then one step for the main failure path.

```json
{"kind": "state", "title": "Grant lifecycle",
 "nodes": [
  {"id": "pending", "label": "pending", "kind": "state", "summary": "Initial state."},
  {"id": "active", "label": "active", "kind": "state", "code_ref": "s:src/grants.py::Grant"},
  {"id": "revoked", "label": "revoked", "kind": "state", "summary": "Final state."}],
 "edges": [
  {"id": "t1", "source": "pending", "target": "active", "label": "approve",
   "guard": "[generation matches]"},
  {"id": "t2", "source": "active", "target": "active", "label": "refresh"},
  {"id": "t3", "source": "active", "target": "revoked", "label": "revoke"}]}
```
