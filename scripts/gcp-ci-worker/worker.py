#!/usr/bin/env python3
"""
GCP Spot VM CI Worker Automation for Woodpecker CI & Headscale.

Zero external dependencies - uses standard library only.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import workers_config
from workers_config import Settings

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_ENV_FILE = workers_config.ENV_FILE
HEADSCALE_COMPOSE = Path("/home/administrator/headscale/docker-compose.yml")
WOODPECKER_ENV = Path("/home/administrator/Programs/woodpecker/.env")
HEADSCALE_URL = "https://headscale.thiocyanate.dev"
TAILSCALE_SERVER_TARGET = "100.64.0.2:9000"
# Each profile sets its VM lifetime (workers.toml lifetime_minutes: an hour by default,
# two hours at most), and no CI job outlives its VM. GCP deletes the VM at this deadline
# (--max-run-duration) even if the guest hangs; a guest systemd timer powers it off at
# the same time as a backstop. The VM metadata key LIFETIME_METADATA_KEY tells
# scripts/ci/run-and-log.sh the lifetime, so it can stop a step before the deadline.
MAX_LIFETIME_MINUTES = workers_config.MAX_LIFETIME_MINUTES
LIFETIME_METADATA_KEY = "ci-lifetime-minutes"


def get_config() -> dict[str, str]:
    """Secrets from .env, with the agent secret falling back to the Woodpecker server's.

    Non-secret settings come from workers.toml (load_settings); other .env keys are
    ignored and reported.
    """
    config, ignored = workers_config.load_secrets(DEFAULT_ENV_FILE)
    if ignored:
        print(
            f"[!] {workers_config.ignored_keys_message(ignored, DEFAULT_ENV_FILE)}", file=sys.stderr
        )
    if not config.get("WOODPECKER_AGENT_SECRET"):
        wp_env = workers_config.parse_env_file(WOODPECKER_ENV)
        if wp_secret := wp_env.get("WOODPECKER_AGENT_SECRET"):
            config["WOODPECKER_AGENT_SECRET"] = wp_secret
    return config


def load_settings() -> Settings:
    return workers_config.load_settings()


def run_gcloud(
    args: list[str], config: dict[str, str], input_data: str | None = None
) -> subprocess.CompletedProcess[str]:
    """Execute a gcloud command, either natively or via Docker if gcloud is not in PATH."""
    gcloud_bin = shutil.which("gcloud")

    if gcloud_bin:
        cmd = [gcloud_bin, *args]
    else:
        # Fall back to Docker containerized gcloud
        gcloud_config_dir = Path.home() / ".config" / "gcloud"
        gcloud_config_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            "docker",
            "run",
            "--rm",
            "-i",
            "-v",
            f"{gcloud_config_dir}:/root/.config/gcloud",
        ]
        # If service account key is referenced, mount its parent directory
        sa_key = config.get("GCP_SERVICE_ACCOUNT_KEY")
        if sa_key and Path(sa_key).is_file():
            sa_path = Path(sa_key).resolve()
            cmd.extend(["-v", f"{sa_path}:{sa_path}:ro"])

        cmd.extend(["google/cloud-sdk:alpine", "gcloud"])
        cmd.extend(args)

    return subprocess.run(cmd, input=input_data, text=True, capture_output=True, check=True)


def generate_headscale_key() -> str:
    """Generate a single-use, ephemeral Headscale pre-auth key tagged tag:ci-worker."""
    cmd = [
        "docker",
        "compose",
        "-f",
        str(HEADSCALE_COMPOSE),
        "exec",
        "-T",
        "headscale",
        "headscale",
        "preauthkeys",
        "create",
        "--user",
        "1",
        "--tags",
        "tag:ci-worker",
        "--ephemeral",
        "--expiration",
        "1h",
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=True)
    key = result.stdout.strip()
    if not key:
        raise RuntimeError(f"Headscale returned empty preauthkey. Stderr: {result.stderr}")
    return key


def create_in_candidates(
    args: list[str],
    config: dict[str, str],
    candidates: list[tuple[str, str]],
    attempts: list[dict[str, Any]] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Keep each machine paired with its zone during capacity fallback."""
    quota_regions: set[str] = set()
    for index, (machine, zone) in enumerate(candidates):
        region = zone.rsplit("-", 1)[0]
        if region in quota_regions:
            continue
        overrides = {"--zone": zone, "--machine-type": machine}
        request = [
            f"{arg.split('=', 1)[0]}={overrides[arg.split('=', 1)[0]]}"
            if arg.split("=", 1)[0] in overrides
            else arg
            for arg in args
        ]
        print(f"[*] Trying {machine} in {zone}...")
        started = time.monotonic()
        try:
            res = run_gcloud(request, config)
            if attempts is not None:
                attempts.append(
                    {
                        "machine_type": machine,
                        "zone": zone,
                        "region": region,
                        "ok": True,
                        "reason": "ok",
                        "elapsed_s": round(time.monotonic() - started, 3),
                    }
                )
            return res
        except subprocess.CalledProcessError as error:
            elapsed = round(time.monotonic() - started, 3)
            detail = error.stderr or ""
            print(detail, file=sys.stderr)
            capacity_error = (
                "ZONE_RESOURCE_POOL_EXHAUSTED" in detail
                or "does not have enough resources available to fulfill the request"
                in " ".join(detail.split())
            )
            # Per-region CPU, external IP (8 per region by default) and instance
            # quotas move the VM to the next region; the project-wide CPU quota
            # cannot be escaped that way.
            regional_quota = (
                "quota" in detail.lower()
                and "exceeded" in detail.lower()
                and "region" in detail.lower()
                and any(
                    metric in detail.lower() for metric in ("cpu", "in_use_addresses", "instances")
                )
                and "CPUS_ALL_REGIONS" not in detail
            )
            if attempts is not None:
                reason = (
                    "stockout"
                    if capacity_error
                    else "regional_quota"
                    if regional_quota
                    else "fatal"
                )
                attempts.append(
                    {
                        "machine_type": machine,
                        "zone": zone,
                        "region": region,
                        "ok": False,
                        "reason": reason,
                        "elapsed_s": elapsed,
                        "detail": " ".join(detail.split())[:300],
                    }
                )
            if regional_quota:
                quota_regions.add(region)
            remaining = [
                pair
                for pair in candidates[index + 1 :]
                if pair[1].rsplit("-", 1)[0] not in quota_regions
            ]
            if not (capacity_error or regional_quota) or not remaining:
                raise
    raise ValueError("At least one worker allocation candidate is required")


