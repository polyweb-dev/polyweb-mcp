# GCP CI worker runbook

`README.md` explains how the worker scripts work. This runbook records how they are
deployed for Polyweb's Woodpecker CI, and the procedures for operating them. It holds no
secrets: those live only in the control host's `.env`.

## Deployment

| Item | Value |
| --- | --- |
| Control host directory | `~/Programs/gcp-ci-worker/` |
| Installed files | `worker.py`, `autoscaler.py`, `workers_config.py`, `workers.toml`, `.env` (mode 600), `.autoscaler_state.json` |
| Service | `gcp-ci-autoscaler`, a systemd user unit: `python3 autoscaler.py` from that directory, `Restart=always` |
| Logs | `journalctl --user -u gcp-ci-autoscaler` |
| Settings | `workers.toml` in this directory, installed next to the scripts |
| GCP project | `polyweb-513423` |
| Woodpecker | server API on `127.0.0.1:8000`; agents reach it over the tailnet (the `woodpecker-tailscale` container) |
| Host constants | Headscale compose path, Woodpecker `.env` path, Headscale URL and tailnet endpoint: top of `worker.py` |

Secrets in `.env`:

- `WOODPECKER_API_TOKEN`: personal API token of the Woodpecker admin user. The autoscaler
  uses it to read the queue, drain agents and cancel overdue pipelines.
- `GCP_SERVICE_ACCOUNT_KEY`: empty. `gcloud` then uses the host's logged-in account. A
  dedicated service account limited to Compute Instance Admin and Service Account User
  would narrow access, and would not expire the way a user login can.
- `WOODPECKER_AGENT_SECRET`: not set. `worker.py` reads it from the Woodpecker server's `.env`.

## Current state (2026-12-07)

- **Worker image:** family `woodpecker-ci-worker-ts11064-20gb`, image
  `woodpecker-worker-ts11064-20gb-20261206`: 20 GB, Tailscale 1.106.4, matching the
  `woodpecker-tailscale` endpoint container.
- **Rollback image:** `woodpecker-worker-ts11064-20261206` (family `woodpecker-ci-worker-ts11064`,
  50 GB). It needs `boot_disk_size = "50GB"`. Delete it once the 20 GB image has run for a while.
- **`woodpecker-ci-worker` family:** empty since `woodpecker-worker-v1` was deleted on
  2026-12-07. It is the default family of `build-image.sh` and of the image-builder workflow,
  so name the family explicitly on every build (see below).
- **Profiles and limits:** `workers.toml`. The README explains each size. VM lifetime is
  60 minutes, 120 for the `mutation` profile.
- **Woodpecker repository timeout:** 120 minutes (repo settings, or `PATCH /api/repos/1`
  with `{"timeout": 120}`), the longest profile lifetime. Raising a profile's lifetime past it
  needs this raised too, or Woodpecker stops the workflow first.
- **Quotas:** `CPUS_ALL_REGIONS` was raised from 64 to 200 project-wide on
  2026-12-15 (the existing preference is still named `woodpecker-global-cpus-64`).
  In Toronto: `N2_CPUS` 100,
  `IN_USE_ADDRESSES` 8, `INSTANCES` 24. `PREEMPTIBLE_CPUS` is 0, so Spot VMs count against
  the normal CPU quota.
- **Other regional limits, checked 2026-12-15:** N2 is 200 in Delhi and 100 in Milan.
  Las Vegas E2 is 24. Each configured region has 8 in-use external IP addresses
  and 24 VM instances. A 200-vCPU global budget does not remove these limits.
- **Regions:** Toronto, then Las Vegas (`us-west4`), then Delhi (Milan for mutation). The
  owner chose them on 2026-11-03 for Spot price, availability and preemption rate. GCP audit
  logs for the 34 days to 2026-12-06: 220 VMs created in `northamerica-northeast2-a`, every
  one on the first attempt, 6 preempted (2.7%). The fallback regions were never needed.

## Roll out the approved 200-vCPU capacity

After the capacity PR has been approved and merged, from the main checkout:

