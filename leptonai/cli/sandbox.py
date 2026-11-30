# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""``lep sandbox``: agent sandboxes and the runs that hold them."""

from .sandbox_pool import pool_group
from .sandbox_run import run_group
from .util import click_group


@click_group()
def sandbox():
    """
    Manage agent sandboxes.

    Agent sandboxes are short-lived, isolated containers for agents, such as
    the code-execution sandboxes of RL training. They belong to a run (`lep
    sandbox run`), which sets where they run, how many may be live and until
    when, and holds the API tokens that create them. A pool (`lep sandbox
    pool`) keeps warm sandboxes ready, so they start in seconds.
    """
    pass


sandbox.add_command(run_group)
sandbox.add_command(pool_group)


def add_command(cli_group):
    cli_group.add_command(sandbox)