def worker_candidates(
    settings: Settings,
    config: dict[str, str],
    profile: str | None,
    explicit_zone: str | None,
    explicit_machine: str | None = None,
) -> list[tuple[str, str]]:
    """Resolve ordered machine/region pairs to available zones, without a VM allocation."""
    pairs = list(settings.profiles[profile or "standard"].candidates)
    if explicit_zone:
        return [(explicit_machine or pairs[0][0], explicit_zone)]
    result = run_gcloud(
        [
            "compute",
            "zones",
            "list",
            f"--project={settings.project}",
            "--filter=status=UP",
            "--format=json(name,region)",
        ],
        config,
    )
    available = json.loads(result.stdout)
    candidates: list[tuple[str, str]] = []
    for machine, region in pairs:
        zones = sorted(
            item["name"] for item in available if item["region"].rsplit("/", 1)[-1] == region
        )
        if not zones:
            print(f"[*] No available Compute zone in {region}; skipping it.")
        candidates.extend((explicit_machine or machine, zone) for zone in zones)
    if not candidates:
        raise RuntimeError("No Compute zones available in the configured worker regions")
    return list(dict.fromkeys(candidates))


def generate_startup_script(
    instance_name: str,
    preauth_key: str,
    agent_secret: str,
    agent_labels: str,
    max_lifetime_min: int,
) -> str:
    """Join the tailnet and start the agent using a pre-baked worker image."""
    if not 0 < max_lifetime_min <= MAX_LIFETIME_MINUTES:
        raise ValueError(f"Worker lifetime must be 1 to {MAX_LIFETIME_MINUTES} minutes")
    return f"""#!/usr/bin/env bash
set -euo pipefail
printf 'CI_WORKER_BOOTSTRAP_START uptime=%s\\n' "$(cut -d' ' -f1 /proc/uptime)"

# A systemd timer survives the startup script and bounds worker runtime.
systemd-run --unit=ci-worker-lifetime --on-active={max_lifetime_min}m /usr/sbin/poweroff
systemctl start docker tailscaled

tailscale up \\
  --login-server={shlex.quote(HEADSCALE_URL)} \\
  --authkey={shlex.quote(preauth_key)} \\
  --hostname={shlex.quote(instance_name)} \\
  --accept-routes=false \\
  --timeout=60s

# Startup metadata can run again after a reboot. Replace the old container.
ci_volumes=()
if [ -d /opt/ci-cache ]; then
  mkdir -p /var/cache/ci/uv /var/cache/ci/pnpm 2>/dev/null || true
  ci_volumes=(-e WOODPECKER_BACKEND_DOCKER_VOLUMES=/opt/ci-cache:/opt/ci-cache:ro,/var/cache/ci/uv:/root/.cache/uv,/var/cache/ci/pnpm:/root/.local/share/pnpm/store)
fi
docker rm -f woodpecker-agent >/dev/null 2>&1 || true
docker run -d \\
  --name woodpecker-agent \\
  --hostname={shlex.quote(instance_name)} \\
  --restart unless-stopped \\
  --pull=never \\
  -v /var/run/docker.sock:/var/run/docker.sock \\
  -e {shlex.quote("WOODPECKER_SERVER=" + TAILSCALE_SERVER_TARGET)} \\
  -e {shlex.quote("WOODPECKER_AGENT_SECRET=" + agent_secret)} \\
  -e {shlex.quote("WOODPECKER_AGENT_LABELS=" + agent_labels)} \\
  -e WOODPECKER_MAX_WORKFLOWS=1 \\
  ${{ci_volumes[@]+"${{ci_volumes[@]}}"}} \\
  woodpeckerci/woodpecker-agent:v3
printf 'CI_WORKER_AGENT_STARTED uptime=%s\\n' "$(cut -d' ' -f1 /proc/uptime)"
"""


