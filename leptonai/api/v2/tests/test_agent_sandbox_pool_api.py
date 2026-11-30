# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""HTTP contract of AgentSandboxPoolAPI."""

import json
import os
import tempfile
from urllib.parse import parse_qs, urlparse

os.environ.setdefault("LEPTON_CACHE_DIR", tempfile.mkdtemp())

import pytest
import responses

from leptonai.api.v2.client import APIClient
from leptonai.api.v2.types.agent_sandbox import (
    AgentSandboxMetadata,
    AgentSandboxPoolResources,
    AgentSandboxPoolService,
    LeptonAgentSandboxPool,
    LeptonAgentSandboxPoolUserSpec,
)
from leptonai.api.v2.types.deployment import EnvVar, Mount, QueueConfig

BASE = "https://gw.example/api/v2/workspaces/ws1"
POOLS = f"{BASE}/agent-sandbox-pools"


def _client():
    return APIClient(workspace_id="ws1", auth_token="tok", url=BASE)


def _pool(name="warm", state="Ready"):
    return {
        "metadata": {
            "name": name,
            "id": name,
            "created_by": "me",
            "visibility": "public",
        },
        "spec": {
            "dedicated_node_group": "dng-1",
            "services": [{"name": "main", "image": "python:3.12-slim"}],
            "resources": {"resource_shape": "cpu.small"},
            "mounts": [{
                "from": "node-nfs:vol",
                "path": "/d",
                "mount_path": "/mnt/d",
                "read_only": True,
            }],
            "pool_min": 0,
            "pool_max": 10,
            "buffer_min": 2,
            "buffer_max": 2,
            "desired": "Active",
        },
        "status": {
            "frozen_profile": {
                "image": "python:3.12-slim",
                "requests": {"cpu": "1"},
                "limits": {"cpu": "1"},
                "gpu_count": 0,
                "gpu_type": "",
            },
            "profile_hash": "abc",
            "observed_generation": 1,
            "state": state,
            "native_pool_name": "lasp-0123",
            "supply": {"total": 2, "allocated": 0, "available": 2, "observed_at": 1},
            "conditions": [],
        },
    }


@responses.activate
def test_create_sends_the_pool_spec_without_unset_fields():
    responses.add(responses.POST, POOLS, json=_pool(), status=201)
    pool = LeptonAgentSandboxPool(
        metadata=AgentSandboxMetadata(name="warm", visibility="private"),
        spec=LeptonAgentSandboxPoolUserSpec(
            dedicated_node_group="dng-1",
            services=[AgentSandboxPoolService(image="python:3.12-slim")],
            resources=AgentSandboxPoolResources(resource_shape="cpu.small"),
            envs=[EnvVar(name="A", value="1")],
            mounts=[
                Mount(
                    path="/d",
                    mount_path="/mnt/d",
                    read_only=True,
                    **{"from": "node-nfs:vol"},
                )
            ],
            queue_config=QueueConfig(priority_class="high-7000"),
            pool_max=10,
            buffer_min=2,
        ),
    )

    created = _client().agent_sandbox_pool.create(pool)

    assert json.loads(responses.calls[0].request.body) == {
        "metadata": {"name": "warm", "visibility": "private"},
        "spec": {
            "dedicated_node_group": "dng-1",
            "services": [{"name": "main", "image": "python:3.12-slim"}],
            "resources": {"resource_shape": "cpu.small"},
            "envs": [{"name": "A", "value": "1"}],
            "mounts": [{
                "path": "/d",
                "from": "node-nfs:vol",
                "mount_path": "/mnt/d",
                "read_only": True,
            }],
            "queue_config": {"priority_class": "high-7000"},
            "pool_max": 10,
            "buffer_min": 2,
        },
    }
    assert created.status.native_pool_name == "lasp-0123"
    assert created.spec.mounts[0].read_only is True


def test_create_needs_a_name_and_a_spec():
    api = _client().agent_sandbox_pool
    with pytest.raises(ValueError, match="name"):
        api.create(LeptonAgentSandboxPool(spec=LeptonAgentSandboxPoolUserSpec()))
    with pytest.raises(ValueError, match="spec"):
        api.create(LeptonAgentSandboxPool(metadata=AgentSandboxMetadata(name="p")))


@responses.activate
def test_list_get_and_delete():
    responses.add(responses.GET, POOLS, json=[_pool("a"), _pool("b", "Preparing")])
    responses.add(responses.GET, f"{POOLS}/a", json=_pool("a"))
    responses.add(responses.DELETE, f"{POOLS}/a", json={})
    api = _client().agent_sandbox_pool

    assert [p.status.state for p in api.list_all()] == ["Ready", "Preparing"]
    assert api.get("a").status.supply.available == 2
    assert api.delete("a") is True


@responses.activate
def test_update_and_drain():
    responses.add(responses.PATCH, f"{POOLS}/warm", json=_pool())
    api = _client().agent_sandbox_pool

    api.update("warm", pool_max=20, buffer_min=4, buffer_max=8)
    api.drain("warm")

    assert json.loads(responses.calls[0].request.body) == {
        "spec": {"pool_max": 20, "buffer_min": 4, "buffer_max": 8}
    }
    assert json.loads(responses.calls[1].request.body) == {
        "spec": {"desired": "Draining"}
    }


def test_update_rejects_nothing_and_bad_desired():
    api = _client().agent_sandbox_pool
    with pytest.raises(ValueError, match="Nothing"):
        api.update("warm")
    with pytest.raises(ValueError):
        api.update("warm", desired="Closed")


@responses.activate
def test_pool_inventory_marks_orphans():
    responses.add(
        responses.GET,
        f"{POOLS}/warm/sandboxes",
        json={
            "items": [{
                "id": "sb-1",
                "run": "gone",
                "orphaned": True,
                "mode": "pool",
                "pool_ref": "lasp-0123",
            }],
            "counts": {"Running": 1},
            "total": 1,
            "page": 1,
            "page_size": 100,
        },
    )

    inventory = _client().agent_sandbox_pool.list_sandboxes("warm", states=["Running"])

    assert parse_qs(urlparse(responses.calls[0].request.url).query) == {
        "state": ["Running"]
    }
    assert inventory.items[0].orphaned is True


@responses.activate
def test_wait_for_ready():
    responses.add(responses.GET, f"{POOLS}/warm", json=_pool(state="Preparing"))
    responses.add(responses.GET, f"{POOLS}/warm", json=_pool(state="Ready"))

    pool = _client().agent_sandbox_pool.wait_for_state(
        "warm", ["Ready"], timeout=10, interval=0
    )

    assert pool.status.state == "Ready"
