# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""``lep sandbox`` sandbox commands against a mocked lifecycle API."""

import json
import os
import tempfile
from urllib.parse import parse_qs, urlparse

os.environ.setdefault("LEPTON_CACHE_DIR", tempfile.mkdtemp())

import pytest
import responses
from click.testing import CliRunner

from leptonai.api.v2.client import APIClient
from leptonai.api.v2.sandbox import SANDBOX_API_KEY_HEADER
from leptonai.cli import lep
from leptonai.cli.sandbox_common import RUN_TOKEN_ENV

BASE = "https://gw.example/api/v2/workspaces/ws1"
URL = f"{BASE}/sandbox/v1"
TOKEN = "tok-AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"


@pytest.fixture(autouse=True)
def api(monkeypatch):
    client = APIClient(workspace_id="ws1", auth_token="tok", url=BASE)
    monkeypatch.setattr("leptonai.cli.sandbox.get_client", lambda: client)
    monkeypatch.setattr("leptonai.cli.cli.check_lepton_version", lambda: None)
    monkeypatch.delenv(RUN_TOKEN_ENV, raising=False)
    monkeypatch.setattr("leptonai.api.v2.sandbox.time.sleep", lambda s: None)
    with responses.RequestsMock() as mock:
        yield mock


def _run_token(api):
    api.add(
        responses.GET,
        f"{BASE}/agent-sandbox-runs/rl-42",
        json={
            "metadata": {"name": "rl-42"},
            "spec": {"api_tokens": [{"value": TOKEN}]},
        },
    )


def _sandbox(sandbox_id="sb-1", state="Running"):
    return {
        "id": sandbox_id,
        "image": {"uri": "python:3.12-slim"},
        "metadata": {"team": "rl"},
        "status": {"state": state},
        "createdAt": "2026-12-01T07:59:00Z",
        "expiresAt": "2026-12-01T09:00:00Z",
    }


def invoke(*args, input=None, env=None):
    return CliRunner().invoke(lep, ["sandbox", *args], input=input, env=env)


def _body(call):
    return json.loads(call.request.body)


def test_create_on_demand_with_the_run_token(api):
    _run_token(api)
    api.add(
        responses.POST,
        f"{URL}/lepton/sandboxes",
        json={
            "id": "sb-1",
            "state": "Running",
            "resource_shape": "cpu.small",
            "expires_at": 1700003600000,
        },
        status=201,
    )

    result = invoke(
        "create",
        "-r",
        "rl-42",
        "-rs",
        "cpu.small",
        "--container-image",
        "python:3.12-slim",
        "--command",
        "sleep infinity",
        "-e",
        "A=1",
        "--lifetime",
        "30m",
        "-l",
        "team=rl",
        "--read-only-mount",
        "/d:/mnt/d:node-nfs:vol",
        "-ni",
        "node-1",
        "-qp",
        "high",
        "--request-id",
        "r-1",
    )

    assert result.exit_code == 0, result.output
    call = api.calls[1]
    assert call.request.headers[SANDBOX_API_KEY_HEADER] == TOKEN
    body = _body(call)
    assert body == {
        "request_id": "r-1",
        "resource_shape": "cpu.small",
        "image": {"uri": "python:3.12-slim"},
        "entrypoint": ["sleep", "infinity"],
        "env": {"A": "1"},
        "timeout": 1800,
        "metadata": {"team": "rl"},
        "mounts": [{
            "path": "/d",
            "from": "node-nfs:vol",
            "mount_path": "/mnt/d",
            "read_only": True,
        }],
        "queue_config": {"priority_class": "high-7000"},
        "affinity": {"allowed_nodes_in_node_group": ["node-1"]},
    }
    assert "Sandbox sb-1 created" in result.stdout
    assert TOKEN not in result.output


def test_create_from_a_pool_with_the_token_from_stdin(api):
    api.add(
        responses.POST,
        f"{URL}/lepton/sandboxes",
        json={"id": "sb-1", "state": "Running", "pool": "warm"},
        status=200,
    )

    result = invoke(
        "create", "--pool", "warm", "--token-stdin", "-o", "json", input=TOKEN
    )

    assert result.exit_code == 0, result.output
    assert api.calls[0].request.headers[SANDBOX_API_KEY_HEADER] == TOKEN
    assert json.loads(result.stdout)["joined"] is True


