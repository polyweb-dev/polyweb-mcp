# Component: parts and dependencies

Use for "what are the pieces and how do they connect" and PR or refactor overviews. For types
with members use [class.md](class.md); for tables with keys use [er.md](er.md).

- **Nodes:** `kind: service` (module/subsystem), `store` (DB, cache, file, table),
  `external` (third party), `abstraction` (interface/port; list implementations in
  `children`). 4–10 nodes. Name what the part is responsible for, not its file name.
- **`code_ref` must name a file or a symbol, never a folder.** For a node that stands for a
  folder or package, point at its entry file (`f:src/app/services/execution.py`) or leave
  `code_ref` out.
- **Layers:** set `layer` on every node to show tiers, top = callers, bottom = core/data
  (e.g. "API", "Domain", "Storage"). 2–4 layers, listed top tier first.
- **Edges** point from user to used. `kind: dependency` (imports/uses), `data` (reads or
  writes data), `async` (events/queues). Label with what crosses ("orders", "auth token").
- **PR or refactor:** draw the result and mark parts with `change: added | modified |
  removed | moved`. For a before/after, put the new design in `what_if_scenarios`.
- To show the real files and real import arrows, use the real graph instead
  ([real-graph.md](real-graph.md)). Use `component` when a concept spans several files.

```json
{"kind": "component", "title": "Billing parts",
 "nodes": [
  {"id": "api", "label": "Billing API", "kind": "service", "layer": "API"},
  {"id": "gateway", "label": "Payment port", "kind": "abstraction", "layer": "Domain",
   "children": ["StripeGateway", "FakeGateway"]},
  {"id": "ledger", "label": "Ledger", "kind": "service", "layer": "Domain", "change": "added"},
  {"id": "db", "label": "Invoices table", "kind": "store", "layer": "Storage"}],
 "edges": [
  {"id": "d1", "source": "api", "target": "gateway", "label": "charge", "kind": "dependency"},
  {"id": "d2", "source": "api", "target": "ledger", "label": "record", "kind": "dependency"},
  {"id": "d3", "source": "ledger", "target": "db", "label": "writes invoices", "kind": "data"}]}
```
