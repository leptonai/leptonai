# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Helpers shared by the ``lep sandbox`` commands.

Data goes to stdout (tables, JSON, token values); notices, prompts and
progress go to stderr, so a command's output can be captured or piped.
"""

import functools
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional

import click

from .util import err_console, find_matching_node_groups

OUTPUT_FORMATS = click.Choice(["table", "json"], case_sensitive=False)


def output_option(func):
    """Add ``-o/--output table|json``."""
    return click.option(
        "--output",
        "-o",
        "output_format",
        type=OUTPUT_FORMATS,
        default="table",
        show_default=True,
        help="Print a table, or JSON for scripts.",
    )(func)


def yes_option(func):
    return click.option(
        "--yes", "-y", is_flag=True, default=False, help="Skip the confirmation."
    )(func)


def visibility_option(func):
    return click.option(
        "--visibility",
        type=click.Choice(["public", "private"]),
        default=None,
        help="private: only you and workspace admins can see it. Default: public.",
    )(func)


def print_json(data: Any) -> None:
    """Print JSON on stdout, without markup or highlighting."""
    click.echo(json.dumps(data, indent=2, ensure_ascii=False))


def notice(message: str) -> None:
    """Print a notice on stderr (rich markup allowed)."""
    err_console.print(message)


def confirm(message: str, yes: bool) -> None:
    """Ask on stderr before a change that cannot be undone; abort on no."""
    if yes:
        return
    if not sys.stdin.isatty():
        raise click.UsageError(f"{message} Pass --yes to confirm without a prompt.")
    click.confirm(message, abort=True, err=True)


_DURATION = re.compile(r"(\d+)\s*([smhd])", re.IGNORECASE)
_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}


def parse_duration(text: str) -> timedelta:
    """Parse ``90s``, ``30m``, ``24h``, ``7d`` or a mix such as ``1h30m``;
    a bare number is seconds."""
    value = (text or "").strip()
    if value.isdigit():
        return timedelta(seconds=int(value))
    parts = _DURATION.findall(value)
    if not parts or _DURATION.sub("", value).strip():
        raise click.BadParameter(
            f"{text!r} is not a duration such as 90s, 30m, 24h or 7d."
        )
    total = timedelta()
    for amount, unit in parts:
        total += timedelta(**{_UNITS[unit.lower()]: int(amount)})
    return total


def parse_time(text: str) -> datetime:
    """Parse an ISO 8601 time such as ``2026-12-31T08:00:00Z``.

    A time without a zone is local time.
    """
    value = (text or "").strip()
    if value.endswith(("Z", "z")):
        value = value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise click.BadParameter(
            f"{text!r} is not a time such as 2026-12-31T08:00:00Z."
        ) from None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed


def parse_labels(values: Iterable[str], option: str = "--label") -> Dict[str, str]:
    labels: Dict[str, str] = {}
    for item in values or ():
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise click.BadParameter(f"{item!r} is not KEY=VALUE.", param_hint=option)
        labels[key] = value
    return labels


def format_ms(ms: Optional[int]) -> str:
    """Unix milliseconds as local time, or ``-``."""
    if not ms:
        return "-"
    return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M:%S")


def format_remaining(ms: Optional[int]) -> str:
    """Time left until Unix milliseconds ``ms``, such as ``5h12m``."""
    if not ms:
        return "-"
    seconds = int(ms / 1000 - datetime.now(timezone.utc).timestamp())
    if seconds <= 0:
        return "passed"
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days}d{hours}h"
    if hours:
        return f"{hours}h{minutes}m"
    return f"{max(minutes, 1)}m"


_STATE_COLORS = {
    "green": {"Active", "Ready", "Running"},
    "red": {"Failed", "CleanupBlocked", "Terminated"},
    "dim": {"Closed", "Drained"},
}


def state_markup(state: Optional[str]) -> str:
    if not state:
        return "-"
    for color, states in _STATE_COLORS.items():
        if state in states:
            return f"[{color}]{state}[/]"
    return f"[yellow]{state}[/]"


def resolve_node_group(term: str) -> str:
    """Return the ID of the one node group whose name or ID is ``term``."""
    matches = find_matching_node_groups([term], is_exact_match=True)
    if not matches:
        raise click.BadParameter(
            f"No node group is named {term!r}; run `lep node list` to see them.",
            param_hint="--node-group",
        )
    return matches[0].metadata.id_


def read_stdin_secret(what: str) -> str:
    """Read one secret value from stdin, such as a token piped in."""
    value = sys.stdin.read().strip()
    if not value:
        raise click.UsageError(f"No {what} on stdin.")
    return value


def counts_text(counts: Dict[str, int]) -> str:
    return ", ".join(f"{state} {n}" for state, n in sorted(counts.items())) or "none"


def split_csv(values: Iterable[str]) -> List[str]:
    """Flatten repeated and comma-separated option values."""
    out: List[str] = []
    for value in values or ():
        out.extend(v.strip() for v in value.split(",") if v.strip())
    return out


# A run token for the sandbox commands, when neither --token-stdin nor --run
# gives one. Tokens are never taken as command-line arguments.
RUN_TOKEN_ENV = "LEPTON_SANDBOX_RUN_TOKEN"


def token_options(func):
    """Add ``--run/-r`` and ``--token-stdin``: how a sandbox command gets its
    run token."""
    func = click.option(
        "--token-stdin",
        is_flag=True,
        default=False,
        help="Read the run token from stdin.",
    )(func)
    return click.option(
        "--run",
        "-r",
        default=None,
        help=(
            "Run of the sandboxes; reads its token (run owner or admin). Without"
            f" it, the token comes from --token-stdin or ${RUN_TOKEN_ENV}."
        ),
    )(func)


def run_token(run: Optional[str], token_stdin: bool, client) -> str:
    if token_stdin:
        return read_stdin_secret("run token")
    if run:
        return client.agent_sandbox_run.get_api_token(run)
    token = os.environ.get(RUN_TOKEN_ENV, "").strip()
    if token:
        return token
    raise click.UsageError(
        f"Give the run with --run, or its token with --token-stdin or ${RUN_TOKEN_ENV}."
    )


def sandbox_errors(func):
    """Turn lifecycle API errors into a one-line message and exit code 1."""
    from leptonai.api.v2.sandbox import SandboxAPIError

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except SandboxAPIError as e:
            hint = f" Retry after {e.retry_after:g}s." if e.retry_after else ""
            raise click.ClickException(f"{e}{hint}") from None

    return wrapper
