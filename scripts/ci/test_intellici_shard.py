"""Unit tests for scripts/ci/intellici_shard.py."""

from __future__ import annotations

import base64
import contextlib
import io
import json
import re
import unittest
from unittest import mock

from scripts.ci import intellici_shard as mod


def _b64(items: object) -> str:
    raw = json.dumps(items, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _run_cli(
    argv: list[str], *, env: dict[str, str] | None = None, stdin_text: str = ""
) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with (
        contextlib.redirect_stdout(out),
        contextlib.redirect_stderr(err),
        mock.patch("sys.stdin", io.StringIO(stdin_text)),
    ):
        rc = mod.main(argv, env=env or {})
    return rc, out.getvalue(), err.getvalue()


class IntelliCIShardTests(unittest.TestCase):
    def test_noop_when_env_unset(self) -> None:
        rc, out, err = _run_cli(["status"])
        self.assertEqual((rc, out.strip(), err), (0, "IntelliCI overrides: none", ""))
        for argv in (
            ["behave-args"],
            ["behave-args", "--discovered", "-"],
            ["pytest-args"],
            ["pytest-args", "--discovered", "-"],
            ["playwright-args", "--base-grep", "@stub", "--base-grep-invert", "@live|@mobile"],
            ["playwright-args", "--lane", "serial", "--base-grep", "@stub"],
            ["playwright-args", "--lane", "intellici-serial", "--base-grep", "@stub"],
        ):
            with self.subTest(argv=argv):
                rc, out, err = _run_cli(argv, stdin_text="tests/unit/a.py::test_one\n")
                self.assertEqual((rc, out, err), (0, "", ""))

    def test_b64_and_csv_decoding_and_fail_open(self) -> None:
        names = ["Scenario with spaces (1) [a+b]", "Only parallel supports OAuth -- @1.1", "café"]
        env = {
            "SHARD_TESTS_B64": _b64([*names, names[0], "  "]),
            "SHARD_TESTS": "ignored_when_b64_set",
            "INTELLICI_QUARANTINE_TESTS": "flake_a, flake_b, flake_a",
            "INTELLICI_PRIORITY_TESTS_B64": _b64(["prio 1", "prio 2"]),
            "INTELLICI_SERIAL_TESTS_B64": _b64(["serial one"]),
            "SHARD_INDEX": "1",
            "SHARD_TOTAL": "2",
            "PLAYWRIGHT_WORKERS": "6",
        }
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            cfg = mod.IntelliCIConfig.from_env(env)
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(cfg.shard_tests, tuple(names))
        self.assertEqual(cfg.quarantine_tests, ("flake_a", "flake_b"))
        self.assertEqual(cfg.priority_tests, ("prio 1", "prio 2"))
        self.assertEqual(cfg.serial_tests, ("serial one",))
        status = mod.format_status(cfg)
        self.assertIn("shard=1/2 assigned=3 priority=2 quarantine=2 serial=1", status)
        self.assertIn("playwright_workers=6", status)

        csv_cfg = mod.IntelliCIConfig.from_env({"SHARD_TESTS": "a, b, a"})
        self.assertEqual(csv_cfg.shard_tests, ("a", "b"))

        bad_cases = [
            {"SHARD_TESTS_B64": "not!valid@base64"},
            {"SHARD_TESTS_B64": base64.urlsafe_b64encode(b"{not-json").decode().rstrip("=")},
            {"SHARD_TESTS_B64": _b64({"not": "a list"})},
            {"SHARD_TESTS_B64": _b64([123, "ok"])},
            {"SHARD_TOTAL": "0", "SHARD_INDEX": "1"},
            {"SHARD_TOTAL": "2", "SHARD_INDEX": "3"},
            {"SHARD_TOTAL": "2"},
            {"SHARD_TOTAL": "abc", "SHARD_INDEX": "1"},
        ]
        for bad_env in bad_cases:
            with self.subTest(bad_env=bad_env):
                buf = io.StringIO()
                with contextlib.redirect_stderr(buf):
                    parsed = mod.IntelliCIConfig.from_env(bad_env)
                self.assertEqual((parsed.shard_index, parsed.shard_total), (1, 1))
                self.assertEqual(parsed.shard_tests, ())
                self.assertTrue(buf.getvalue().strip())

    def test_hash_sharding_is_disjoint_and_complete(self) -> None:
        discovered = [f"tests/unit/mod_{i}.py::test_case_{i}" for i in range(40)]
        seen: list[str] = []
        for idx in range(1, 5):
            cfg = mod.IntelliCIConfig.from_env({"SHARD_INDEX": str(idx), "SHARD_TOTAL": "4"})
            res = mod.select_tests(discovered, cfg)
            self.assertGreater(len(res.selected), 0)
            seen.extend(res.selected)
        self.assertEqual(len(seen), len(set(seen)))
        self.assertEqual(set(seen), set(discovered))

    def test_lpt_intersection_deleted_tests_and_hash_fallback(self) -> None:
        discovered = ["alpha", "beta", "gamma", "delta"]
        cfg = mod.IntelliCIConfig.from_env(
            {"SHARD_INDEX": "1", "SHARD_TOTAL": "2", "SHARD_TESTS_B64": _b64(["beta", "deleted"])}
        )
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            res = mod.select_tests(discovered, cfg)
        self.assertEqual(res.selected, ("beta",))
        self.assertFalse(res.used_hash_fallback)
        self.assertIn("matched 1/2 assigned tests from 4 discovered", buf.getvalue())

        stale_cfg = mod.IntelliCIConfig.from_env(
            {"SHARD_INDEX": "1", "SHARD_TOTAL": "2", "SHARD_TESTS_B64": _b64(["renamed_only"])}
        )
        fallback_buf = io.StringIO()
        with contextlib.redirect_stderr(fallback_buf):
            fallback_res = mod.select_tests(discovered, stale_cfg)
        self.assertTrue(fallback_res.used_hash_fallback)
        self.assertIn("falling back to CRC32", fallback_buf.getvalue())
        expected = tuple(n for n in discovered if mod.crc32_shard(n, 2) == 1)
        self.assertEqual(fallback_res.selected, expected)

    def test_priority_ordering_and_quarantine_modes(self) -> None:
        discovered = [
            "tests/unit/a.py::test_1",
            "tests/unit/a.py::test_flaky",
            "tests/unit/b.py::test_fail_second",
            "tests/unit/c.py::test_fail_first",
        ]
        env = {
            "INTELLICI_PRIORITY_TESTS_B64": _b64(
                ["tests/unit/c.py::test_fail_first", "test_fail_second"]
            ),
            "INTELLICI_QUARANTINE_TESTS_B64": _b64(["test_flaky"]),
        }
        stdin = "\n".join(discovered)
        rc, out, _ = _run_cli(
            ["select", "--discovered", "-", "--exclude-quarantine"], env=env, stdin_text=stdin
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            out.splitlines(),
            [
                "tests/unit/c.py::test_fail_first",
                "tests/unit/b.py::test_fail_second",
                "tests/unit/a.py::test_1",
            ],
        )
        rc_q, out_q, _ = _run_cli(
            ["select", "--discovered", "-", "--only-quarantine"], env=env, stdin_text=stdin
        )
        self.assertEqual((rc_q, out_q.splitlines()), (0, ["tests/unit/a.py::test_flaky"]))

    def test_behave_args_regex_safety_and_quarantine(self) -> None:
        special = "Quota (USD) + fallback [v1.2] -- @1.1"
        other = "Invoiced accounts record nothing"
        flaky = "Flaky scenario with $5.00"
        discovered = "\n".join([special, other, flaky])

        rc, out, _ = _run_cli(
            ["behave-args", "--discovered", "-"],
            env={
                "SHARD_INDEX": "1",
                "SHARD_TOTAL": "2",
                "SHARD_TESTS_B64": _b64([special, flaky]),
                "INTELLICI_QUARANTINE_TESTS_B64": _b64([flaky]),
            },
            stdin_text=discovered,
        )
        self.assertEqual(rc, 0)
        tokens = out.splitlines()
        self.assertEqual(tokens[0], "--name")
        pattern = re.compile(tokens[1])
        self.assertIsNotNone(pattern.search(special))
        self.assertIsNotNone(pattern.search(f"{special} "))
        self.assertIsNone(pattern.search(other))
        self.assertIsNone(pattern.search(flaky))

        rc_q, out_q, _ = _run_cli(
            ["behave-args", "--discovered", "-"],
            env={"INTELLICI_QUARANTINE_TESTS_B64": _b64([flaky])},
            stdin_text=discovered,
        )
        self.assertEqual(rc_q, 0)
        q_tokens = out_q.splitlines()
        self.assertEqual(q_tokens[0], "--name")
        q_re = re.compile(q_tokens[1])
        self.assertIsNone(q_re.search(flaky))
        self.assertIsNotNone(q_re.search(special))
        self.assertIsNotNone(q_re.search(other))

    def test_pytest_args_collect_only_parsing_and_direct_quarantine(self) -> None:
        collect_output = (
            "tests/unit/a.py::test_alpha\n"
            "tests/unit/b.py::TestCls::test_beta[a+b]\n"
            "tests/unit/c.py::test_flake\n"
            "\n"
            "3 tests collected in 0.12s\n"
        )
        env = {
            "INTELLICI_PRIORITY_TESTS_B64": _b64(["tests/unit/b.py::TestCls::test_beta[a+b]"]),
            "INTELLICI_QUARANTINE_TESTS_B64": _b64(["tests/unit/c.py::test_flake"]),
        }
        rc, out, err = _run_cli(
            ["pytest-args", "--discovered", "-"], env=env, stdin_text=collect_output
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            out.splitlines(),
            ["tests/unit/b.py::TestCls::test_beta[a+b]", "tests/unit/a.py::test_alpha"],
        )
        self.assertIn("pytest selected 2/3 tests", err)

        rc_d, out_d, _ = _run_cli(
            ["pytest-args"],
            env={"INTELLICI_QUARANTINE_TESTS_B64": _b64(["tests/unit/c.py::test_flake"])},
        )
        self.assertEqual(
            (rc_d, out_d.splitlines()), (0, ["--deselect", "tests/unit/c.py::test_flake"])
        )

    def test_playwright_args_lanes_quarantine_serial_and_sharding(self) -> None:
        env = {
            "PLAYWRIGHT_WORKERS": "4",
            "INTELLICI_QUARANTINE_TESTS_B64": _b64(["Flaky (modal) [1]"]),
            "INTELLICI_SERIAL_TESTS_B64": _b64(["Needs isolation + timer"]),
        }
        rc_p, out_p, err_p = _run_cli(
            [
                "playwright-args",
                "--lane",
                "parallel",
                "--base-grep",
                "@stub",
                "--base-grep-invert",
                "@live|@mobile",
            ],
            env=env,
        )
        self.assertEqual(rc_p, 0)
        self.assertIn("workers=4", err_p)
        p_lines = out_p.splitlines()
        self.assertEqual(p_lines[:3], ["--grep", "@stub", "--grep-invert"])
        p_inv = re.compile(p_lines[3])
        self.assertIsNotNone(p_inv.search("foo @live"))
        self.assertIsNotNone(p_inv.search("file Flaky (modal) [1] @stub"))
        self.assertIsNotNone(p_inv.search("file Needs isolation + timer @stub"))
        self.assertIsNone(p_inv.search("file Healthy scenario @stub"))

        rc_s, out_s, _ = _run_cli(
            [
                "playwright-args",
                "--lane",
                "intellici-serial",
                "--base-grep",
                "@stub",
                "--base-grep-invert",
                "@live|@mobile",
            ],
            env=env,
        )
        self.assertEqual(rc_s, 0)
        s_lines = out_s.splitlines()
        self.assertEqual(s_lines[0], "--grep")
        s_re = re.compile(s_lines[1])
        self.assertIsNotNone(s_re.search("file Needs isolation + timer @stub"))
        self.assertIsNone(s_re.search("file Needs isolation + timer @live"))
        self.assertIsNone(s_re.search("file Healthy scenario @stub"))

        rc_sh, out_sh, _ = _run_cli(
            ["playwright-args", "--lane", "parallel", "--base-grep", "@stub"],
            env={"SHARD_INDEX": "2", "SHARD_TOTAL": "3"},
        )
        self.assertEqual(rc_sh, 0)
        self.assertEqual(
            out_sh.splitlines(), ["--grep", "@stub", "--shard=2/3", "--pass-with-no-tests"]
        )


if __name__ == "__main__":
    unittest.main()
