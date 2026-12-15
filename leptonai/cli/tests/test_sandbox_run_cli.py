# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""``lep sandbox run`` against a mocked workspace API."""

import json
import os
import tempfile
import time
from urllib.parse import parse_qs, urlparse

os.environ.setdefault("LEPTON_CACHE_DIR", tempfile.mkdtemp())

import pytest
import responses
from click.testing import CliRunner

from leptonai.api.v2.client import APIClient
from leptonai.api.v2.types.agent_sandbox import agent_sandbox_api_token_id
from leptonai.cli import lep

BASE = "https://gw.example/api/v2/workspaces/ws1"
RUNS = f"{BASE}/agent-sandbox-runs"
TOKEN = "tok-AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
TOKEN_ID = agent_sandbox_api_token_id(TOKEN)


@pytest.fixture(autouse=True)
def workspace(monkeypatch):
    client = APIClient(workspace_id="ws1", auth_token="tok", url=BASE)
    monkeypatch.setattr("leptonai.cli.sandbox_run.get_client", lambda: client)
    monkeypatch.setattr("leptonai.cli.sandbox_run.resolve_node_group", lambda t: t)
    monkeypatch.setattr("leptonai.cli.cli.check_lepton_version", lambda: None)
    with responses.RequestsMock() as mock:
        yield mock


def _run(name="rl-42", tokens=(TOKEN,), state="Active", labels=None, deadline=None):
    return {
        "metadata": {
            "name": name,
            "id": name,
            "created_by": "me",
            "resource_version": "3",
        },
        "spec": {
            "source": {"system": "lep", "id": name},
            "dedicated_node_group": "dng-1",
            "resource_classes": [{"resource_shape": "cpu.small"}],
            "max_concurrent": 10,
            "deadline": deadline or 1800000000000,
            "api_tokens": [{"value": t} for t in tokens],
            "labels": labels or {},
            "desired": "Active",
        },
        "status": {"state": state, "counts": {"live": 2}, "conditions": []},
    }


def invoke(*args, input=None):
    result = CliRunner().invoke(lep, ["sandbox", "run", *args], input=input)
    return result


def _body(call):
    return json.loads(call.request.body)


def test_create_builds_the_run(workspace):
    workspace.add(responses.POST, RUNS, json=_run(), status=201)

    result = invoke(
        "create",
        "-n",
        "rl-42",
        "-ng",
        "dng-1",
        "-rs",
        "cpu.small,gpu.1xh100",
        "--max-concurrent",
        "10",
        "--max-on-demand",
        "4",
        "--lifetime",
        "2h",
        "-l",
        "team=rl",
        "--visibility",
        "private",
        "--image-pull-secrets",
        "regcred",
        "--with-reservation",
        "r-1",
        "--allow-burst-to-other-reservation",
    )

    assert result.exit_code == 0, result.output
    body = _body(workspace.calls[0])
    assert body["metadata"] == {"name": "rl-42", "visibility": "private"}
    spec = body["spec"]
    assert spec["source"] == {"system": "lep", "id": "rl-42"}
    assert spec["resource_classes"] == [
        {"resource_shape": "cpu.small"},
        {"resource_shape": "gpu.1xh100"},
    ]
    assert spec["max_on_demand"] == 4
    assert spec["labels"] == {"team": "rl"}
    assert spec["image_pull_secrets"] == ["regcred"]
    assert spec["reservation_config"] == {
        "reservation_id": "r-1",
        "allow_burst_to_other_reservations": True,
    }
    assert abs(spec["deadline"] - (time.time() + 7200) * 1000) < 10_000
    assert "api_tokens" not in spec
    assert "Run rl-42 created" in result.stdout
    assert TOKEN not in result.output