def cmd_create(args: argparse.Namespace) -> int:
    """Provision a new GCP Spot instance."""
    config = get_config()
    settings = load_settings()

    profile_name = getattr(args, "profile", None) or "standard"
    profile = settings.profiles[profile_name]
    project_id = args.project or settings.project
    agent_labels = args.labels or profile.labels
    lifetime_min = int(args.lifetime or profile.lifetime_minutes)
    if not 0 < lifetime_min <= profile.lifetime_minutes:
        print(
            f"Error: --lifetime must be 1 to {profile.lifetime_minutes} minutes; CI jobs on "
            f"the {profile_name} profile have a fixed {profile.lifetime_minutes}-minute limit "
            "(workers.toml lifetime_minutes).",
            file=sys.stderr,
        )
        return 1

    agent_secret = config.get("WOODPECKER_AGENT_SECRET")

    if not agent_secret:
        print("Error: WOODPECKER_AGENT_SECRET could not be found.", file=sys.stderr)
        return 1

    # Optional service account authentication
    sa_key = config.get("GCP_SERVICE_ACCOUNT_KEY")
    if sa_key and Path(sa_key).is_file():
        print("[*] Activating GCP service account...")
        run_gcloud(
            [
                "auth",
                "activate-service-account",
                f"--key-file={sa_key}",
                f"--project={project_id}",
            ],
            config,
        )

    candidates = worker_candidates(
        dataclasses.replace(settings, project=project_id),
        config,
        profile_name,
        args.zone,
        args.machine_type,
    )
    machine_type, zone = candidates[0]
    instance_name = args.name or f"gcp-worker-{int(time.time())}"

    print(f"[*] Generating ephemeral Headscale pre-auth key for '{instance_name}'...")
    preauth_key = generate_headscale_key()

    print(f"[*] Generating bootstrap cloud-init script (safety watchdog: {lifetime_min}m)...")
    startup_content = generate_startup_script(
        instance_name=instance_name,
        preauth_key=preauth_key,
        agent_secret=agent_secret,
        agent_labels=agent_labels,
        max_lifetime_min=lifetime_min,
    )

    with tempfile.NamedTemporaryFile("w", prefix="startup-", suffix=".sh", delete=False) as tmp:
        tmp.write(startup_content)
        tmp_path = Path(tmp.name)

    try:
        print(f"[*] Provisioning GCP Spot VM '{instance_name}' ({machine_type}) in {zone}...")
        gcloud_args = [
            "compute",
            "instances",
            "create",
            instance_name,
            f"--project={project_id}",
            f"--zone={zone}",
            f"--machine-type={machine_type}",
            "--provisioning-model=SPOT",
            "--instance-termination-action=DELETE",
            f"--max-run-duration={lifetime_min}m",
            f"--image-family={settings.image_family}",
            f"--image-project={settings.image_project}",
            f"--boot-disk-size={settings.boot_disk_size}",
            "--boot-disk-type=pd-balanced",
            f"--metadata-from-file=startup-script={tmp_path}",
            f"--metadata={LIFETIME_METADATA_KEY}={lifetime_min}",
            f"--labels=role=ci-worker,managed-by=woodpecker,profile={profile_name}",
        ]
        attempts: list[dict[str, Any]] = []
        started = time.monotonic()
        try:
            res = create_in_candidates(gcloud_args, config, candidates, attempts=attempts)
        except Exception:
            fail_payload = {
                "ok": False,
                "vm_name": instance_name,
                "profile": profile_name,
                "vcpus": profile.vcpus,
                "provision_s": round(time.monotonic() - started, 3),
                "attempts": attempts,
            }
            print(f"CI_WORKER_RESULT_JSON={json.dumps(fail_payload)}", file=sys.stderr)
            raise
        winner = next((a for a in reversed(attempts) if a.get("ok")), None)
        actual_machine = winner["machine_type"] if winner else machine_type
        actual_zone = winner["zone"] if winner else zone
        actual_region = winner["region"] if winner else zone.rsplit("-", 1)[0]
        ok_payload = {
            "ok": True,
            "vm_name": instance_name,
            "profile": profile_name,
            "machine_type": actual_machine,
            "vcpus": profile.vcpus,
            "zone": actual_zone,
            "region": actual_region,
            "boot_disk_size": settings.boot_disk_size,
            "lifetime_minutes": lifetime_min,
            "provision_s": round(time.monotonic() - started, 3),
            "attempts": attempts,
        }
        print(res.stdout)
        print(f"CI_WORKER_RESULT_JSON={json.dumps(ok_payload)}")
        print("=" * 70)
        print(f"[SUCCESS] Spot worker '{instance_name}' created successfully.")
        print(f"Labels: {agent_labels}")
        print("Tailscale & Woodpecker Agent are bootstrapping in the background.")
        print("=" * 70)
    finally:
        tmp_path.unlink(missing_ok=True)

    return 0