```bash
install -m 644 scripts/gcp-ci-worker/workers.toml ~/Programs/gcp-ci-worker/workers.toml
python3 - <<'PY'
import json
import runpy
from pathlib import Path
builder = runpy.run_path('scripts/ci-intel/build_dashboards.py')
payload = builder['build_live_fleet_dashboard']()
target = Path.home() / 'Programs/grafana/dashboards/ci-live-fleet.json'
temporary = target.with_suffix('.tmp')
temporary.write_text(json.dumps(payload, indent=2) + '\n', encoding='utf-8')
temporary.replace(target)
PY
```

The autoscaler reloads `workers.toml` every 10 seconds; no restart or state reset
is needed. Grafana's file provisioner then loads the fleet dashboard. Its capacity
stat uses the latest snapshot's `used_vcpus / max_vcpus`, and utilization is a
percentage of that same snapshot's budget (yellow at 75%, red at 100%). The
historical chart retains the old 64-vCPU budget before the rollout.

Confirm the service is active, the newest fleet snapshot reports `max_vcpus = 200`,
and tracked workers remain at or below 200 vCPUs and 50 VMs. Monitor regional
fallback events; reaching 100 N2 vCPUs in Toronto is still a regional quota limit.
If a new request would exceed that limit (for example, another 16-vCPU worker
when Toronto already uses 96), GCP rejects that candidate and the allocator
skips Toronto's remaining zones. Standard jobs then try Las Vegas and Delhi;
mutation jobs try Delhi and Milan. Regional IP and instance exhaustion use the
same fallback. Running jobs stay on their current VMs. A project-wide quota
error stops allocation instead of retrying other regions.

To roll back, restore the previous `workers.toml` (64 vCPUs / 16 workers). Active
jobs finish normally; the lower budget blocks additional allocations while they
drain. The updated Grafana dashboard follows the restored budget automatically.

## Update the scripts or settings

Every setting change is a pull request that edits `workers.toml`. After it merges:

```bash
uv run --no-sync python -m unittest discover -s scripts/gcp-ci-worker -p 'test_*.py' -q
cat ~/Programs/gcp-ci-worker/.autoscaler_state.json   # prefer an empty worker list
cd scripts/gcp-ci-worker
install -m 755 worker.py autoscaler.py ~/Programs/gcp-ci-worker/
install -m 644 workers_config.py workers.toml ~/Programs/gcp-ci-worker/
systemctl --user restart gcp-ci-autoscaler
systemctl --user is-active gcp-ci-autoscaler
journalctl --user -u gcp-ci-autoscaler --since -5min --no-pager
```

- The autoscaler rereads `workers.toml` and `.env` on every poll. A `workers.toml`-only change
  needs no restart; a script change does.
- An invalid `workers.toml` is logged and the previous settings stay in force.
- A restart stops the poll loop only. It never deletes workers, and `.autoscaler_state.json`
  carries worker ownership across it, so running jobs are not interrupted.
- An "Ignoring non-secret keys" warning names `.env` keys to delete.
- `WORKER_LOST` and `WORKFLOW_ORPHANED` lines come from the 5-minute liveness check (see
  `README.md`): a Spot VM was preempted and its pipeline was cancelled. Rerun the pipeline.
  To see preemptions: `gcloud logging read --project polyweb-513423 --freshness=1d
  'protoPayload.methodName:"preempted"'`.

## Rotate the Woodpecker API token

1. In Woodpecker, open User settings → CLI & API and click **Reset token**. The page shows a
   newly signed token on every visit, but every one stays valid until a reset; only
   **Reset token** revokes the old ones.
2. Replace `WOODPECKER_API_TOKEN` in `~/Programs/gcp-ci-worker/.env` and keep mode 600. No
   restart: the next poll uses it. The poll already in progress may log one `401`.
3. Update every other client of this user's token. The executor's Woodpecker MCP
   connection (`woodpecker`, owner org, name `agent`) sends it as `Authorization: Bearer`.
   The executor cannot edit a saved key: remove the connection and add it again with the same
   name. Removing the last connection also removes the integration. Register it again first:
   a remote MCP server, streamable HTTP, auth header `Authorization` with prefix `Bearer `.
4. Verify:
   - the old token now returns `401` from `/api/user`, and the new one `200`;
   - the autoscaler journal has no `Authentication failed` after the switch;
   - an executor `list_repos` call works.

