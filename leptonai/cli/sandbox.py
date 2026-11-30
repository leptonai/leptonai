# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""``lep sandbox``: agent sandboxes and the runs and pools behind them."""

import json
import shlex
from datetime import datetime
from typing import Dict, Optional

import click
from rich.table import Table

from leptonai.api.v2.agent_sandbox import dump_model
from leptonai.api.v2.sandbox import SandboxLifecycleAPI, lifecycle_url
from leptonai.api.v2.spec_utils import make_mounts_from_strings
from leptonai.api.v2.types.affinity import LeptonResourceAffinity
from leptonai.api.v2.types.deployment import QueueConfig
from leptonai.api.v2.types.sandbox import (
    SANDBOX_EXECD_PORT,
    Sandbox,
    SandboxNetworkPolicy,
    SandboxNetworkPolicyStatus,
    SandboxNetworkRule,
)

from .sandbox_common import (
    confirm,
    format_ms,
    notice,
    output_option,
    parse_duration,
    parse_labels,
    parse_time,
    print_json,
    run_token,
    sandbox_errors,
    split_csv,
    state_markup,
    token_options,
    yes_option,
)
from .sandbox_pool import pool_group
from .sandbox_run import run_group
from .util import _validate_queue_priority, click_group, console, get_client

_MOUNT_HELP = (
    "as FROM_PATH:MOUNT_PATH:VOLUME, such as /data:/mnt/data:node-nfs:my-nfs;"
    " VOLUME is a node-nfs or node-local volume of the run's node group."
)


@click_group()
def sandbox():
    """
    Manage agent sandboxes.

    Agent sandboxes are short-lived, isolated containers for agents, such as
    the code-execution sandboxes of RL training. They belong to a run (`lep
    sandbox run`), which sets where they run, how many may be live and until
    when, and holds the API tokens that create them. A pool (`lep sandbox
    pool`) keeps warm sandboxes ready, so they start in seconds.

    The sandbox commands use a run token: pass the run with --run (as its
    owner or a workspace admin), or the token with --token-stdin or
    $LEPTON_SANDBOX_RUN_TOKEN.
    """
    pass


sandbox.add_command(run_group)
sandbox.add_command(pool_group)


def _lifecycle(run: Optional[str], token_stdin: bool) -> SandboxLifecycleAPI:
    client = get_client()
    token = run_token(run, token_stdin, client)
    return SandboxLifecycleAPI(lifecycle_url(client.url), token)


def _time(value: Optional[datetime]) -> str:
    return value.astimezone().strftime("%Y-%m-%d %H:%M:%S") if value else "-"


def _sandbox_json(box: Sandbox) -> Dict:
    return dump_model(box)


