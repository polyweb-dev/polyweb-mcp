"""Autoscaler capacity and lifecycle checks without cloud allocation."""

import copy
import tempfile
import unittest
import unittest.mock
from pathlib import Path
from unittest.mock import patch

import autoscaler
import workers_config

# The committed workers.toml drives profile routing and the CPU budget.
autoscaler.apply_profiles(workers_config.load_settings())


def task(size="standard", name=None, provider="gcp"):
    return {"labels": {"size": size, "provider": provider}, "agent_name": name}


def max_age(profile="standard"):
    return autoscaler.worker_lifetime_seconds(profile) + autoscaler.WORKER_MAX_AGE_MARGIN_SECONDS


def worker(name="vm", profile="standard", **extra):
    return {"name": name, "profile": profile, "created_at": 900, "last_busy": 990, **extra}


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.spawn = self.enterContext(patch.object(autoscaler, "spawn_worker", return_value=True))
        self.destroy = self.enterContext(
            patch.object(autoscaler, "destroy_worker", return_value=True)
        )
        self.enterContext(patch.object(autoscaler, "save_state"))
        self.enterContext(patch.object(autoscaler, "emit_telemetry"))

    def manage(self, queue, state=None, now=1000, **limits):
        if state is None:
            state = {"workers": {}}
        autoscaler.manage_queue(queue, state, 120, now, **limits)
        return state

    def test_two_standard_workflows_get_separate_vms(self):
        state = self.manage({"pending": [task(), task()]})
        self.assertEqual(self.spawn.call_count, 2)
        self.assertEqual(len(state["workers"]), 2)
        self.assertEqual({w["profile"] for w in state["workers"].values()}, {"standard"})

    def test_mixed_pipeline_is_no_longer_serialized_on_combined_worker(self):
        state = self.manage({"pending": [task("heavy"), task()]}, max_cpus=80)
        self.assertEqual(
            {w["profile"] for w in state["workers"].values()}, {"mutation", "standard"}
        )

    def test_booting_workers_are_counted_across_polls_and_restart(self):
        queue = {"pending": [task(), task()]}
        state = self.manage(queue)
        restored = copy.deepcopy(state)
        self.manage(queue, restored, now=1005)
        self.assertEqual(self.spawn.call_count, 2)

    def test_running_worker_does_not_cover_pending_capacity(self):
        state = {"workers": {"vm": worker()}}
        self.manage({"running": [task(name="vm")], "pending": [task()]}, state)
        self.spawn.assert_called_once()
        self.destroy.assert_not_called()
        self.assertTrue(state["workers"]["vm"]["seen_running"])

    def test_named_running_worker_is_protected_even_for_unrecognized_labels(self):
        state = {"workers": {"vm": worker(last_busy=1)}}
        self.manage({"running": [task(provider="other", name="vm")]}, state)
        self.destroy.assert_not_called()

    def test_legacy_profile_keyed_state_preserves_active_worker(self):
        state = {"workers": {"standard": worker(last_busy=1)}}
        self.manage({"running": [task(name="vm")]}, state)
        self.assertEqual(set(state["workers"]), {"vm"})
        self.spawn.assert_not_called()
        self.destroy.assert_not_called()

    def test_legacy_combined_worker_without_profile_can_drain(self):
        state = {"workers": {"combined": {"name": "old", "last_busy": 1}}}
        self.manage({"running": [task(name="old")]}, state)
        self.destroy.assert_not_called()
        self.assertEqual(state["workers"]["old"]["profile"], "combined")

    def test_legacy_running_response_without_agent_name_is_conservative(self):
        state = {"workers": {"standard": worker(last_busy=1)}}
        self.manage({"running": [task()]}, state)
        self.destroy.assert_not_called()

    def test_worker_count_cap(self):
        state = self.manage({"pending": [task()] * 5}, max_workers=2)
        self.assertEqual(len(state["workers"]), 2)

    def test_cpu_budget_limits_standard_workers(self):
        state = self.manage({"pending": [task()] * 5}, max_cpus=32)
        self.assertEqual(len(state["workers"]), 2)

    def test_committed_capacity_handles_200_vcpus_across_polls(self):
        settings = workers_config.load_settings()
        for sizes, expected in (
            (["heavy"] * 3 + ["medium", "small"], {"mutation": 3, "medium": 1}),
            (["small"] * 51, {"small": 50}),
        ):
            with self.subTest(sizes=expected):
                self.spawn.reset_mock()
                queue = {"pending": [task(size) for size in sizes]}
                state = self.manage(
                    queue, max_workers=settings.max_workers, max_cpus=settings.max_total_cpus
                )
                workers = list(state["workers"].values())
                self.assertEqual(sum(autoscaler.worker_cpus(w["profile"]) for w in workers), 200)
                self.assertEqual(
                    {
                        profile: sum(w["profile"] == profile for w in workers)
                        for profile in expected
                    },
                    expected,
                )
                self.manage(
                    queue,
                    state,
                    now=1005,
                    max_workers=settings.max_workers,
                    max_cpus=settings.max_total_cpus,
                )
                self.assertEqual(self.spawn.call_count, len(workers))
                snapshot = autoscaler.build_fleet_snapshot(queue, state, settings.max_total_cpus)
                self.assertEqual(snapshot["used_vcpus"], 200)
                self.assertEqual(snapshot["max_vcpus"], 200)
                self.assertEqual(snapshot["quota_blocked"], 1)


    def test_small_and_medium_workflows_get_their_own_profiles(self):
        state = self.manage({"pending": [task("small"), task("medium"), task()]})
        self.assertEqual(
            sorted(call.args[0] for call in self.spawn.call_args_list),
            ["medium", "small", "standard"],
        )
        self.assertEqual(len(state["workers"]), 3)

    def test_cpu_budget_counts_each_profile_size(self):
        # 16 + 8 + 4 vCPUs fit in 28; a second small workflow does not.
        state = self.manage(
            {"pending": [task(), task("medium"), task("small"), task("small")]}, max_cpus=28
        )
        self.assertEqual(
            sorted(w["profile"] for w in state["workers"].values()),
            ["medium", "small", "standard"],
        )

    def test_profiles_reuse_only_their_own_size(self):
        # A larger idle VM is not reused for a smaller workflow: it would bill the
        # larger machine for the whole job instead of a short idle tail.
        state = {"workers": {"vm": worker(profile="standard")}}
        self.manage({"pending": [task("small")]}, state)
        self.assertEqual(self.spawn.call_args.args[0], "small")
        self.manage({"pending": [task("small")]}, {"workers": {"vm": worker(profile="small")}})
        self.spawn.assert_called_once()

    def test_worker_of_a_removed_profile_counts_at_the_largest_size(self):
        # Editing workers.toml must not let a live VM slip out of the CPU budget.
        state = {"workers": {"old": worker(name="old", profile="retired", last_busy=990)}}
        self.manage({"running": [task(name="old")], "pending": [task()]}, state, max_cpus=64)
        self.spawn.assert_not_called()

    def test_invalid_settings_keep_the_previous_ones(self):
        previous = workers_config.load_settings()
        with patch.object(workers_config, "load_settings", side_effect=ValueError("bad")):
            self.assertIs(autoscaler.load_settings(previous), previous)

    def test_every_size_label_maps_to_a_budgeted_profile(self):
        for size, profile in autoscaler.SIZE_PROFILES.items():
            with self.subTest(size=size):
                self.assertEqual(autoscaler.task_profile(task(size)), profile)
                self.assertIn(profile, autoscaler.PROFILE_CPUS)

    def test_heavy_workflow_waits_for_busy_standard_worker_to_finish(self):
        state = {"workers": {"vm": worker()}}
        self.manage({"running": [task(name="vm")], "pending": [task("heavy")]}, state)
        self.spawn.assert_not_called()
        self.destroy.assert_not_called()

    def test_idle_incompatible_worker_is_reclaimed_to_fit_heavy_workflow(self):
        state = {"workers": {"vm": worker()}}
        self.manage({"pending": [task("heavy")]}, state)
        self.destroy.assert_called_once_with("vm")
        self.spawn.assert_called_once()
        self.assertEqual(self.spawn.call_args.args[0], "mutation")

    def test_booting_mutation_worker_is_reserved_before_reclaiming_capacity(self):
        # POLYWEBMCP-70: a pending standard workflow earlier in the queue must not
        # trigger make_room to delete a still-booting 64-vCPU mutation worker that
        # a later pending heavy workflow needs.
        state = {
            "workers": {
                "heavy-vm": worker("heavy-vm", "mutation", created_at=970, last_busy=970),
            }
        }
        drain = unittest.mock.Mock(return_value=True)
        self.manage(
            {"pending": [task("standard"), task("heavy")]},
            state,
            now=1000,
            max_cpus=64,
            drain=drain,
        )
        drain.assert_not_called()
        self.destroy.assert_not_called()
        self.spawn.assert_not_called()
        self.assertIn("heavy-vm", state["workers"])
        self.assertEqual(state["workers"]["heavy-vm"]["last_busy"], 1000)

    def test_unneeded_booting_worker_is_still_reclaimed_for_other_profile(self):
        # If no pending heavy workflow needs the booting mutation worker (e.g. its
        # pipeline was cancelled while booting), capacity reclamation still frees it.
        state = {
            "workers": {
                "heavy-vm": worker("heavy-vm", "mutation", created_at=970, last_busy=970),
            }
        }
        self.manage({"pending": [task("standard")]}, state, now=1000, max_cpus=64)
        self.destroy.assert_called_once_with("heavy-vm")
        self.spawn.assert_called_once()
        self.assertEqual(self.spawn.call_args.args[0], "standard")

    def test_excess_booting_worker_beyond_pending_demand_is_reclaimed_keeping_warm(self):
        # Two standard workers exist for one pending standard workflow; keep the warm
        # worker and reclaim only the excess booting worker so heavy fits in 80 vCPUs.
        state = {
            "workers": {
                "s-warm": worker(
                    "s-warm", "standard", created_at=900, last_busy=990, seen_running=True
                ),
                "s-boot": worker("s-boot", "standard", created_at=980, last_busy=980),
            }
        }
        self.manage({"pending": [task("heavy"), task("standard")]}, state, now=1000, max_cpus=80)
        self.destroy.assert_called_once_with("s-boot")
        self.assertIn("s-warm", state["workers"])
        self.spawn.assert_called_once()
        self.assertEqual(self.spawn.call_args.args[0], "mutation")

    def test_make_room_skips_reclaim_when_reserved_workers_still_block_budget(self):
        # Reserved standard worker (16 vCPUs) already prevents heavy (64 vCPUs) from
        # fitting in 64 vCPUs; do not needlessly delete an unrelated idle medium worker.
        state = {
            "workers": {
                "s-boot": worker("s-boot", "standard", created_at=980, last_busy=980),
                "med-idle": worker("med-idle", "medium", created_at=950, last_busy=980),
            }
        }
        self.manage({"pending": [task("heavy"), task("standard")]}, state, now=1000, max_cpus=64)
        self.destroy.assert_not_called()
        self.spawn.assert_not_called()
        self.assertEqual(set(state["workers"]), {"s-boot", "med-idle"})

    def test_multiple_pending_profiles_reserve_matching_workers_before_reclaim(self):
        # Within 24 vCPUs, preserve the booting standard worker (16 vCPUs) for the
        # later pending standard workflow and reclaim the unneeded medium worker (8 vCPUs)
        # so the earlier pending small workflow (4 vCPUs) fits.
        state = {
            "workers": {
                "s1": worker("s1", "standard", created_at=980, last_busy=980),
                "med1": worker("med1", "medium", created_at=970, last_busy=970),
            }
        }
        self.manage({"pending": [task("small"), task("standard")]}, state, now=1000, max_cpus=24)
        self.destroy.assert_called_once_with("med1")
        self.assertIn("s1", state["workers"])
        self.spawn.assert_called_once()
        self.assertEqual(self.spawn.call_args.args[0], "small")

    def test_exact_profile_worker_is_preferred_over_combined_worker(self):
        state = {
            "workers": {
                "comb": worker("comb", "combined", created_at=980, last_busy=980),
                "std": worker("std", "standard", created_at=980, last_busy=980),
            }
        }
        self.manage({"pending": [task("standard"), task("heavy")]}, state, now=1000, max_cpus=80)
        self.destroy.assert_not_called()
        self.spawn.assert_not_called()

    def test_idle_matching_worker_is_reused(self):
        self.manage({"pending": [task()]}, {"workers": {"vm": worker()}})
        self.spawn.assert_not_called()
        self.destroy.assert_not_called()

    def test_dependent_and_other_provider_workflows_do_not_allocate(self):
        self.manage(
            {"waiting_on_deps": [task()], "pending": [task(provider="other"), task("unknown")]}
        )
        self.spawn.assert_not_called()

    def test_paused_queue_does_not_change_workers(self):
        state = {"workers": {"vm": worker(last_busy=1)}}
        before = copy.deepcopy(state)
        self.manage({"paused": True, "pending": [task()]}, state)
        self.assertEqual(state, before)
        self.spawn.assert_not_called()
        self.destroy.assert_not_called()

    def test_completed_worker_is_deleted_after_idle_timeout(self):
        state = {"workers": {"vm": worker(last_busy=1, seen_running=True)}}
        self.manage({}, state)
        self.destroy.assert_called_once_with("vm")
        self.assertEqual(state["workers"], {})

    def test_failed_destruction_keeps_worker_tracked(self):
        self.destroy.return_value = False
        state = {"workers": {"vm": worker(last_busy=1)}}
        self.manage({}, state)
        self.assertIn("vm", state["workers"])

    def test_failed_reclamation_does_not_exceed_budget(self):
        self.destroy.return_value = False
        self.manage({"pending": [task("heavy")]}, {"workers": {"vm": worker()}})
        self.spawn.assert_not_called()

    def test_failed_provision_does_not_track_phantom_workers_or_retry_same_poll(self):
        self.spawn.return_value = False
        state = self.manage({"pending": [task()] * 3})
        self.spawn.assert_called_once()
        self.assertEqual(state["workers"], {})

    def test_worker_that_never_connects_is_replaced_after_startup_deadline(self):
        state = {"workers": {"vm": worker(created_at=500)}}
        self.manage({"pending": [task()]}, state)
        self.destroy.assert_called_once_with("vm")
        self.spawn.assert_called_once()
        self.assertNotIn("vm", state["workers"])

    def test_live_worker_is_not_deleted_at_startup_deadline(self):
        state = {"workers": {"vm": worker(created_at=1, last_busy=1)}}
        self.manage({"running": [task(name="vm")]}, state)
        self.destroy.assert_not_called()


