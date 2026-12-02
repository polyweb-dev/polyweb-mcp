# Real graph: actual files, metrics, what-if moves

Use when the answer is about real modules: where code lives, what depends on it, what is risky
(CRAP, coverage, cycles, wrong-way arrows), or what a refactor would break. You do not
author boxes: these tools show the indexed code graph live on the canvas.

**"What breaks if we move / split / extract X?" always gets a `create_proposal`.** Do not
answer it only in prose: the proposal shows the moved cards and counts the red arrows.

- **Find keys:** `search(workspace_path, q="charge")` returns `f:<path>` / `s:<path>::<name>` keys.
- **Find risk:** `hotspots(workspace_path)`, then focus the top 3–5.
- **Show the files of a flow:** `focus_view(workspace_path, nodes=[keys], title, narrative,
  annotations={key: "one-line note"}, hops=1)`. 3–8 nodes. `expand=True` adds to the current
  view instead of replacing it.
- **Walk a path in order:** `tour(workspace_path, title, steps=[...])` numbers the nodes.
- **What-if refactor or new feature:** `create_proposal(workspace_path, title, operations)`.
  Ops: `move_module`, `add_module`, `modify_module`, `remove_module`, `add_edge`,
  `remove_edge`, `invert_edge` (see the tool's own description for fields). To move a file
  to another layer: one `move_module` with `target_level`. To extract a
  file into a new package: `add_module` for the new path, `add_edge`s that mirror its
  imports (new → dependency) AND its callers (caller → new), `remove_module` for the old
  one. Levels are recomputed, so other modules may show as "moved": that is a knock-on
  effect, mention it, do not treat it as an error. Report the violation change it returns in one
  sentence ("+2 red arrows: routers now import down into …").
- **Order for a risk + refactor question:** `hotspots`/`search` → `focus_view` on the
  files → `create_proposal` for the change → 3–5 sentence answer.
- **Concept plus code:** draw the idea as a `sequence` or `flow` first, then `focus_view` on
  the 3–6 files that implement it.

If `pushed_clients == 0` in any result, open its `url` for the user.