Paste tokens into an editor or a secrets prompt, not through a terminal's OSC 52 clipboard,
which hangs vim when the terminal does not answer.

## Build and switch the worker image

```bash
GCP_PROJECT_ID=polyweb-513423 GCP_ZONE=us-central1-a \
GCP_IMAGE_FAMILY=woodpecker-ci-worker-ts<version>-20gb GCP_IMAGE_DISK_SIZE=20GB \
  bash scripts/gcp-ci-worker/build-image.sh woodpecker-worker-ts<version>-20gb-<yyyymmdd>
```

1. The build prints `CI_IMAGE_TAILSCALE_VERSION`. It must equal
   `docker exec woodpecker-tailscale tailscale version`. A mismatch leaves agents unable to
   connect.
2. In a pull request, set `gcp.image_family` in `workers.toml` to the new family. Also set
   `gcp.boot_disk_size` if the image size changed: it can't be smaller than the image.
3. After merge, install `workers.toml`. The next VM uses the new image.
4. Run one small and one medium workflow.
   - Confirm the VM booted the new family on the intended disk size, in the instance
     insert audit log or with `gcloud compute disks list` while it runs.
   - Confirm the step log shows enough free disk.

The `image-builder` workflow (a `deployment` event on `feature/project` with target
`worker-image`) can build the image on a CI worker instead.
- It needs the `gcp_image_builder_key` repository secret, a service account key with
  Compute instance, disk and image permissions, restricted to deployment events and the
  `google/cloud-sdk:stable` image.
- It does not set `GCP_IMAGE_FAMILY`, so its image joins `woodpecker-ci-worker`. Workers
  won't use that image until `workers.toml` names the family.

Startup timing: the serial log markers `CI_WORKER_BOOTSTRAP_START` and
`CI_WORKER_AGENT_STARTED` use kernel uptime and exclude GCP allocation time. Measure
allocation and agent connection time separately.

## Roll back

- **Scripts or settings:** revert the pull request and install again.
- **Image:** set `gcp.image_family` to the previous family, and `gcp.boot_disk_size` to at
  least that image's size.
- **A workflow's size:** set its `size` label in `.woodpecker/*.yaml` back to `standard`.

## Clean up

- **Abandoned image builders:** after an interrupted build, delete any VM labelled
  `role=ci-image-builder` and its boot disk.
- **Old images:** delete them once a newer image has run for a while. Never delete the
  family `workers.toml` names. Deleting an image does not affect existing VMs.
- **Leftover worker resources:** `worker.py destroy` removes the VM, its disk and its
  Headscale node. If the autoscaler was stopped mid-run, check
  `gcloud compute instances list --filter="name~^gcp-spot"` and the Headscale node list.

## History

- **2026-11-03:**
  - The owner chose the current machine and region pairs. They replace the earlier
    Iowa C3D zone list and the Delhi, Milan and Dallas N2-standard list.
  - GCP approved the 64 vCPU global quota.
  - Read-only Compute API checks confirmed every pair; no VM was created for that check.
- **2026-12-06:** a worker image with Tailscale 1.106.4 (50 GB) replaced the
  `woodpecker-ci-worker` family, to match the endpoint's Tailscale version.
- **2026-12-06 to 2026-12-07, POLYWEBMCP-69:**
  - Small and medium profiles, with six workflows moved onto them (#91).
  - `max_workers` 16, so the 64 vCPU budget is the only binding limit.
  - A 20 GB image replaced the 50 GB one.
  - Non-secret settings moved from `.env` to `workers.toml` (#92).
  - The Woodpecker API token was rotated.
- **2026-12-07:** a 5-minute liveness check releases preempted workers and cancels the
  workflows they orphaned, after a preempted mutation VM stalled pipelines 429 and 430.
  Mutation VMs became single-use (`single_use = true`) after a reused one cut a
  `ui-mutation` shard off at its 60-minute lifetime (pipeline 440). VM lifetime became a
  per-profile setting (`lifetime_minutes`); mutation VMs live 120 minutes, after a
  `domains-shared` shard needed 43 of its 55 minutes (pipeline 442). The Woodpecker
  repository timeout went from 60 to 120 minutes to match.
