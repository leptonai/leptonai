# Agent sandboxes

Agent sandboxes are short-lived, isolated containers for agents, such as the
code-execution sandboxes of RL training or evaluation. This guide covers the
`lep sandbox` commands and the Python SDK.

The workspace needs the agent sandbox feature; ask your workspace admin to
enable it.

## Runs

A **run** groups the sandboxes of one job. It fixes:

- the node group and resource shapes of its on-demand sandboxes;
- how many sandboxes may be live at once (`max_concurrent`), and how many of
  them may be on demand rather than from a pool (`max_on_demand`);
- a deadline, at most 30 days ahead; no sandbox outlives it;
- the API tokens that create and manage its sandboxes.

A run moves one way: `Active`, then `Draining` (no new sandboxes), then
`Closed` (its sandboxes are deleted).

### With the CLI

```bash
lep sandbox run create -n rl-42 -ng my-node-group -rs cpu.small \
  --max-concurrent 100 --lifetime 24h --source rl-trainer/job-42
lep sandbox run list
lep sandbox run get -n rl-42
```

`--source` names the job the run belongs to; it defaults to `lep/<name>`.
Repeat `-rs` for more shapes. On-demand sandboxes use the run's
`--image-pull-secrets` and `--with-reservation`.

Change capacity, the deadline or labels; the deadline can only move later:

```bash
lep sandbox run update -n rl-42 --max-concurrent 200 --extend 12h -l stage=eval
```

Stop it:

```bash
lep sandbox run drain -n rl-42        # refuse new sandboxes
lep sandbox run close -n rl-42 --wait # delete its sandboxes
lep sandbox run remove -n rl-42       # delete the run
```

### API tokens

A run token authenticates the sandbox lifecycle API. Without
`--token-stdin`, `create` generates one. Only the run creator and workspace
admins can see or change a run's tokens; others read `***`.

```bash
TOKEN=$(lep sandbox run token show -n rl-42)   # print a token on stdout
lep sandbox run token list -n rl-42            # token IDs
NEW=$(lep sandbox run token add -n rl-42)      # rotate: add a token...
lep sandbox run token remove -n rl-42 --id <old-id>  # ...then remove the old
```

A token ID is the first 16 hex characters of the token's SHA-256; audit
records use it, so the value never needs to appear in a log. Sandboxes
stop accepting a removed token within seconds.

### Sandboxes, priorities and the audit report

These read with your workspace login, without a run token:

```bash
lep sandbox run sandboxes -n rl-42 -s Running   # the run's sandboxes
lep sandbox run priorities -n rl-42             # priorities sandboxes may use
lep sandbox run audit -n rl-42 --since 2h       # lifecycle calls and token changes
```

Only the run creator and workspace admins can read the audit report.

### With the SDK

```python
from datetime import timedelta

from leptonai.api.v2 import APIClient
from leptonai.api.v2.agent_sandbox import deadline_after
from leptonai.api.v2.types.agent_sandbox import (
    AgentSandboxMetadata,
    AgentSandboxResourceClass,
    AgentSandboxRunSource,
    LeptonAgentSandboxRun,
    LeptonAgentSandboxRunUserSpec,
)

client = APIClient()
runs = client.agent_sandbox_run

run = runs.create(
    LeptonAgentSandboxRun(
        metadata=AgentSandboxMetadata(name="rl-42"),
        spec=LeptonAgentSandboxRunUserSpec(
            source=AgentSandboxRunSource(system="rl-trainer", id="job-42"),
            dedicated_node_group="my-node-group",
            resource_classes=[AgentSandboxResourceClass(resource_shape="cpu.small")],
            max_concurrent=100,
            deadline=deadline_after(timedelta(hours=24)),
        ),
    )
)
token = runs.get_api_token(run)

runs.update("rl-42", max_concurrent=200, labels={"stage": "eval"})
new_token = runs.add_api_token("rl-42")
runs.remove_api_token("rl-42", token)  # a value or its ID

inventory = runs.list_sandboxes("rl-42", states=["Running"])
report = runs.audit("rl-42", start=timedelta(hours=-2))

runs.close("rl-42")
runs.wait_for_state("rl-42", ["Closed"])
runs.delete("rl-42")
```

`update(api_tokens=[...])` replaces the whole token list. It sends the run's
`metadata.resource_version` as `If-Match`, so it fails with 409 instead of
overwriting a change made since you read the run; prefer `add_api_token` and
`remove_api_token`, which never race.

Errors raise `ClientError` (4xx) or `ServerError` (5xx) from
`leptonai.api.v2.api_resource`; `error.response` holds the response, with
token values redacted.

