# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""``lep sandbox run``: agent sandbox runs."""

from typing import Any, Dict, List, Optional

import click
from rich.table import Table

from leptonai.api.v2.agent_sandbox import dump_model, to_unix_ms
from leptonai.api.v2.types.agent_sandbox import (
    AGENT_SANDBOX_MASKED_TOKEN,
    AgentSandboxMetadata,
    AgentSandboxResourceClass,
    AgentSandboxRunSource,
    AgentSandboxRunState,
    LeptonAgentSandboxRun,
    LeptonAgentSandboxRunUserSpec,
)
from leptonai.api.v2.types.deployment import ReservationConfig

from .sandbox_common import (
    confirm,
    counts_text,
    format_ms,
    format_remaining,
    notice,
    output_option,
    parse_duration,
    parse_labels,
    parse_time,
    print_json,
    read_stdin_secret,
    resolve_node_group,
    split_csv,
    state_markup,
    visibility_option,
    yes_option,
)
from .util import click_group, console, get_client

_MAX_LIFETIME_DAYS = 30


@click_group(name="run")
def run_group():
    """
    Manage agent sandbox runs.

    A run groups the sandboxes of one job, such as an RL training run. It
    fixes the node group and resource shapes of its on-demand sandboxes, caps
    how many sandboxes may be live, ends at a deadline, and holds the API
    tokens that create and manage its sandboxes.
    """
    pass


def run_json(run: LeptonAgentSandboxRun, show_tokens: bool = False) -> Dict[str, Any]:
    """A run as JSON; token values are replaced by their IDs unless shown."""
    data = dump_model(run)
    tokens = (run.spec.api_tokens if run.spec else None) or []
    if tokens and not show_tokens:
        data["spec"]["api_tokens"] = [
            (
                {"id": t.token_id, "value": AGENT_SANDBOX_MASKED_TOKEN}
                if t.token_id
                else {"value": AGENT_SANDBOX_MASKED_TOKEN}
            )
            for t in tokens
        ]
    return data


def _state(run: LeptonAgentSandboxRun) -> Optional[str]:
    return run.status.state if run.status else None


def _live(run: LeptonAgentSandboxRun) -> str:
    counts = run.status.counts if run.status else None
    live = counts.live if counts and counts.live is not None else "-"
    return f"{live}/{run.spec.max_concurrent if run.spec else '-'}"


def _print_summary(run: LeptonAgentSandboxRun, verb: str) -> None:
    spec = run.spec or LeptonAgentSandboxRunUserSpec()
    console.print(
        f"Run [bold]{run.metadata.name}[/] {verb}: {state_markup(_state(run))}, node"
        f" group {spec.dedicated_node_group}, up to {spec.max_concurrent} live"
        " sandboxes"
        f" ({spec.max_on_demand if spec.max_on_demand is not None else spec.max_concurrent} on"
        f" demand), deadline {format_ms(spec.deadline)}."
    )