class TimeLimitTests(unittest.TestCase):
    def setUp(self):
        self.destroy = self.enterContext(
            patch.object(autoscaler, "destroy_worker", return_value=True)
        )
        self.enterContext(patch.object(autoscaler, "spawn_worker", return_value=True))
        self.enterContext(patch.object(autoscaler, "save_state"))

    def test_worker_past_the_fixed_limit_is_deleted_even_while_busy(self):
        now = 10_000
        old = worker(created_at=now - max_age(), last_busy=now)
        state = {"workers": {"vm": old}}
        autoscaler.manage_queue({"running": [task(name="vm")]}, state, 120, now)
        self.destroy.assert_called_once_with("vm")
        self.assertEqual(state["workers"], {})

    def test_busy_worker_inside_the_limit_is_kept(self):
        now = 10_000
        state = {"workers": {"vm": worker(created_at=now - 50 * 60, last_busy=now)}}
        autoscaler.manage_queue({"running": [task(name="vm")]}, state, 120, now)
        self.destroy.assert_not_called()

    def test_each_profile_has_its_own_lifetime(self):
        # The mutation profile's VMs live two hours; the others keep one.
        self.assertEqual(autoscaler.worker_lifetime_seconds("standard"), 60 * 60)
        self.assertEqual(autoscaler.worker_lifetime_seconds("mutation"), 120 * 60)
        now = 20_000
        state = {
            "workers": {
                "heavy": worker("heavy", "mutation", created_at=now - 90 * 60, last_busy=now),
                "std": worker("std", created_at=now - max_age(), last_busy=now),
            }
        }
        running = {"running": [task("heavy", name="heavy"), task(name="std")]}
        autoscaler.manage_queue(running, state, 120, now)
        self.destroy.assert_called_once_with("std")
        self.assertEqual(set(state["workers"]), {"heavy"})

    def test_mutation_worker_past_its_two_hours_is_deleted(self):
        now = 20_000
        old = worker("heavy", "mutation", created_at=now - max_age("mutation"), last_busy=now)
        state = {"workers": {"heavy": old}}
        autoscaler.manage_queue({"running": [task("heavy", name="heavy")]}, state, 120, now)
        self.destroy.assert_called_once_with("heavy")

    def test_a_profile_removed_from_the_settings_keeps_the_longest_lifetime(self):
        self.assertEqual(
            autoscaler.worker_lifetime_seconds("retired"), autoscaler.job_limit_seconds()
        )

    def pipeline(self, number, started, workflows, status="running", created=None):
        return {
            "number": number,
            "status": status,
            "started": started,
            "created": created or started,
            "workflows": workflows,
        }

    def reap(self, pipelines, now):
        """Run the reaper against a fake API; return cancel calls."""
        details = {p["number"]: p for p in pipelines}
        calls = []

        def fake(server, token, path, method="GET"):
            calls.append((method, path))
            if path == "/api/user/repos":
                return [{"id": 1, "full_name": "org/repo", "active": True}]
            if "?page=1&" in path:
                return [{k: v for k, v in p.items() if k != "workflows"} for p in pipelines]
            if "?page=" in path:
                return []
            if method == "POST":
                return None
            return details[int(path.rsplit("/", 1)[1])]

        with patch.object(autoscaler, "api_request", side_effect=fake):
            cancelled = autoscaler.reap_overdue_pipelines("http://ci", "token", now)
        return cancelled, [path for method, path in calls if method == "POST"]

    def test_workflow_running_past_the_longest_lifetime_cancels_its_pipeline(self):
        now = 100_000
        limit = autoscaler.job_limit_seconds()
        self.assertEqual(limit, 120 * 60)
        stuck = {"name": "api-bdd", "state": "running", "started": now - limit}
        done = {"name": "api-unit", "state": "success", "started": now - limit}
        cancelled, posts = self.reap([self.pipeline(205, now - limit - 100, [stuck, done])], now)
        self.assertEqual(cancelled, [(1, 205)])
        self.assertEqual(posts, ["/api/repos/1/pipelines/205/cancel"])

    def test_a_two_hour_mutation_workflow_is_not_cancelled_at_one_hour(self):
        now = 100_000
        long = {"name": "ui-mutation", "state": "running", "started": now - 90 * 60}
        cancelled, posts = self.reap([self.pipeline(442, now - 90 * 60, [long])], now)
        self.assertEqual((cancelled, posts), ([], []))

    def test_long_pipeline_whose_workflows_are_each_short_is_left_alone(self):
        # Workflows that waited for capacity: the pipeline is old, each job is not.
        now = 100_000
        late = {"name": "api-mutation", "state": "running", "started": now - 20 * 60}
        cancelled, posts = self.reap([self.pipeline(7, now - 90 * 60, [late])], now)
        self.assertEqual((cancelled, posts), ([], []))

    def test_recent_and_finished_pipelines_are_not_fetched_or_cancelled(self):
        now = 100_000
        recent = self.pipeline(8, now - 600, [{"state": "running", "started": now - 600}])
        finished = self.pipeline(9, now - 9000, [], status="killed")
        cancelled, posts = self.reap([recent, finished], now)
        self.assertEqual((cancelled, posts), ([], []))