def cmd_list(args: argparse.Namespace) -> int:
    """List all active GCP spot CI workers."""
    config = get_config()
    project_id = args.project or load_settings().project

    gcloud_args = [
        "compute",
        "instances",
        "list",
        f"--project={project_id}",
        "--filter=labels.role=ci-worker",
        "--format=json(name,zone,status)"
        if getattr(args, "json", False)
        else "--format=table(name,zone,machineType,status,creationTimestamp)",
    ]
    res = run_gcloud(gcloud_args, config)
    print(res.stdout)
    return 0


def cmd_destroy(args: argparse.Namespace) -> int:
    """Destroy a GCP spot instance and clean up Headscale state."""
    config = get_config()
    project_id = args.project or load_settings().project

    instance_name = args.name
    # Resolve the actual zone rather than assuming the primary zone after fallback.
    result = run_gcloud(
        [
            "compute",
            "instances",
            "list",
            f"--project={project_id}",
            f"--filter=name={instance_name} AND labels.role=ci-worker",
            "--format=json(name,zone)",
        ],
        config,
    )
    matches = [item for item in json.loads(result.stdout) if item["name"] == instance_name]
    if args.zone:
        matches_in_zone = [item for item in matches if item["zone"].rsplit("/", 1)[-1] == args.zone]
        if matches and not matches_in_zone:
            raise RuntimeError(
                f"Worker {instance_name} exists in a different zone; omit --zone to discover it"
            )
        matches = matches_in_zone
    if len(matches) > 1:
        raise RuntimeError(f"Multiple workers named {instance_name}; specify --zone")
    if matches:
        zone = matches[0]["zone"].rsplit("/", 1)[-1]
        print(f"[*] Deleting GCP instance '{instance_name}' in zone {zone}...")
        res = run_gcloud(
            [
                "compute",
                "instances",
                "delete",
                instance_name,
                f"--project={project_id}",
                f"--zone={zone}",
                "--quiet",
            ],
            config,
        )
        print(res.stdout)
    else:
        print(f"[*] GCP worker '{instance_name}' is already absent; checking Headscale state.")

    # Check Headscale for leftover node record
    print(f"[*] Checking Headscale nodes for '{instance_name}'...")
    try:
        nodes_res = subprocess.run(
            [
                "docker",
                "compose",
                "-f",
                str(HEADSCALE_COMPOSE),
                "exec",
                "-T",
                "headscale",
                "headscale",
                "nodes",
                "list",
                "-o",
                "json",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        nodes: list[dict[str, Any]] = json.loads(nodes_res.stdout)
        for n in nodes:
            if n.get("name") == instance_name or n.get("givenName") == instance_name:
                node_id = n.get("id")
                print(f"[*] Purging node ID {node_id} from Headscale...")
                subprocess.run(
                    [
                        "docker",
                        "compose",
                        "-f",
                        str(HEADSCALE_COMPOSE),
                        "exec",
                        "-T",
                        "headscale",
                        "headscale",
                        "nodes",
                        "delete",
                        "-i",
                        str(node_id),
                        "--force",
                    ],
                    check=False,
                )
    except Exception as e:
        print(f"Notice: Headscale node cleanup check skipped: {e}")

    print(f"[SUCCESS] Worker '{instance_name}' destroyed.")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    """Show status of Headscale nodes on the tailnet."""
    subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            str(HEADSCALE_COMPOSE),
            "exec",
            "-T",
            "headscale",
            "headscale",
            "nodes",
            "list",
        ],
        check=True,
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="GCP Spot CI Worker Management for Woodpecker & Headscale",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # create
    p_create = subparsers.add_parser("create", help="Provision a new GCP Spot CI worker")
    p_create.add_argument(
        "--profile",
        choices=list(load_settings().profiles),
        help="Profile from workers.toml (default: standard)",
    )
    p_create.add_argument("--name", help="Custom instance name (default: auto-timestamped)")
    p_create.add_argument("--project", help="GCP Project ID (overrides workers.toml)")
    p_create.add_argument("--zone", help="GCP zone (disables candidate fallback)")
    p_create.add_argument("--machine-type", help="Machine type (e.g. e2-standard-4)")
    p_create.add_argument(
        "--labels", help="Woodpecker agent labels (e.g. 'size=large,provider=gcp')"
    )
    p_create.add_argument(
        "--lifetime",
        type=int,
        help="Max lifetime in minutes before deletion (at most the profile's lifetime_minutes)",
    )
    p_create.set_defaults(func=cmd_create)

    # list
    p_list = subparsers.add_parser("list", help="List active GCP spot workers")
    p_list.add_argument("--project", help="GCP Project ID (overrides workers.toml)")
    p_list.add_argument(
        "--json", action="store_true", help="JSON name, zone and status (used by the autoscaler)"
    )
    p_list.set_defaults(func=cmd_list)

    # destroy
    p_destroy = subparsers.add_parser("destroy", help="Destroy a GCP spot worker")
    p_destroy.add_argument("name", help="Instance name to delete")
    p_destroy.add_argument("--project", help="GCP Project ID (overrides workers.toml)")
    p_destroy.add_argument("--zone", help="GCP zone (default: looked up)")
    p_destroy.set_defaults(func=cmd_destroy)

    # status
    p_status = subparsers.add_parser("status", help="Show Headscale tailnet nodes")
    p_status.set_defaults(func=cmd_status)

    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
