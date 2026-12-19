#!/usr/bin/env python3
"""
Woodpecker CI Queue Autoscaler for GCP Spot Workers.

Monitors Woodpecker CI queue via REST API and automatically spins up
Independent Spot instances on GCP for ready workflows,
and tears them down when builds finish.

Zero external dependencies - Python stdlib only.
"""

from __future__ import annotations

import functools
import json
import logging
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import workers_config

SCRIPT_DIR = Path(__file__).resolve().parent
STATE_FILE = SCRIPT_DIR / ".autoscaler_state.json"
TELEMETRY_SPOOL = SCRIPT_DIR / ".telemetry_spool.jsonl"
TELEMETRY_SPOOL_MAX_BYTES = 10 * 1024 * 1024
WORKER_SCRIPT = SCRIPT_DIR / "worker.py"
_LAST_SPAWN_META: dict[str, dict[str, Any]] = {}


def emit_telemetry(kind: str, payload: dict[str, Any]) -> None:
    """Append one JSONL telemetry record to the local spool. Strictly fail-open."""
    try:
        if TELEMETRY_SPOOL.is_file() and TELEMETRY_SPOOL.stat().st_size >= TELEMETRY_SPOOL_MAX_BYTES:
            return
        record = {"kind": kind, "payload": {"ts": time.time(), **payload}}
        line = json.dumps(record, separators=(",", ":")) + "\n"
        with open(TELEMETRY_SPOOL, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


def _parse_worker_result(output: str) -> dict[str, Any] | None:
    prefix = "CI_WORKER_RESULT_JSON="
    for line in reversed((output or "").splitlines()):
        if line.startswith(prefix):
            try:
                data = json.loads(line[len(prefix) :])
                return data if isinstance(data, dict) else None
            except ValueError:
                return None
    return None

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("gcp-ci-autoscaler")

RUNNING = True

# Fixed policy: no CI job (Woodpecker workflow) outlives its worker VM, whose lifetime
# is its profile's lifetime_minutes (an hour by default, two hours at most). The job
# wrapper and the VM deadline normally end a job first; the reaper catches a workflow
# whose agent vanished, which Woodpecker otherwise shows as running indefinitely
# (pipeline 205 ran for 24 hours that way). It cancels at the longest profile
# lifetime, since a workflow does not say which profile ran it; the liveness check
# below catches a vanished agent much sooner.
JOB_LIMIT_SECONDS = workers_config.DEFAULT_LIFETIME_MINUTES * 60
# GCP deletes a VM at its lifetime; a worker still tracked this much later is stale.
WORKER_MAX_AGE_MARGIN_SECONDS = 5 * 60
# Seal reusable VMs before their fixed lifetime so Woodpecker never assigns them a
# fresh workflow that run-and-log.sh would then kill with exit 124.
AGING_SEAL_MARGIN_SECONDS = 18 * 60
REAP_INTERVAL_SECONDS = 60
REAP_LOOKBACK_SECONDS = 3 * 24 * 60 * 60
REAP_MAX_PAGES = 5


def signal_handler(signum: int, frame: Any) -> None:
    global RUNNING
    logger.info("Received termination signal, shutting down autoscaler loop...")
    RUNNING = False


signal.signal(signal.SIGINT, signal_handler)
signal.signal(signal.SIGTERM, signal_handler)


def load_state() -> dict[str, Any]:
    """Load tracked workers state from disk."""
    if not STATE_FILE.is_file():
        return {"workers": {}}
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
            if not isinstance(state, dict):
                raise ValueError("Autoscaler state must be an object")
            return state
    except Exception as e:
        logger.warning("Could not read %s, starting fresh state: %s", STATE_FILE, e)
        return {"workers": {}}


def save_state(state: dict[str, Any]) -> None:
    """Save tracked workers state to disk."""
    try:
        temporary = STATE_FILE.with_suffix(".tmp")
        with open(temporary, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
        temporary.replace(STATE_FILE)
    except Exception as e:
        logger.error("Failed to write state file %s: %s", STATE_FILE, e)


def api_request(
    server_url: str,
    token: str,
    path: str,
    method: str = "GET",
    body: dict[str, Any] | None = None,
) -> Any:
    """Call the Woodpecker REST API and return the decoded JSON body (or None)."""
    url = f"{server_url.rstrip('/')}{path}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": "gcp-ci-autoscaler/1.0",
    }
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=10) as resp:
        payload = resp.read()
    return json.loads(payload.decode("utf-8")) if payload.strip() else None


def fetch_queue_info(server_url: str, token: str) -> dict[str, Any] | None:
    """Query Woodpecker /api/queue/info."""
    try:
        result = api_request(server_url, token, "/api/queue/info")
        if not isinstance(result, dict):
            raise ValueError("Queue response must be an object")
        return result
    except urllib.error.HTTPError as e:
        if e.code == 401:
            logger.error("Authentication failed: WOODPECKER_API_TOKEN is invalid or unauthorized.")
        else:
            logger.error("HTTP error querying queue info: %s %s", e.code, e.reason)
    except Exception as e:
        logger.error("Error connecting to Woodpecker server at %s: %s", server_url, e)
    return None