class DrainTests(unittest.TestCase):
    """Deletion must not race Woodpecker handing the agent a new workflow."""

    def setUp(self):
        self.destroy = self.enterContext(
            patch.object(autoscaler, "destroy_worker", return_value=True)
        )
        self.spawn = self.enterContext(patch.object(autoscaler, "spawn_worker", return_value=True))
        self.enterContext(patch.object(autoscaler, "save_state"))

    def api(self, agents, running=()):
        """Fake Woodpecker API: agents list, agent PATCH, queue info."""
        calls = []

        def fake(server, token, path, method="GET", body=None):
            calls.append((method, path, body))
            if path.startswith("/api/agents?page=1"):
                return agents
            if path.startswith("/api/agents?page="):
                return []
            if method == "PATCH":
                return {}
            if path == "/api/queue/info":
                return {"running": list(running), "pending": []}
            raise AssertionError(path)

        self.enterContext(patch.object(autoscaler, "api_request", side_effect=fake))
        return calls

    def test_idle_agent_is_marked_no_schedule_with_its_name_then_deleted(self):
        calls = self.api([{"id": 7, "name": "vm", "no_schedule": False}])
        self.assertTrue(autoscaler.drain_agent("http://ci", "token", "vm"))
        patches = [(path, body) for method, path, body in calls if method == "PATCH"]
        # The agent PATCH replaces the name, so it must be sent back unchanged.
        self.assertEqual(patches, [("/api/agents/7", {"name": "vm", "no_schedule": True})])

    def test_agent_that_took_a_workflow_meanwhile_is_not_deleted(self):
        self.api([{"id": 7, "name": "vm"}], running=[{"agent_id": 7, "agent_name": ""}])
        self.assertFalse(autoscaler.drain_agent("http://ci", "token", "vm"))

    def test_unregistered_agent_is_safe_to_delete(self):
        calls = self.api([{"id": 8, "name": "other"}])
        self.assertTrue(autoscaler.drain_agent("http://ci", "token", "vm"))
        self.assertFalse([c for c in calls if c[0] == "PATCH"])

    def test_api_failure_keeps_the_vm(self):
        self.enterContext(patch.object(autoscaler, "api_request", side_effect=OSError("down")))
        self.assertFalse(autoscaler.drain_agent("http://ci", "token", "vm"))

    def test_busy_drained_worker_is_kept_and_not_offered_for_new_work(self):
        state = {"workers": {"vm": worker(last_busy=1)}}
        drain = unittest.mock.Mock(return_value=False)
        autoscaler.manage_queue({"pending": [task()]}, state, 120, 1000, drain=drain)
        drain.assert_called_once_with("vm")
        self.destroy.assert_not_called()
        self.assertTrue(state["workers"]["vm"]["draining"])
        # The pending workflow gets a fresh worker rather than the draining one.
        self.spawn.assert_called_once()

    def test_drained_idle_worker_is_deleted(self):
        state = {"workers": {"vm": worker(last_busy=1, seen_running=True)}}
        drain = unittest.mock.Mock(return_value=True)
        autoscaler.manage_queue({}, state, 120, 1000, drain=drain)
        self.destroy.assert_called_once_with("vm")
        self.assertEqual(state["workers"], {})

    def test_over_age_worker_is_deleted_without_waiting_for_a_drain(self):
        now = 10_000
        old = worker(created_at=now - max_age(), last_busy=now)
        state = {"workers": {"vm": old}}
        drain = unittest.mock.Mock(return_value=False)
        autoscaler.manage_queue({"running": [task(name="vm")]}, state, 120, now, drain=drain)
        drain.assert_not_called()
        self.destroy.assert_called_once_with("vm")