def test_create_with_a_network_policy_file(api, tmp_path):
    policy = tmp_path / "policy.json"
    policy.write_text(
        json.dumps({
            "defaultAction": "deny",
            "egress": [{"action": "allow", "target": "pypi.org"}],
        })
    )
    api.add(responses.POST, f"{URL}/lepton/sandboxes", json={"id": "sb-1"}, status=201)

    result = invoke(
        "create", "-rs", "s", "--container-image", "i", "--network-policy-file",
        str(policy), env={RUN_TOKEN_ENV: TOKEN},
    )  # fmt: skip

    assert result.exit_code == 0, result.output
    assert _body(api.calls[0])["network_policy"] == {
        "defaultAction": "deny",
        "egress": [{"action": "allow", "target": "pypi.org"}],
    }


def test_commands_need_a_token():
    result = invoke("list")
    assert result.exit_code != 0
    assert RUN_TOKEN_ENV in result.output


def test_lifecycle_errors_are_one_line(api):
    api.add(
        responses.POST,
        f"{URL}/lepton/sandboxes",
        json={"code": "ResourceExhausted", "message": "run is at capacity"},
        status=429,
        headers={"X-Lepton-Reason": "MAX_CONCURRENT", "Retry-After": "1"},
    )

    result = invoke(
        "create", "-rs", "s", "--container-image", "i", env={RUN_TOKEN_ENV: TOKEN}
    )

    assert result.exit_code == 1
    assert (
        "429 ResourceExhausted: run is at capacity (reason MAX_CONCURRENT)"
        in result.output
    )
    assert "Retry after 1s" in result.output
    assert "Traceback" not in result.output


def test_list_filters_and_prints(api):
    api.add(
        responses.GET,
        f"{URL}/sandboxes",
        json={"items": [_sandbox()], "pagination": {"hasNextPage": False}},
    )

    result = invoke(
        "list", "-s", "Running", "-l", "team=rl", env={RUN_TOKEN_ENV: TOKEN}
    )

    assert result.exit_code == 0, result.output
    query = parse_qs(urlparse(api.calls[0].request.url).query)
    assert query["state"] == ["Running"] and query["metadata"] == ["team=rl"]
    assert "sb-1" in result.stdout and "team=rl" in result.stdout


def test_get_prints_json(api):
    api.add(responses.GET, f"{URL}/sandboxes/sb-1", json=_sandbox())

    result = invoke("get", "--id", "sb-1", env={RUN_TOKEN_ENV: TOKEN})

    assert json.loads(result.stdout)["status"]["state"] == "Running"


def test_endpoint_hides_headers_unless_asked(api):
    api.add(
        responses.GET,
        f"{URL}/sandboxes/sb-1/endpoints/44772",
        json={
            "endpoint": "exec.example",
            "headers": {"OpenSandbox-Secure-Access": "secret"},
        },
    )

    plain = invoke("endpoint", "--id", "sb-1", env={RUN_TOKEN_ENV: TOKEN})
    shown = invoke(
        "endpoint", "--id", "sb-1", "--show-headers", env={RUN_TOKEN_ENV: TOKEN}
    )

    assert plain.stdout == "https://exec.example\n"
    assert "secret" not in plain.output
    assert json.loads(shown.stdout)["headers"] == {
        "OpenSandbox-Secure-Access": "secret"
    }


def test_renew_label_and_remove(api):
    api.add(
        responses.POST,
        f"{URL}/sandboxes/sb-1/renew-expiration",
        json={"expiresAt": "2026-12-01T10:00:00Z"},
    )
    api.add(responses.PATCH, f"{URL}/sandboxes/sb-1/metadata", json=_sandbox())
    api.add(responses.DELETE, f"{URL}/sandboxes/sb-1", status=204)
    env = {RUN_TOKEN_ENV: TOKEN}

    renewed = invoke(
        "renew", "--id", "sb-1", "--expires-at", "2026-12-01T10:00:00Z", env=env
    )
    labeled = invoke(
        "label", "--id", "sb-1", "-l", "team=eval", "--unset", "old", env=env
    )
    removed = invoke("remove", "--id", "sb-1", "-y", env=env)

    assert renewed.exit_code == 0, renewed.output
    assert labeled.exit_code == 0, labeled.output
    assert removed.exit_code == 0, removed.output
    assert _body(api.calls[0]) == {"expiresAt": "2026-12-01T10:00:00Z"}
    assert _body(api.calls[1]) == {"team": "eval", "old": None}
    assert api.calls[2].request.method == "DELETE"


