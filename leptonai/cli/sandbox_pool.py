# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""``lep sandbox pool``: warm pools of agent sandboxes."""

import shlex

import click
from rich.table import Table

from leptonai.api.v2.agent_sandbox import dump_model
from leptonai.api.v2.spec_utils import (
    make_env_vars_from_strings,
    make_mounts_from_strings,
)
from leptonai.api.v2.types.affinity import LeptonResourceAffinity
from leptonai.api.v2.types.agent_sandbox import (
    AgentSandboxMetadata,
    AgentSandboxPoolResources,
    AgentSandboxPoolService,
    AgentSandboxPoolState,
    LeptonAgentSandboxPool,
    LeptonAgentSandboxPoolUserSpec,
)
from leptonai.api.v2.types.deployment import QueueConfig, ReservationConfig

from .sandbox_common import (
    confirm,
    notice,
    output_option,
    print_json,
    resolve_node_group,
    split_csv,
    state_markup,
    visibility_option,
    yes_option,
)
from .sandbox_run import inventory_table, print_inventory_footer
from .util import _validate_queue_priority, click_group, console, get_client

_MOUNT_HELP = (
    "as FROM_PATH:MOUNT_PATH:VOLUME, such as /data:/mnt/data:node-nfs:my-nfs;"
    " repeatable."
)


@click_group(name="pool")
def pool_group():
    """
    Manage warm pools of agent sandboxes.

    A pool keeps warm Pods of one image and resource shape ready on a node
    group. A sandbox created from a pool starts in seconds and takes the
    pool's environment, mounts, priority and reservation.
    """
    pass


def _state(pool: LeptonAgentSandboxPool):
    return pool.status.state if pool.status else None


def _print_summary(pool: LeptonAgentSandboxPool, verb: str) -> None:
    spec = pool.spec or LeptonAgentSandboxPoolUserSpec()
    console.print(
        f"Pool [bold]{pool.metadata.name}[/] {verb}: {state_markup(_state(pool))},"
        f" {spec.pool_min or 0} to {spec.pool_max} Pods, buffer"
        f" {spec.buffer_min or 0} to {spec.buffer_max or spec.buffer_min or 0}."
    )


