---
name: gitea-packages
description: Use when locating or downloading generic Gitea packages, including test or build artifacts produced by CI pipelines.
---

# Gitea packages

Use `python3 scripts/gitea_packages.py` from the repository root (`python` is not on the host PATH).

```bash
python3 scripts/gitea_packages.py list --query NAME --page 1 --limit 50
python3 scripts/gitea_packages.py versions PACKAGE
python3 scripts/gitea_packages.py get PACKAGE VERSION
python3 scripts/gitea_packages.py files PACKAGE VERSION
python3 scripts/gitea_packages.py download PACKAGE VERSION FILENAME
```

The owner defaults to `polyweb`; use `--owner OWNER` before the subcommand to change it. Search filters package names, not file contents. Check subsequent pages when results fill a page. Downloads are streamed to the gitignored `.gitea-packages/` directory at the repository root, using the artifact filename. The script creates the directory when needed and does not overwrite existing files.

CI packages are named `polyweb-<workflow>` after the `.woodpecker/*.yaml` basename (for example `polyweb-api-unit`, `polyweb-ui-quality`, `polyweb-code-quality-crap`, `polyweb-ui-bombadil`, `polyweb-formal-tla`) with versions `pipeline-<N>-r<reruns>-<ns>`; each holds one `reports.zip`. Lint output is under `test_reports/lint/`, CRAP reports under `test_reports/crap/`. A workflow appears here only after `scripts/ci/upload_gitea.py` registers it. See `scripts/ci/README.md`.