class SingleUseTests(unittest.TestCase):
    """A heavy VM runs one workflow: a reused one cut pipeline 440's second shard off."""

    def setUp(self):
        self.destroy = self.enterContext(
            patch.object(autoscaler, "destroy_worker", return_value=True)
        )
        self.spawn = self.enterContext(patch.object(autoscaler, "spawn_worker", return_value=True))
        self.enterContext(patch.object(autoscaler, "save_state"))
        self.seal = unittest.mock.Mock(return_value=True)
        self.drain = unittest.mock.Mock(return_value=True)

    def manage(self, queue, state, now=1000):
        autoscaler.manage_queue(
            queue, state, 120, now, max_cpus=64, drain=self.drain, seal=self.seal
        )

    def test_committed_mutation_profile_is_single_use(self):
        self.assertIn("mutation", autoscaler.SINGLE_USE_PROFILES)
        self.assertNotIn("standard", autoscaler.SINGLE_USE_PROFILES)

    def test_busy_single_use_worker_is_resealed_every_poll_and_not_offered_again(self):
        # Pipeline 441: the flag set right after registration was lost, so the seal
        # is reapplied while the worker is busy (seal_agent PATCHes only if it is off).
        state = {"workers": {"vm": worker(profile="mutation")}}
        queue = {"running": [task("heavy", name="vm")], "pending": [task("heavy")]}
        self.manage(queue, state)
        self.manage(queue, state, now=1010)
        self.assertEqual(self.seal.call_args_list, [unittest.mock.call("vm")] * 2)
        self.assertTrue(state["workers"]["vm"]["sealed"])
        # The next heavy workflow waits for the budget, not for this VM.
        self.spawn.assert_not_called()

    def test_sealed_worker_is_deleted_when_its_workflow_ends_and_replaced(self):
        state = {"workers": {"vm": worker(profile="mutation")}}
        self.manage({"running": [task("heavy", name="vm")], "pending": [task("heavy")]}, state)
        # Next poll: its workflow ended; no idle timeout before the fresh VM starts.
        self.manage({"pending": [task("heavy")]}, state, now=1020)
        self.destroy.assert_called_once_with("vm")
        self.assertEqual(self.spawn.call_args.args[0], "mutation")
        self.assertNotIn("vm", state["workers"])

    def test_failed_seal_is_retried_and_reusable_profiles_are_never_sealed(self):
        self.seal.return_value = False
        state = {"workers": {"vm": worker(profile="mutation"), "std": worker("std")}}
        queue = {"running": [task("heavy", name="vm"), task(name="std")]}
        self.manage(queue, state)
        self.manage(queue, state, now=1010)
        self.assertEqual(self.seal.call_args_list, [unittest.mock.call("vm")] * 2)
        self.assertNotIn("sealed", state["workers"]["vm"])
        self.assertNotIn("sealed", state["workers"]["std"])

    def test_aging_reusable_worker_is_sealed_while_busy_and_retired_immediately_after(self):
        now = 10_000
        aging_created = now - (
            autoscaler.worker_lifetime_seconds("standard") - autoscaler.AGING_SEAL_MARGIN_SECONDS
        )
        state = {
            "workers": {
                "old-busy": worker("old-busy", "standard", created_at=aging_created, last_busy=now),
                "old-idle": worker(
                    "old-idle", "standard", created_at=aging_created, last_busy=now - 10, seen_running=True
                ),
            }
        }
        self.manage(
            {"running": [task("standard", name="old-busy")], "pending": [task("standard")]},
            state,
            now=now,
        )
        # Idle aging VM is retired immediately; busy aging VM is sealed and kept until done.
        self.destroy.assert_called_once_with("old-idle")
        self.assertTrue(state["workers"]["old-busy"]["sealed"])
        self.assertTrue(state["workers"]["old-busy"]["draining"])
        self.seal.assert_called_once_with("old-busy")
        # Pending workflow gets a fresh VM rather than reserving the aging draining VM.
        self.spawn.assert_called_once()
        # Next poll: busy aging VM finished -> retired without waiting for idle timeout.
        self.manage({"running": [], "pending": []}, state, now=now + 10)
        self.assertEqual(
            [c.args[0] for c in self.destroy.call_args_list], ["old-idle", "old-busy"]
        )

    def test_seal_marks_the_agent_no_schedule_with_its_name(self):
        calls = []

        def fake(server, token, path, method="GET", body=None):
            calls.append((method, path, body))
            return [{"id": 9, "name": "vm"}] if path.startswith("/api/agents?page=1") else {}

        with patch.object(autoscaler, "api_request", side_effect=fake):
            self.assertTrue(autoscaler.seal_single_use("http://ci", "token", "vm"))
        patches = [(path, body) for method, path, body in calls if method == "PATCH"]
        self.assertEqual(patches, [("/api/agents/9", {"name": "vm", "no_schedule": True})])

    def test_seal_of_an_already_sealed_agent_sends_no_patch(self):
        calls = []

        def fake(server, token, path, method="GET", body=None):
            calls.append(method)
            return [{"id": 9, "name": "vm", "no_schedule": True}]

        with patch.object(autoscaler, "api_request", side_effect=fake):
            self.assertTrue(autoscaler.seal_single_use("http://ci", "token", "vm"))
        self.assertNotIn("PATCH", calls)

    def test_seal_of_an_unregistered_or_unreachable_agent_reports_failure(self):
        with patch.object(autoscaler, "api_request", return_value=[]):
            self.assertFalse(autoscaler.seal_single_use("http://ci", "token", "vm"))
        with patch.object(autoscaler, "api_request", side_effect=OSError("down")):
            self.assertFalse(autoscaler.seal_single_use("http://ci", "token", "vm"))


