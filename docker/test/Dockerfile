# Dockerfile for running unit tests and mutation tests in a Linux environment.
# Solves Windows ARG_MAX/WinError 206 command-line limits and enables fast parallel execution.

FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

LABEL org.opencontainers.image.licenses="Apache-2.0"

WORKDIR /app

# Enable bytecode compilation and frozen sync
ENV UV_COMPILE_BYTECODE=1
ENV UV_LINK_MODE=copy
# Use null keyring backend in headless container (no D-Bus/desktop keyring service)
ENV PYTHON_KEYRING_BACKEND=keyring.backends.null.Keyring

# Copy dependency specifications first for optimal Docker layer caching
COPY pyproject.toml uv.lock ./

# Install dependencies into virtual environment with persistent uv cache mount
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-install-project

# Copy project source code, tests, and documentation/configs
COPY src/ ./src/
COPY tests/ ./tests/
COPY scripts/ci/mutmut_report.py ./scripts/ci/
COPY README.md .env.example .gitignore LICENSE NOTICE LICENSING.md CONTRIBUTORS.md THIRD_PARTY_NOTICES.md ./

# Install the project itself
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen

# Default command: mutation testing with mutmut ([tool.mutmut] in pyproject.toml), then the
# report in test_reports/mutation/. Results in mutants/ are reused by the next run.
CMD ["sh", "-c", "uv run mutmut run; status=$?; uv run python scripts/ci/mutmut_report.py || status=1; exit $status"]
