"""Shared CLI I/O, secret-hygiene, exit-code, and output helpers."""

import argparse
import getpass
import json
import math
import os
import sys
from collections.abc import Callable, Collection, Sequence
from enum import IntEnum
from pathlib import Path
from typing import Any, Final, Literal, Never

from pydantic import TypeAdapter

from polyweb.models.client import ClientErrorCode as _E
from polyweb.models.client import ClientErrorPayload
from polyweb.services.api_client import PolywebClientError, redact_secrets

OutputFormat = Literal["json", "compact", "text"]
DEFAULT_BLOCKED_SECRET_FLAGS: Final[frozenset[str]] = frozenset(
    {"-p", "--pass", "--passwd", "--password", "--passphrase", "--secret", "--secret-key"}
    | {"--token", "--access-token", "--refresh-token", "--admin-token", "--auth-token"}
    | {"--bearer-token", "--api-key"}
)
_SECRET_FLAG_MSG: Final[str] = (
    "do not pass secrets on the command line; "
    "use --password-stdin / --api-key-stdin, env var, or interactive prompt"
)
_FORMATS: Final[dict[str, OutputFormat]] = {"json": "json", "compact": "compact", "text": "text"}
_IO_ERRS = (OSError, UnicodeDecodeError, ValueError, KeyboardInterrupt)
_ANY_ADAPTER: Final[TypeAdapter[Any]] = TypeAdapter(Any)


class ExitCode(IntEnum):
    OK = 0
    ERROR = 1
    USAGE = 2
    AUTH = 3
    NOT_FOUND = 4
    RETRYABLE = 5


class CliUsageError(RuntimeError):
    def __init__(self, detail: str, *, code: _E = _E.VALIDATION_ERROR) -> None:
        cleaned = redact_secrets(detail)
        super().__init__(cleaned)
        self.payload = ClientErrorPayload(code=code, detail=cleaned)


def exit_code_for_error(error: PolywebClientError | CliUsageError) -> int:
    c = error.payload.code
    if c in {_E.VALIDATION_ERROR, _E.CONFIRMATION_REQUIRED}:
        return ExitCode.USAGE
    if c in {_E.UNAUTHENTICATED, _E.FORBIDDEN, _E.POLICY_DENIED}:
        return ExitCode.AUTH
    if c is _E.NOT_FOUND:
        return ExitCode.NOT_FOUND
    if c in {_E.RATE_LIMITED, _E.PAYMENT_REQUIRED, _E.UPSTREAM_UNAVAILABLE, _E.SERVICE_UNAVAILABLE}:
        return ExitCode.RETRYABLE
    return ExitCode.ERROR


class SecretSafeParser(argparse.ArgumentParser):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)

    def error(self, message: str) -> Never:
        del message
        raise CliUsageError("invalid command arguments")


def reject_secret_flags(
    argv: Sequence[str], blocked_flags: Collection[str] = DEFAULT_BLOCKED_SECRET_FLAGS
) -> None:
    norm = {f.strip().lower().replace("_", "-") for f in blocked_flags}
    shorts = {f[1] for f in norm if len(f) == 2 and f[0] == "-" and f[1] != "-"}
    for raw in argv[: argv.index("--")] if "--" in argv else argv:
        head = raw.split("=", 1)[0].strip().lower()
        is_short = head.startswith("-") and not head.startswith("--")
        if head.replace("_", "-") in norm or (is_short and any(c in shorts for c in head[1:])):
            raise CliUsageError(_SECRET_FLAG_MSG)


def _is_tty(stream: Any) -> bool:
    try:
        return stream is not None and bool(stream.isatty())
    except (OSError, ValueError):
        return False


def _read_stdin(msg: str) -> str:
    try:
        if sys.stdin is None:
            raise OSError("stdin unavailable")
        return str(sys.stdin.read())
    except _IO_ERRS as exc:
        raise CliUsageError(msg) from exc


def read_secret_input(
    *,
    label: str,
    from_stdin: bool,
    env_var: str | None = None,
    allow_prompt: bool = True,
    strip_whitespace: bool = True,
) -> str:
    if from_stdin:
        raw = _read_stdin(f"cannot read {label} from stdin")
    elif env_var is not None and env_var in os.environ:
        raw = os.environ[env_var]
    elif allow_prompt and _is_tty(sys.stdin):
        try:
            raw = getpass.getpass(f"{label}: ")
        except (EOFError, *_IO_ERRS) as exc:
            raise CliUsageError(f"{label} entry cancelled") from exc
    else:
        raise CliUsageError(f"{label} requires a terminal, stdin flag, or environment variable")
    if not (val := raw.strip() if strip_whitespace else raw.rstrip("\r\n")):
        raise CliUsageError(f"{label} must not be empty")
    return val


