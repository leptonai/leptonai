# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""End-to-end walk through agent sandboxes.

Creates a run, optionally a pool, sandboxes from both, then reads endpoints,
changes an egress policy, reads logs and events, and removes everything it
created, also when a step fails. It uses the workspace you are logged in to
with `lep login`.

    python examples/sandbox/demo.py --node-group my-node-group --resource-shape cpu.small
"""

import argparse
import time
import uuid
from datetime import timedelta

from leptonai.api.v2 import APIClient
from leptonai.api.v2.agent_sandbox import deadline_after
from leptonai.api.v2.types.agent_sandbox import (
    AgentSandboxMetadata,
    AgentSandboxPoolResources,
    AgentSandboxPoolService,
    AgentSandboxResourceClass,
    AgentSandboxRunSource,
    LeptonAgentSandboxPool,
    LeptonAgentSandboxPoolUserSpec,
    LeptonAgentSandboxRun,
    LeptonAgentSandboxRunUserSpec,
)
from leptonai.api.v2.types.sandbox import SandboxNetworkPolicy, SandboxNetworkRule


def step(text: str) -> None:
    print(f"\n== {text}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--node-group", required=True, help="Node group ID.")
    parser.add_argument("--resource-shape", required=True)
    parser.add_argument("--image", default="python:3.12-slim")
    parser.add_argument("--prefix", default="sandbox-demo")
    parser.add_argument("--with-pool", action="store_true", help="Also use a pool.")
    args = parser.parse_args()

    client = APIClient()
    runs, pools = client.agent_sandbox_run, client.agent_sandbox_pool
    suffix = uuid.uuid4().hex[:6]
    run_name = f"{args.prefix}-run-{suffix}"
    pool_name = f"{args.prefix}-pool-{suffix}"
    created_pool = False

    try:
        step(f"Create run {run_name}")
        run = runs.create(
            LeptonAgentSandboxRun(
                metadata=AgentSandboxMetadata(name=run_name),
                spec=LeptonAgentSandboxRunUserSpec(
                    source=AgentSandboxRunSource(system="demo", id=suffix),
                    dedicated_node_group=args.node_group,
                    resource_classes=[
                        AgentSandboxResourceClass(resource_shape=args.resource_shape)
                    ],
                    max_concurrent=4,
                    deadline=deadline_after(timedelta(hours=2)),
                ),
            )
        )
        run = runs.wait_for_state(run, ["Active"], timeout=300)
        print("state:", run.status.state)
        print("priorities:", [p.name for p in runs.available_priorities(run).items])

        if args.with_pool:
            step(f"Create pool {pool_name}")
            pools.create(
                LeptonAgentSandboxPool(
                    metadata=AgentSandboxMetadata(name=pool_name),
                    spec=LeptonAgentSandboxPoolUserSpec(
                        dedicated_node_group=args.node_group,
                        services=[
                            AgentSandboxPoolService(
                                image=args.image, command=["sleep", "infinity"]
                            )
                        ],
                        resources=AgentSandboxPoolResources(
                            resource_shape=args.resource_shape
                        ),
                        pool_max=2,
                        buffer_min=1,
                    ),
                )
            )
            created_pool = True
            pool = pools.wait_for_state(pool_name, ["Ready", "Failed"], timeout=900)
            print("state:", pool.status.state, "supply:", pool.status.supply)

        sandboxes = runs.lifecycle(run)

        step("Create an on-demand sandbox")
        started = time.monotonic()
        box = sandboxes.create(
            image=args.image,
            resource_shape=args.resource_shape,
            entrypoint=[
                "python",
                "-c",
                "print('hello from the sandbox'); import time; time.sleep(3600)",
            ],
            timeout=timedelta(minutes=30),
            metadata={"demo": suffix},
        )
        print(f"{box.id} {box.state} in {time.monotonic() - started:.0f}s")

        same = sandboxes.create(
            image=args.image,
            resource_shape=args.resource_shape,
            request_id=box.request_id,
        )
        print("same request ID returns the same sandbox:", same.id == box.id)

        if args.with_pool:
            step("Take a sandbox from the pool")
            started = time.monotonic()
            warm = sandboxes.create(pool=pool_name)
            print(f"{warm.id} {warm.state} in {time.monotonic() - started:.1f}s")

        step("Read sandboxes")
        for item in sandboxes.list_all(metadata={"demo": suffix}):
            print(item.id, item.state, item.expires_at)
        inventory = runs.list_sandboxes(run)
        print("inventory:", inventory.counts)
        endpoint = sandboxes.get_endpoint(box.id)
        print("endpoint:", endpoint.url, f"({len(endpoint.headers)} access headers)")
        print("renewed to:", sandboxes.renew(box.id, timedelta(minutes=45)))

        step("Egress policy")
        sandboxes.replace_network_policy(
            box.id,
            SandboxNetworkPolicy(
                default_action="deny",
                egress=[SandboxNetworkRule(action="allow", target="pypi.org")],
            ),
        )
        sandboxes.add_network_rules(
            box.id,
            [SandboxNetworkRule(action="allow", target="files.pythonhosted.org")],
        )
        policy = sandboxes.get_network_policy(box.id)
        print(policy.mode, [r.target for r in policy.policy.egress])

        step("Diagnostics")
        time.sleep(15)  # logs can take some seconds to appear
        print("logs:", sandboxes.get_logs(box.id).content.strip() or "(none yet)")
        print("events:", sandboxes.get_events(box.id).content.strip()[:500])

        step("Audit report")
        for entry in runs.audit(run).entries:
            print(entry.timestamp, entry.type, entry.action or entry.operation)
    finally:
        step("Clean up")
        try:
            runs.close(run_name)
            runs.wait_for_state(run_name, ["Closed", "CleanupBlocked"], timeout=600)
            runs.delete(run_name)
            runs.wait_for_deletion(run_name, timeout=600)
            print(f"run {run_name} removed")
        except Exception as e:  # keep cleaning up the pool
            print(f"could not remove run {run_name}: {e}")
        if created_pool:
            try:
                pools.delete(pool_name)
                pools.wait_for_deletion(pool_name, timeout=600)
                print(f"pool {pool_name} removed")
            except Exception as e:
                print(f"could not remove pool {pool_name}: {e}")


if __name__ == "__main__":
    main()