class LivenessTests(unittest.TestCase):
    """A preempted Spot VM must not hold capacity or leave its workflow running."""

    def setUp(self):
        self.destroy = self.enterContext(
            patch.object(autoscaler, "destroy_worker", return_value=True)
        )
        self.spawn = self.enterContext(patch.object(autoscaler, "spawn_worker", return_value=True))
        self.enterContext(patch.object(autoscaler, "save_state"))

    def test_preempted_worker_is_untracked_and_its_vm_cleaned_up(self):
        now = 10_000
        state = {"workers": {"gone": worker("gone", "mutation", created_at=now - 600)}}
        lost = autoscaler.prune_lost_workers(state, {}, now)
        self.assertEqual(lost, ["gone"])
        self.assertEqual(state["workers"], {})
        self.destroy.assert_called_once_with("gone")

    def test_terminated_vm_counts_as_lost_and_running_vm_is_kept(self):
        now = 10_000
        state = {
            "workers": {
                "stopped": worker("stopped", created_at=now - 600),
                "alive": worker("alive", created_at=now - 600),
            }
        }
        instances = {"stopped": "TERMINATED", "alive": "RUNNING"}
        self.assertEqual(autoscaler.prune_lost_workers(state, instances, now), ["stopped"])
        self.assertEqual(list(state["workers"]), ["alive"])

    def test_just_spawned_worker_is_not_judged_before_its_vm_is_listed(self):
        now = 10_000
        state = {"workers": {"new": worker("new", created_at=now - 30)}}
        self.assertEqual(autoscaler.prune_lost_workers(state, {}, now), [])
        self.destroy.assert_not_called()

    def test_failed_vm_listing_keeps_every_worker(self):
        now = 10_000
        state = {"workers": {"vm": worker(created_at=now - 600)}}
        self.enterContext(patch.object(autoscaler, "list_worker_instances", return_value=None))
        cancel = self.enterContext(
            patch.object(autoscaler, "cancel_orphaned_pipelines", return_value=[])
        )
        autoscaler.check_liveness(state, "http://ci", "token", now)
        self.assertIn("vm", state["workers"])
        cancel.assert_called_once_with("http://ci", "token", now, set())

    def test_pending_heavy_workflow_gets_a_new_worker_once_the_lost_one_is_released(self):
        # Pipeline 430: the preempted mutation VM was reserved for the next heavy
        # workflow on every poll, so no replacement could start.
        now = 10_000
        gone = worker("gone", "mutation", created_at=now - 600, last_busy=now, seen_running=True)
        state = {"workers": {"gone": gone}}
        queue = {"pending": [task("heavy")]}
        autoscaler.manage_queue(queue, state, 120, now)
        self.spawn.assert_not_called()
        autoscaler.prune_lost_workers(state, {}, now)
        autoscaler.manage_queue(queue, state, 120, now)
        self.assertEqual(self.spawn.call_args.args[0], "mutation")

    def test_worker_listing_parses_gcloud_json(self):
        out = (
            '[{"name": "a", "zone": "z", "status": "RUNNING"}, {"name": "b", "status": "STOPPING"}]'
        )
        done = autoscaler.subprocess.CompletedProcess([], 0, stdout=out)
        with patch.object(autoscaler.subprocess, "run", return_value=done) as run:
            self.assertEqual(autoscaler.list_worker_instances(), {"a": "RUNNING", "b": "STOPPING"})
        self.assertEqual(run.call_args.args[0][-2:], ["list", "--json"])

    def test_worker_listing_failure_returns_none(self):
        error = autoscaler.subprocess.CalledProcessError(1, "gcloud")
        with patch.object(autoscaler.subprocess, "run", side_effect=error):
            self.assertIsNone(autoscaler.list_worker_instances())

    def orphans(self, workflows, agents, lost=(), now=100_000):
        """Run the orphan check against a fake API; return cancel calls."""
        pipeline = {
            "number": 429,
            "status": "running",
            "started": now - 3000,
            "created": now - 3000,
        }
        posts = []

        def fake(server, token, path, method="GET"):
            if method == "POST":
                posts.append(path)
                return None
            if path == "/api/user/repos":
                return [{"id": 1, "full_name": "org/repo", "active": True}]
            if path.startswith("/api/agents?page=1"):
                return agents
            if "?page=1&" in path:
                return [pipeline]
            if "?page=" in path:
                return []
            return {**pipeline, "workflows": workflows}

        with patch.object(autoscaler, "api_request", side_effect=fake):
            cancelled = autoscaler.cancel_orphaned_pipelines("http://ci", "token", now, set(lost))
        return cancelled, posts

    def running(self, agent_id, started_ago=1500, now=100_000):
        return {
            "name": "api-mutation",
            "state": "running",
            "agent_id": agent_id,
            "started": now - started_ago,
        }

    def test_workflow_whose_agent_was_deleted_is_cancelled(self):
        cancelled, posts = self.orphans([self.running(331)], agents=[])
        self.assertEqual(cancelled, [(1, 429)])
        self.assertEqual(posts, ["/api/repos/1/pipelines/429/cancel"])

    def test_workflow_on_a_lost_worker_is_cancelled_even_if_its_agent_looks_fresh(self):
        agent = {"id": 7, "name": "gone", "last_contact": 100_000}
        cancelled, _ = self.orphans([self.running(7)], agents=[agent], lost={"gone"})
        self.assertEqual(cancelled, [(1, 429)])

    def test_workflow_whose_agent_went_silent_is_cancelled(self):
        agent = {"id": 7, "name": "vm", "last_contact": 100_000 - 6 * 60}
        cancelled, _ = self.orphans([self.running(7)], agents=[agent])
        self.assertEqual(cancelled, [(1, 429)])

    def test_workflow_on_a_live_agent_or_just_started_is_left_alone(self):
        agent = {"id": 7, "name": "vm", "last_contact": 100_000 - 20}
        healthy = self.running(7)
        starting = self.running(99, started_ago=30)
        done = {**self.running(99), "state": "success"}
        cancelled, posts = self.orphans([healthy, starting, done], agents=[agent])
        self.assertEqual((cancelled, posts), ([], []))


