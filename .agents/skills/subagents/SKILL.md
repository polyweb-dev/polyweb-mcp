---
name: subagents
description: Use when choosing the subagent to delegate to for a task, (research, UI design review, implementation, bug hunting, computer use, or second-opinion review). Manual use only.
disable-model-invocation: true
---

# Subagent Model Choice

Always set the effort option explicitly (`codex`: `reasoningEffort`, `claudeAgent`: `effort`, `antigravity`: `thought_level`); Codex models default to lower effort.

| Model (effort) | Provider / Model ID | Use it for |
| :--- | :--- | :--- |
| **Codex GPT 6 Luna** (high) | `codex` / `gpt-6-luna` | Exploring the codebase and simple research: tracing code paths, web lookup, summarizing large reads, and tracking bulk CI runs. |
| **Claude Haiku 5.5** (high) | `claudeAgent` / `claude-haiku-5-5` | Fallback for GPT 6 Luna only when Luna hits quota limits. |
| **Claude Opus 5.5** (medium) | `claudeAgent` / `claude-opus-5-5` | Design reviewer, Ask to judge UI with feature map to identify problems with aesthetic. Can be used to iteratively improve UI till Opus is satisfied. |
| **Claude Opus 5.5** (medium) | `antigravity` / `claude-opus-5-5` | Same model as Opus above, provided by Antigravity on limited quota, if Claude is out of Quota, use this through Antigravity, to judge the UI in the same manner. |
| **Antigravity Gemini 4 Neon** (high) | `antigravity` / `gemini-4-neon` | **The workhorse.** Well-planned, scoped implementation; code change review; most bugs can be solved by neon at this reasoning level. All ML & AI related tasks as well can be handled by Neon. |
| **Codex GPT 6.1 Sol** (high) | `codex` / `gpt-6.1-sol` | The nitpicker for hard bugs that Neon misses. Identifies and explains the bug; Neon fixes it. Let Neon weigh minor findings before acting, because GPT 6.1 Sol can be an over-engineer. Rare usecases. |
| **Codex GPT 6.1 Terra** (high) | `codex` / `gpt-6.1-terra` | Computer use: test the app like a real user from feature map descriptions. |
| **Antigravity Gemini 4 Neon** (extra) | `antigravity` / `gemini-4-neon` | Hardest bugs and tasks; second-opinion reviews when unsure of another model's code. |