## Pools

A **pool** keeps warm Pods of one image and resource shape ready on a node
group, so a sandbox taken from it starts in seconds. The pool fixes the
image, shape, environment, mounts, priority and reservation; only its
capacity changes later:

- `pool_max`: most Pods the pool may hold, warm or taken (at most 20,000);
- `pool_min`: fewest Pods it keeps;
- `buffer_min` and `buffer_max`: how many idle warm Pods it keeps.

A pool is `Preparing` until its first warm Pods are up, then `Ready`.
Draining it (`Draining`, then `Drained`) is one way.

### With the CLI

```bash
lep sandbox pool create -n warm-py -ng my-node-group -rs cpu.small \
  --container-image python:3.12-slim --command "sleep infinity" \
  --pool-max 50 --buffer-min 5 --buffer-max 10 --wait
lep sandbox pool list
lep sandbox pool update -n warm-py --pool-max 100 --buffer-min 10 --buffer-max 20
lep sandbox pool sandboxes -n warm-py     # sandboxes taken from the pool
lep sandbox pool drain -n warm-py
lep sandbox pool remove -n warm-py
```

The image is used exactly as written; pin a digest when every sandbox must
run the same content. `-e`, `-s`, `--mount`, `--read-only-mount`,
`--image-pull-secrets`, `-ni`, `-qp`, `-cbp`, `-cp`, `--with-reservation`
and `--allow-burst-to-other-reservation` work as for `lep job create`, and
every sandbox taken from the pool inherits them.

`lep sandbox pool sandboxes` lists only sandboxes of runs you can see. A
sandbox whose run was deleted shows as `(deleted)`, to workspace admins only.

### With the SDK

```python
from leptonai.api.v2 import APIClient
from leptonai.api.v2.types.agent_sandbox import (
    AgentSandboxMetadata,
    AgentSandboxPoolResources,
    AgentSandboxPoolService,
    LeptonAgentSandboxPool,
    LeptonAgentSandboxPoolUserSpec,
)

pools = APIClient().agent_sandbox_pool
pools.create(
    LeptonAgentSandboxPool(
        metadata=AgentSandboxMetadata(name="warm-py"),
        spec=LeptonAgentSandboxPoolUserSpec(
            dedicated_node_group="my-node-group",
            services=[
                AgentSandboxPoolService(
                    image="python:3.12-slim", command=["sleep", "infinity"]
                )
            ],
            resources=AgentSandboxPoolResources(resource_shape="cpu.small"),
            pool_max=50,
            buffer_min=5,
            buffer_max=10,
        ),
    )
)
pool = pools.wait_for_state("warm-py", ["Ready", "Failed"])
pools.update("warm-py", pool_max=100)
pools.drain("warm-py")
pools.delete("warm-py")
```

## Sandboxes

The sandbox lifecycle API creates and manages a run's sandboxes. It does not
take your workspace login: it takes one of the run's tokens, and sees only
that run's sandboxes. The `lep sandbox` commands get the token from:

- `--run NAME`, which reads a token of the run (as its creator or a
  workspace admin);
- `--token-stdin`, such as `lep sandbox list --token-stdin < token.txt`;
- or the `LEPTON_SANDBOX_RUN_TOKEN` environment variable.

### Create

An on-demand sandbox takes an image and one of the run's resource shapes. A
sandbox from a pool takes the pool's image, shape, mounts and priority:

```bash
lep sandbox create -r rl-42 -rs cpu.small --container-image python:3.12-slim \
  --command "sleep infinity" --lifetime 1h -l task=t-17
lep sandbox create -r rl-42 --pool warm-py
```

`create` waits until the sandbox is `Running`. A sandbox lives until
`--lifetime` passes, or until the run's deadline without it.

On-demand sandboxes also take, per sandbox:

- `--mount` and `--read-only-mount`: `node-nfs` or `node-local` volumes of
  the run's node group;
