"""Checks for backend coverage collection, combining, and report uploads."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

import backend_coverage
import upload_gitea as uploader
import yaml

REPO = Path(__file__).resolve().parents[2]
# A parent process and a child process each import a different polyweb module.
CHILD = (
    "import subprocess, sys; import polyweb.infrastructure.dates; "
    "subprocess.run([sys.executable, '-c', "
    "'import polyweb.infrastructure.borrowed_transport'], check=True); "
    "sys.exit({status})"
)


def measured_files(data: Path) -> set[str]:
    with sqlite3.connect(data) as connection:
        return {Path(path).as_posix() for (path,) in connection.execute("SELECT path FROM file")}


class BackendCoverageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        # The CI settings, narrowed to one package so reports stay quick.
        config = backend_coverage.RCFILE.read_text()
        narrowed = config.replace(
            'source_pkgs = ["polyweb"]', 'source_pkgs = ["polyweb.infrastructure"]'
        )
        self.assertNotEqual(narrowed, config)
        rcfile = self.root / "coverage.toml"
        rcfile.write_text(narrowed)
        rcfile_patch = patch.object(backend_coverage, "RCFILE", rcfile)
        rcfile_patch.start()
        self.addCleanup(rcfile_patch.stop)

    def run_suite(self, suite: str, status: int) -> int:
        command = [sys.executable, "-c", CHILD.format(status=status)]
        return backend_coverage.run(self.root, suite, command)

    def test_failed_command_keeps_status_and_measures_child_processes(self) -> None:
        self.assertEqual(self.run_suite("unit", 3), 3)
        out = self.root / "coverage/backend/unit"
        self.assertEqual(
            {path.name for path in out.iterdir()},
            {
                "coverage.sqlite",
                "coverage.xml",
                "coverage.json",
                "coverage.lcov",
                "summary.txt",
            },
        )
        self.assertFalse((out / "html").exists())
        files = measured_files(out / "coverage.sqlite")
        for module in ["dates.py", "borrowed_transport.py"]:
            self.assertIn(f"src/polyweb/infrastructure/{module}", files)
        self.assertIn("TOTAL", (out / "summary.txt").read_text())
        # Crapper reads only the combined file, never per-suite reports.
        self.assertFalse((self.root / "coverage/backend/lcov.info").exists())

    def test_combined_suites_write_the_single_crapper_input(self) -> None:
        self.assertEqual(self.run_suite("unit", 0), 0)
        self.assertEqual(self.run_suite("integration", 0), 0)
        bundle = self.root / "bundle"
        shutil.copytree(self.root / "coverage", bundle / "coverage")
        status = backend_coverage.combine(
            self.root, "combined", [self.root / "coverage/backend/unit/coverage.sqlite", bundle]
        )
        self.assertEqual(status, 0)
        lcov = (self.root / "coverage/backend/lcov.info").read_text()
        self.assertIn("polyweb/infrastructure/dates.py", lcov)
        self.assertEqual(lcov, (self.root / "coverage/backend/combined/coverage.lcov").read_text())

    def test_command_without_python_records_no_data_and_fails(self) -> None:
        status = backend_coverage.run(self.root, "unit", ["true"])
        self.assertEqual(status, 1)
        summary = self.root / "coverage/backend/unit/summary.txt"
        self.assertEqual(summary.read_text(), "No coverage data was recorded.\n")

    def test_suite_names_cannot_leave_the_report_tree(self) -> None:
        for name in ["../unit", "unit/x", "", "Unit"]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                backend_coverage.output_dir(self.root, name)

    def test_combine_without_data_files_is_an_error(self) -> None:
        (self.root / "empty").mkdir()
        with self.assertRaisesRegex(ValueError, "No coverage.sqlite"):
            backend_coverage.combine(self.root, "combined", [self.root / "empty"])


class CoverageUploadTests(unittest.TestCase):
    def test_uploads_reports_and_only_validated_coverage_data(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            suite = root / "coverage/backend/unit"
            (suite / "html").mkdir(parents=True)
            (root / "coverage/backend/other/nested").mkdir(parents=True)
            for name in ["coverage.lcov", "coverage.xml", "summary.txt", "html/index.html"]:
                (suite / name).write_text("example")
            (suite / "coverage.sqlite.host.1.x").write_text("leftover worker data")
            schema = "CREATE TABLE coverage_schema (version integer); CREATE TABLE meta (k text);"
            schema += "CREATE TABLE file (id integer, path text);"
            for path, script in [
                (suite / "coverage.sqlite", schema),
                (root / "coverage/backend/other/coverage.sqlite", "CREATE TABLE credential (k);"),
                (root / "coverage/backend/other/nested/coverage.sqlite", schema),
                (root / "coverage/backend/coverage.sqlite", schema),
            ]:
                with sqlite3.connect(path) as connection:
                    connection.executescript(script)
                connection.close()
            (root / "coverage/backend/lcov.info").write_text("combined locally")
            files = uploader.report_files(root, "api-unit")
            self.assertEqual(
                {path.relative_to(root).as_posix() for path in files},
                {
                    "coverage/backend/unit/coverage.lcov",
                    "coverage/backend/unit/coverage.sqlite",
                    "coverage/backend/unit/coverage.xml",
                    "coverage/backend/unit/summary.txt",
                    "coverage/backend/unit/html/index.html",
                },
            )

    def test_non_sqlite_file_with_coverage_data_name_is_excluded(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "coverage/backend/unit").mkdir(parents=True)
            (root / "coverage/backend/unit/coverage.sqlite").write_text("SECRET=value")
            self.assertEqual(uploader.report_files(root, "api-unit"), [])


class WorkflowTests(unittest.TestCase):
    def test_backend_suites_run_pytest_under_the_coverage_helper(self) -> None:
        for workflow, suite in [("api-unit", "unit"), ("api-integration", "integration")]:
            with self.subTest(workflow=workflow):
                config = yaml.safe_load((REPO / ".woodpecker" / f"{workflow}.yaml").read_text())
                script = "\n".join(next(iter(config["steps"].values()))["commands"])
                pytest_lines = [line for line in script.splitlines() if "pytest tests/" in line]
                self.assertEqual(len(pytest_lines), 1)
                helper, _, measured = pytest_lines[0].partition(" -- ")
                self.assertEqual(
                    helper.strip(), f"uv run python scripts/ci/backend_coverage.py run {suite}"
                )
                # A timeout must stop the tests, not the helper that writes reports.
                self.assertNotIn("timeout", helper)
                self.assertIn("uv run pytest", measured)


def _greenlet_reproducer_source() -> tuple[str, int]:
    """Build a minimal async SQLAlchemy module with an uncalled collision zone at lines 511+."""
    lines = [
        "from __future__ import annotations",
        "import asyncio",
        "from sqlalchemy import Column, Integer, String, select",
        "from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine",
        "from sqlalchemy.orm import DeclarativeBase",
        "",
        "class Base(DeclarativeBase):",
        "    pass",
        "",
        "class Item(Base):",
        '    __tablename__ = "items"',
        "    id = Column(Integer, primary_key=True)",
        "    name = Column(String, nullable=False)",
        "",
        "async def run_in_tx(factory: async_sessionmaker[AsyncSession], op):",
        "    async with factory() as session:",
        "        async with session.begin():",
        "            result = await op(session)",
        "        return result",
        "",
        "async def fetch_item(session: AsyncSession, item_id: int) -> Item:",
        "    return (await session.execute(select(Item).where(Item.id == item_id))).scalar_one()",
        "",
        "async def update_item(factory, item_id: int, flag: bool) -> str:",
        "    async def operation(session: AsyncSession) -> str:",
        "        row = await fetch_item(session, item_id)",
        "        if flag:",
        '            row.name = f"updated-{item_id}"',
        "        else:",
        '            row.name = f"other-{item_id}"',
        "        await session.flush()",
        "        result = row.name",
        "        return result",
        "    out = await run_in_tx(factory, operation)",
        "    return out.upper()",
        "",
        "async def run_orm_workflow() -> list[str]:",
        '    engine = create_async_engine("sqlite+aiosqlite:///:memory:")',
        "    async with engine.begin() as conn:",
        "        await conn.run_sync(Base.metadata.create_all)",
        "    factory = async_sessionmaker(engine, expire_on_commit=False)",
        "    async with factory() as session:",
        "        async with session.begin():",
        '            session.add_all([Item(id=1, name="a"), Item(id=2, name="b")])',
        "    outs = list(",
        "        await asyncio.gather(",
        "            update_item(factory, 1, True), update_item(factory, 2, False)",
        "        )",
        "    )",
        "    await engine.dispose()",
        "    return outs",
    ]
    lines.extend([""] * (510 - len(lines)))
    uncalled_body_start = len(lines) + 2
    lines.append("def uncalled_phantom_target(x: int) -> int:")
    lines.extend(f"    v_{i} = x + {i}" for i in range(1, 20))
    lines.append("    return v_19")
    return "\n".join(lines) + "\n", uncalled_body_start


def _measure_reproducer(
    workdir: Path,
    mode: str,
    rc_text: str,
    module_path: Path,
    runner_path: Path,
) -> tuple[set[int], list[list[int]], list[tuple[int, int]]]:
    mode_dir = workdir / mode
    mode_dir.mkdir()
    rc_path = mode_dir / "coverage.toml"
    rc_path.write_text(rc_text, encoding="utf-8")
    data_path = mode_dir / "coverage.sqlite"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(workdir)
    env["COVERAGE_RCFILE"] = str(rc_path)
    env["COVERAGE_FILE"] = str(data_path)
    env["COVERAGE_PROCESS_START"] = str(rc_path)
    subprocess.run([sys.executable, str(runner_path)], env=env, check=True)
    env.pop("COVERAGE_PROCESS_START")
    subprocess.run([sys.executable, "-m", "coverage", "combine", "-q"], env=env, check=True)
    json_path = mode_dir / "coverage.json"
    subprocess.run(
        [sys.executable, "-m", "coverage", "json", "-q", "-o", str(json_path)],
        env=env,
        check=True,
    )
    info = json.loads(json_path.read_text(encoding="utf-8"))["files"][str(module_path)]
    line_count = len(module_path.read_text(encoding="utf-8").splitlines())
    with sqlite3.connect(data_path) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
        arcs = (
            connection.execute("SELECT fromno, tono FROM arc").fetchall() if "arc" in tables else []
        )
    out_of_range = [(f, t) for f, t in arcs if abs(f) > line_count or abs(t) > line_count]
    return set(info["executed_lines"]), info.get("executed_branches", []), out_of_range


class GreenletCoverageAccuracyTests(unittest.TestCase):
    def test_coverage_toml_pins_ctrace_with_greenlet_and_thread(self) -> None:
        raw = tomllib.loads(backend_coverage.RCFILE.read_text(encoding="utf-8"))
        run_cfg = raw["tool"]["coverage"]["run"]
        self.assertEqual(run_cfg.get("core"), "ctrace")
        self.assertTrue(run_cfg.get("branch"))
        self.assertEqual(set(run_cfg.get("concurrency", [])), {"greenlet", "thread"})

    def test_greenlet_tracking_matches_sysmon_without_dropped_or_phantom_lines(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            source, uncalled_body_start = _greenlet_reproducer_source()
            module_path = workdir / "repro_mod.py"
            module_path.write_text(source, encoding="utf-8")
            runner_path = workdir / "run_repro.py"
            runner_path.write_text(
                "import asyncio, repro_mod\n"
                'assert asyncio.run(repro_mod.run_orm_workflow()) == ["UPDATED-1", "OTHER-2"]\n',
                encoding="utf-8",
            )

            base_rc = backend_coverage.RCFILE.read_text(encoding="utf-8")
            targeted_rc = base_rc.replace(
                'source_pkgs = ["polyweb"]', f'source = ["{workdir.as_posix()}"]'
            ).replace('source = ["src/polyweb/persistence/migrations/versions"]', "")
            targeted_rc = targeted_rc.replace("relative_files = true", "relative_files = false")
            thread_only_rc = targeted_rc.replace(
                'concurrency = ["greenlet", "thread"]', 'concurrency = ["thread"]'
            )
            sysmon_rc = thread_only_rc.replace("branch = true", "branch = false").replace(
                'core = "ctrace"', 'core = "sysmon"'
            )

            greenlet_lines, greenlet_branches, greenlet_oor = _measure_reproducer(
                workdir, "greenlet", targeted_rc, module_path, runner_path
            )
            sysmon_lines, _, sysmon_oor = _measure_reproducer(
                workdir, "sysmon", sysmon_rc, module_path, runner_path
            )
            thread_lines, _, thread_oor = _measure_reproducer(
                workdir, "thread", thread_only_rc, module_path, runner_path
            )

            # Prove the reproducer actually triggers thread-only greenlet corruption:
            # both missed post-await lines AND phantom uncalled lines / out-of-range arcs.
            self.assertTrue(sysmon_lines - thread_lines, "expected thread-only to drop lines")
            self.assertTrue(
                [ln for ln in thread_lines if ln >= uncalled_body_start],
                "expected thread-only to leak phantom lines into uncalled function",
            )
            self.assertGreater(len(thread_oor), 0)

            # Prove scripts/ci/coverage.toml (ctrace + greenlet,thread) matches sys.monitoring
            # ground truth exactly while keeping branch coverage and zero corrupt arcs.
            self.assertEqual(greenlet_lines, sysmon_lines)
            self.assertEqual([ln for ln in greenlet_lines if ln >= uncalled_body_start], [])
            self.assertEqual(greenlet_oor, [])
            self.assertEqual(sysmon_oor, [])
            self.assertEqual(len(greenlet_branches), 2)


if __name__ == "__main__":
    unittest.main()