@sandbox.command(name="create")
@token_options
@click.option(
    "--resource-shape",
    "-rs",
    default=None,
    help="One of the run's resource shapes (on demand).",
)
@click.option("--container-image", default=None, help="Image (on demand).")
@click.option(
    "--pool",
    default=None,
    help=(
        "Take a warm sandbox from this pool instead; it brings its image,"
        " shape, mounts and priority."
    ),
)
@click.option(
    "--command",
    default=None,
    help=(
        "Command to run, such as 'sleep infinity'. Default: the pool's command"
        " or an idle process."
    ),
)
@click.option("--env", "-e", multiple=True, help="NAME=VALUE; repeatable.")
@click.option(
    "--lifetime",
    default=None,
    help=(
        "How long the sandbox lives, such as 30m; at least 1m."
        " Default: until the run's deadline."
    ),
)
@click.option("--label", "-l", multiple=True, help="KEY=VALUE metadata; repeatable.")
@click.option(
    "--request-id",
    default=None,
    help="Idempotency key: a create with the same ID returns the same sandbox.",
)
@click.option("--mount", multiple=True, help="Read-write mount, " + _MOUNT_HELP)
@click.option(
    "--read-only-mount", multiple=True, help="Read-only mount, " + _MOUNT_HELP
)
@click.option(
    "--node-id",
    "-ni",
    "node_ids",
    multiple=True,
    help="Place the sandbox on these nodes of the run's node group.",
)
@click.option(
    "--queue-priority",
    "-qp",
    callback=_validate_queue_priority,
    default=None,
    help=(
        "Priority, such as low, mid, high or 1 to 9; see `lep sandbox run priorities`."
    ),
)
@click.option("--can-be-preempted", "-cbp", is_flag=True, default=None)
@click.option("--can-preempt", "-cp", is_flag=True, default=None)
@click.option(
    "--network-policy-file",
    type=click.Path(exists=True, dir_okay=False),
    default=None,
    help=(
        'JSON egress policy: {"defaultAction": "deny", "egress":'
        ' [{"action": "allow", "target": "pypi.org"}]}.'
    ),
)
@click.option(
    "--create-timeout",
    type=float,
    default=900,
    show_default=True,
    help="Seconds to wait for the sandbox to be Running.",
)
@output_option
@sandbox_errors
def create(
    run,
    token_stdin,
    resource_shape,
    container_image,
    pool,
    command,
    env,
    lifetime,
    label,
    request_id,
    mount,
    read_only_mount,
    node_ids,
    queue_priority,
    can_be_preempted,
    can_preempt,
    network_policy_file,
    create_timeout,
    output_format,
):
    """Create a sandbox and wait until it is Running."""
    mounts = make_mounts_from_strings(list(mount)) or []
    for item in make_mounts_from_strings(list(read_only_mount)) or []:
        item.read_only = True
        mounts.append(item)
    queue_config = None
    if queue_priority or can_be_preempted is not None or can_preempt is not None:
        queue_config = QueueConfig(
            priority_class=queue_priority,
            can_be_preempted=can_be_preempted,
            can_preempt=can_preempt,
        )
    network_policy = None
    if network_policy_file:
        with open(network_policy_file) as f:
            network_policy = SandboxNetworkPolicy(**json.load(f))
    timeout = None
    if lifetime:
        timeout = parse_duration(lifetime)
    sandboxes = _lifecycle(run, token_stdin)
    notice("Creating the sandbox; this waits until it is Running...")
    created = sandboxes.create(
        image=container_image,
        resource_shape=resource_shape,
        pool=pool,
        entrypoint=shlex.split(command) if command else None,
        env=parse_labels(env, "--env") or None,
        timeout=timeout,
        metadata=parse_labels(label) or None,
        mounts=mounts or None,
        queue_config=queue_config,
        affinity=(
            LeptonResourceAffinity(allowed_nodes_in_node_group=list(node_ids))
            if node_ids
            else None
        ),
        network_policy=network_policy,
        request_id=request_id,
        create_timeout=create_timeout,
    )
    if output_format == "json":
        print_json(dump_model(created))
        return
    verb = "found (same request ID)" if created.joined else "created"
    console.print(
        f"Sandbox [bold]{created.id}[/] {verb}: {state_markup(created.state)},"
        f" shape {created.resource_shape or '-'}"
        f"{f', pool {created.pool}' if created.pool else ''},"
        f" expires {format_ms(created.expires_at)}."
    )


@sandbox.command(name="list")
@token_options
@click.option("--state", "-s", "states", multiple=True, help="Keep these states.")
@click.option("--label", "-l", multiple=True, help="Keep sandboxes with KEY=VALUE.")
@output_option
@sandbox_errors
def list_command(run, token_stdin, states, label, output_format):
    """List the run's sandboxes, newest first."""
    boxes = _lifecycle(run, token_stdin).list_all(
        states=split_csv(states) or None, metadata=parse_labels(label) or None
    )
    if output_format == "json":
        print_json([_sandbox_json(b) for b in boxes])
        return
    table = Table(title="Sandboxes")
    for column in ("ID", "State", "Image or pool", "Created", "Expires", "Metadata"):
        table.add_column(column)
    for b in boxes:
        source = (
            f"pool {b.allocation.pool_ref}"
            if b.allocation and b.allocation.pool_ref
            else (b.image.uri if b.image else "-")
        )
        table.add_row(
            b.id,
            state_markup(b.state),
            source,
            _time(b.created_at),
            _time(b.expires_at),
            ", ".join(f"{k}={v}" for k, v in sorted(b.metadata.items())) or "-",
        )
    console.print(table)


@sandbox.command(name="get")
@token_options
@click.option("--id", "sandbox_id", required=True, help="Sandbox ID.")
@sandbox_errors
def get(run, token_stdin, sandbox_id):
    """Print a sandbox as JSON."""
    print_json(_sandbox_json(_lifecycle(run, token_stdin).get(sandbox_id)))


@sandbox.command(name="endpoint")
@token_options
@click.option("--id", "sandbox_id", required=True, help="Sandbox ID.")
@click.option(
    "--port",
    type=click.IntRange(1, 65535),
    default=SANDBOX_EXECD_PORT,
    show_default=True,
    help="Sandbox port; the default is the command execution daemon's.",
)
@click.option(
    "--show-headers",
    is_flag=True,
    default=False,
    help="Also print the access headers. They are credentials: do not log them.",
)
@sandbox_errors
def endpoint(run, token_stdin, sandbox_id, port, show_headers):
    """Print the URL of a sandbox port, and with --show-headers the headers
    to send, as JSON."""
    result = _lifecycle(run, token_stdin).get_endpoint(sandbox_id, port)
    if show_headers:
        print_json({"url": result.url, "headers": result.headers})
    else:
        click.echo(result.url)
        notice(
            f"Requests need the {len(result.headers)} access headers;"
            " print them with --show-headers."
        )


