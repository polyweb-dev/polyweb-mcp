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

_SEP = "\u203a"


def _b64(items: object) -> str:
    raw = json.dumps(items, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _cli(
    argv: list[str], env: dict[str, str] | None = None, stdin: str = ""
) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with (
        contextlib.redirect_stdout(out),
        contextlib.redirect_stderr(err),
        mock.patch("sys.stdin", io.StringIO(stdin)),
    ):
        rc = mod.main(argv, env=env or {})
    return rc, out.getvalue(), err.getvalue()


class IntelliCIShardTests(unittest.TestCase):
    def test_noop_when_env_unset(self) -> None:
        self.assertEqual(_cli(["status"]), (0, "IntelliCI overrides: none\n", ""))
        for argv in (
            ["behave-args"],
            ["behave-args", "--discovered=-"],
            ["pytest-args"],
            ["pytest-args", "--discovered=-"],
            ["playwright-args", "--base-grep=@stub", "--base-grep-invert=@live|@mobile"],
            ["playwright-args", "--lane=serial", "--base-grep=@stub"],
            ["playwright-args", "--lane=intellici-serial", "--base-grep=@stub"],
        ):
            with self.subTest(argv=argv):
                self.assertEqual(_cli(argv, stdin="tests/unit/a.py::test_1\n"), (0, "", ""))

    def test_decoding_and_fail_open_including_unicode_digits(self) -> None:
        names = ["Scenario (1) [a+b]", "Only parallel supports OAuth -- @1.1", "café"]
        env = {
            "SHARD_TESTS_B64": _b64([*names, names[0], "  "]),
            "SHARD_TESTS": "ignored",
            "QUARANTINE_TESTS": "flake_a, flake_b, flake_a",
            "INTELLICI_PRIORITY_TESTS_B64": _b64(["prio 1"]),
            "INTELLICI_SERIAL_TESTS_B64": _b64(["serial 1"]),
            "SHARD_INDEX": "1",
            "SHARD_TOTAL": "2",
            "PLAYWRIGHT_WORKERS": "6",
        }
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            cfg = mod.IntelliCIConfig.from_env(env)
        self.assertEqual(
            (err.getvalue(), cfg.shard_tests, cfg.quarantine_tests),
            ("", tuple(names), ("flake_a", "flake_b")),
        )
        self.assertIn("shard=1/2 assigned=3 priority=1 quarantine=2", mod.format_status(cfg))
        self.assertEqual(
            mod.IntelliCIConfig.from_env({"SHARD_TESTS": "a, b, a"}).shard_tests, ("a", "b")
        )
        for bad in (
            {"SHARD_TESTS_B64": "not!valid@base64"},
            {"SHARD_TESTS_B64": base64.urlsafe_b64encode(b"{bad").decode().rstrip("=")},
            {"SHARD_TESTS_B64": _b64({"k": "v"})},
            {"SHARD_TESTS_B64": _b64([123, "ok"])},
            {"SHARD_TOTAL": "0", "SHARD_INDEX": "1"},
            {"SHARD_TOTAL": "2", "SHARD_INDEX": "3"},
            {"SHARD_TOTAL": "2"},
            {"SHARD_TOTAL": "²", "SHARD_INDEX": "1"},
            {"SHARD_TOTAL": "2", "SHARD_INDEX": "٢"},
        ):
            with self.subTest(bad=bad):
                buf = io.StringIO()
                with contextlib.redirect_stderr(buf):
                    c = mod.IntelliCIConfig.from_env(bad)
                self.assertEqual((c.shard_index, c.shard_total, c.shard_tests), (1, 1, ()))
                self.assertTrue(buf.getvalue().strip())

    def test_sharding_partition_lpt_intersection_and_fallback(self) -> None:
        discovered = [f"tests/unit/m_{i}.py::test_{i}" for i in range(40)]
        seen: list[str] = []
        for idx in range(1, 5):
            cfg = mod.IntelliCIConfig.from_env({"SHARD_INDEX": str(idx), "SHARD_TOTAL": "4"})
            res = mod.select_tests(discovered, cfg)
            self.assertGreater(len(res.selected), 0)
            seen.extend(res.selected)
        self.assertEqual((len(seen), set(seen)), (len(discovered), set(discovered)))

        small = ["alpha", "beta", "gamma", "delta"]
        c_hit = mod.IntelliCIConfig.from_env(
            {"SHARD_INDEX": "1", "SHARD_TOTAL": "2", "SHARD_TESTS_B64": _b64(["beta", "x"])}
        )
        c_fb = mod.IntelliCIConfig.from_env(
            {"SHARD_INDEX": "1", "SHARD_TOTAL": "2", "SHARD_TESTS_B64": _b64(["stale"])}
        )
        with contextlib.redirect_stderr(io.StringIO()):
            hit, fb = mod.select_tests(small, c_hit), mod.select_tests(small, c_fb)
        self.assertEqual((hit.selected, hit.used_hash_fallback), (("beta",), False))
        self.assertTrue(fb.used_hash_fallback)
        self.assertEqual(fb.selected, tuple(n for n in small if mod.crc32_shard(n, 2) == 1))

    def test_junit_classname_and_slash_parametrize_matching(self) -> None:
        items = [
            "tests/unit/adapters/test_cache.py::test_wire[typesafe/jev-1.14]",
            "tests/unit/adapters/test_foo.py::TestBar::test_baz[a/b]",
            "tests/unit/adapters/test_other.py::test_baz[a/b]",
            "tests/unit/adapters/test_contract.py::test_flaky",
        ]
        prio = [
            "tests.unit.adapters.test_foo.TestBar::test_baz[a/b]",
            "test_wire[typesafe/jev-1.14]",
        ]
        env = {
            "INTELLICI_PRIORITY_TESTS_B64": _b64(prio),
            "INTELLICI_QUARANTINE_TESTS_B64": _b64(
                ["tests.unit.adapters.test_contract::test_flaky"]
            ),
        }
        stdin = "\n".join(items)
        rc, out, _ = _cli(["select", "--discovered=-", "--exclude-quarantine"], env, stdin)
        self.assertEqual((rc, out.splitlines()), (0, [items[1], items[0], items[2]]))
        rc_q, out_q, _ = _cli(["select", "--discovered=-", "--only-quarantine"], env, stdin)
        self.assertEqual((rc_q, out_q.splitlines()), (0, [items[3]]))

    def test_behave_args_junit_classname_empty_discovery_and_exit_3(self) -> None:
        special, other, flaky = "Quota (USD) + [v1.2] -- @1.1", "Invoiced ok", "Flaky $5.00"
        stdin = "\n".join([special, other, flaky])
        env = {
            "SHARD_INDEX": "1",
            "SHARD_TOTAL": "2",
            "SHARD_TESTS_B64": _b64([f"quota.Quota::{special}", f"flaky.F::{flaky}"]),
            "INTELLICI_QUARANTINE_TESTS_B64": _b64([f"flaky.F::{flaky}"]),
        }
        rc, out, _ = _cli(["behave-args", "--discovered=-"], env, stdin)
        flag, expr = out.splitlines()
        pat = re.compile(expr)
        self.assertEqual((rc, flag), (0, "--name"))
        self.assertTrue(pat.search(special) and pat.search(f"{special} "))
        self.assertFalse(pat.search(other) or pat.search(flaky))

        s12 = {"SHARD_INDEX": "1", "SHARD_TOTAL": "2"}
        rc_e, out_e, err_e = _cli(["behave-args", "--discovered=-"], s12, "")
        self.assertEqual((rc_e, out_e), (0, ""))
        self.assertIn("empty discovered list", err_e)
        fq = _b64([flaky])
        e_s = {**s12, "SHARD_TESTS_B64": fq, "INTELLICI_QUARANTINE_TESTS_B64": fq}
        self.assertEqual(_cli(["behave-args", "--discovered=-"], e_s, stdin)[:2], (3, ""))

    def test_pytest_args_safety_target_deselect_and_exit_3(self) -> None:
        a, b, c = (
            "tests/unit/a.py::test_alpha",
            "tests/unit/b.py::TestCls::test_beta[a/b]",
            "tests/unit/c.py::test_flake",
        )
        coll = f"{a}\n{b}\n{c}\n\n3 tests collected\n"
        q_env = {"INTELLICI_QUARANTINE_TESTS_B64": _b64(["tests.unit.c::test_flake"])}
        rc_q, out_q, _ = _cli(["pytest-args", "--discovered=-", "--target=tests/unit"], q_env, coll)
        self.assertEqual((rc_q, out_q.splitlines()), (0, ["--deselect", c, "--", "tests/unit"]))
        env_p = {
            "INTELLICI_PRIORITY_TESTS_B64": _b64(["test_beta[a/b]"]),
            "INTELLICI_QUARANTINE_TESTS_B64": _b64([c]),
        }
        rc_p, out_p, err_p = _cli(["pytest-args", "--discovered=-"], env_p, coll)
        self.assertEqual((rc_p, out_p.splitlines()), (0, ["--", b, a]))
        self.assertIn("pytest selected 2/3", err_p)

        s12 = {"SHARD_INDEX": "1", "SHARD_TOTAL": "2"}
        self.assertEqual(
            _cli(["pytest-args"], {**s12, "SHARD_TESTS_B64": _b64(["-o", a])})[1].splitlines(),
            ["--", a],
        )
        rc_f, out_f, err_f = _cli(
            ["pytest-args"], {**s12, "SHARD_TESTS_B64": _b64(["-o", "--rootdir=/etc"])}
        )
        self.assertEqual((rc_f, out_f), (0, ""))
        self.assertIn("unsafe pytest token", err_f)
        rc_dq, out_dq, err_dq = _cli(
            ["pytest-args"], {"INTELLICI_QUARANTINE_TESTS_B64": _b64(["bad expr (x)", c])}
        )
        self.assertEqual((rc_dq, out_dq.splitlines()), (0, ["--deselect", c]))
        self.assertIn("skipping non-nodeid", err_dq)
        fc = _b64([c])
        self.assertEqual(
            _cli(
                ["pytest-args", "--discovered=-"],
                {**s12, "SHARD_TESTS_B64": fc, "INTELLICI_QUARANTINE_TESTS_B64": fc},
                coll,
            )[:2],
            (3, ""),
        )

    def test_playwright_junit_separator_lpt_fallback_and_lanes(self) -> None:
        pw_list = "\n".join(
            [
                "Listing tests:",
                f"  [chromium] {_SEP} keys.spec.js:6:7 {_SEP} Account keys {_SEP} Adds key",
                f"  [chromium] {_SEP} modal.spec.js:9:7 {_SEP} Modals {_SEP} Flaky (modal) [1]",
                f"  [chromium] {_SEP} t.spec.js:4:7 {_SEP} Timers {_SEP} Needs isolation + timer",
                f"  [chromium-serial] {_SEP} delay.spec.js:5:7 {_SEP} Delays {_SEP} Fixed delay",
                "Total: 4 tests in 4 files",
            ]
        )
        t_iso = f"Timers {_SEP} Needs isolation + timer"
        env = {
            "PLAYWRIGHT_WORKERS": "4",
            "SHARD_INDEX": "1",
            "SHARD_TOTAL": "2",
            "SHARD_TESTS_B64": _b64([f"keys.spec.js::Account keys {_SEP} Adds key", t_iso]),
            "INTELLICI_QUARANTINE_TESTS_B64": _b64([f"Modals {_SEP} Flaky (modal) [1]"]),
            "INTELLICI_SERIAL_TESTS_B64": _b64([t_iso]),
        }
        p_cmd = [
            "playwright-args",
            "--lane=parallel",
            "--discovered=-",
            "--base-grep=@stub",
            "--base-grep-invert=@live",
        ]
        rc_p, out_p, err_p = _cli(p_cmd, env, pw_list)
        p_lines = out_p.splitlines()
        self.assertEqual(rc_p, 0)
        self.assertIn("workers=4", err_p)
        self.assertNotIn("--pass-with-no-tests", p_lines)
        self.assertIsNotNone(re.search(p_lines[1], "keys.spec.js Account keys Adds key @stub"))
        self.assertIsNone(re.search(p_lines[1], "keys.spec.js Account keys Adds key @live"))
        p_inv = re.compile(p_lines[3])
        self.assertTrue(p_inv.search("modal.spec.js Modals Flaky (modal) [1] @stub"))
        self.assertTrue(p_inv.search("t.spec.js Timers Needs isolation + timer @stub"))

        s_cmd = ["playwright-args", "--lane=serial", "--discovered=-", "--base-grep=@stub"]
        self.assertEqual(_cli(s_cmd, env, pw_list)[0], 3)
        is_cmd = [
            "playwright-args",
            "--lane=intellici-serial",
            "--discovered=-",
            "--base-grep=@stub",
        ]
        rc_is, out_is, _ = _cli(is_cmd, env, pw_list)
        self.assertEqual(rc_is, 0)
        self.assertIsNotNone(
            re.search(out_is.splitlines()[1], "t.spec.js Timers Needs isolation + timer @stub")
        )

        fb_env = {
            "SHARD_INDEX": "1",
            "SHARD_TOTAL": "2",
            "SHARD_TESTS_B64": _b64(["Deleted suite"]),
        }
        fb_cmd = ["playwright-args", "--lane=parallel", "--discovered=-", "--base-grep=@stub"]
        rc_fb, out_fb, err_fb = _cli(fb_cmd, fb_env, pw_list)
        self.assertEqual(
            (rc_fb, out_fb.splitlines()),
            (0, ["--grep", "@stub", "--shard=1/2", "--pass-with-no-tests"]),
        )
        self.assertIn("falling back to --shard=1/2", err_fb)


if __name__ == "__main__":
    unittest.main()
