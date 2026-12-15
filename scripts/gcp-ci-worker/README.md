# GCP Spot workers for Woodpecker CI

These scripts create GCP Spot VMs for Woodpecker workflows and delete idle workers.
Each agent accepts one workflow at a time.
The autoscaler creates separate worker capacity for independent ready workflows.

## Files

- `worker.py`: create, list, inspect, and delete workers.
- `autoscaler.py`: allocate workers from the Woodpecker queue.
- `workers.toml`: all non-secret settings (image, limits, profiles), committed.
- `workers_config.py`: loads and validates `workers.toml`; reads secrets from `.env`.
- `worker.env.example`: template for the private `.env`, which holds only secrets.
- `prepare-image.sh`: prepare the worker image.
- `build-image.sh`: create the image and remove the temporary builder.
- `test_worker.py`, `test_autoscaler.py`, `test_workers_config.py`: unit tests with mocked cloud operations.
- `RUNBOOK.md`: this deployment's state and operating procedures.

## Prerequisites

Use Python 3.11 or later (for `tomllib`) and an authenticated `gcloud` CLI on the control host.
The GCP account requires Compute instance, disk, and image permissions.
Worker creation also requires access to the Headscale administration container.
The worker network must reach Headscale and the Woodpecker agent endpoint.

Review the deployment constants in `worker.py` before installation on another host.
These constants include the container configuration path, agent endpoint, and secret fallback path.
Also review the defaults in the image scripts and the image-builder workflow.
`RUNBOOK.md` records how these scripts are deployed for Polyweb's CI and how to operate them.
Keep secrets out of both: they belong only in the private `.env`.

## Configuration

Settings are split by sensitivity:

- `workers.toml` holds every non-secret setting: GCP project, image family and project,
  boot disk size, Woodpecker server URL, autoscaler limits and timeouts, and the worker
  profiles. It is committed, so a change goes through review and its history stays in git.
- `.env` holds only secrets: `WOODPECKER_API_TOKEN` (queue API access),
  `WOODPECKER_AGENT_SECRET` (agent registration; falls back to the Woodpecker server's
  `.env`) and the optional `GCP_SERVICE_ACCOUNT_KEY` path. Any other key in `.env` is
  ignored, and both scripts report it by name so it can be deleted.

Install `workers.toml`, `workers_config.py`, `worker.py` and `autoscaler.py` in the same
private directory, next to `.env`. The autoscaler rereads `workers.toml` on every poll and
keeps its last valid settings if an edit does not validate; the worker CLI reads it for each
command. `workers.toml` is validated on load: counts must be whole numbers of at least 1,
`size_label`s must be unique, and every candidate machine must have its profile's `vcpus`.

On the first installation, create `.env` from `worker.env.example` and restrict it with
`chmod 600`. Preserve it on later updates.

Each profile lists `machine@region` candidates in order.
The CLI tries all available zones in each region before the next candidate.
Capacity shortages and regional CPU, external IP address, and instance quota failures permit fallback.
A regional quota failure skips the other zones in that region.
Permission failures and global CPU quota failures stop allocation.

An explicit `--zone` disables fallback.
An explicit `--machine-type` overrides the machine for each preferred region.

## Worker capacity

Each workflow requests a size with its `size` label. The autoscaler starts the profile in
`workers.toml` with that `size_label`:

| `size` label | Profile | vCPUs | Machines (Toronto, Las Vegas, Delhi) | Workflows |
| --- | --- | --- | --- | --- |
| `small` | `small` | 4 | `n2-highcpu-4`, `e2-highcpu-4`, `n2-highcpu-4` | `api-bdd`, `api-live` |
| `medium` | `medium` | 8 | `n2-highcpu-8`, `e2-highcpu-8`, `n2-highcpu-8` | `api-latency`, `provider-mock`, `ui-bombadil`, `formal-tla` |
| `standard` | `standard` | 16 | `n2-highcpu-16`, `e2-highcpu-16`, `n2-highcpu-16` | `api-unit`, `api-integration`, `ui-quality`, `ui-bdd`, `code-quality-crap`, `image-builder` |
| `heavy` | `mutation` | 64 | `n2-highcpu-64` in Toronto, Delhi, Milan | `api-mutation`, `ui-mutation` |