@sandbox.command(name="renew")
@token_options
@click.option("--id", "sandbox_id", required=True, help="Sandbox ID.")
@click.option("--lifetime", default=None, help="End this long from now, such as 1h.")
@click.option("--expires-at", default=None, help="End at this time instead.")
@sandbox_errors
def renew(run, token_stdin, sandbox_id, lifetime, expires_at):
    """Set when a sandbox ends; it cannot pass the run's deadline."""
    if bool(lifetime) == bool(expires_at):
        raise click.UsageError("Give --lifetime or --expires-at.")
    when = parse_duration(lifetime) if lifetime else parse_time(expires_at)
    ends = _lifecycle(run, token_stdin).renew(sandbox_id, when)
    console.print(f"Sandbox [bold]{sandbox_id}[/] now ends at {_time(ends)}.")


@sandbox.command(name="label")
@token_options
@click.option("--id", "sandbox_id", required=True, help="Sandbox ID.")
@click.option("--label", "-l", multiple=True, help="Set KEY=VALUE; repeatable.")
@click.option("--unset", multiple=True, help="Remove a KEY; repeatable.")
@sandbox_errors
def label(run, token_stdin, sandbox_id, label, unset):
    """Set or remove a sandbox's metadata labels."""
    changes: Dict[str, Optional[str]] = dict(parse_labels(label))
    changes.update({key: None for key in unset})
    if not changes:
        raise click.UsageError("Give --label or --unset.")
    box = _lifecycle(run, token_stdin).update_metadata(sandbox_id, changes)
    console.print(
        f"Sandbox [bold]{box.id}[/] metadata: "
        + (", ".join(f"{k}={v}" for k, v in sorted(box.metadata.items())) or "none")
    )


@sandbox.command(name="remove")
@token_options
@click.option(
    "--id", "sandbox_ids", multiple=True, required=True, help="Sandbox ID; repeatable."
)
@yes_option
@click.option("--wait", is_flag=True, default=False, help="Wait until they are gone.")
@sandbox_errors
def remove(run, token_stdin, sandbox_ids, yes, wait):
    """Delete sandboxes."""
    confirm(f"Delete {len(sandbox_ids)} sandbox(es)?", yes)
    sandboxes = _lifecycle(run, token_stdin)
    for sandbox_id in sandbox_ids:
        sandboxes.delete(sandbox_id)
        if wait:
            sandboxes.wait_for_deletion(sandbox_id)
            console.print(f"Sandbox [bold]{sandbox_id}[/] deleted.")
        else:
            console.print(f"Sandbox [bold]{sandbox_id}[/] is being deleted.")


@sandbox.group(name="network")
def network_group():
    """
    Read and change a running sandbox's egress policy.

    Rules are checked in order, then the default action applies. The
    platform's own deny rules apply on top of any policy.
    """
    pass


def _print_policy(result: SandboxNetworkPolicyStatus, output_format: str) -> None:
    if output_format == "json":
        print_json(dump_model(result))
        return
    policy = result.policy
    console.print(
        f"Mode {result.mode or '-'}"
        + (f", default {policy.default_action}" if policy else "")
        + (f" ({result.reason})" if result.reason else "")
    )
    if policy is None:
        notice("Read the rules with `lep sandbox network get`.")
        return
    table = Table()
    for column in ("Action", "Target", "Ports"):
        table.add_column(column)
    for rule in policy.egress:
        table.add_row(
            rule.action,
            rule.target or "(any)",
            ",".join(str(p) for p in rule.ports or []) or "all",
        )
    console.print(table)


def _ports(text: Optional[str]):
    if not text:
        return None
    try:
        return [int(p) for p in split_csv([text])]
    except ValueError:
        raise click.BadParameter("use PORT[,PORT...].", param_hint="--ports") from None


@network_group.command(name="get")
@token_options
@click.option("--id", "sandbox_id", required=True, help="Sandbox ID.")
@output_option
@sandbox_errors
def network_get(run, token_stdin, sandbox_id, output_format):
    """Show a sandbox's egress policy."""
    _print_policy(
        _lifecycle(run, token_stdin).get_network_policy(sandbox_id), output_format
    )


