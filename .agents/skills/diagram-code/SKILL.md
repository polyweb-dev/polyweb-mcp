---
name: diagram-code
description: Explain how code works as a small conceptual diagram (sequence, flow, state, component, class or ER) or as a spotlight on the real dependency graph. Picks the diagram kind from the question, keeps it to a few nodes, and grounds it in code. Manual use only.
disable-model-invocation: true
---

# Diagram code

A diagram answers ONE question. Pick the kind from the question, draw the fewest boxes that
answer it, then stop.

## 1. Pick the kind

| The user asks… | Kind | Read |
| --- | --- | --- |
| Who calls whom, in what order? (request, handshake, OAuth, retries over time) | `sequence` | [references/sequence.md](references/sequence.md) |
| What are the steps, branches and failure paths of one feature? | `flow` | [references/flow.md](references/flow.md) |
| What states can X be in, and what moves it between them? | `state` | [references/state.md](references/state.md) |
| Which parts exist and what depends on what? (services, stores, ports) | `component` | [references/component.md](references/component.md) |
| Which types exist, what inherits or owns what? | `class` | [references/class.md](references/class.md) |
| What tables and keys, how do rows relate? | `er` | [references/er.md](references/er.md) |
| Which real files/functions, how risky, what breaks if I move this? | real graph | [references/real-graph.md](references/real-graph.md) |

Read ONLY the one reference you picked. Ties: time order matters → `sequence`; a thing with a
lifecycle → `state`; else `flow`. Types with methods → `class`; tables with keys → `er`.

Two questions = two diagrams. Never mix a lifecycle and a call order in one.

## 2. Rules for every kind

1. **4–8 nodes.** Hard cap 12. A node is one responsibility a reader can hold in their head
   ("Token store", "Refresh token"), never a function name list.
2. **Node labels ≤ 4 words. `summary` = one sentence, ≤ 15 words.** Caveats, edge cases and
   lists of reasons go in `detail` or `children`, which the reader opens on demand.
3. **Edge labels ≤ 5 words**, a verb phrase ("issues code", "polls"). Never list several
   causes on one edge ("denied, expired or revoked" → "flow ends", causes in `detail`).
   Max ~1.5 edges per node; more means you are mixing two questions — split.
   Class and ER boxes carry members or columns, not long labels: the label is the type or
   table name only.
4. **Ground in code.** Put `code_ref` (`f:<repo path>` or `s:<repo path>::<Qualified.name>`)
   only on a node or edge that IS that code. Actors and outside systems get none. Read the
   code first; never invent paths.
5. **Add `replay_steps`** (3–7) when order matters: each step lights `active_nodes` /
   `active_edges` and says in one or two sentences what happens and why.
6. **Risks and alternatives:** put a known risk in the node's `detail`, starting
   "Risk:". Put an alternative design in `what_if_scenarios`, marking changed parts with
   `change: added|modified|removed|moved`. Do not draw two designs in one diagram.

## 3. Workflow

1. Read the code that answers the question (search, then open only what you need). Run
   searches inside the repo you are diagramming, which may not be your current folder.
2. Pick the kind. Read its reference.
3. Write the node list first (ids are short kebab-case). Check: ≤ 8? one question?
4. Add edges, then replay steps.
5. **Check before sending:** nodes ≤ 8 · labels ≤ 4 words · edge labels ≤ 5 words ·
   summaries ≤ 15 words · every edge end is a node id · only fields the reference names ·
   class/er: ≤ 8 members per box, no `layer`.
6. Call `create_diagram` with `workspace_path` = the repo root. If the result says
   `pushed_clients == 0`, open its `url` for the user.
7. Reply with 2–4 sentences: what the diagram shows and the one thing to notice. Do not
   repeat the diagram as text.

To revise, call `create_diagram` again with the same `diagram_id`. Do not create near-duplicates.
