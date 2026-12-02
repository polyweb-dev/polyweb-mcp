# Flow: steps, branches, failure paths

Use for "what happens when…", feature logic, validation, retry and error handling.

- **Nodes:** `kind: step` for actions, `decision` for a yes/no question (label it as a
  question: "Quota left?"), `store` for where data lands, `external` for outside systems.
  4–8 nodes; one entry node.
- **Edges:** `kind: sync` for "then". From a `decision`, use `kind: branch` with
  `label: "yes"` / `"no"` (or the condition). Failure paths go to one shared error node,
  not one per step.
- **Order:** list nodes in reading order, entry first. Keep back edges (retries) to one or two.
- **Swimlanes (optional):** set `layer` on EVERY node (e.g. "Client", "Server", "DB") when
  who-does-what matters. Use 2–4 lanes. Either all nodes have a layer or none do.
- Sub-steps belong in `children` of one `abstraction` node, not as more boxes.
- **Two modes, two diagrams.** If the paths split into separate modes (e.g. "single route"
  vs "fan-out") that each have their own branches, draw the mode you were asked about, or
  draw each mode as its own diagram. Do not merge them into one 12-box chart.
- Put the "why" of a branch in the decision's `detail`, not in edge labels.

```json
{"kind": "flow", "title": "Charge card",
 "nodes": [
  {"id": "start", "label": "Receive order", "kind": "step"},
  {"id": "valid", "label": "Card valid?", "kind": "decision"},
  {"id": "charge", "label": "Charge card", "kind": "external", "code_ref": "s:src/pay.py::charge"},
  {"id": "save", "label": "Save receipt", "kind": "store"},
  {"id": "fail", "label": "Reject order", "kind": "step", "detail": "Risk: no retry on timeout."}],
 "edges": [
  {"id": "e1", "source": "start", "target": "valid", "label": "validate"},
  {"id": "e2", "source": "valid", "target": "charge", "label": "yes", "kind": "branch"},
  {"id": "e3", "source": "valid", "target": "fail", "label": "no", "kind": "branch"},
  {"id": "e4", "source": "charge", "target": "save", "label": "on success"}]}
```
