# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""``lep sandbox pool`` against a mocked workspace API."""

import json
import os
import tempfile

os.environ.setdefault("LEPTON_CACHE_DIR", tempfile.mkdtemp())

import pytest
import responses
from click.testing import CliRunner

from leptonai.api.v2.client import APIClient
from leptonai.cli import lep

BASE = "https://gw.example/api/v2/workspaces/ws1"
POOLS = f"{BASE}/agent-sandbox-pools"


@pytest.fixture(autouse=True)
def workspace(monkeypatch):
    client = APIClient(workspace_id="ws1", auth_token="tok", url=BASE)
    monkeypatch.setattr("leptonai.cli.sandbox_pool.get_client", lambda: client)
    monkeypatch.setattr("leptonai.cli.sandbox_pool.resolve_node_group", lambda t: t)
    monkeypatch.setattr("leptonai.cli.cli.check_lepton_version", lambda: None)
    with responses.RequestsMock() as mock:
        yield mock


def _pool(name="warm", state="Ready"):
    return {
        "metadata": {"name": name, "id": name},
        "spec": {
            "dedicated_node_group": "dng-1",
            "services": [{"name": "main", "image": "python:3.12-slim"}],
            "resources": {"resource_shape": "cpu.small"},
            "pool_max": 10,
            "buffer_min": 2,
        },
        "status": {
            "state": state,
            "native_pool_name": "lasp-1",
            "supply": {"total": 2, "allocated": 1, "available": 1},
        },
    }


def invoke(*args):
    return CliRunner().invoke(lep, ["sandbox", "pool", *args])


def _body(call):
    return json.loads(call.request.body)


def test_create_builds_the_pool(workspace):
    workspace.add(responses.POST, POOLS, json=_pool(state="Preparing"), status=201)

    result = invoke(
        "create",
        "-n",
        "warm",
        "-ng",
        "dng-1",
        "-rs",
        "cpu.small",
        "--container-image",
        "python:3.12-slim",
        "--command",
        "sleep 'a b'",
        "--pool-max",
        "10",
        "--buffer-min",
        "2",
        "-e",
        "A=1",
        "-s",
        "TOKEN=my-secret",
        "--mount",
        "/w:/mnt/w:node-nfs:vol",
        "--read-only-mount",
        "/d:/mnt/d:node-nfs:vol",
        "-ni",
        "node-1",
        "-qp",
        "high",
        "-cbp",
        "--with-reservation",
        "r-1",
        "--visibility",
        "private",
    )

    assert result.exit_code == 0, result.output
    body = _body(workspace.calls[0])
    assert body["metadata"] == {"name": "warm", "visibility": "private"}
    spec = body["spec"]
    assert spec["services"] == [
        {"name": "main", "image": "python:3.12-slim", "command": ["sleep", "a b"]}
    ]
    assert spec["resources"] == {
        "resource_shape": "cpu.small",
        "affinity": {
            "allowed_dedicated_node_groups": ["dng-1"],
            "allowed_nodes_in_node_group": ["node-1"],
        },
    }
    assert spec["envs"] == [
        {"name": "A", "value": "1"},
        {"name": "TOKEN", "value_from": {"secret_name_ref": "my-secret"}},
    ]
    assert [m.get("read_only") for m in spec["mounts"]] == [None, True]
    assert spec["mounts"][1]["from"] == "node-nfs:vol"
    assert spec["queue_config"] == {
        "priority_class": "high-7000",
        "can_be_preempted": True,
    }
    assert spec["reservation_config"] == {"reservation_id": "r-1"}
    assert spec["pool_max"] == 10 and spec["buffer_min"] == 2
    assert "Pool warm created" in result.stdout


def test_create_keeps_the_image_as_written(workspace):
    workspace.add(responses.POST, POOLS, json=_pool(), status=201)

    invoke(
        "create", "-n", "warm", "-ng", "g", "-rs", "s", "--container-image",
        "python:3.12-slim", "--pool-max", "1",
    )  # fmt: skip

    assert (
        _body(workspace.calls[0])["spec"]["services"][0]["image"] == "python:3.12-slim"
    )


def test_list_shows_supply(workspace):
    workspace.add(responses.GET, POOLS, json=[_pool("a"), _pool("b", "Drained")])

    table = invoke("list")
    filtered = invoke("list", "-s", "ready", "-o", "json")

    assert table.exit_code == 0, table.output
    assert "1/2" in table.stdout
    assert [p["metadata"]["name"] for p in json.loads(filtered.stdout)] == ["a"]


def test_update_drain_and_remove(workspace):
    workspace.add(responses.PATCH, f"{POOLS}/warm", json=_pool())
    workspace.add(responses.DELETE, f"{POOLS}/warm", json={})

    assert invoke("update", "-n", "warm", "--pool-max", "20").exit_code == 0
    assert invoke("drain", "-n", "warm", "-y").exit_code == 0
    assert invoke("remove", "-n", "warm", "-y").exit_code == 0

    assert _body(workspace.calls[0]) == {"spec": {"pool_max": 20}}
    assert _body(workspace.calls[1]) == {"spec": {"desired": "Draining"}}
    assert workspace.calls[2].request.method == "DELETE"


def test_update_needs_a_change():
    result = invoke("update", "-n", "warm")
    assert result.exit_code != 0
    assert "Nothing to update" in result.output


def test_sandboxes_shows_orphans(workspace):
    workspace.add(
        responses.GET,
        f"{POOLS}/warm/sandboxes",
        json={
            "items": [{"id": "sb-1", "run": "old", "orphaned": True, "mode": "pool"}],
            "counts": {"Running": 1},
            "total": 1,
            "page": 1,
            "page_size": 100,
        },
    )

    result = invoke("sandboxes", "-n", "warm")

    assert result.exit_code == 0, result.output
    assert "old (deleted)" in result.stdout