AGENT_PAGES = 10


def find_agent(server_url: str, token: str, name: str) -> dict[str, Any] | None:
    """The Woodpecker agent a worker registered; agents use the VM name as hostname."""
    for page in range(1, AGENT_PAGES + 1):
        agents = api_request(server_url, token, f"/api/agents?page={page}&perPage=100")
        if not agents:
            return None
        for agent in agents:
            if agent.get("name") == name:
                return dict(agent)
    return None


def seal_agent(server_url: str, token: str, name: str) -> dict[str, Any] | None:
    """Mark a worker's agent no_schedule so Woodpecker gives it no new workflow.

    Its running workflow continues. Returns the agent, or None if it never registered.
    """
    agent = find_agent(server_url, token, name)
    if agent is None:
        return None
    if not agent.get("no_schedule"):
        # PATCH replaces the name as well, so send it back unchanged.
        api_request(
            server_url,
            token,
            f"/api/agents/{agent['id']}",
            method="PATCH",
            body={"name": agent["name"], "no_schedule": True},
        )
        logger.info("Stopped new work for worker '%s' (agent %s).", name, agent["id"])
    return agent


def seal_single_use(server_url: str, token: str, name: str) -> bool:
    """seal_agent for a busy single-use worker; True once its agent takes no new work."""
    try:
        return seal_agent(server_url, token, name) is not None
    except Exception as e:
        logger.error("Could not stop new work for worker '%s'; retrying: %s", name, e)
        return False


def drain_agent(server_url: str, token: str, name: str) -> bool:
    """Stop Woodpecker scheduling on a worker; True when it is safe to delete.

    Deleting a VM from a queue snapshot races with assignment: Woodpecker can hand
    the agent a workflow while the VM is being deleted, and that workflow is then
    orphaned (pipeline 83). So: mark the agent no_schedule, then re-read the queue.
    An agent that never registered is safe to delete. Any API failure keeps the VM;
    GCP still deletes it at its fixed lifetime.
    """
    try:
        agent = seal_agent(server_url, token, name)
        if agent is None:
            return True
        qinfo = fetch_queue_info(server_url, token)
        if qinfo is None:
            return False
        for task in qinfo.get("running") or []:
            if task.get("agent_name") == name or task.get("agent_id") == agent["id"]:
                logger.info(
                    "Worker '%s' took a workflow before it was drained; deleting it after that.",
                    name,
                )
                return False
        return True
    except Exception as e:
        logger.error("Could not drain worker '%s'; keeping it for now: %s", name, e)
        return False


def overdue_workflows(pipeline: dict[str, Any], now: float, limit: int) -> list[dict[str, Any]]:
    """Workflows still marked running after the fixed job limit."""
    return [
        workflow
        for workflow in pipeline.get("workflows") or []
        if workflow.get("state") == "running"
        and workflow.get("started")
        and now - workflow["started"] >= limit
    ]


def running_pipelines(
    server_url: str, token: str, now: float, min_age: float
) -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
    """(repo, pipeline detail) for each running pipeline started at least ``min_age`` ago."""
    for repo in api_request(server_url, token, "/api/user/repos") or []:
        if not repo.get("active", True):
            continue
        repo_id = repo["id"]
        for page in range(1, REAP_MAX_PAGES + 1):
            pipelines = api_request(
                server_url,
                token,
                f"/api/repos/{repo_id}/pipelines?page={page}&perPage=50&per_page=50",
            )
            if not pipelines:
                break
            for summary in pipelines:
                if summary.get("status") != "running" or not summary.get("started"):
                    continue
                if now - summary["started"] < min_age:
                    continue
                number = summary["number"]
                pipeline = api_request(
                    server_url, token, f"/api/repos/{repo_id}/pipelines/{number}"
                )
                yield repo, {"number": number, **(pipeline or {})}
            if min(p.get("created") or now for p in pipelines) < now - REAP_LOOKBACK_SECONDS:
                break


def cancel_pipeline(server_url: str, token: str, repo_id: int, number: int) -> bool:
    try:
        api_request(
            server_url, token, f"/api/repos/{repo_id}/pipelines/{number}/cancel", method="POST"
        )
        return True
    except Exception as e:
        logger.error("Could not cancel pipeline %s: %s", number, e)
        return False


