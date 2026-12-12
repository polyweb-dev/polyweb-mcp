## Summary

<!-- Describe what this PR changes and why. For size:XS/S/M non-breaking fixes, keep this brief.
For size:L+, features, migrations, or breaking changes, follow the full checklist in
.agents/skills/pull-request-message/SKILL.md. -->

## Release Compatibility Declaration

- Release impact: fix
- Affected surfaces: none
- Upgrade and docs impact: none

<!--
Valid values:
- Release impact: none | fix | feature | breaking
- Affected surfaces: comma-separated list from dashboard, rest_api, mcp, database, configuration, docs, none
- Upgrade and docs impact: describe migration source revision, expected result, and recovery steps (or `none`)
-->

## Verification

<!-- State what you ran and observed (failing-before/passing-after, repro output, or screenshots).
Temporary proof does not require keeping a permanent CI test. -->

- [ ] GitHub `PR checks` and `Release compatibility` pass
- [ ] Applicable Woodpecker CI suites (`api-unit`, `ui-quality`, integration / BDD / CRAP / mutation) pass