@run_group.command(name="create")
@click.option("--name", "-n", required=True, help="Run name, a DNS-1123 label.")
@click.option(
    "--node-group",
    "-ng",
    required=True,
    help="Node group of the run's on-demand sandboxes (name or ID).",
)
@click.option(
    "--resource-shape",
    "-rs",
    "resource_shapes",
    multiple=True,
    required=True,
    help="A resource shape sandboxes may use; repeat or comma-separate for more.",
)
@click.option(
    "--max-concurrent",
    type=click.IntRange(min=1),
    required=True,
    help="Most sandboxes of the run that may be live at once.",
)
@click.option(
    "--max-on-demand",
    type=click.IntRange(min=0),
    default=None,
    help="Most on-demand sandboxes (not from a pool). Default: --max-concurrent.",
)
@click.option(
    "--lifetime",
    default="24h",
    show_default=True,
    help=f"How long the run lasts, such as 6h or 7d; at most {_MAX_LIFETIME_DAYS}d.",
)
@click.option("--deadline", default=None, help="End time instead of --lifetime.")
@click.option(
    "--source",
    default=None,
    help=(
        "SYSTEM/ID of the job the run belongs to, such as rl-trainer/job-42."
        " Default: lep/<name>."
    ),
)
@click.option(
    "--image-pull-secrets",
    multiple=True,
    help="Workspace image pull secrets of on-demand sandboxes.",
)
@click.option(
    "--with-reservation",
    default=None,
    help="Reservation of the run's on-demand sandboxes.",
)
@click.option(
    "--allow-burst-to-other-reservation",
    is_flag=True,
    default=False,
    help="Let on-demand sandboxes use other reservations' free capacity.",
)
@click.option("--label", "-l", multiple=True, help="KEY=VALUE label; repeatable.")
@visibility_option
@click.option(
    "--token-stdin",
    is_flag=True,
    default=False,
    help=(
        "Read the run's API token from stdin instead of letting the server"
        " generate one."
    ),
)
@click.option("--wait", is_flag=True, default=False, help="Wait until it is Active.")
@click.option("--wait-timeout", type=float, default=300, show_default=True)
@output_option
def create(
    name,
    node_group,
    resource_shapes,
    max_concurrent,
    max_on_demand,
    lifetime,
    deadline,
    source,
    image_pull_secrets,
    with_reservation,
    allow_burst_to_other_reservation,
    label,
    visibility,
    token_stdin,
    wait,
    wait_timeout,
    output_format,
):
    """Create a run."""
    if deadline:
        deadline_ms = to_unix_ms(parse_time(deadline))
    else:
        span = parse_duration(lifetime)
        if span.total_seconds() > _MAX_LIFETIME_DAYS * 86400:
            raise click.BadParameter(
                f"at most {_MAX_LIFETIME_DAYS}d.", param_hint="--lifetime"
            )
        deadline_ms = to_unix_ms(span)
    system, _, source_id = (source or f"lep/{name}").partition("/")
    if not system or not source_id:
        raise click.BadParameter("use SYSTEM/ID.", param_hint="--source")
    if allow_burst_to_other_reservation and not with_reservation:
        raise click.UsageError(
            "--allow-burst-to-other-reservation needs --with-reservation."
        )
    shapes = split_csv(resource_shapes)
    tokens = [read_stdin_secret("run API token")] if token_stdin else None
    spec = LeptonAgentSandboxRunUserSpec(
        source=AgentSandboxRunSource(system=system, id=source_id),
        dedicated_node_group=resolve_node_group(node_group),
        resource_classes=[AgentSandboxResourceClass(resource_shape=s) for s in shapes],
        max_concurrent=max_concurrent,
        max_on_demand=max_on_demand,
        deadline=deadline_ms,
        image_pull_secrets=split_csv(image_pull_secrets) or None,
        labels=parse_labels(label) or None,
        api_tokens=tokens,
    )
    if with_reservation:
        spec.reservation_config = ReservationConfig(
            reservation_id=with_reservation,
            allow_burst_to_other_reservations=allow_burst_to_other_reservation or None,
        )
    client = get_client()
    run = client.agent_sandbox_run.create(
        LeptonAgentSandboxRun(
            metadata=AgentSandboxMetadata(name=name, visibility=visibility),
            spec=spec,
        )
    )
    if wait:
        notice(f"Waiting for run {name} to be Active...")
        run = client.agent_sandbox_run.wait_for_state(
            name, [AgentSandboxRunState.ACTIVE], timeout=wait_timeout
        )
    if output_format == "json":
        print_json(run_json(run))
        return
    _print_summary(run, "created")
    notice(f"Show its API token with: lep sandbox run token show -n {name}")


@run_group.command(name="list")
@click.option(
    "--keyword", "-q", default=None, help="Keep runs whose name contains this."
)
@click.option(
    "--state", "-s", "states", multiple=True, help="Keep runs in these states."
)
@click.option("--label", "-l", multiple=True, help="Keep runs with KEY=VALUE.")
@output_option
def list_command(keyword, states, label, output_format):
    """List runs."""
    runs = get_client().agent_sandbox_run.list_all()
    wanted_states = {s.lower() for s in split_csv(states)}
    labels = parse_labels(label)
    if keyword:
        runs = [r for r in runs if keyword.lower() in (r.metadata.name or "").lower()]
    if wanted_states:
        runs = [r for r in runs if (_state(r) or "").lower() in wanted_states]
    if labels:
        runs = [
            r
            for r in runs
            if all(
                ((r.spec and r.spec.labels) or {}).get(k) == v
                for k, v in labels.items()
            )
        ]
    if output_format == "json":
        print_json([run_json(r) for r in runs])
        return
    table = Table(title="Agent sandbox runs", show_lines=False)
    for column in ("Name", "State", "Node group", "Live/max", "Deadline", "Created by"):
        table.add_column(column)
    for r in runs:
        spec = r.spec or LeptonAgentSandboxRunUserSpec()
        table.add_row(
            r.metadata.name,
            state_markup(_state(r)),
            spec.dedicated_node_group or "-",
            _live(r),
            f"{format_ms(spec.deadline)} ({format_remaining(spec.deadline)})",
            r.metadata.created_by or "-",
        )
    console.print(table)


