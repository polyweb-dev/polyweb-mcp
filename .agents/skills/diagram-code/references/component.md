# Component: parts and dependencies

Use for "what are the pieces and how do they connect" and PR or refactor overviews. For types
with members use [class.md](class.md); for tables with keys use [er.md](er.md).

- **Nodes:** `kind: service` (module/subsystem), `store` (DB, cache, file, table),
  `external` (third party), `abstraction` (interface/port; list implementations in
  `children`). 4–10 nodes. Name what the part is responsible for, not its file name.
- **Code grounding (required):** every code-backed node (all kinds except `external`) MUST
  have a real `code_ref` naming a file or symbol, never a folder (for a package, point at its
  entry file such as `f:src/app/services/execution.py`). Every key dependency/data/async edge
  between code-backed nodes MUST have a `code_ref` pointing to the import, client call,
  endpoint, or repository/publisher code.
- **Layers:** set `layer` on every node to show tiers, top = callers, bottom = core/data
  (e.g. "API", "Domain", "Storage"). 2–4 layers, listed top tier first.
- **Edges** point from user to used. `kind: dependency` (imports/uses), `data` (reads or
  writes data), `async` (events/queues). Label with what crosses ("orders", "auth token").
- **PR or refactor / what-if:** draw the result and mark parts with `change: added | modified |
  removed | moved`. For a before/after, put the new design in `what_if_scenarios`, preserving
  base node `id`s and `layer`s for unchanged, `modified`, and `removed` items and marking
  `change` on **both nodes and edges** so it reads like a PR git diff.
- To show the real files and real import arrows, use the real graph instead
  ([real-graph.md](real-graph.md)). Use `component` when a concept spans several files.

```json
{"kind": "component", "title": "Billing parts",
 "nodes": [
  {"id": "api", "label": "Billing API", "kind": "service", "layer": "API",
   "code_ref": "f:src/billing/routes.py"},
  {"id": "gateway", "label": "Payment port", "kind": "abstraction", "layer": "Domain",
   "children": ["StripeGateway", "FakeGateway"], "code_ref": "s:src/billing/gateway.py::PaymentGateway"},
  {"id": "ledger", "label": "Ledger", "kind": "service", "layer": "Domain",
   "code_ref": "f:src/billing/ledger.py"},
  {"id": "db", "label": "Invoices table", "kind": "store", "layer": "Storage",
   "code_ref": "s:src/billing/models.py::Invoice"}],
 "edges": [
  {"id": "d1", "source": "api", "target": "gateway", "label": "charge", "kind": "dependency",
   "code_ref": "s:src/billing/routes.py::charge_invoice"},
  {"id": "d2", "source": "api", "target": "ledger", "label": "record", "kind": "dependency",
   "code_ref": "s:src/billing/ledger.py::record_charge"},
  {"id": "d3", "source": "ledger", "target": "db", "label": "writes invoices", "kind": "data",
   "code_ref": "s:src/billing/ledger.py::save_invoice"}]}
```
