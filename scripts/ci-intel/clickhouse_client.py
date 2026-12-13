"""Minimal stdlib HTTP client for ClickHouse (JSONEachRow inserts + queries)."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable
from typing import Any


class ClickHouseError(RuntimeError):
    """Raised on ClickHouse HTTP failures."""


class ClickHouseClient:
    """Zero-dependency ClickHouse HTTP client."""

    def __init__(
        self,
        url: str,
        user: str,
        password: str,
        database: str = "ci_intel",
        timeout: float = 30.0,
    ) -> None:
        self.url = url.rstrip("/")
        self.user = user
        self.password = password
        self.database = database
        self.timeout = timeout

    def _request(
        self,
        params: dict[str, str],
        body: bytes = b"",
        method: str = "POST",
    ) -> str:
        qs = urllib.parse.urlencode(params)
        req = urllib.request.Request(
            f"{self.url}/?{qs}",
            data=body if method == "POST" else None,
            method=method,
            headers={
                "X-ClickHouse-User": self.user,
                "X-ClickHouse-Key": self.password,
                "Content-Type": "text/plain; charset=utf-8",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            raise ClickHouseError(f"ClickHouse HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise ClickHouseError(f"ClickHouse connection failed: {exc}") from exc

    def execute(self, sql: str) -> str:
        return self._request({"database": self.database}, body=sql.encode("utf-8"))

    def execute_script(self, sql_script: str) -> None:
        """Execute semicolon-separated DDL statements one by one."""
        statements = []
        current: list[str] = []
        for raw_line in sql_script.splitlines():
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("--"):
                continue
            current.append(raw_line)
            if stripped.endswith(";"):
                statements.append("\n".join(current).rstrip(";").strip())
                current = []
        if current:
            statements.append("\n".join(current).strip())
        for stmt in statements:
            if stmt:
                self.execute(stmt)

    def query_json_rows(self, sql: str) -> list[dict[str, Any]]:
        out = self.execute(f"{sql.rstrip(';')} FORMAT JSONEachRow")
        return [json.loads(line) for line in out.splitlines() if line.strip()]

    def insert_json_rows(
        self,
        table: str,
        rows: Iterable[dict[str, Any]],
        batch_size: int = 2000,
    ) -> int:
        total = 0
        batch: list[str] = []
        for row in rows:
            batch.append(json.dumps(row, separators=(",", ":"), ensure_ascii=False))
            if len(batch) >= batch_size:
                self._flush_batch(table, batch)
                total += len(batch)
                batch.clear()
        if batch:
            self._flush_batch(table, batch)
            total += len(batch)
        return total

    def _flush_batch(self, table: str, lines: list[str]) -> None:
        payload = ("\n".join(lines) + "\n").encode("utf-8")
        self._request(
            {
                "database": self.database,
                "query": f"INSERT INTO {table} FORMAT JSONEachRow",
                "date_time_input_format": "best_effort",
            },
            body=payload,
        )