@run_group.command(name="get")
@click.option("--name", "-n", required=True, help="Run name.")
@click.option(
    "--show-tokens",
    is_flag=True,
    default=False,
    help="Show token values instead of their IDs (run owner or admin only).",
)
def get(name, show_tokens):
    """Print a run as JSON."""
    print_json(run_json(get_client().agent_sandbox_run.get(name), show_tokens))


@run_group.command(name="update")
@click.option("--name", "-n", required=True, help="Run name.")
@click.option("--max-concurrent", type=click.IntRange(min=1), default=None)
@click.option("--max-on-demand", type=click.IntRange(min=0), default=None)
@click.option("--extend", default=None, help="Move the deadline later, such as 6h.")
@click.option("--deadline", default=None, help="New end time; it can only be later.")
@click.option("--label", "-l", multiple=True, help="Set KEY=VALUE; repeatable.")
@click.option("--unset-label", multiple=True, help="Remove a label KEY; repeatable.")
@output_option
def update(
    name,
    max_concurrent,
    max_on_demand,
    extend,
    deadline,
    label,
    unset_label,
    output_format,
):
    """Change a run's capacity, deadline or labels."""
    if extend and deadline:
        raise click.UsageError("Use --extend or --deadline, not both.")
    client = get_client()
    current = None
    new_deadline = None
    if extend:
        current = client.agent_sandbox_run.get(name)
        new_deadline = current.spec.deadline + int(
            parse_duration(extend).total_seconds() * 1000
        )
    elif deadline:
        new_deadline = to_unix_ms(parse_time(deadline))
    labels = None
    if label or unset_label:
        current = current or client.agent_sandbox_run.get(name)
        labels = dict((current.spec.labels if current.spec else None) or {})
        labels.update(parse_labels(label))
        for key in unset_label:
            labels.pop(key, None)
    if (
        max_concurrent is None
        and max_on_demand is None
        and new_deadline is None
        and labels is None
    ):
        raise click.UsageError("Nothing to update.")
    run = client.agent_sandbox_run.update(
        name,
        max_concurrent=max_concurrent,
        max_on_demand=max_on_demand,
        deadline=new_deadline,
        labels=labels,
    )
    if output_format == "json":
        print_json(run_json(run))
    else:
        _print_summary(run, "updated")


@run_group.command(name="drain")
@click.option("--name", "-n", required=True, help="Run name.")
@yes_option
def drain(name, yes):
    """Stop new sandboxes of a run; live ones keep running. Cannot be undone."""
    confirm(f"Drain run {name}? It will refuse new sandboxes for good.", yes)
    run = get_client().agent_sandbox_run.drain(name)
    _print_summary(run, "draining")


@run_group.command(name="close")
@click.option("--name", "-n", required=True, help="Run name.")
@yes_option
@click.option("--wait", is_flag=True, default=False, help="Wait until it is Closed.")
@click.option("--wait-timeout", type=float, default=600, show_default=True)
def close(name, yes, wait, wait_timeout):
    """Close a run and delete its sandboxes. Cannot be undone."""
    confirm(f"Close run {name}? All its sandboxes will be deleted.", yes)
    client = get_client()
    run = client.agent_sandbox_run.close(name)
    if wait:
        notice(f"Waiting for run {name} to be Closed...")
        run = client.agent_sandbox_run.wait_for_state(
            name,
            [AgentSandboxRunState.CLOSED, AgentSandboxRunState.CLEANUP_BLOCKED],
            timeout=wait_timeout,
        )
    _print_summary(run, "closing" if _state(run) != "Closed" else "closed")


@run_group.command(name="remove")
@click.option("--name", "-n", required=True, help="Run name.")
@yes_option
@click.option("--wait", is_flag=True, default=False, help="Wait until it is gone.")
@click.option("--wait-timeout", type=float, default=600, show_default=True)
def remove(name, yes, wait, wait_timeout):
    """Delete a run. Its sandboxes are deleted first."""
    confirm(f"Delete run {name} and all its sandboxes?", yes)
    client = get_client()
    client.agent_sandbox_run.delete(name)
    if wait:
        notice(f"Waiting for run {name} to be gone...")
        client.agent_sandbox_run.wait_for_deletion(name, timeout=wait_timeout)
        console.print(f"Run [bold]{name}[/] deleted.")
    else:
        console.print(
            f"Run [bold]{name}[/] is being deleted; it is gone once its sandboxes are."
        )


