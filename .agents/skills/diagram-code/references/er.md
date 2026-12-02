# ER: tables, keys and how rows relate

Use for "what tables and keys exist, how do rows relate": a schema, ORM models, a migration.
Not for classes and their methods (use [class.md](class.md)).

- **Nodes = tables.** Leave `kind` out (it is stored as `entity`). `id` = the table name, and
  `label` = the table name as the schema writes it. 3–8 tables. Do not set `layer`: the "one"
  side is drawn above the "many" side.
- **Columns** go in `columns`, never in `label` or `summary`. Each is a string:
  `"name: type [PK] [FK(<table>.<column>)] [NULL] [UNIQUE]"`.
  Examples: `"id: int PK"`, `"user_id: int FK(users.id)"`, `"email: text UNIQUE"`.
  A `?` after the type means nullable: `"name: text?"`. A column can be `PK FK(...)` at once.
- `FK(<table>...)` must name a node `id` of this diagram. Column names are unique per table.
- Object form when you need more: `{"name": "user_id", "type": "int", "references":
  "users.id", "code_ref": "s:<path>::Order.user_id"}`.
- **Show keys first, then at most 8 other columns.** Put the rest in `detail`.
- **Edges = relationships.** Leave `kind` out. Point from the "one" table to the "many" table.
  `label` is a verb ("places"). Set both ends:
  `source_card` and `target_card` = `one`, `zero_or_one`, `many` or `one_or_many`.
  1:N is `source_card: "one"`, `target_card: "many"`. Never write `"1:N"`.
- **Many-to-many:** draw the junction table with its two FK columns and two 1:N edges.
- **Self-reference** (`manager_id: int FK(employees.id)`): an edge whose `source` equals its
  `target`.
- **What-if:** put `change: added|modified|removed|moved` on a column object, a table or an edge.
  Example column: `{"name": "deleted_at", "type": "timestamp", "nullable": true, "change": "added"}`.

```json
{"kind": "er", "title": "Orders schema",
 "nodes": [
  {"id": "users", "label": "users", "columns": ["id: int PK", "email: text UNIQUE", "name: text?"]},
  {"id": "orders", "label": "orders", "code_ref": "s:src/db/models.py::Order",
   "columns": ["id: int PK", "user_id: int FK(users.id)", "placed_at: timestamp"]},
  {"id": "items", "label": "order_items",
   "columns": ["order_id: int PK FK(orders.id)", "sku: text PK", "qty: int"]}],
 "edges": [
  {"id": "r1", "source": "users", "target": "orders", "label": "places",
   "source_card": "one", "target_card": "many"},
  {"id": "r2", "source": "orders", "target": "items", "label": "contains",
   "source_card": "one", "target_card": "one_or_many"}]}
```