@pool_group.command(name="create")
@click.option("--name", "-n", required=True, help="Pool name, a DNS-1123 label.")
@click.option("--node-group", "-ng", required=True, help="Node group (name or ID).")
@click.option(
    "--resource-shape", "-rs", required=True, help="Resource shape of each Pod."
)
@click.option(
    "--container-image",
    required=True,
    help="Sandbox image, used exactly as written; give a digest for fixed content.",
)
@click.option(
    "--command",
    default=None,
    help="Command a sandbox runs when its create gives none, such as 'sleep infinity'.",
)
@click.option(
    "--pool-max",
    type=click.IntRange(0, 20000),
    required=True,
    help="Most Pods the pool may hold, warm or taken.",
)
@click.option("--pool-min", type=click.IntRange(min=0), default=None)
@click.option(
    "--buffer-min",
    type=click.IntRange(min=0),
    default=None,
    help="Fewest idle warm Pods to keep. Default 0.",
)
@click.option(
    "--buffer-max",
    type=click.IntRange(min=0),
    default=None,
    help="Most idle warm Pods to keep. Default: --buffer-min.",
)
@click.option("--env", "-e", multiple=True, help="NAME=VALUE; repeatable.")
@click.option("--secret", "-s", multiple=True, help="NAME=SECRET_NAME, or SECRET_NAME.")
@click.option("--mount", multiple=True, help="Read-write mount, " + _MOUNT_HELP)
@click.option(
    "--read-only-mount", multiple=True, help="Read-only mount, " + _MOUNT_HELP
)
@click.option(
    "--image-pull-secrets", multiple=True, help="Workspace image pull secrets."
)
@click.option(
    "--node-id",
    "-ni",
    "node_ids",
    multiple=True,
    help="Keep Pods on these nodes of the node group; repeatable.",
)
@click.option(
    "--queue-priority",
    "-qp",
    callback=_validate_queue_priority,
    default=None,
    help="Priority of the pool's Pods, such as low, mid, high or 1 to 9.",
)
@click.option("--can-be-preempted", "-cbp", is_flag=True, default=None)
@click.option("--can-preempt", "-cp", is_flag=True, default=None)
@click.option("--with-reservation", default=None, help="Reservation of the Pods.")
@click.option(
    "--allow-burst-to-other-reservation",
    is_flag=True,
    default=False,
    help="Let the Pods use other reservations' free capacity.",
)
@visibility_option
@click.option("--wait", is_flag=True, default=False, help="Wait until it is Ready.")
@click.option("--wait-timeout", type=float, default=900, show_default=True)
@output_option
def create(
    name,
    node_group,
    resource_shape,
    container_image,
    command,
    pool_max,
    pool_min,
    buffer_min,
    buffer_max,
    env,
    secret,
    mount,
    read_only_mount,
    image_pull_secrets,
    node_ids,
    queue_priority,
    can_be_preempted,
    can_preempt,
    with_reservation,
    allow_burst_to_other_reservation,
    visibility,
    wait,
    wait_timeout,
    output_format,
):
    """Create a pool."""
    if allow_burst_to_other_reservation and not with_reservation:
        raise click.UsageError(
            "--allow-burst-to-other-reservation needs --with-reservation."
        )
    node_group_id = resolve_node_group(node_group)
    mounts = make_mounts_from_strings(list(mount)) or []
    for item in make_mounts_from_strings(list(read_only_mount)) or []:
        item.read_only = True
        mounts.append(item)
    spec = LeptonAgentSandboxPoolUserSpec(
        dedicated_node_group=node_group_id,
        services=[
            AgentSandboxPoolService(
                image=container_image,
                command=shlex.split(command) if command else None,
            )
        ],
        resources=AgentSandboxPoolResources(
            resource_shape=resource_shape,
            affinity=(
                LeptonResourceAffinity(
                    allowed_dedicated_node_groups=[node_group_id],
                    allowed_nodes_in_node_group=list(node_ids),
                )
                if node_ids
                else None
            ),
        ),
        envs=make_env_vars_from_strings(list(env), list(secret)),
        mounts=mounts or None,
        image_pull_secrets=split_csv(image_pull_secrets) or None,
        pool_min=pool_min,
        pool_max=pool_max,
        buffer_min=buffer_min,
        buffer_max=buffer_max,
    )
    if queue_priority or can_be_preempted is not None or can_preempt is not None:
        spec.queue_config = QueueConfig(
            priority_class=queue_priority,
            can_be_preempted=can_be_preempted,
            can_preempt=can_preempt,
        )
    if with_reservation:
        spec.reservation_config = ReservationConfig(
            reservation_id=with_reservation,
            allow_burst_to_other_reservations=allow_burst_to_other_reservation or None,
        )
    client = get_client()
    pool = client.agent_sandbox_pool.create(
        LeptonAgentSandboxPool(
            metadata=AgentSandboxMetadata(name=name, visibility=visibility),
            spec=spec,
        )
    )
    if wait:
        notice(f"Waiting for pool {name} to be Ready...")
        pool = client.agent_sandbox_pool.wait_for_state(
            name,
            [AgentSandboxPoolState.READY, AgentSandboxPoolState.FAILED],
            timeout=wait_timeout,
        )
    if output_format == "json":
        print_json(dump_model(pool))
        return
    _print_summary(pool, "created")