@run_group.group(name="token")
def token_group():
    """
    Manage a run's API tokens.

    A run token authenticates the sandbox lifecycle API (the
    OPEN-SANDBOX-API-KEY header). Only the run creator and workspace admins
    can read or change a run's tokens.
    """
    pass


@token_group.command(name="list")
@click.option("--name", "-n", required=True, help="Run name.")
@output_option
def token_list(name, output_format):
    """List a run's token IDs."""
    run = get_client().agent_sandbox_run.get(name)
    tokens = (run.spec.api_tokens if run.spec else None) or []
    rows = [{"id": t.token_id, "masked": t.masked} for t in tokens]
    if output_format == "json":
        print_json(rows)
        return
    if any(t.masked for t in tokens):
        notice(
            "[yellow]Token values are hidden: only the run creator or a workspace"
            " admin can see them and their IDs.[/]"
        )
    table = Table(title=f"API tokens of run {name}")
    table.add_column("ID")
    for t in tokens:
        table.add_row(t.token_id or AGENT_SANDBOX_MASKED_TOKEN)
    console.print(table)


@token_group.command(name="show")
@click.option("--name", "-n", required=True, help="Run name.")
@click.option("--id", "token_id", default=None, help="Token ID. Default: the first.")
def token_show(name, token_id):
    """Print a token value on stdout, such as for TOKEN=$(lep ...)."""
    client = get_client()
    if not token_id:
        click.echo(client.agent_sandbox_run.get_api_token(name))
        return
    run = client.agent_sandbox_run.get(name)
    for token in (run.spec.api_tokens if run.spec else None) or []:
        if token.token_id == token_id:
            click.echo(token.value)
            return
    raise click.BadParameter(f"run {name} has no token {token_id}.", param_hint="--id")


@token_group.command(name="add")
@click.option("--name", "-n", required=True, help="Run name.")
@click.option(
    "--token-stdin",
    is_flag=True,
    default=False,
    help="Read the token from stdin instead of generating one.",
)
def token_add(name, token_stdin):
    """Add a token to a run and print its value on stdout."""
    value = read_stdin_secret("run API token") if token_stdin else None
    client = get_client()
    token = client.agent_sandbox_run.add_api_token(name, value)
    notice(f"Token added to run {name}.")
    if not token_stdin:
        click.echo(token)


@token_group.command(name="remove")
@click.option("--name", "-n", required=True, help="Run name.")
@click.option("--id", "token_id", required=True, help="Token ID (see token list).")
@yes_option
def token_remove(name, token_id, yes):
    """Remove a token; sandboxes stop accepting it within seconds."""
    client = get_client()
    run = client.agent_sandbox_run.get(name)
    tokens = (run.spec.api_tokens if run.spec else None) or []
    remaining = [t for t in tokens if t.token_id != token_id]
    if len(remaining) == len(tokens) and not any(t.masked for t in tokens):
        raise click.BadParameter(
            f"run {name} has no token {token_id}.", param_hint="--id"
        )
    warning = (
        " The run will have no token left, so no client can reach its sandboxes."
        if not remaining
        else ""
    )
    confirm(f"Remove token {token_id} from run {name}?{warning}", yes)
    client.agent_sandbox_run.remove_api_token(name, token_id)
    console.print(f"Token {token_id} removed from run [bold]{name}[/].")


@run_group.command(name="priorities")
@click.option("--name", "-n", required=True, help="Run name.")
@output_option
def priorities(name, output_format):
    """List the priorities the run's on-demand sandboxes may use."""
    result = get_client().agent_sandbox_run.available_priorities(name)
    if output_format == "json":
        print_json(dump_model(result))
        return
    if not result.items:
        console.print(f"No priority is available to run {name}'s sandboxes.")
        return
    table = Table(title=f"Priorities of run {name}")
    for column in ("Name", "Value", "Default", "Description"):
        table.add_column(column)
    for item in result.items:
        table.add_row(
            item.name,
            str(item.value if item.value is not None else "-"),
            "yes" if item.name == result.default else "",
            item.description or "",
        )
    console.print(table)
    if not result.default:
        notice("There is no default: name a priority when you create a sandbox.")