def reap_overdue_pipelines(
    server_url: str, token: str, now: float, limit: int | None = None
) -> list[tuple[int, int]]:
    """Cancel every pipeline that has a workflow running past the fixed job limit.

    Woodpecker enforces timeouts on the agent, so a workflow whose agent or VM
    disappeared stays "running" on the server forever. Returns (repo id,
    pipeline number) pairs that were cancelled.
    """
    if limit is None:
        limit = job_limit_seconds()
    cancelled: list[tuple[int, int]] = []
    for repo, pipeline in running_pipelines(server_url, token, now, limit):
        overdue = overdue_workflows(pipeline, now, limit)
        if not overdue:
            continue
        number = pipeline["number"]
        for workflow in overdue:
            logger.error(
                "CI_TIME_LIMIT_EXCEEDED: %s pipeline %s workflow '%s' has been running "
                "%d minutes, past the fixed %d-minute CI job limit (agent %s). "
                "Cancelling the pipeline; rerun it if the stall was intermittent.",
                repo.get("full_name", repo["id"]),
                number,
                workflow.get("name"),
                (now - workflow["started"]) // 60,
                limit // 60,
                workflow.get("agent_id"),
            )
        if cancel_pipeline(server_url, token, repo["id"], number):
            cancelled.append((repo["id"], number))
            for workflow in overdue:
                emit_telemetry(
                    "provisioner_event",
                    {
                        "event_type": "pipeline_reaped",
                        "pipeline_number": number,
                        "workflow_name": str(workflow.get("name") or ""),
                        "reason": "lifetime_exceeded",
                        "duration_s": round(max(0.0, now - workflow["started"]), 3),
                        "detail": f"agent {workflow.get('agent_id')}",
                    },
                )
    return cancelled


def reap_safely(server_url: str, token: str, now: float) -> None:
    try:
        reap_overdue_pipelines(server_url, token, now)
    except Exception as e:
        logger.error("Overdue pipeline check failed: %s", e)


# Liveness check, every LIVENESS_INTERVAL_SECONDS. GCP can preempt a Spot VM at any
# time and nothing tells the autoscaler or Woodpecker (upstream #7063). Before this
# check, the dead VM stayed tracked: it held its share of the CPU budget, and a
# pending workflow of its size was "reserved" onto it every poll, so no replacement
# started until the worker age limit; its own workflow stayed "running" until the
# job-limit reaper (pipelines 429 and 430, a 64-vCPU mutation worker preempted after
# 4 minutes). The check stops tracking workers whose VM no longer runs and cancels
# running workflows whose agent is gone or silent.
LIVENESS_INTERVAL_SECONDS = 5 * 60
# A worker or workflow younger than this is never judged lost: its VM or agent may
# still be starting.
LOST_GRACE_SECONDS = 2 * 60
# Agents report health every few seconds; this long without contact means the agent died.
AGENT_SILENCE_SECONDS = 5 * 60
LIVE_INSTANCE_STATES = frozenset({"PROVISIONING", "STAGING", "RUNNING"})


def list_worker_instances() -> dict[str, str] | None:
    """GCP status of every CI worker VM, by name; None when the listing fails."""
    cmd = [sys.executable, str(WORKER_SCRIPT), "list", "--json"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=120)
        return {str(item["name"]): str(item.get("status", "")) for item in json.loads(proc.stdout)}
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as e:
        logger.error("Could not list worker VMs; skipping the lost-worker check: %s", e)
        return None


def prune_lost_workers(state: dict[str, Any], instances: dict[str, str], now: float) -> list[str]:
    """Stop tracking workers whose VM no longer runs, releasing their capacity."""
    workers = normalize_workers(state)
    lost = []
    for name, worker in list(workers.items()):
        if now - worker.get("created_at", now) < LOST_GRACE_SECONDS:
            continue
        status = instances.get(name)
        if status in LIVE_INSTANCE_STATES:
            continue
        logger.error(
            "WORKER_LOST: worker '%s' (profile %s) has no running VM (GCP status: %s), "
            "a Spot preemption or the end of its lifetime. Releasing its capacity.",
            name,
            worker.get("profile"),
            status or "absent",
        )
        # Deletes a VM left TERMINATED and the Headscale node; an absent VM is fine.
        # A stopped VM holds no vCPU quota, so the worker is untracked either way.
        destroy_worker(name)
        emit_telemetry(
            "provisioner_event",
            {
                "event_type": "worker_lost",
                "vm_name": name,
                "profile": str(worker.get("profile") or ""),
                "machine_type": str(worker.get("machine_type") or ""),
                "vcpus": worker_cpus(str(worker.get("profile") or "")),
                "region": str(worker.get("region") or ""),
                "zone": str(worker.get("zone") or ""),
                "reason": "preempted_or_lost",
                "duration_s": round(max(0.0, now - worker.get("created_at", now)), 3),
                "detail": f"gcp_status={status or 'absent'}",
            },
        )
        del workers[name]
        lost.append(name)
    if lost:
        save_state(state)
    return lost


