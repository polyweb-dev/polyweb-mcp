"""Shared secret-input and body-parsing helpers for admin CLI subcommands."""

from __future__ import annotations

import argparse
import os
from collections.abc import Callable, Iterable
from typing import Any

from pydantic import SecretStr

from polyweb.cli import _io


def validate_secret_env(ns: argparse.Namespace) -> str | None:
    """Validate mutually exclusive ``--secret-stdin`` / ``--secret-env`` flags."""
    if ns.secret_stdin and ns.secret_env is not None:
        raise _io.CliUsageError("cannot combine --secret-stdin and --secret-env")
    if ns.secret_env is None:
        return None
    if not (ev := str(ns.secret_env).strip()) or ev not in os.environ:
        raise _io.CliUsageError("secret environment variable is missing or unset")
    return ev


def parse_secret_free_body(
    raw: str,
    *,
    secret_stdin: bool,
    has_secret: Callable[[dict[str, Any]], bool],
    error_msg: str,
) -> dict[str, Any]:
    """Parse ``--body`` JSON while rejecting stdin conflicts and inline secret keys."""
    if secret_stdin and raw.strip() == "@-":
        raise _io.CliUsageError("cannot combine --body @- with --secret-stdin")
    data = _io.parse_json_arg(raw, flag="--body")
    if has_secret(data):
        raise _io.CliUsageError(error_msg)
    return data


def read_secret_arg(ns: argparse.Namespace, label: str, *, allow_prompt: bool) -> SecretStr:
    """Read an API key from ``--secret-stdin``, ``--secret-env``, or interactive prompt."""
    ev, st = validate_secret_env(ns), bool(ns.secret_stdin)
    raw = _io.read_secret_input(
        label=f"{label} API key",
        from_stdin=st,
        env_var=ev,
        allow_prompt=allow_prompt and ev is None,
    )
    return SecretStr(raw)


def validate_secret_slot_flags(
    ns: argparse.Namespace, *, clear_label: Callable[[str], str]
) -> tuple[str | None, list[str]]:
    """Validate ``--secret-slot`` / ``--clear-secret`` combinations before reading secrets."""
    slot: str | None = ns.secret_slot
    clears: list[str] = [str(item) for item in (ns.clear_secret or ())]
    if (ns.secret_stdin or ns.secret_env is not None) and slot is None:
        raise _io.CliUsageError("--secret-stdin and --secret-env require --secret-slot")
    if slot is not None and slot in clears:
        raise _io.CliUsageError(f"cannot both set and clear {clear_label(slot)}")
    return slot, clears


def resolve_secret_after_precheck(
    ctx: Any, ns: argparse.Namespace, label: str, *, allow_prompt: bool
) -> SecretStr:
    """Check secret env and target availability before reading the secret value."""
    validate_secret_env(ns)
    ctx.require_target()
    return read_secret_arg(ns, label, allow_prompt=allow_prompt)


def add_secret_input_flags(parsers: Iterable[argparse.ArgumentParser]) -> None:
    """Attach ``--secret-stdin`` and ``--secret-env`` options to each parser."""
    for parser in parsers:
        parser.add_argument("--secret-stdin", action="store_true")
        parser.add_argument("--secret-env", default=None)


def add_body_secret_slot_flags(
    parser: argparse.ArgumentParser, *, slots: tuple[str, ...], body_help: str
) -> None:
    """Attach ``--body``, ``--secret-slot``, and ``--clear-secret`` flags for CAS PUT commands."""
    parser.add_argument("--body", required=True, help=body_help)
    parser.add_argument("--secret-slot", choices=slots, default=None)
    parser.add_argument("--clear-secret", action="append", choices=slots, default=None)