def inventory_table(title: str, inventory, show_run: bool) -> Table:
    table = Table(title=title)
    columns = ["ID", "State", "Mode"]
    if show_run:
        columns.append("Run")
    columns += ["Priority", "Node", "Created", "Expires"]
    for column in columns:
        table.add_column(column)
    for item in inventory.items:
        row = [item.id, state_markup(item.state), item.mode or "-"]
        if show_run:
            row.append(f"{item.run}{' (deleted)' if item.orphaned else ''}")
        row += [
            (item.queue_config.priority_class if item.queue_config else None) or "-",
            (item.placement.node if item.placement else None) or "-",
            format_ms(item.created_at),
            format_ms(item.expires_at),
        ]
        table.add_row(*row)
    return table


def print_inventory_footer(inventory) -> None:
    pages = max(1, -(-inventory.total // max(inventory.page_size, 1)))
    notice(
        f"{inventory.total} matching, page {inventory.page} of {pages}."
        f" All states: {counts_text(inventory.counts)}."
    )


@run_group.command(name="sandboxes")
@click.option("--name", "-n", required=True, help="Run name.")
@click.option("--state", "-s", "states", multiple=True, help="Keep these states.")
@click.option("--page", type=click.IntRange(min=1), default=None)
@click.option("--page-size", type=click.IntRange(1, 500), default=None)
@output_option
def sandboxes(name, states, page, page_size, output_format):
    """List a run's sandboxes, newest first. Needs no run token."""
    inventory = get_client().agent_sandbox_run.list_sandboxes(
        name, states=split_csv(states), page=page, page_size=page_size
    )
    if output_format == "json":
        print_json(dump_model(inventory))
        return
    console.print(inventory_table(f"Sandboxes of run {name}", inventory, False))
    print_inventory_footer(inventory)


def _audit_detail(entry) -> str:
    if entry.type == "token":
        parts = [entry.operation or "", f"by {entry.user or '-'}"]
        if entry.token_ids_added:
            parts.append("added " + ", ".join(entry.token_ids_added))
        if entry.token_ids_removed:
            parts.append("removed " + ", ".join(entry.token_ids_removed))
        return " ".join(p for p in parts if p)
    if entry.type == "exec":
        return (
            f"{entry.sandbox_id} port {entry.port} {entry.method} {entry.path}"
            f" -> {entry.status} ({entry.duration_ms} ms)"
        )
    text = f"{entry.action} {entry.sandbox_id or ''} {entry.outcome or ''}"
    if entry.http_status:
        text += f" {entry.http_status}"
    if entry.error_code:
        text += f" {entry.error_code}"
    if entry.token_id:
        text += f" token {entry.token_id}"
    return text.strip()


@run_group.command(name="audit")
@click.option("--name", "-n", required=True, help="Run name.")
@click.option(
    "--since",
    default=None,
    help="Start this long ago, such as 2h. Default: the run's creation.",
)
@click.option("--start", default=None, help="Start time instead of --since.")
@click.option("--end", default=None, help="End time. Default: 31 days after start.")
@click.option("--limit", type=click.IntRange(1, 10000), default=None)
@output_option
def audit(name, since, start, end, limit, output_format):
    """Show a run's audit report: sandbox calls and token changes."""
    if since and start:
        raise click.UsageError("Use --since or --start, not both.")
    start_value = None
    if since:
        start_value = to_unix_ms(-parse_duration(since))
    elif start:
        start_value = to_unix_ms(parse_time(start))
    report = get_client().agent_sandbox_run.audit(
        name,
        start=start_value,
        end=to_unix_ms(parse_time(end)) if end else None,
        limit=limit,
    )
    if output_format == "json":
        print_json(dump_model(report))
        return
    table = Table(title=f"Audit of run {name}")
    for column in ("Time", "Type", "Detail"):
        table.add_column(column)
    for entry in report.entries:
        table.add_row(format_ms(entry.timestamp), entry.type, _audit_detail(entry))
    console.print(table)
    notes: List[str] = [f"{format_ms(report.start)} to {format_ms(report.end)}."]
    if report.truncated:
        notes.append("[yellow]Truncated: narrow the window or raise --limit.[/]")
    if not report.exec_access_available:
        notes.append("Execution access is not recorded yet, so no exec entries.")
    notice(" ".join(notes))