def test_create_takes_the_token_from_stdin_and_prints_json(workspace):
    workspace.add(responses.POST, RUNS, json=_run(), status=201)

    result = invoke(
        "create",
        "-n",
        "rl-42",
        "-ng",
        "dng-1",
        "-rs",
        "cpu.small",
        "--max-concurrent",
        "1",
        "--source",
        "rl-trainer/job-42",
        "--token-stdin",
        "-o",
        "json",
        input=TOKEN + "\n",
    )

    assert result.exit_code == 0, result.output
    spec = _body(workspace.calls[0])["spec"]
    assert spec["api_tokens"] == [{"value": TOKEN}]
    assert spec["source"] == {"system": "rl-trainer", "id": "job-42"}
    printed = json.loads(result.stdout)
    assert printed["spec"]["api_tokens"] == [{"id": TOKEN_ID, "value": "***"}]


def test_create_rejects_burst_without_reservation():
    result = invoke(
        "create", "-n", "x", "-ng", "g", "-rs", "s", "--max-concurrent", "1",
        "--allow-burst-to-other-reservation",
    )  # fmt: skip
    assert result.exit_code != 0
    assert "needs --with-reservation" in result.output


def test_create_rejects_a_lifetime_over_30_days():
    result = invoke(
        "create", "-n", "x", "-ng", "g", "-rs", "s", "--max-concurrent", "1",
        "--lifetime", "31d",
    )  # fmt: skip
    assert result.exit_code != 0
    assert "at most 30d" in result.output


def test_list_filters_and_prints_json(workspace):
    workspace.add(
        responses.GET,
        RUNS,
        json=[
            _run("a", labels={"team": "rl"}),
            _run("b", state="Closed"),
            _run("ab", labels={"team": "eval"}),
        ],
    )

    result = invoke("list", "-q", "a", "-s", "active", "-l", "team=rl", "-o", "json")

    assert result.exit_code == 0, result.output
    assert [r["metadata"]["name"] for r in json.loads(result.stdout)] == ["a"]


def test_list_prints_a_table(workspace):
    workspace.add(responses.GET, RUNS, json=[_run("a")])

    result = invoke("list")

    assert result.exit_code == 0, result.output
    assert "2/10" in result.stdout
    assert "dng-1" in result.stdout


def test_get_masks_tokens_unless_asked(workspace):
    workspace.add(responses.GET, f"{RUNS}/rl-42", json=_run())

    masked = invoke("get", "-n", "rl-42")
    shown = invoke("get", "-n", "rl-42", "--show-tokens")

    assert TOKEN not in masked.stdout
    assert json.loads(masked.stdout)["spec"]["api_tokens"][0]["id"] == TOKEN_ID
    assert json.loads(shown.stdout)["spec"]["api_tokens"] == [{"value": TOKEN}]


def test_update_extends_the_deadline_and_merges_labels(workspace):
    current = _run(labels={"a": "1", "b": "2"}, deadline=1800000000000)
    workspace.add(responses.GET, f"{RUNS}/rl-42", json=current)
    workspace.add(responses.PATCH, f"{RUNS}/rl-42", json=current)

    result = invoke(
        "update", "-n", "rl-42", "--extend", "1h", "-l", "c=3", "--unset-label", "a"
    )

    assert result.exit_code == 0, result.output
    patch = [c for c in workspace.calls if c.request.method == "PATCH"][0]
    assert _body(patch) == {
        "spec": {"deadline": 1800000000000 + 3600_000, "labels": {"b": "2", "c": "3"}}
    }
    assert "If-Match" not in patch.request.headers


def test_update_needs_a_change():
    result = invoke("update", "-n", "rl-42")
    assert result.exit_code != 0
    assert "Nothing to update" in result.output


def test_close_needs_yes_without_a_terminal():
    result = invoke("close", "-n", "rl-42")
    assert result.exit_code != 0
    assert "--yes" in result.output


def test_close_and_remove(workspace):
    workspace.add(responses.PATCH, f"{RUNS}/rl-42", json=_run(state="Closing"))
    workspace.add(responses.DELETE, f"{RUNS}/rl-42", json={})

    closed = invoke("close", "-n", "rl-42", "-y")
    removed = invoke("remove", "-n", "rl-42", "-y")

    assert closed.exit_code == 0, closed.output
    assert removed.exit_code == 0, removed.output
    assert _body(workspace.calls[0]) == {"spec": {"desired": "Closed"}}
    assert workspace.calls[1].request.method == "DELETE"


