"""Unit tests for scripts/ci/intellici_shard.py."""

from __future__ import annotations

import base64
import contextlib
import io
import json
import re
import unittest
from collections.abc import Sequence
from unittest import mock

from scripts.ci import intellici_shard as mod

_SEP = "\u203a"


def _b64(items: object) -> str:
    raw = json.dumps(items, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _senv(
    idx: int, total: int, slc: Sequence[str], kn: Sequence[str] | None = None, **kw: str
) -> dict[str, str]:
    env = {
        "SHARD_INDEX": str(idx),
        "SHARD_TOTAL": str(total),
        "SHARD_TESTS_B64": _b64(list(slc)),
        **kw,
    }
    if kn is not None:
        env["SHARD_KNOWN_TESTS_B64"] = _b64(list(kn))
    return env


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
            "SHARD_KNOWN_TESTS_B64": _b64([*names, "other_known"]),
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
            (err.getvalue(), cfg.shard_tests, cfg.shard_known_tests, cfg.quarantine_tests),
            ("", tuple(names), (*names, "other_known"), ("flake_a", "flake_b")),
        )
        self.assertIn(
            "shard=1/2 assigned=3 known=4 priority=1 quarantine=2", mod.format_status(cfg)
        )
        self.assertEqual(
            mod.IntelliCIConfig.from_env({"SHARD_TESTS": "a, b, a"}).shard_tests, ("a", "b")
        )
        for bad in (
            {"SHARD_TESTS_B64": "not!valid@base64"},
            {"SHARD_TESTS_B64": base64.urlsafe_b64encode(b"{bad").decode().rstrip("=")},
            {"SHARD_TESTS_B64": _b64({"k": "v"})},
            {"SHARD_TESTS_B64": _b64([123, "ok"])},
            {"SHARD_KNOWN_TESTS_B64": "not!valid@base64"},
            {"SHARD_KNOWN_TESTS_B64": _b64([123])},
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
                self.assertEqual(
                    (c.shard_index, c.shard_total, c.shard_tests, c.shard_known_tests),
                    (1, 1, (), ()),
                )
                self.assertTrue(buf.getvalue().strip())

    def test_sharding_partition_lpt_intersection_and_fallback(self) -> None:
        discovered = [f"tests/unit/m_{i}.py::test_{i}" for i in range(40)]
        seen: list[str] = []
        for idx in range(1, 5):
            cfg = mod.IntelliCIConfig.from_env({"SHARD_INDEX": str(idx), "SHARD_TOTAL": "4"})
            with contextlib.redirect_stderr(io.StringIO()):
                res = mod.select_tests(discovered, cfg)
            self.assertGreater(len(res.selected), 0)
            seen.extend(res.selected)
        self.assertEqual((len(seen), set(seen)), (len(discovered), set(discovered)))

        small = ["alpha", "beta", "gamma", "delta"]
        c_hit = mod.IntelliCIConfig.from_env(
            {
                "SHARD_INDEX": "1",
                "SHARD_TOTAL": "2",
                "SHARD_TESTS_B64": _b64(["beta", "x"]),
                "SHARD_KNOWN_TESTS_B64": _b64(small),
            }
        )
        c_fb = mod.IntelliCIConfig.from_env(
            {"SHARD_INDEX": "1", "SHARD_TOTAL": "2", "SHARD_TESTS_B64": _b64(["beta", "x"])}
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
        all_k = _b64([f"quota.Quota::{special}", f"other.O::{other}", f"flaky.F::{flaky}"])
        env = {
            "SHARD_INDEX": "1",
            "SHARD_TOTAL": "2",
            "SHARD_TESTS_B64": _b64([f"quota.Quota::{special}", f"flaky.F::{flaky}"]),
            "SHARD_KNOWN_TESTS_B64": all_k,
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
        e_s = {
            **s12,
            "SHARD_TESTS_B64": fq,
            "SHARD_KNOWN_TESTS_B64": all_k,
            "INTELLICI_QUARANTINE_TESTS_B64": fq,
        }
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
                {
                    **s12,
                    "SHARD_TESTS_B64": fc,
                    "SHARD_KNOWN_TESTS_B64": _b64([a, b, c]),
                    "INTELLICI_QUARANTINE_TESTS_B64": fc,
                },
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
        k_all = [
            f"keys.spec.js::Account keys {_SEP} Adds key",
            f"modal.spec.js::Modals {_SEP} Flaky (modal) [1]",
            t_iso,
            f"delay.spec.js::Delays {_SEP} Fixed delay",
        ]
        env = {
            "PLAYWRIGHT_WORKERS": "4",
            "SHARD_INDEX": "1",
            "SHARD_TOTAL": "2",
            "SHARD_TESTS_B64": _b64([k_all[0], t_iso]),
            "SHARD_KNOWN_TESTS_B64": _b64(k_all),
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

    def test_known_remainder_100pct_coverage_across_all_runners(self) -> None:
        # 10 profiled slow tests + 35 fast unprofiled + 5 brand-new PR tests across 4 shards.
        n = 4
        # 1) Pytest: JUnit classname::name in K, priority-first ordering, quarantine exclusion.
        py_disc = [
            *(f"tests/unit/slow_{i}.py::test_slow_{i}" for i in range(10)),
            *(f"tests/unit/fast_{i}.py::test_fast_{i}" for i in range(35)),
            *(f"tests/unit/new_pr_{i}.py::test_brand_new_{i}" for i in range(5)),
        ]
        py_k = [f"tests.unit.slow_{i}::test_slow_{i}" for i in range(10)]
        py_seen: list[str] = []
        for idx in range(1, n + 1):
            slc = py_k[idx - 1 :: n]
            env = _senv(
                idx,
                n,
                slc,
                py_k,
                INTELLICI_PRIORITY_TESTS_B64=_b64(["tests.unit.new_pr_0::test_brand_new_0"]),
                INTELLICI_QUARANTINE_TESTS_B64=_b64(["tests.unit.fast_0::test_fast_0"]),
            )
            rc, out, err = _cli(["pytest-args", "--discovered=-"], env, "\n".join(py_disc))
            chosen = out.splitlines()[1:]
            self.assertEqual(rc, 0)
            self.assertIn(f"matched_known={len(slc)} remainder_unknown=", err)
            self.assertIn("/50", err)
            for k in slc:
                self.assertTrue(any(c.endswith(f"::{k.rsplit('::', 1)[-1]}") for c in chosen))
            if "tests/unit/new_pr_0.py::test_brand_new_0" in chosen:
                self.assertEqual(chosen[0], "tests/unit/new_pr_0.py::test_brand_new_0")
            py_seen.extend(chosen)
        exp_py = set(py_disc) - {"tests/unit/fast_0.py::test_fast_0"}
        self.assertEqual((len(py_seen), set(py_seen)), (len(exp_py), exp_py))

        # 2) Behave: JUnit classname::scenario in K.
        bh_disc = [
            *(f"Slow scenario {i}" for i in range(10)),
            *(f"Fast scenario {i}" for i in range(35)),
            *(f"New PR scenario {i}" for i in range(5)),
        ]
        bh_k = [f"slow.Slow::Slow scenario {i}" for i in range(10)]
        bh_seen: list[str] = []
        for idx in range(1, n + 1):
            slc = bh_k[idx - 1 :: n]
            rc, out, err = _cli(
                ["behave-args", "--discovered=-"], _senv(idx, n, slc, bh_k), "\n".join(bh_disc)
            )
            self.assertEqual(rc, 0)
            self.assertIn(f"matched_known={len(slc)} remainder_unknown=", err)
            pat = re.compile(out.splitlines()[1])
            bh_seen.extend(s for s in bh_disc if pat.search(s))
        self.assertEqual((len(bh_seen), set(bh_seen)), (len(bh_disc), set(bh_disc)))

        # 3) Playwright: features-gen paths, trailing @tags, Example #1 vs #10, parallel + serial.
        pw_rows = [
            *(
                ("chromium", f"s_{i}", "Suite", f"Example #{i + 1}", "@stub @slow")
                for i in range(10)
            ),
            *(("chromium", f"f_{i}", "Fast", f"Case {i}", "@stub") for i in range(34)),
            ("chromium-serial", "ser", "Serial", "Timer flow", "@serial @stub"),
            *(("chromium", f"new_{i}", "NewPR", f"Added {i}", "@stub") for i in range(5)),
        ]
        pw_list = "\n".join(
            f"  [{p}] {_SEP} tests/features-gen/{f}.feature.spec.js:9:3 {_SEP} {d} {_SEP} {t} {g}"
            for p, f, d, t, g in pw_rows
        )
        pw_rt = [(p, f"{p} {f}.feature.spec.js {d} {t} {g}") for p, f, d, t, g in pw_rows]
        pw_k = [f"s_{i}.feature.spec.js::Suite {_SEP} Example #{i + 1}" for i in range(10)]
        pw_seen: list[str] = []
        for idx in range(1, n + 1):
            slc = pw_k[idx - 1 :: n]
            env = _senv(idx, n, slc, pw_k)
            for lane, proj in (("parallel", "chromium"), ("serial", "chromium-serial")):
                cmd = ["playwright-args", f"--lane={lane}", "--discovered=-", "--base-grep=@stub"]
                rc, out, err = _cli(cmd, env, pw_list)
                self.assertIn(f"matched_known={len(slc)} remainder_unknown=", err)
                if rc == 0:
                    gp = re.compile(out.splitlines()[1])
                    pw_seen.extend(rt for p, rt in pw_rt if p == proj and gp.search(rt))
                else:
                    self.assertEqual(rc, 3)
        all_rt = [rt for _, rt in pw_rt]
        self.assertEqual((len(pw_seen), set(pw_seen)), (len(all_rt), set(all_rt)))

    def test_failsafe_crc32_and_native_shard_when_known_absent_or_malformed(self) -> None:
        disc = [f"tests/unit/m_{i}.py::test_{i}" for i in range(40)]
        bh = [f"Scenario {i}" for i in range(40)]
        pw_list = "\n".join(
            f"  [chromium] {_SEP} tests/features-gen/f_{i}.spec.js:4:3 {_SEP} S {_SEP} T {i} @stub"
            for i in range(20)
        )
        for extra in (
            {},
            {"SHARD_KNOWN_TESTS_B64": "malformed!payload"},
            {"SHARD_TESTS_B64": "malformed!slice", "SHARD_KNOWN_TESTS_B64": _b64(disc[:4])},
        ):
            with self.subTest(extra=extra):
                py_seen, bh_seen = [], []
                for idx in range(1, 5):
                    env = {**_senv(idx, 4, [disc[idx - 1], f"S::Scenario {idx - 1}"]), **extra}
                    rc_p, out_p, err_p = _cli(
                        ["pytest-args", "--discovered=-"], env, "\n".join(disc)
                    )
                    self.assertEqual(rc_p, 0)
                    self.assertTrue("SHARD_KNOWN_TESTS_B64 absent" in err_p or "malformed" in err_p)
                    py_seen.extend(out_p.splitlines()[1:])

                    rc_b, out_b, err_b = _cli(["behave-args", "--discovered=-"], env, "\n".join(bh))
                    self.assertEqual(rc_b, 0)
                    self.assertTrue("SHARD_KNOWN_TESTS_B64 absent" in err_b or "malformed" in err_b)
                    bh_seen.extend(s for s in bh if re.search(out_b.splitlines()[1], s))

                    pw_env = {**_senv(idx, 4, [f"S {_SEP} T {idx - 1}"]), **extra}
                    pw_cmd = [
                        "playwright-args",
                        "--lane=parallel",
                        "--discovered=-",
                        "--base-grep=@stub",
                    ]
                    rc_w, out_w, err_w = _cli(pw_cmd, pw_env, pw_list)
                    self.assertEqual(
                        (rc_w, out_w.splitlines()),
                        (0, ["--grep", "@stub", f"--shard={idx}/4", "--pass-with-no-tests"]),
                    )
                    self.assertTrue("SHARD_KNOWN_TESTS_B64 absent" in err_w or "malformed" in err_w)
                self.assertEqual((len(py_seen), set(py_seen)), (len(disc), set(disc)))
                self.assertEqual((len(bh_seen), set(bh_seen)), (len(bh), set(bh)))

    def test_zero_lpt_matches_on_one_shard_preserves_full_coverage(self) -> None:
        disc = [
            "tests/unit/a.py::test_slow",
            *(f"tests/unit/n_{i}.py::test_new_{i}" for i in range(15)),
        ]
        kn = ["tests.unit.a::test_slow", "tests.unit.gone::test_deleted"]
        for s2_slice in (["tests.unit.gone::test_deleted"], []):
            with self.subTest(s2_slice=s2_slice):
                rc1, out1, err1 = _cli(
                    ["pytest-args", "--discovered=-"], _senv(1, 2, [kn[0]], kn), "\n".join(disc)
                )
                rc2, out2, err2 = _cli(
                    ["pytest-args", "--discovered=-"], _senv(2, 2, s2_slice, kn), "\n".join(disc)
                )
                self.assertEqual((rc1, rc2), (0, 0))
                self.assertIn("matched_known=1 remainder_unknown=", err1)
                self.assertIn("matched_known=0 remainder_unknown=", err2)
                s1, s2 = out1.splitlines()[1:], out2.splitlines()[1:]
                self.assertGreater(len(s2), 0)
                self.assertEqual((len(s1) + len(s2), set(s1) | set(s2)), (len(disc), set(disc)))

        # When every discovered test belongs to another shard's K_j, empty shard cleanly exits 3.
        self.assertEqual(
            _cli(["pytest-args", "--discovered=-"], _senv(2, 2, [kn[1]], kn), disc[0])[:2], (3, "")
        )
        pw_one = f"  [chromium] {_SEP} a.spec.js:1:1 {_SEP} A {_SEP} Slow @stub"
        pw_e = _senv(2, 2, [f"Gone {_SEP} Deleted"], [f"A {_SEP} Slow", f"Gone {_SEP} Deleted"])
        self.assertEqual(
            _cli(
                ["playwright-args", "--lane=parallel", "--discovered=-", "--base-grep=@stub"],
                pw_e,
                pw_one,
            )[:2],
            (3, ""),
        )
        self.assertEqual(
            _cli(
                [
                    "playwright-args",
                    "--lane=intellici-serial",
                    "--discovered=-",
                    "--base-grep=@stub",
                ],
                {**pw_e, "INTELLICI_SERIAL_TESTS_B64": _b64([f"A {_SEP} Slow"])},
                pw_one,
            )[:2],
            (0, ""),
        )

    def test_oversized_regex_and_argv_guards(self) -> None:
        # 1) Playwright N=4 total bytes in (64 KiB, 128 KiB]: all shards fall back symmetrically.
        pad = "x" * 180
        big_pw = "\n".join(
            f"  [chromium] {_SEP} s_{i}.spec.js:1:1 {_SEP} Suite {_SEP} {pad}_{i} @stub"
            for i in range(400)
        )
        kn4 = [f"Suite {_SEP} {pad}_{i}" for i in range(4)]
        for idx in range(1, 5):
            rc, out, err = _cli(
                ["playwright-args", "--lane=parallel", "--discovered=-", "--base-grep=@stub"],
                _senv(idx, 4, [kn4[idx - 1]], kn4),
                big_pw,
            )
            self.assertEqual(
                (rc, out.splitlines()),
                (0, ["--grep", "@stub", f"--shard={idx}/4", "--pass-with-no-tests"]),
            )
            self.assertIn("regex budget exceeded", err)

        # 2) Playwright N=2 near 64 KiB (~65.3 KiB): fits with @stub, falls back with long bg.
        near_pw = "\n".join(
            f"  [chromium] {_SEP} n_{i}.spec.js:1:1 {_SEP} S {_SEP} {'a' * 170}_{i} @stub"
            for i in range(318)
        )
        near_k = [f"S {_SEP} {'a' * 170}_0", f"S {_SEP} {'a' * 170}_1"]
        rc_ok, out_ok, _ = _cli(
            ["playwright-args", "--lane=parallel", "--discovered=-", "--base-grep=@stub"],
            _senv(1, 2, [near_k[0]], near_k),
            near_pw,
        )
        self.assertEqual(rc_ok, 0)
        self.assertNotIn("--shard=1/2", out_ok)
        long_bg = "@stub|" + "t" * 500
        for idx in (1, 2):
            rc_n, out_n, err_n = _cli(
                ["playwright-args", "--lane=parallel", "--discovered=-", f"--base-grep={long_bg}"],
                _senv(idx, 2, [near_k[idx - 1]], near_k),
                near_pw,
            )
            self.assertEqual(
                (rc_n, out_n.splitlines()),
                (0, ["--grep", long_bg, f"--shard={idx}/2", "--pass-with-no-tests"]),
            )
            self.assertIn("regex budget exceeded", err_n)

        # 3) Omitted --discovered overflowing --grep / --grep-invert: unsharded fail-open.
        huge_slc = [f"Suite {_SEP} {pad}_{i}" for i in range(400)]
        rc_u, out_u, err_u = _cli(
            ["playwright-args", "--lane=parallel", "--base-grep=@stub"],
            _senv(1, 2, huge_slc, huge_slc, INTELLICI_QUARANTINE_TESTS_B64=_b64(["Q1"])),
        )
        self.assertEqual(
            (rc_u, out_u.splitlines()),
            (0, ["--grep", "@stub", "--grep-invert", r"(?:Q1(?:\s+@|\s*$))"]),
        )
        self.assertIn("failing open to unsharded suite", err_u)
        rc_inv, out_inv, _ = _cli(
            ["playwright-args", "--lane=parallel", "--base-grep=@stub"],
            _senv(1, 2, huge_slc, huge_slc, INTELLICI_QUARANTINE_TESTS_B64=_b64(huge_slc)),
        )
        self.assertEqual((rc_inv, out_inv.splitlines()), (0, ["--grep", "@stub"]))

        big_bh = [f"Scenario_{i}_{'y' * 220}" for i in range(700)]
        rc_b, out_b, err_b = _cli(
            ["behave-args", "--discovered=-"],
            {"SHARD_INDEX": "1", "SHARD_TOTAL": "2"},
            "\n".join(big_bh),
        )
        self.assertEqual((rc_b, out_b), (0, ""))
        self.assertIn("behave --name regex exceeds", err_b)

        big_py = [f"tests/unit/long_{'z' * 140}_{i}.py::test_case_{i}" for i in range(3600)]
        rc_p, out_p, _ = _cli(
            ["pytest-args", "--discovered=-", "--target=tests/unit"],
            _senv(1, 2, big_py[:3550], big_py),
            "\n".join(big_py),
        )
        lines = out_p.splitlines()
        self.assertEqual(
            (rc_p, lines[:2], lines[-2:]), (0, ["--deselect", big_py[3550]], ["--", "tests/unit"])
        )


if __name__ == "__main__":
    unittest.main()