def list_agents(server_url: str, token: str) -> dict[int, dict[str, Any]]:
    agents: dict[int, dict[str, Any]] = {}
    for page in range(1, AGENT_PAGES + 1):
        batch = api_request(server_url, token, f"/api/agents?page={page}&perPage=100")
        if not batch:
            break
        agents.update({agent["id"]: agent for agent in batch})
        if len(batch) < 100:
            break
    return agents


def orphan_reason(
    workflow: dict[str, Any], agents: dict[int, dict[str, Any]], lost: set[str], now: float
) -> str | None:
    """Why a running workflow can no longer finish, or None while its agent is alive."""
    if workflow.get("state") != "running" or not workflow.get("started"):
        return None
    agent_id = workflow.get("agent_id")
    if not agent_id or now - workflow["started"] < LOST_GRACE_SECONDS:
        return None
    agent = agents.get(agent_id)
    if agent is None:
        return f"agent {agent_id} no longer exists"
    if agent.get("name") in lost:
        return f"the VM of agent {agent_id} ('{agent['name']}') is gone"
    silent = now - (agent.get("last_contact") or 0)
    if silent >= AGENT_SILENCE_SECONDS:
        return (
            f"agent {agent_id} ('{agent.get('name')}') has been silent {silent // 60:.0f} minutes"
        )
    return None


def cancel_orphaned_pipelines(
    server_url: str, token: str, now: float, lost: set[str]
) -> list[tuple[int, int]]:
    """Cancel pipelines with a running workflow whose agent is gone or silent."""
    agents = list_agents(server_url, token)
    cancelled: list[tuple[int, int]] = []
    for repo, pipeline in running_pipelines(server_url, token, now, LOST_GRACE_SECONDS):
        reasons = [
            (workflow, reason)
            for workflow in pipeline.get("workflows") or []
            if (reason := orphan_reason(workflow, agents, lost, now))
        ]
        if not reasons:
            continue
        number = pipeline["number"]
        for workflow, reason in reasons:
            logger.error(
                "WORKFLOW_ORPHANED: %s pipeline %s workflow '%s' is marked running but %s. "
                "Cancelling the pipeline; rerun it.",
                repo.get("full_name", repo["id"]),
                number,
                workflow.get("name"),
                reason,
            )
        if cancel_pipeline(server_url, token, repo["id"], number):
            cancelled.append((repo["id"], number))
            for workflow, reason in reasons:
                emit_telemetry(
                    "provisioner_event",
                    {
                        "event_type": "workflow_orphaned",
                        "pipeline_number": number,
                        "workflow_name": str(workflow.get("name") or ""),
                        "reason": "agent_gone_or_silent",
                        "duration_s": round(max(0.0, now - (workflow.get("started") or now)), 3),
                        "detail": reason,
                    },
                )
    return cancelled


def check_liveness(state: dict[str, Any], server_url: str, token: str, now: float) -> None:
    """Release lost workers, then cancel the workflows they (or any dead agent) orphaned."""
    instances = list_worker_instances()
    lost = set(prune_lost_workers(state, instances, now)) if instances is not None else set()
    try:
        cancel_orphaned_pipelines(server_url, token, now, lost)
    except Exception as e:
        logger.error("Orphaned workflow check failed: %s", e)


def spawn_worker(profile: str, instance_name: str) -> bool:
    """Launch worker.py create --profile <profile> --name <name>."""
    logger.info("Spawning GCP Spot worker '%s' with profile '%s'...", instance_name, profile)
    cmd = [
        sys.executable,
        str(WORKER_SCRIPT),
        "create",
        "--profile",
        profile,
        "--name",
        instance_name,
    ]
    started = time.monotonic()
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
        logger.info("Worker '%s' provisioned successfully.\n%s", instance_name, proc.stdout)
        meta = _parse_worker_result(proc.stdout) or {}
        attempts = meta.get("attempts") if isinstance(meta.get("attempts"), list) else []
        failed_attempts = [a for a in attempts if isinstance(a, dict) and not a.get("ok")]
        for att in failed_attempts:
            emit_telemetry(
                "provisioner_event",
                {
                    "event_type": "spawn_fallback",
                    "vm_name": instance_name,
                    "profile": profile,
                    "machine_type": str(att.get("machine_type") or ""),
                    "vcpus": worker_cpus(profile),
                    "region": str(att.get("region") or ""),
                    "zone": str(att.get("zone") or ""),
                    "reason": str(att.get("reason") or "fallback"),
                    "duration_s": float(att.get("elapsed_s") or 0.0),
                    "detail": str(att.get("detail") or ""),
                },
            )
        _LAST_SPAWN_META[instance_name] = {
            "machine_type": str(meta.get("machine_type") or ""),
            "region": str(meta.get("region") or ""),
            "zone": str(meta.get("zone") or ""),
        }
        emit_telemetry(
            "provisioner_event",
            {
                "event_type": "spawn_ok",
                "vm_name": instance_name,
                "profile": profile,
                "machine_type": str(meta.get("machine_type") or ""),
                "vcpus": int(meta.get("vcpus") or worker_cpus(profile)),
                "region": str(meta.get("region") or ""),
                "zone": str(meta.get("zone") or ""),
                "reason": "ok",
                "duration_s": float(meta.get("provision_s") or round(time.monotonic() - started, 3)),
                "fallback_attempts": len(failed_attempts),
            },
        )
        return True
    except subprocess.CalledProcessError as e:
        logger.error(
            "Failed to provision worker '%s':\nStdout: %s\nStderr: %s",
            instance_name,
            e.stdout,
            e.stderr,
        )
        meta = _parse_worker_result(e.stderr or "") or {}
        attempts = meta.get("attempts") if isinstance(meta.get("attempts"), list) else []
        last = attempts[-1] if attempts and isinstance(attempts[-1], dict) else {}
        emit_telemetry(
            "provisioner_event",
            {
                "event_type": "spawn_failed",
                "vm_name": instance_name,
                "profile": profile,
                "machine_type": str(last.get("machine_type") or ""),
                "vcpus": worker_cpus(profile),
                "region": str(last.get("region") or ""),
                "zone": str(last.get("zone") or ""),
                "reason": str(last.get("reason") or "error"),
                "duration_s": float(meta.get("provision_s") or round(time.monotonic() - started, 3)),
                "fallback_attempts": len(attempts),
                "detail": str(last.get("detail") or " ".join((e.stderr or "").split())[:300]),
            },
        )
        return False