class StateTests(unittest.TestCase):
    def test_saved_state_can_be_loaded_without_partial_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            state = {"workers": {"vm": worker()}}
            with patch.object(autoscaler, "STATE_FILE", path):
                autoscaler.save_state(state)
                self.assertEqual(autoscaler.load_state(), state)
                self.assertFalse(path.with_suffix(".tmp").exists())


class TelemetryTests(unittest.TestCase):
    def test_emit_telemetry_is_fail_open_on_unwritable_path(self):
        with patch.object(autoscaler, "TELEMETRY_SPOOL", Path("/nonexistent-dir/spool.jsonl")):
            autoscaler.emit_telemetry("provisioner_event", {"event_type": "spawn_ok"})

    def test_lifecycle_events_and_fleet_snapshot_spool(self):
        import json as _json

        with tempfile.TemporaryDirectory() as directory:
            spool = Path(directory) / ".telemetry_spool.jsonl"
            with (
                patch.object(autoscaler, "TELEMETRY_SPOOL", spool),
                patch.object(autoscaler, "save_state"),
                patch.object(autoscaler, "destroy_worker", return_value=True),
            ):
                state = {"workers": {"vm-1": worker(name="vm-1", profile="standard", created_at=900, last_busy=900)}}
                # Worker takes its first job at t=945 -> boot_to_job_s = 45
                autoscaler.manage_queue({"running": [task(name="vm-1")]}, state, 120, 945)
                # Worker sits idle past 120s -> retired with reason idle_timeout
                autoscaler.manage_queue({"running": [], "pending": []}, state, 120, 1100)
                snap = autoscaler.build_fleet_snapshot(
                    {"pending": [task("heavy")], "running": []},
                    {"workers": {"vm-2": worker(name="vm-2", profile="standard")}},
                    max_cpus=64,
                )
                self.assertEqual(snap["used_vcpus"], 16)
                self.assertEqual(snap["pending_heavy"], 1)
                self.assertEqual(snap["quota_blocked"], 1)

            records = [_json.loads(line) for line in spool.read_text().splitlines()]
            types = [r["payload"]["event_type"] for r in records]
            self.assertEqual(types, ["worker_busy", "worker_retired"])
            self.assertEqual(records[0]["payload"]["duration_s"], 45.0)
            self.assertEqual(records[1]["payload"]["reason"], "idle_timeout")


if __name__ == "__main__":
    unittest.main()