def require_confirmation(prompt: str, *, yes: bool) -> None:
    if yes:
        return
    if not _is_tty(sys.stdin):
        msg = f"{prompt} requires --yes in non-interactive mode"
        raise CliUsageError(msg, code=_E.CONFIRMATION_REQUIRED)
    print(f"{prompt} [y/N]: ", end="", file=sys.stderr, flush=True)
    try:
        ans = sys.stdin.readline().strip().lower()
    except _IO_ERRS as exc:
        raise CliUsageError("aborted") from exc
    if ans not in {"y", "yes"}:
        raise CliUsageError("aborted")


def parse_json_value(raw: str, *, flag: str) -> Any:
    if not (s := raw.strip()):
        raise CliUsageError(f"{flag} must not be empty")
    try:
        src = _read_stdin(f"cannot read {flag} input") if s == "@-" else s
        if s.startswith("@") and s != "@-":
            src = Path(s[1:].strip()).read_text("utf-8")
        return json.loads(src)
    except json.JSONDecodeError as exc:
        raise CliUsageError(f"{flag} must be valid JSON") from exc
    except _IO_ERRS as exc:
        raise CliUsageError(f"cannot read {flag} input") from exc


def parse_json_arg(raw: str, *, flag: str) -> dict[str, Any]:
    if not isinstance(parsed := parse_json_value(raw, flag=flag), dict):
        raise CliUsageError(f"{flag} must be a JSON object")
    return parsed


def resolve_output_format(explicit: str | None, *, is_tty: bool | None = None) -> OutputFormat:
    if explicit is None:
        return "text" if (_is_tty(sys.stdout) if is_tty is None else is_tty) else "json"
    if explicit in _FORMATS:
        return _FORMATS[explicit]
    raise CliUsageError("invalid output format")


def sniff_output_format(argv: Sequence[str], *, is_tty: bool | None = None) -> OutputFormat:
    pre, found = argv[: argv.index("--")] if "--" in argv else argv, None
    for i, tok in enumerate(pre):
        if tok in {"--json", "--compact"}:
            found = tok[2:]
        elif tok == "--output" and i + 1 < len(pre) and pre[i + 1] in _FORMATS:
            found = pre[i + 1]
        elif tok.startswith("--output=") and tok[9:] in _FORMATS:
            found = tok[9:]
    return resolve_output_format(found, is_tty=is_tty)


def emit_json(data: Any, *, compact: bool = False) -> None:
    raw = _ANY_ADAPTER.dump_python(data, mode="json", exclude_none=True)
    sep = (",", ":") if compact else None
    print(json.dumps(raw, sort_keys=True, indent=None if compact else 2, separators=sep))


def emit_error(error: PolywebClientError | CliUsageError, *, output_format: str) -> int:
    p = error.payload.model_copy(update={"detail": redact_secrets(error.payload.detail)})
    if output_format in {"json", "compact"}:
        print(p.model_dump_json(exclude_none=True), file=sys.stderr)
    else:
        ra = f"{p.retry_after_s}s" if p.retry_after_s is not None else None
        pairs = (("provider", p.provider), ("retry_after", ra), ("trace_id", p.trace_id))
        tail = "".join(f" {k}={v}" for k, v in pairs if v)
        print(f"error [{p.code.value}]: {p.detail}{tail}", file=sys.stderr)
    return exit_code_for_error(error)


def _pos[T: (int, float)](raw: str, cast: Callable[[str], T]) -> T:
    try:
        v = cast(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive number") from exc
    if not math.isfinite(v) or v <= 0:
        raise argparse.ArgumentTypeError("must be a positive number")
    return v


def positive_int(raw: str) -> int:
    return _pos(raw, int)


def add_common_client_flags(
    p: argparse._ActionsContainer, *, suppress_defaults: bool = False
) -> None:
    sup = argparse.SUPPRESS
    dn: Any = sup if suppress_defaults else None
    dt: Any = sup if suppress_defaults else 30.0
    for flag in ("--api-url", "--profile"):
        p.add_argument(flag, default=dn)
    p.add_argument("--allow-insecure-http", action="store_true", default=dn)
    p.add_argument("--output", choices=("text", "json", "compact"), default=dn)
    p.add_argument("--json", dest="output", action="store_const", const="json", default=sup)
    p.add_argument("--compact", dest="output", action="store_const", const="compact", default=sup)
    p.add_argument("--timeout", type=lambda s: _pos(s, float), default=dt)