The sizes come from the step metrics that `scripts/ci/run-and-log.sh` records (POLYWEBMCP-69).
A workflow gets the smallest machine that covers its peak CPU and memory, so it costs less
without taking longer. Small jobs are serial suites that keep about one core busy and stay
under 1.2 GiB. Medium jobs keep 2 to 5 cores busy and peak below 3.6 GiB. `api-latency` uses
one core too, but on 4 vCPUs (two physical cores) its client and server share a core and it
ran 25% slower, so it runs on medium. Standard jobs are CPU bound; `ui-bdd` stays there
because its Playwright scenarios took 25 s on 8 vCPUs with 8 or 12 workers, against 18 s on 16.
Recheck the step metrics before moving a workflow to another size.

The autoscaler budgets a profile's `vcpus`, not the machine actually created, so loading
`workers.toml` rejects a candidate whose machine type has a different vCPU count. A worker
whose profile was removed from `workers.toml` counts at the largest profile's size until it
is deleted.
An idle worker serves only workflows of its own size; a larger idle VM is not reused for a
smaller job, because the larger machine would then be billed for the whole job.
The CLI retains the combined profile for manual use and compatibility with old workers.
The autoscaler no longer groups mixed pipelines onto one combined worker.

| `[autoscaler]` setting | Value | Purpose |
| --- | --- | --- |
| `max_workers` | `50` | Maximum tracked worker count |
| `max_total_cpus` | `200` | Maximum total worker vCPUs (the project-wide GCP vCPU quota) |
| `poll_interval_seconds` | `10` | Queue poll interval |
| `idle_timeout_seconds` | `120` | Idle period before worker deletion |
| `worker_startup_timeout_seconds` | `300` | Deadline for a new worker to accept work |

The CPU budget includes idle VMs and VMs whose agents have not connected.
The budget permits twelve standard workers (192 vCPUs), or three mutation workers
plus one medium worker (200 vCPUs), subject to regional quotas and Spot capacity.
`max_workers` is 50 (200 vCPUs / the smallest profile's 4 vCPUs), so this internal
worker-count ceiling does not bind before the CPU budget. Each VM has an external
IP and a region allows eight by default; like a
regional CPU quota, an exhausted address or instance quota moves the VM to the next region.
A mutation workflow waits while active standard workers consume the required budget.
The autoscaler can delete unused workers to release capacity for another profile.
It protects workers with active workflows.
GCP quotas and Spot availability can still delay allocation.

Each agent retains `WOODPECKER_MAX_WORKFLOWS=1`.
The autoscaler can reuse a compatible idle VM for another workflow.
Dependent workflows receive capacity only after Woodpecker places them in the ready queue.
A worker that never accepts work receives a replacement after the startup timeout.
Each profile's VM lifetime is fixed from boot by its `lifetime_minutes` (default 60, at most
120; the `mutation` profile has 120). `worker.py create --lifetime` can shorten it, never
extend it, and writes it to the VM's `ci-lifetime-minutes` metadata, from which
`scripts/ci/run-and-log.sh` derives the step limit. A reused VM has only what is left of its
lifetime, which cut the second mutation shard of pipeline 440 off after 36 minutes. So a profile with
`single_use = true` (the `mutation` profile) runs one workflow per VM: once it is busy, the
autoscaler marks its agent `no_schedule` (the running workflow continues), and when that
workflow ends it deletes the VM at once, so the next heavy workflow gets a fresh one.
Before it deletes an idle or unneeded worker, the autoscaler drains it: it marks the
Woodpecker agent `no_schedule` (sending the agent name back, because the agent PATCH
replaces it), then reads the queue again. A worker that took a workflow meanwhile is kept
until it is idle. This closes the race that orphaned a workflow assigned during deletion.
GCP deletes the VM at its lifetime (`--max-run-duration` with the `DELETE` action),
even if the guest hangs. The autoscaler also deletes any tracked worker 5 minutes past its
profile's lifetime and cancels any pipeline whose workflow has run for the longest profile
lifetime (120 minutes);
see the time limit section in `scripts/ci/README.md`.

Every 5 minutes the autoscaler also checks liveness, because GCP can preempt a Spot VM at
any time and neither Woodpecker nor the autoscaler is told. It lists the CI VMs
(`worker.py list --json`) and stops tracking any worker older than 2 minutes whose VM is
not `PROVISIONING`, `STAGING` or `RUNNING` (log `WORKER_LOST`), which frees its share of the
CPU budget for the queue on the same poll. It then cancels any pipeline with a workflow
running for over 2 minutes whose agent no longer exists, belongs to a lost worker, or has
not reported for 5 minutes (log `WORKFLOW_ORPHANED`); rerun that pipeline. A failed VM
listing skips the lost-worker part and keeps every worker. Before this check, a preempted
64-vCPU mutation worker blocked the next heavy workflow for about an hour (pipelines 429
and 430).