POLICY_URL = f"{URL}/sandboxes/sb-1/networkpolicy"


def test_network_get_prints_rules(api):
    api.add(
        responses.GET,
        POLICY_URL,
        json={
            "status": "ok",
            "mode": "enforcing",
            "policy": {
                "defaultAction": "deny",
                "egress": [
                    {"action": "allow", "target": "pypi.org"},
                    {"action": "deny", "target": "", "ports": [22, 23]},
                ],
            },
        },
    )

    result = invoke("network", "get", "--id", "sb-1", env={RUN_TOKEN_ENV: TOKEN})

    assert result.exit_code == 0, result.output
    assert "Mode enforcing, default deny" in result.stdout
    assert "pypi.org" in result.stdout and "22,23" in result.stdout


def test_network_set_add_and_remove(api, tmp_path):
    policy = tmp_path / "p.json"
    policy.write_text(
        json.dumps({
            "defaultAction": "allow",
            "egress": [{"action": "deny", "target": "1.2.3.4"}],
        })
    )
    for method in (responses.PUT, responses.PUT, responses.PATCH, responses.DELETE):
        api.add(method, POLICY_URL, json={"status": "ok", "mode": "enforcing"})
    env = {RUN_TOKEN_ENV: TOKEN}

    from_file = invoke("network", "set", "--id", "sb-1", "--file", str(policy), env=env)
    deny_all = invoke(
        "network", "set", "--id", "sb-1", "--default-action", "deny", env=env
    )
    added = invoke(
        "network", "add", "--id", "sb-1", "--action", "allow", "--target",
        "10.0.0.0/8", "--ports", "443,8443", env=env,
    )  # fmt: skip
    removed = invoke(
        "network", "remove", "--id", "sb-1", "--target", "pypi.org", "--port-only",
        env=env,
    )  # fmt: skip

    for result in (from_file, deny_all, added, removed):
        assert result.exit_code == 0, result.output
    assert _body(api.calls[0]) == {
        "defaultAction": "allow",
        "egress": [{"action": "deny", "target": "1.2.3.4"}],
    }
    assert _body(api.calls[1]) == {"defaultAction": "deny", "egress": []}
    assert _body(api.calls[2]) == [
        {"action": "allow", "target": "10.0.0.0/8", "ports": [443, 8443]}
    ]
    assert _body(api.calls[3]) == ["pypi.org", ""]


def test_network_add_needs_a_target_or_ports():
    result = invoke(
        "network",
        "add",
        "--id",
        "sb-1",
        "--action",
        "allow",
        env={RUN_TOKEN_ENV: TOKEN},
    )
    assert result.exit_code != 0
    assert "--target, --ports or both" in result.output


def test_logs_print_the_content_and_warn_on_stderr(api):
    api.add(
        responses.GET,
        f"{URL}/sandboxes/sb-1/diagnostics/logs",
        json={
            "content": "line 1\nline 2\n",
            "truncated": True,
            "warnings": ["kubelet unavailable"],
        },
    )

    result = invoke("logs", "--id", "sb-1", env={RUN_TOKEN_ENV: TOKEN})

    assert result.exit_code == 0, result.output
    assert result.stdout == "line 1\nline 2\n"
    assert "kubelet unavailable" in result.stderr
    assert "cut to its size limit" in result.stderr


def test_events_and_context(api):
    api.add(
        responses.GET,
        f"{URL}/sandboxes/sb-1/diagnostics/events",
        json={"content": "Pulled image"},
    )
    api.add(
        responses.GET,
        f"{URL}/sandboxes/sb-1/diagnostics/context",
        json={"sandboxId": "sb-1", "backendIdentifiers": {"podName": "p"}},
    )
    env = {RUN_TOKEN_ENV: TOKEN}

    events = invoke("events", "--id", "sb-1", "--scope", "runtime", env=env)
    context = invoke("context", "--id", "sb-1", env=env)

    assert events.stdout == "Pulled image\n"
    assert parse_qs(urlparse(api.calls[0].request.url).query) == {"scope": ["runtime"]}
    assert json.loads(context.stdout)["backendIdentifiers"] == {"podName": "p"}