@pool_group.command(name="list")
@click.option(
    "--keyword", "-q", default=None, help="Keep pools whose name contains this."
)
@click.option("--state", "-s", "states", multiple=True, help="Keep these states.")
@output_option
def list_command(keyword, states, output_format):
    """List pools."""
    pools = get_client().agent_sandbox_pool.list_all()
    wanted = {s.lower() for s in split_csv(states)}
    if keyword:
        pools = [p for p in pools if keyword.lower() in (p.metadata.name or "").lower()]
    if wanted:
        pools = [p for p in pools if (_state(p) or "").lower() in wanted]
    if output_format == "json":
        print_json([dump_model(p) for p in pools])
        return
    table = Table(title="Agent sandbox pools")
    for column in (
        "Name",
        "State",
        "Node group",
        "Shape",
        "Image",
        "Available/total",
        "Pool min-max",
    ):
        table.add_column(column)
    for p in pools:
        spec = p.spec or LeptonAgentSandboxPoolUserSpec()
        supply = p.status.supply if p.status else None
        image = spec.services[0].image if spec.services else "-"
        table.add_row(
            p.metadata.name,
            state_markup(_state(p)),
            spec.dedicated_node_group or "-",
            spec.resources.resource_shape if spec.resources else "-",
            image,
            f"{supply.available}/{supply.total}" if supply else "-",
            f"{spec.pool_min or 0}-{spec.pool_max}",
        )
    console.print(table)


@pool_group.command(name="get")
@click.option("--name", "-n", required=True, help="Pool name.")
def get(name):
    """Print a pool as JSON."""
    print_json(dump_model(get_client().agent_sandbox_pool.get(name)))


@pool_group.command(name="update")
@click.option("--name", "-n", required=True, help="Pool name.")
@click.option("--pool-min", type=click.IntRange(min=0), default=None)
@click.option("--pool-max", type=click.IntRange(0, 20000), default=None)
@click.option("--buffer-min", type=click.IntRange(min=0), default=None)
@click.option("--buffer-max", type=click.IntRange(min=0), default=None)
@output_option
def update(name, pool_min, pool_max, buffer_min, buffer_max, output_format):
    """Resize a pool."""
    if all(v is None for v in (pool_min, pool_max, buffer_min, buffer_max)):
        raise click.UsageError("Nothing to update.")
    pool = get_client().agent_sandbox_pool.update(
        name,
        pool_min=pool_min,
        pool_max=pool_max,
        buffer_min=buffer_min,
        buffer_max=buffer_max,
    )
    if output_format == "json":
        print_json(dump_model(pool))
    else:
        _print_summary(pool, "updated")


@pool_group.command(name="drain")
@click.option("--name", "-n", required=True, help="Pool name.")
@yes_option
def drain(name, yes):
    """Stop a pool from serving new sandboxes. Cannot be undone."""
    confirm(
        f"Drain pool {name}? It stops serving new sandboxes for good; taken ones"
        " keep running.",
        yes,
    )
    _print_summary(get_client().agent_sandbox_pool.drain(name), "draining")


@pool_group.command(name="remove")
@click.option("--name", "-n", required=True, help="Pool name.")
@yes_option
@click.option("--wait", is_flag=True, default=False, help="Wait until it is gone.")
@click.option("--wait-timeout", type=float, default=600, show_default=True)
def remove(name, yes, wait, wait_timeout):
    """Delete a pool and its warm Pods."""
    confirm(f"Delete pool {name} and its warm Pods?", yes)
    client = get_client()
    client.agent_sandbox_pool.delete(name)
    if wait:
        notice(f"Waiting for pool {name} to be gone...")
        client.agent_sandbox_pool.wait_for_deletion(name, timeout=wait_timeout)
        console.print(f"Pool [bold]{name}[/] deleted.")
    else:
        console.print(f"Pool [bold]{name}[/] is being deleted.")


@pool_group.command(name="sandboxes")
@click.option("--name", "-n", required=True, help="Pool name.")
@click.option("--state", "-s", "states", multiple=True, help="Keep these states.")
@click.option("--page", type=click.IntRange(min=1), default=None)
@click.option("--page-size", type=click.IntRange(1, 500), default=None)
@output_option
def sandboxes(name, states, page, page_size, output_format):
    """List the sandboxes taken from a pool, of runs you can see."""
    inventory = get_client().agent_sandbox_pool.list_sandboxes(
        name, states=split_csv(states), page=page, page_size=page_size
    )
    if output_format == "json":
        print_json(dump_model(inventory))
        return
    console.print(inventory_table(f"Sandboxes of pool {name}", inventory, True))
    print_inventory_footer(inventory)