## Worker image

The image uses Ubuntu 24.04 AMD64 with Docker CE and Tailscale.
It caches the Woodpecker agent and the Python test image.
The preparation script removes machine identity and Tailscale state before image capture.
The builder receives no agent credentials or Headscale credentials.
Image tags resolve at build time. Rebuild the image to receive updates.

Set your project and zone explicitly:

```bash
GCP_PROJECT_ID="<project-id>" GCP_ZONE="<zone>" \
  bash scripts/gcp-ci-worker/build-image.sh "<new-image-name>"
```

Use a unique image name for each build.
`GCP_IMAGE_FAMILY` selects the family the image joins (default `woodpecker-ci-worker`).
`GCP_IMAGE_DISK_SIZE` sets the builder disk and so the image size (default `20GB`).
A worker boot disk cannot be smaller than its image, so the image size is the smallest
`gcp.boot_disk_size` in `workers.toml` can be. Workers use 5–9 GB at the start of a job and
write at most about 3 GB, so 20 GB leaves room. The build prints
`CI_IMAGE_TAILSCALE_VERSION`; it must match the Tailscale version of the Woodpecker
tailnet endpoint before `gcp.image_family` in `workers.toml` switches to the new family.
The script waits up to 20 minutes for package installation and image downloads.
Its exit trap deletes the builder VM and its boot disk.
After an interrupted build, check for abandoned VMs with the `role=ci-image-builder` label.

For a CI image build, configure `.woodpecker/image-builder.yaml` for your deployment.
Use a branch that its `when` filters accept and the deployment target `worker-image`.
Supply the `gcp_image_builder_key` repository secret with Compute permissions.
Restrict the secret to deployment events and the configured builder image.
The workflow requires an available GCP worker.
For the first image, use the control-host command above.

Worker startup uses the prepared image without package installation or image downloads.
GCP deletes each VM after its configured lifetime; a guest systemd timer powers it off at the same time as a backstop.
The autoscaler deletes idle VMs and their Headscale nodes.

## Installation and updates

Run the unit tests from the repository root:

```bash
uv run --no-sync python -m unittest discover -s scripts/gcp-ci-worker -p 'test_*.py' -q
```

Before an update, confirm that the queue and tracked worker state are empty.
Stop the autoscaler service before replacement of its executable.
Set the destination to your private installation directory:

```bash
CI_WORKER_DIR="/path/to/ci-worker"
install -m 755 scripts/gcp-ci-worker/worker.py "$CI_WORKER_DIR/worker.py"
install -m 755 scripts/gcp-ci-worker/autoscaler.py "$CI_WORKER_DIR/autoscaler.py"
install -m 644 scripts/gcp-ci-worker/workers_config.py scripts/gcp-ci-worker/workers.toml "$CI_WORKER_DIR/"
```

Configure a service to execute `autoscaler.py` with Python 3 from that directory.
Start the service after installation and confirm that it remains active.
Preserve `.env` and `.autoscaler_state.json` on every update.
The state file records worker ownership.
The autoscaler converts old profile keys to VM names and writes state through atomic file replacement.

For the approved 200-vCPU rollout, follow `RUNBOOK.md`'s capacity procedure after
PR approval. Installing `workers.toml` takes effect on the next poll without a
restart. Grafana reads the configured budget from fleet snapshots, so it shows
the deployed limit even during rollout or rollback.

## Verification

1. Trigger one API workflow and one UI workflow on a remote branch.
2. Confirm that both workflows execute at the same time on separate agents.
3. Confirm that the worker count and total vCPUs remain within the configured limits.
4. Confirm that both workflows and their artifact uploads succeed.
5. Wait for the idle timeout.
6. Confirm that the VMs, boot disks, and Headscale nodes disappear.

For image startup checks, inspect `CI_WORKER_BOOTSTRAP_START` and `CI_WORKER_AGENT_STARTED` in the VM serial log.
These markers use kernel uptime and exclude GCP allocation time.
Measure allocation and agent connection time separately.
Record deployment-specific measurements and changes in `RUNBOOK.md`.

To restore an earlier image, select another image family or deprecate the current family member.
Worker startup requires a prepared image.

## References

- [GCP custom images](https://docs.cloud.google.com/compute/docs/images/create-custom)
- [GCP Spot VM prices](https://cloud.google.com/spot-vms/pricing)
- [Woodpecker workflow syntax](https://woodpecker-ci.org/docs/usage/workflow-syntax)
- [Woodpecker API](https://woodpecker-ci.org/api)