@network_group.command(name="set")
@token_options
@click.option("--id", "sandbox_id", required=True, help="Sandbox ID.")
@click.option(
    "--file",
    "policy_file",
    type=click.Path(exists=True, dir_okay=False),
    default=None,
    help='JSON policy, such as {"defaultAction": "deny", "egress": [...]}.',
)
@click.option(
    "--default-action",
    type=click.Choice(["allow", "deny"]),
    default=None,
    help="Replace the policy with no rules and this default.",
)
@output_option
@sandbox_errors
def network_set(
    run, token_stdin, sandbox_id, policy_file, default_action, output_format
):
    """Replace a sandbox's egress policy."""
    if bool(policy_file) == bool(default_action):
        raise click.UsageError("Give --file or --default-action.")
    if policy_file:
        with open(policy_file) as f:
            policy = SandboxNetworkPolicy(**json.load(f))
    else:
        policy = SandboxNetworkPolicy(default_action=default_action)
    result = _lifecycle(run, token_stdin).replace_network_policy(sandbox_id, policy)
    _print_policy(result, output_format)


@network_group.command(name="add")
@token_options
@click.option("--id", "sandbox_id", required=True, help="Sandbox ID.")
@click.option("--action", type=click.Choice(["allow", "deny"]), required=True)
@click.option(
    "--target",
    default=None,
    help="DNS name, *.domain, IP address or CIDR. Leave out for a rule on ports alone.",
)
@click.option(
    "--ports", default=None, help="PORT[,PORT...]; needs an IP or CIDR target."
)
@output_option
@sandbox_errors
def network_add(run, token_stdin, sandbox_id, action, target, ports, output_format):
    """Put a rule ahead of a sandbox's existing ones."""
    if not target and not ports:
        raise click.UsageError("Give --target, --ports or both.")
    rule = SandboxNetworkRule(action=action, target=target, ports=_ports(ports))
    result = _lifecycle(run, token_stdin).add_network_rules(sandbox_id, [rule])
    _print_policy(result, output_format)


@network_group.command(name="remove")
@token_options
@click.option("--id", "sandbox_id", required=True, help="Sandbox ID.")
@click.option(
    "--target",
    "targets",
    multiple=True,
    help="Target whose rules to remove; repeatable.",
)
@click.option(
    "--port-only",
    is_flag=True,
    default=False,
    help="Also remove the rules on ports alone, without a target.",
)
@output_option
@sandbox_errors
def network_remove(run, token_stdin, sandbox_id, targets, port_only, output_format):
    """Remove rules from a sandbox's egress policy."""
    selectors = list(targets) + ([""] if port_only else [])
    if not selectors:
        raise click.UsageError("Give --target or --port-only.")
    result = _lifecycle(run, token_stdin).remove_network_rules(sandbox_id, selectors)
    _print_policy(result, output_format)


def _print_diagnostic(result, output_format: str) -> None:
    if output_format == "json":
        print_json(dump_model(result))
        return
    click.echo(result.content, nl=not result.content.endswith("\n"))
    for warning in result.warnings:
        notice(f"[yellow]Warning:[/] {warning}")
    if result.truncated:
        notice("[yellow]The output was cut to its size limit.[/]")


@sandbox.command(name="logs")
@token_options
@click.option("--id", "sandbox_id", required=True, help="Sandbox ID.")
@click.option(
    "--scope", type=click.Choice(["all", "container"]), default="all", show_default=True
)
@output_option
@sandbox_errors
def logs(run, token_stdin, sandbox_id, scope, output_format):
    """Print a sandbox's container output. Right after a sandbox starts,
    it may take some seconds to appear."""
    _print_diagnostic(
        _lifecycle(run, token_stdin).get_logs(sandbox_id, scope), output_format
    )


@sandbox.command(name="events")
@token_options
@click.option("--id", "sandbox_id", required=True, help="Sandbox ID.")
@click.option(
    "--scope", type=click.Choice(["all", "runtime"]), default="all", show_default=True
)
@output_option
@sandbox_errors
def events(run, token_stdin, sandbox_id, scope, output_format):
    """Print a sandbox's Kubernetes events, such as scheduling and image pulls."""
    _print_diagnostic(
        _lifecycle(run, token_stdin).get_events(sandbox_id, scope), output_format
    )


@sandbox.command(name="context")
@token_options
@click.option("--id", "sandbox_id", required=True, help="Sandbox ID.")
@sandbox_errors
def context(run, token_stdin, sandbox_id):
    """Print where a sandbox runs (namespace, workload, Pod) as JSON."""
    print_json(
        dump_model(_lifecycle(run, token_stdin).get_diagnostic_context(sandbox_id))
    )


def add_command(cli_group):
    cli_group.add_command(sandbox)
