# 5-Point PR Scoring Rubric

Read this file when reviewing or re-scoring a PR (`R1 -> R2 -> R3`).

## Dimensions

Score every review round explicitly (`1`–`5` per dimension) and track round-over-round deltas so improvements and regressions stay visible:

1. **`Correctness & Edge Cases` (`/5`)** — logic soundness, error paths, concurrency/idempotency, boundary validation, regressions.
2. **`Architecture & Layering` (`/5`)** — respects `.agents/skills/backend-code-structure` / `.agents/skills/frontend-code-structure`, `check_layer_boundaries.py`, `depcruise`, pure core, minimal diff without bolted-on complexity.
3. **`Reuse & Duplication` (`/5`)** — explicitly check Uncle Bob's **Dryer** report (`dry-*.txt` / `scripts/ci/check_dryer_diff.py`), `knip` dead-code hygiene, sibling callers, and reuse of existing `domains/`, `shared/`, and `services/` helpers instead of parallel re-implementations.
4. **`UI & Feature-Map Fidelity` (`/5`, `N/A` for pure backend)** — cross-check directly against `.agents/skills/verify-polyweb/features/*.md` (layout, theme tokens, plain-language copy, keyboard/focus handling, zero leaked backend enum names).
5. **`Verification & Proof` (`/5`)** — failing-before / passing-after proof, no bloated or tautological tests, all required Woodpecker suites from `scripts/ci/check_required_ci.py --list` green on HEAD (or verified via `git patch-id --stable`).

## Score Anchors

| Score | Meaning | Concrete Anchor |
| :--- | :--- | :--- |
| **`5/5`** | Exemplary | Clean edge/error handling, `CRAP <= 15`, simplifies or deletes legacy code, Dryer/`knip`/feature-map spotless, direct before/after proof + all required CI green. |
| **`4/5`** | Merge-ready | Sound logic, fits layering (`CRAP <= 30`, `complexity <= 10`), 0 new Dryer clones `>= 0.85`, matches Polyweb UI/feature map, direct proof + required CI green. |
| **`3/5`** | Passable w/ nits | Works cleanly with only non-blocking polish/minor edge notes; zero layer, Dryer, or feature-map contract violations. |
| **`2/5`** | Request changes | User-reachable bug/race, bolted-on guard/scope creep, new Dryer clone `>= 0.85`, parallel duplicate engine, leaked raw backend enums/jargon, missing before/after proof, or skipped required CI. |
| **`1/5`** | Hard block | Broken intent, crash, data/secret/PII leak, unapproved UX paradigm shift, layer/CRAP violation, `ui-bombadil` break, or weakened test assertions. |

## Merge Bar & Escalation Rules

- **Integer scores only (never round up):** Every dimension, **Engineering**, and **Overall** score must be an integer `1/5`, `2/5`, `3/5`, `4/5`, or `5/5` — always **truncate (`floor`)**, never round up.
  - **`Engineering`:** `floor(mean of non-CI dimensions)`.
  - **`Overall`:** `floor(mean of applicable dimensions)`, further capped via `min`:
    - If **any** dimension is `1/5` (hard block) → cap `Overall` at **`1/5`**.
    - If any **code blocker** or non-CI dimension is `2/5` → cap `Overall` at **`2/5`**.
    - If **CI-blocked only** (`0` code blockers, missing required CI) → cap `Overall` at **`3/5`**.
- **Prominent H1 heading:** Put `# Overall: <N>/5` as a Markdown `#` heading right at the top of the scorecard so the score stands out immediately in GitHub PR reviews.
- **Merge bar:** **`Overall >= 4/5`**, **no dimension `< 3/5`** (a `1/5` or `2/5` in *any* single dimension blocks merge), and **zero open blockers**.
- **Scorecard clarity:** Report integer **Engineering** score separately from **CI Gate Status** so clean code waiting only on Woodpecker CI (`# Overall: 3/5` with `Engineering: 4/5 | CI Gate: MISSING ...`) is clearly distinguished from code defects.
- **Attack-the-Premise escalation:** If a PR stays at **`Reuse & Duplication <= 2/5`** after Round 2 (e.g., repeatedly patching edge cases in a parallel re-implementation of an existing module), stop incremental patching and require consolidating onto the shared domain/infrastructure primitive.
- **Regression tracking:** Fixing findings raises the affected dimension; introducing bloat, regressions, or scope creep explicitly lowers it and triggers the anti-scope-creep stop rule.

## Scorecard Template

```markdown
# Overall: 4/5

### Review Scorecard (R1 -> R2)
- Correctness & Edge Cases: `3/5` -> `4/5`
- Architecture & Layering: `4/5` -> `4/5`
- Reuse & Duplication: `3/5` -> `5/5` (Dryer clean, reused `shared/` helper)
- UI & Feature-Map Fidelity: `4/5` -> `4/5` (checked `features/playground.md`)
- Verification & Proof: `2/5` -> `5/5` (required suites green @ `<sha>`)
- **Engineering:** `3/5` -> **`4/5`** | **CI Gate:** PASS @ `<sha>` | **Blockers:** `0` | **Verdict:** Ready
```