- `-qp`, `-cbp` and `-cp`: priority and preemption (`lep sandbox run
  priorities` lists the run's priorities);
- `-ni`: nodes of the run's node group;
- `--network-policy-file`: an egress policy, such as
  `{"defaultAction": "deny", "egress": [{"action": "allow", "target": "pypi.org"}]}`.

**Request IDs.** A create carries a request ID (`--request-id`, else a
random one). Sending the same create again returns the same sandbox instead
of a second one, so a create can be retried safely. The server answers a
create within about two minutes; a sandbox still starting then, such as
during a long image pull, is waited for by sending the create again until
`--create-timeout` (default 15 minutes) passes.

**Capacity.** A create beyond the run's `max_concurrent` or `max_on_demand`
fails with reason `MAX_CONCURRENT` or `MAX_ON_DEMAND`; one from a pool with
no warm Pod fails with `POOL_CAPACITY_EXHAUSTED` and says when to retry.

### Manage

```bash
lep sandbox list -r rl-42 -s Running -l task=t-17
lep sandbox get -r rl-42 --id <id>
lep sandbox renew -r rl-42 --id <id> --lifetime 2h   # at most the run's deadline
lep sandbox label -r rl-42 --id <id> -l stage=eval --unset task
lep sandbox remove -r rl-42 --id <id>
```

### Run commands in a sandbox

`lep sandbox endpoint` prints where to reach a sandbox port; the default is
the port of the sandbox's command execution daemon. Requests also need the
access headers, which `--show-headers` prints; they are credentials, so do
not log them:

```bash
lep sandbox endpoint -r rl-42 --id <id> --show-headers
```

To run commands and move files, use the OpenSandbox SDK with the domain
`<gateway host>/api/v2/workspaces/<workspace>/sandbox`, protocol `https`
and the run token as its API key.

### With the SDK

```python
from datetime import timedelta

from leptonai.api.v2 import APIClient
from leptonai.api.v2.sandbox import SandboxAPIError

client = APIClient()
sandboxes = client.agent_sandbox_run.lifecycle("rl-42")

created = sandboxes.create(
    image="python:3.12-slim",
    resource_shape="cpu.small",
    entrypoint=["sleep", "infinity"],
    timeout=timedelta(hours=1),
    metadata={"task": "t-17"},
)
warm = sandboxes.create(pool="warm-py")

endpoint = sandboxes.get_endpoint(created.id)  # endpoint.url, endpoint.headers
sandboxes.renew(created.id, timedelta(hours=2))
sandboxes.update_metadata(created.id, {"stage": "eval", "task": None})
for box in sandboxes.list_all(states=["Running"]):
    print(box.id, box.state, box.expires_at)
sandboxes.delete(created.id)
```

Someone who is not the run's owner builds the client from a token instead:

```python
from leptonai.api.v2.sandbox import SandboxLifecycleAPI, lifecycle_url

sandboxes = SandboxLifecycleAPI(lifecycle_url(client.url), token)
```

Errors raise `SandboxAPIError`, with the HTTP `status_code`, the `code`,
the `reason` (such as `MAX_CONCURRENT` or `RUN_NOT_ACTIVE`), the
`sandbox_id` it concerns and `retry_after`. A create still starting after
`create_timeout` raises `SandboxCreateTimeout`; the sandbox keeps starting,
and calling `create` again with the same `request_id` waits for it.

## Egress policy

A running sandbox's egress policy can be read and changed. Rules are checked
in order, then the default action applies; the platform's own deny rules
apply on top. A pooled sandbox's policy is changed the same way.

```bash
lep sandbox network get -r rl-42 --id <id>
lep sandbox network set -r rl-42 --id <id> --default-action deny     # deny all
lep sandbox network set -r rl-42 --id <id> --file policy.json        # replace
lep sandbox network add -r rl-42 --id <id> --action allow --target pypi.org
lep sandbox network add -r rl-42 --id <id> --action allow --target 10.0.0.0/8 --ports 443
lep sandbox network remove -r rl-42 --id <id> --target pypi.org
```

`set` replaces the whole policy, so include every rule you want to keep.
`add` puts rules ahead of the existing ones; a rule for a target that
already has one replaces it. A rule with `--ports` needs an IP or CIDR
target, or no target at all; DNS names take no ports. `remove --port-only`
removes the rules on ports alone.

In the SDK: `get_network_policy`, `replace_network_policy`,
`add_network_rules` and `remove_network_rules`. A change answers with the
new `mode` and may leave out the rules; read them with `get_network_policy`.

## Diagnostics

```bash
lep sandbox logs -r rl-42 --id <id>      # container output
lep sandbox events -r rl-42 --id <id>    # scheduling, image pulls, restarts
lep sandbox context -r rl-42 --id <id>   # namespace, workload and Pod names
```

Right after a sandbox starts, its logs may take some seconds to appear. In
the SDK: `get_logs`, `get_events` and `get_diagnostic_context`.

## Try it end to end

[demo.py](demo.py) creates a run, optionally a pool, creates sandboxes,
reads their endpoint, changes an egress policy, reads logs and events, and
removes everything it created:

```bash
python examples/sandbox/demo.py --node-group my-node-group --resource-shape cpu.small
python examples/sandbox/demo.py --node-group my-node-group --resource-shape cpu.small --with-pool
```

