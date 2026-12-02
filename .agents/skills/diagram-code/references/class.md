# Class: types, members, inheritance and ownership

Use for "which types exist, what inherits or owns what": domain models, interfaces and their
implementations, a refactor of types. Not for tables (use [er.md](er.md)).

- **Nodes = classes.** Leave `kind` out (it is stored as `class`). `label` = the class name as
  the code writes it. 3–8 classes. Do not set `layer`: parents are drawn above children.
- **`stereotype`** (optional): `interface`, `abstract`, `enum`, `dataclass`… Write it without
  `«»`. For an `enum`, list the literals in `attributes` as names only (`"PENDING"`).
- **Members** go in `attributes` (fields) and `methods` (functions), never in `label` or
  `summary`. Each is a string `"<vis> name: type"` or `"<vis> name(args): ReturnType"`.
  `<vis>` is optional: `+` public, `-` private, `#` protected, `~` package.
  Examples: `"- token: str"`, `"+ charge(amount: Money): Receipt"`, `"PENDING"`.
- Object form when you need more: `{"name": "charge(amount: Money)", "type": "Receipt",
  "visibility": "+", "static": true, "abstract": true, "code_ref": "s:<path>::Cls.charge"}`.
- **At most 8 members per compartment.** Pick the ones that answer the question; put the rest
  in `detail`. Skip dunders, getters and private helpers.
- **Edges** (`kind` is required, it decides the arrow end):
  - `inherits` (subclass) and `implements` (realizes an interface): `source` = child,
    `target` = parent. The triangle is drawn at the parent.
  - `composition` (owns, part dies with it) and `aggregation` (holds, part lives on):
    `source` = whole, `target` = part. The diamond is drawn at the whole.
  - `dependency` (uses, imports): `source` uses `target`.
  - `association` (knows / references): label it with a verb ("paid with").
  - Child → parent, whole → part. Never the other way round.
  - Draw only relations the code has (a field, a base class, a call). Two types that are
    merely similar get no edge: that is two questions, so draw two diagrams.
- **Multiplicity** (optional): `source_card` / `target_card` as text: `1`, `0..1`, `*`, `1..*`.
- **What-if:** put `change: added|modified|removed|moved` on a member object, a class or an edge.
  Example member: `{"name": "refund(r: Receipt)", "type": "None", "change": "added"}`.

```json
{"kind": "class", "title": "Payment types",
 "nodes": [
  {"id": "payment", "label": "PaymentMethod", "stereotype": "interface",
   "methods": ["+ charge(amount: Money): Receipt"], "code_ref": "s:src/billing/payment.py::PaymentMethod"},
  {"id": "card", "label": "CardPayment", "attributes": ["- token: str", "- last4: str"],
   "methods": ["+ charge(amount: Money): Receipt"]},
  {"id": "order", "label": "Order", "attributes": ["+ id: int", "+ total: Money"]},
  {"id": "line", "label": "LineItem", "attributes": ["+ sku: str", "+ qty: int"]}],
 "edges": [
  {"id": "i1", "source": "card", "target": "payment", "kind": "implements"},
  {"id": "c1", "source": "order", "target": "line", "kind": "composition", "target_card": "1..*"},
  {"id": "a1", "source": "order", "target": "payment", "kind": "association", "label": "paid with",
   "source_card": "*", "target_card": "1"}]}
```