def destroy_worker(instance_name: str) -> bool:
    """Launch worker.py destroy <name>."""
    logger.info("Destroying GCP Spot worker '%s'...", instance_name)
    cmd = [
        sys.executable,
        str(WORKER_SCRIPT),
        "destroy",
        instance_name,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
        logger.info("Worker '%s' destroyed successfully.\n%s", instance_name, proc.stdout)
        return True
    except subprocess.CalledProcessError as e:
        logger.error(
            "Failed to destroy worker '%s':\nStdout: %s\nStderr: %s",
            instance_name,
            e.stdout,
            e.stderr,
        )
        return False


def label_value(task_labels: Any, key: str) -> str:
    """Read labels from current API maps and legacy list/string forms."""
    if isinstance(task_labels, dict):
        return str(task_labels.get(key, ""))
    entries = task_labels.split(",") if isinstance(task_labels, str) else task_labels
    if isinstance(entries, list):
        for item in entries:
            label, separator, value = str(item).partition("=")
            if separator and label.strip() == key:
                return value.strip()
    return ""


# From workers.toml, refreshed every poll (apply_profiles). PROFILE_CPUS: vCPUs of each
# profile, which the CPU budget counts. SIZE_PROFILES: workflow `size` label -> profile.
# PROFILE_LIFETIMES: VM lifetime of each profile, in seconds.
PROFILE_CPUS: dict[str, int] = {}
SIZE_PROFILES: dict[str, str] = {}
SINGLE_USE_PROFILES: set[str] = set()
PROFILE_LIFETIMES: dict[str, int] = {}


def apply_profiles(settings: workers_config.Settings) -> None:
    PROFILE_CPUS.clear()
    PROFILE_CPUS.update(settings.profile_cpus())
    PROFILE_LIFETIMES.clear()
    PROFILE_LIFETIMES.update(
        {name: minutes * 60 for name, minutes in settings.lifetime_minutes().items()}
    )
    SIZE_PROFILES.clear()
    SIZE_PROFILES.update(settings.size_profiles())
    SINGLE_USE_PROFILES.clear()
    SINGLE_USE_PROFILES.update(settings.single_use_profiles())


def job_limit_seconds() -> int:
    """The longest VM lifetime of any profile: no workflow can run longer."""
    return max(PROFILE_LIFETIMES.values(), default=JOB_LIMIT_SECONDS)


def worker_lifetime_seconds(profile: str) -> int:
    """A profile that left workers.toml keeps the longest lifetime, like worker_cpus."""
    return PROFILE_LIFETIMES.get(profile, job_limit_seconds())


def worker_cpus(profile: str) -> int:
    """A worker whose profile left workers.toml still holds its VM: count it at the
    largest size rather than letting it slip out of the budget."""
    return PROFILE_CPUS.get(profile, max(PROFILE_CPUS.values(), default=0))


def task_profile(task: dict[str, Any]) -> str | None:
    """Only ready GCP workflows with a supported size request capacity."""
    if label_value(task.get("labels"), "provider") != "gcp":
        return None
    return SIZE_PROFILES.get(label_value(task.get("labels"), "size"))


def normalize_workers(state: dict[str, Any]) -> dict[str, Any]:
    """Migrate profile-keyed state without losing ownership of live VMs."""
    workers = {}
    for key, worker in state.setdefault("workers", {}).items():
        worker.setdefault("profile", key)
        workers[worker["name"]] = worker
    state["workers"] = workers
    return workers


def compatible(worker: dict[str, Any], profile: str) -> bool:
    return worker["profile"] in {profile, "combined"}


Drain = Callable[[str], bool]


def retire_worker(
    name: str,
    workers: dict[str, Any],
    state: dict[str, Any],
    drain: Drain | None = None,
    *,
    reason: str = "retired",
    now: float | None = None,
) -> bool:
    """Delete a worker. With ``drain``, first stop new work reaching it; a worker
    that took a workflow meanwhile is kept (and marked draining) until idle."""
    if drain is not None and not drain(name):
        workers[name]["draining"] = True
        save_state(state)
        return False
    if not destroy_worker(name):
        return False
    worker = workers[name]
    ts = time.time() if now is None else now
    emit_telemetry(
        "provisioner_event",
        {
            "event_type": "worker_retired",
            "vm_name": name,
            "profile": str(worker.get("profile") or ""),
            "machine_type": str(worker.get("machine_type") or ""),
            "vcpus": worker_cpus(str(worker.get("profile") or "")),
            "region": str(worker.get("region") or ""),
            "zone": str(worker.get("zone") or ""),
            "reason": reason,
            "duration_s": round(max(0.0, ts - worker.get("created_at", ts)), 3),
        },
    )
    del workers[name]
    save_state(state)
    return True


def busy_workers(qinfo: dict[str, Any], workers: dict[str, Any]) -> set[str]:
    """Protect named running agents, conservatively handling legacy queue responses."""
    busy = set()
    for task in qinfo.get("running", []) or []:
        name = task.get("agent_name")
        if name in workers:
            busy.add(name)
        elif not name and (profile := task_profile(task)):
            busy.update(name for name, worker in workers.items() if compatible(worker, profile))
    return busy


def make_room(
    workers: dict[str, Any],
    reserved: set[str],
    profile: str,
    state: dict[str, Any],
    max_workers: int,
    max_cpus: int,
    drain: Drain | None = None,
) -> bool:
    """Reclaim unused workers when a different size needs the capacity budget."""

    def fits() -> bool:
        cpus = sum(worker_cpus(w["profile"]) for w in workers.values())
        return len(workers) < max_workers and cpus + worker_cpus(profile) <= max_cpus

    needed_cpus = worker_cpus(profile)
    reserved_count = sum(1 for name in workers if name in reserved)
    reserved_cpus = sum(
        worker_cpus(worker["profile"]) for name, worker in workers.items() if name in reserved
    )
    if reserved_count >= max_workers or reserved_cpus + needed_cpus > max_cpus:
        return False

    for name in list(workers):
        if fits():
            return True
        if name not in reserved and not retire_worker(
            name, workers, state, drain, reason="make_room_reclaim"
        ):
            return False
    return fits()


def _find_available_worker(workers: dict[str, Any], reserved: set[str], profile: str) -> str | None:
    """Pick an unreserved, non-draining worker compatible with ``profile``.

    Prefers an exact profile match over a legacy ``combined`` worker, and an
    already-warm worker over a still-booting one.
    """
    candidates = [
        (name, worker)
        for name, worker in workers.items()
        if name not in reserved and compatible(worker, profile) and not worker.get("draining")
    ]
    if not candidates:
        return None
    candidates.sort(
        key=lambda item: (
            item[1]["profile"] != profile,
            not item[1].get("seen_running"),
        )
    )
    return candidates[0][0]


def _reserve_pending_workers(
    pending: list[dict[str, Any]],
    workers: dict[str, Any],
    reserved: set[str],
    now: float,
) -> list[str]:
    """Reserve existing warm or booting workers for matching pending workflows.

    Runs before capacity reclamation so ``make_room`` cannot delete a still-booting
    or idle worker that a later pending workflow of its profile needs. Returns the
    profiles of pending workflows that still need a new VM.
    """
    unmatched: list[str] = []
    for task in pending:
        profile = task_profile(task)
        if profile is None:
            continue
        available = _find_available_worker(workers, reserved, profile)
        if available is not None:
            reserved.add(available)
            workers[available]["last_busy"] = now
        else:
            unmatched.append(profile)
    return unmatched


def is_aging(worker: dict[str, Any], now: float) -> bool:
    """True once a worker has less than AGING_SEAL_MARGIN_SECONDS of lifetime left."""
    lifetime = worker_lifetime_seconds(str(worker.get("profile") or ""))
    created_at = float(worker.get("created_at", now))
    return lifetime > AGING_SEAL_MARGIN_SECONDS and (
        now - created_at >= lifetime - AGING_SEAL_MARGIN_SECONDS
    )


def seal_single_use_workers(
    workers: dict[str, Any],
    busy: set[str],
    state: dict[str, Any],
    seal: Drain | None,
    now: float | None = None,
) -> None:
    """Stop Woodpecker giving a busy single-use or aging worker a second workflow.

    Its current workflow continues; once it ends, manage_queue deletes the VM and a
    pending workflow of that size gets a fresh one with its full lifetime.
    The seal is checked on every poll while the worker is busy, not set once: in
    pipeline 441 an agent sealed a second after it registered was back to
    no_schedule=false when its workflow ended, and took the next shard. seal_agent
    only sends a PATCH when the flag is off.
    """
    if seal is None:
        return
    for name in busy:
        worker = workers[name]
        reason = (
            "single_use"
            if worker["profile"] in SINGLE_USE_PROFILES
            else ("aging" if now is not None and is_aging(worker, now) else "")
        )
        if reason and seal(name) and not worker.get("sealed"):
            worker.update(sealed=True, draining=True, seal_reason=reason)
            emit_telemetry(
                "provisioner_event",
                {
                    "event_type": "worker_sealed",
                    "vm_name": name,
                    "profile": str(worker.get("profile") or ""),
                    "machine_type": str(worker.get("machine_type") or ""),
                    "vcpus": worker_cpus(str(worker.get("profile") or "")),
                    "region": str(worker.get("region") or ""),
                    "zone": str(worker.get("zone") or ""),
                    "reason": reason,
                },
            )
            save_state(state)


def manage_queue(
    qinfo: dict[str, Any],
    state: dict[str, Any],
    idle_timeout: int,
    now: float,
    max_workers: int = 4,
    max_cpus: int = 64,
    startup_timeout: int = 300,
    drain: Drain | None = None,
    seal: Drain | None = None,
) -> None:
    """Allocate one capacity-1 agent per ready workflow, including booting agents.

    ``drain`` (see drain_agent) runs before an idle or unneeded worker is deleted,
    so Woodpecker cannot hand it a workflow while its VM is being deleted.
    ``seal`` (see seal_single_use) stops new work reaching a busy single-use worker.
    """
    if qinfo.get("paused"):
        return
    workers = normalize_workers(state)
    busy = busy_workers(qinfo, workers)
    for name, worker in list(workers.items()):
        age = now - worker.get("created_at", now)
        lifetime = worker_lifetime_seconds(worker.get("profile", ""))
        if age >= lifetime + WORKER_MAX_AGE_MARGIN_SECONDS:
            # GCP deletes the VM at its lifetime; never keep or protect it longer.
            logger.error(
                "CI_TIME_LIMIT_EXCEEDED: worker '%s' is %d minutes old, past its profile's "
                "fixed %d-minute lifetime; deleting it.",
                name,
                age // 60,
                lifetime // 60,
            )
            retire_worker(name, workers, state, reason="lifetime_exceeded", now=now)
            busy.discard(name)
    for name in busy:
        worker = workers[name]
        if not worker.get("seen_running"):
            worker["first_busy_at"] = now
            emit_telemetry(
                "provisioner_event",
                {
                    "event_type": "worker_busy",
                    "vm_name": name,
                    "profile": str(worker.get("profile") or ""),
                    "machine_type": str(worker.get("machine_type") or ""),
                    "vcpus": worker_cpus(str(worker.get("profile") or "")),
                    "region": str(worker.get("region") or ""),
                    "zone": str(worker.get("zone") or ""),
                    "reason": "first_job",
                    "duration_s": round(max(0.0, now - worker.get("created_at", now)), 3),
                },
            )
        worker.update(last_busy=now, seen_running=True)
    seal_single_use_workers(workers, busy, state, seal, now=now)
    for name, worker in list(workers.items()):
        if name in busy:
            continue
        expired = (
            not worker.get("seen_running")
            and now - worker.get("created_at", now) >= startup_timeout
        )
        idle = now - worker.get("last_busy", now) >= idle_timeout
        aging = is_aging(worker, now)
        # A sealed (single-use or aging) worker finished its workflow: delete it now.
        if expired or idle or aging or worker.get("sealed"):
            reason = (
                f"{worker['seal_reason']}_done"
                if worker.get("sealed") and worker.get("seal_reason")
                else "single_use_done"
                if worker.get("sealed")
                else "aging_retire"
                if aging
                else "startup_timeout"
                if expired
                else "idle_timeout"
            )
            retire_worker(name, workers, state, drain, reason=reason, now=now)

    reserved = set(busy)
    unmatched_profiles = _reserve_pending_workers(
        qinfo.get("pending", []) or [], workers, reserved, now
    )
    failed_profiles: set[str] = set()
    for profile in unmatched_profiles:
        if profile in failed_profiles or not make_room(
            workers, reserved, profile, state, max_workers, max_cpus, drain
        ):
            continue
        # Names remain unique for several allocations in the same poll and after restart.
        name = f"gcp-spot-{profile}-{time.time_ns()}"
        if not spawn_worker(profile, name):
            failed_profiles.add(profile)
            continue
        meta = _LAST_SPAWN_META.pop(name, {})
        workers[name] = {
            "name": name,
            "profile": profile,
            "created_at": now,
            "last_busy": now,
            **{k: v for k, v in meta.items() if v},
        }
        reserved.add(name)
        save_state(state)
    save_state(state)


def build_fleet_snapshot(
    qinfo: dict[str, Any],
    state: dict[str, Any],
    max_cpus: int,
) -> dict[str, Any]:
    """Summarize live worker fleet, vCPU budget utilization, and pending queue depth."""
    workers = state.get("workers") or {}
    busy = busy_workers(qinfo, workers)
    draining = sum(1 for w in workers.values() if w.get("draining"))
    used_vcpus = sum(worker_cpus(str(w.get("profile") or "")) for w in workers.values())
    pending = qinfo.get("pending") or []
    running = qinfo.get("running") or []
    counts = {"small": 0, "medium": 0, "standard": 0, "heavy": 0}
    quota_blocked = False
    for task in pending:
        if label_value(task.get("labels"), "provider") != "gcp":
            continue
        size = label_value(task.get("labels"), "size")
        if size in counts:
            counts[size] += 1
        prof = task_profile(task)
        if prof and used_vcpus + worker_cpus(prof) > max_cpus:
            quota_blocked = True
    return {
        "active_workers": len(workers),
        "busy_workers": len(busy),
        "idle_workers": max(0, len(workers) - len(busy)),
        "draining_workers": draining,
        "used_vcpus": used_vcpus,
        "max_vcpus": max_cpus,
        "pending_total": len(pending),
        "pending_small": counts["small"],
        "pending_medium": counts["medium"],
        "pending_standard": counts["standard"],
        "pending_heavy": counts["heavy"],
        "running_total": len(running),
        "quota_blocked": 1 if quota_blocked else 0,
        "paused": 1 if qinfo.get("paused") else 0,
    }


def load_settings(
    previous: workers_config.Settings | None,
) -> workers_config.Settings | None:
    """Reload workers.toml; on a bad edit keep running on the last good settings."""
    try:
        settings = workers_config.load_settings()
    except (OSError, ValueError) as e:
        logger.error("Invalid %s, keeping the previous settings: %s", workers_config.CONFIG_FILE, e)
        return previous
    apply_profiles(settings)
    return settings


def run_loop() -> None:
    logger.info("Starting GCP Spot CI Autoscaler service...")
    state = load_state()
    last_reap = 0.0
    last_liveness = 0.0
    last_snapshot_ts = 0.0
    last_snapshot_sig: tuple[Any, ...] | None = None
    settings: workers_config.Settings | None = None
    reported_ignored: list[str] = []

    while RUNNING:
        settings = load_settings(settings)
        if settings is None:
            time.sleep(30)
            continue
        secrets, ignored = workers_config.load_secrets()
        if ignored != reported_ignored:
            reported_ignored = ignored
            if ignored:
                logger.warning(workers_config.ignored_keys_message(ignored))
        server_url = settings.server_url
        token = secrets.get("WOODPECKER_API_TOKEN", "").strip()
        poll_interval = settings.poll_interval_seconds

        if not token:
            logger.warning(
                "WOODPECKER_API_TOKEN is not set in %s. Waiting for token to be configured...",
                workers_config.ENV_FILE,
            )
            time.sleep(poll_interval * 2)
            continue

        # Before the queue pass, so capacity a lost worker held is reused this poll.
        if time.time() - last_liveness >= LIVENESS_INTERVAL_SECONDS:
            last_liveness = time.time()
            check_liveness(state, server_url, token, last_liveness)

        qinfo = fetch_queue_info(server_url, token)
        if qinfo is not None:
            poll_now = time.time()
            manage_queue(
                qinfo,
                state,
                settings.idle_timeout_seconds,
                poll_now,
                max_workers=settings.max_workers,
                max_cpus=settings.max_total_cpus,
                startup_timeout=settings.worker_startup_timeout_seconds,
                drain=functools.partial(drain_agent, server_url, token),
                seal=functools.partial(seal_single_use, server_url, token),
            )
            snap = build_fleet_snapshot(qinfo, state, settings.max_total_cpus)
            sig = tuple(snap.values())
            active_now = snap["active_workers"] > 0 or snap["pending_total"] > 0
            min_gap = 15.0 if active_now else 60.0
            if sig != last_snapshot_sig or (poll_now - last_snapshot_ts) >= min_gap:
                emit_telemetry("fleet_snapshot", snap)
                last_snapshot_ts = poll_now
                last_snapshot_sig = sig

        if time.time() - last_reap >= REAP_INTERVAL_SECONDS:
            last_reap = time.time()
            reap_safely(server_url, token, last_reap)

        # Sleep for poll interval
        for _ in range(poll_interval):
            if not RUNNING:
                break
            time.sleep(1)

    logger.info("Autoscaler stopped cleanly.")


if __name__ == "__main__":
    run_loop()