def test_token_show_prints_only_the_value(workspace):
    workspace.add(responses.GET, f"{RUNS}/rl-42", json=_run())

    result = invoke("token", "show", "-n", "rl-42")

    assert result.exit_code == 0, result.output
    assert result.stdout == TOKEN + "\n"


def test_token_show_of_a_masked_run_fails(workspace):
    workspace.add(responses.GET, f"{RUNS}/rl-42", json=_run(tokens=["***"]))

    result = invoke("token", "show", "-n", "rl-42")

    assert result.exit_code != 0
    assert "masked" in result.output


def test_token_add_prints_the_generated_token(workspace):
    workspace.add(responses.POST, f"{RUNS}/rl-42/api-tokens", json=_run())

    result = invoke("token", "add", "-n", "rl-42")

    assert result.exit_code == 0, result.output
    sent = _body(workspace.calls[0])["api_token"]
    assert result.stdout == sent + "\n"


def test_token_remove_by_id(workspace):
    workspace.add(
        responses.GET,
        f"{RUNS}/rl-42",
        json=_run(tokens=[TOKEN, "x" * 20 + "AbCdEfGhIjKlMn"]),
    )
    workspace.add(responses.DELETE, f"{RUNS}/rl-42/api-tokens/{TOKEN_ID}", json=_run())

    result = invoke("token", "remove", "-n", "rl-42", "--id", TOKEN_ID, "-y")

    assert result.exit_code == 0, result.output
    assert workspace.calls[1].request.url.endswith(f"/api-tokens/{TOKEN_ID}")


def test_token_remove_of_an_unknown_id_fails(workspace):
    workspace.add(responses.GET, f"{RUNS}/rl-42", json=_run())

    result = invoke("token", "remove", "-n", "rl-42", "--id", "0" * 16, "-y")

    assert result.exit_code != 0
    assert "has no token" in result.output


def test_token_list_shows_ids(workspace):
    workspace.add(responses.GET, f"{RUNS}/rl-42", json=_run())

    result = invoke("token", "list", "-n", "rl-42", "-o", "json")

    assert json.loads(result.stdout) == [{"id": TOKEN_ID, "masked": False}]


def test_priorities(workspace):
    workspace.add(
        responses.GET,
        f"{RUNS}/rl-42/available-priorities",
        json={"default": "", "items": [{"name": "high-7000", "value": 7000}]},
    )

    result = invoke("priorities", "-n", "rl-42")

    assert result.exit_code == 0, result.output
    assert "high-7000" in result.stdout
    assert "no default" in result.stderr


def test_sandboxes_passes_filters(workspace):
    workspace.add(
        responses.GET,
        f"{RUNS}/rl-42/sandboxes",
        json={
            "items": [{"id": "sb-1", "state": "Running", "mode": "pool"}],
            "counts": {"Running": 1},
            "total": 1,
            "page": 1,
            "page_size": 50,
        },
    )

    result = invoke("sandboxes", "-n", "rl-42", "-s", "Running", "--page-size", "50")

    assert result.exit_code == 0, result.output
    query = parse_qs(urlparse(workspace.calls[0].request.url).query)
    assert query == {"state": ["Running"], "page_size": ["50"]}
    assert "sb-1" in result.stdout


def test_audit_since(workspace):
    workspace.add(
        responses.GET,
        f"{RUNS}/rl-42/audit",
        json={
            "run": "rl-42",
            "start": 1,
            "end": 2,
            "entries": [{
                "timestamp": 1,
                "type": "lifecycle",
                "action": "create",
                "sandbox_id": "sb-1",
            }],
        },
    )

    result = invoke("audit", "-n", "rl-42", "--since", "2h")

    assert result.exit_code == 0, result.output
    start = int(parse_qs(urlparse(workspace.calls[0].request.url).query)["start"][0])
    assert abs(start - (time.time() - 7200) * 1000) < 10_000
    assert "create sb-1" in result.stdout
