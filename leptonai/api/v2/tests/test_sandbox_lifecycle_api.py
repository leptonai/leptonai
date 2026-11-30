# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""HTTP contract of SandboxLifecycleAPI."""

import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

os.environ.setdefault("LEPTON_CACHE_DIR", tempfile.mkdtemp())

import pytest
import requests
import responses

from leptonai.api.v2 import sandbox as sandbox_module
from leptonai.api.v2.client import APIClient
from leptonai.api.v2.sandbox import (
    SANDBOX_API_KEY_HEADER,
    SandboxAPIError,
    SandboxCreateTimeout,
    SandboxLifecycleAPI,
    lifecycle_url,
)
from leptonai.api.v2.types.affinity import LeptonResourceAffinity
from leptonai.api.v2.types.deployment import Mount, QueueConfig
from leptonai.api.v2.types.sandbox import SandboxNetworkPolicy, SandboxNetworkRule

BASE = "https://gw.example/api/v2/workspaces/ws1"
URL = f"{BASE}/sandbox/v1"
TOKEN = "tok-AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
NATIVE = f"{URL}/lepton/sandboxes"


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(sandbox_module.time, "sleep", lambda s: None)


def _api():
    return SandboxLifecycleAPI(URL, TOKEN)


def _created(**fields):
    body = {
        "id": "sb-1",
        "state": "Running",
        "resource_shape": "cpu.small",
        "pool": "",
        "request_id": "r-1",
        "metadata": {},
        "created_at": 1700000000000,
        "expires_at": 1700003600000,
    }
    body.update(fields)
    return body


def _sandbox(sandbox_id="sb-1", state="Running"):
    return {
        "id": sandbox_id,
        "image": {"uri": "python:3.12-slim"},
        "entrypoint": ["sleep", "infinity"],
        "metadata": {"lepton.ai/request-id": "r-1", "team": "rl"},
        "status": {
            "state": state,
            "reason": "RUNNING",
            "lastTransitionAt": "2026-12-01T08:00:00Z",
        },
        "createdAt": "2026-12-01T07:59:00Z",
        "expiresAt": "2026-12-01T09:00:00Z",
        "mounts": [{
            "from": "node-nfs:v",
            "path": "/d",
            "mountPath": "/mnt/d",
            "readOnly": True,
        }],
    }


def _body(call):
    return json.loads(call.request.body)


@responses.activate
def test_create_on_demand_sends_the_native_body():
    responses.add(
        responses.POST,
        NATIVE,
        json=_created(
            mounts=[{
                "from": "node-nfs:v",
                "path": "/d",
                "mount_path": "/mnt/d",
                "read_only": True,
            }]
        ),
        status=201,
    )

    created = _api().create(
        image="python:3.12-slim",
        resource_shape="cpu.small",
        entrypoint=["sleep", "infinity"],
        env={"A": "1"},
        timeout=timedelta(minutes=30),
        metadata={"team": "rl"},
        mounts=[
            Mount(
                path="/d", mount_path="/mnt/d", read_only=True, **{"from": "node-nfs:v"}
            )
        ],
        queue_config=QueueConfig(priority_class="high-7000"),
        affinity=LeptonResourceAffinity(allowed_nodes_in_node_group=["n1"]),
        network_policy=SandboxNetworkPolicy(
            default_action="deny",
            egress=[SandboxNetworkRule(action="allow", target="pypi.org")],
        ),
        request_id="r-1",
    )

    call = responses.calls[0]
    assert call.request.headers[SANDBOX_API_KEY_HEADER] == TOKEN
    assert "Authorization" not in call.request.headers
    assert _body(call) == {
        "request_id": "r-1",
        "resource_shape": "cpu.small",
        "image": {"uri": "python:3.12-slim"},
        "entrypoint": ["sleep", "infinity"],
        "env": {"A": "1"},
        "timeout": 1800,
        "metadata": {"team": "rl"},
        "mounts": [{
            "path": "/d",
            "from": "node-nfs:v",
            "mount_path": "/mnt/d",
            "read_only": True,
        }],
        "queue_config": {"priority_class": "high-7000"},
        "affinity": {"allowed_nodes_in_node_group": ["n1"]},
        "network_policy": {
            "defaultAction": "deny",
            "egress": [{"action": "allow", "target": "pypi.org"}],
        },
    }
    assert created.id == "sb-1"
    assert created.joined is False
    assert created.mounts[0].read_only is True


@responses.activate
def test_create_from_a_pool_and_a_generated_request_id():
    responses.add(responses.POST, NATIVE, json=_created(pool="warm"), status=200)

    created = _api().create(pool="warm")

    body = _body(responses.calls[0])
    assert body["pool"] == "warm"
    assert set(body) == {"pool", "request_id"}
    assert len(body["request_id"]) == 36
    assert created.joined is True


def test_create_refuses_inconsistent_arguments():
    api = _api()
    with pytest.raises(ValueError, match="image and resource_shape"):
        api.create(image="python:3.12-slim")
    with pytest.raises(ValueError, match="from its pool"):
        api.create(pool="warm", image="python:3.12-slim")
    with pytest.raises(ValueError, match="60 seconds"):
        api.create(image="i", resource_shape="s", timeout=30)


@responses.activate
def test_create_resends_while_starting_and_joins():
    starting = {
        "json": {"code": "RequestTimeout", "message": "sandbox is still starting"},
        "status": 504,
        "headers": {"X-Lepton-Reason": "STARTING", "X-Lepton-Sandbox-ID": "sb-1"},
    }
    responses.add(responses.POST, NATIVE, **starting)
    responses.add(responses.POST, NATIVE, **starting)
    responses.add(responses.POST, NATIVE, json=_created(), status=200)

    created = _api().create(image="i", resource_shape="s", request_id="r-1")

    assert len(responses.calls) == 3
    assert {_body(c)["request_id"] for c in responses.calls} == {"r-1"}
    assert created.id == "sb-1" and created.joined


@responses.activate
def test_create_gives_up_after_create_timeout(monkeypatch):
    responses.add(
        responses.POST,
        NATIVE,
        json={"code": "RequestTimeout", "message": "starting"},
        status=504,
        headers={"X-Lepton-Reason": "STARTING", "X-Lepton-Sandbox-ID": "sb-9"},
    )

    with pytest.raises(SandboxCreateTimeout) as error:
        _api().create(image="i", resource_shape="s", request_id="r-9", create_timeout=0)

    assert error.value.sandbox_id == "sb-9"
    assert error.value.request_id == "r-9"
    assert isinstance(error.value, TimeoutError)


@responses.activate
def test_create_resends_after_a_lost_connection():
    responses.add(responses.POST, NATIVE, body=requests.ConnectionError("reset"))
    responses.add(responses.POST, NATIVE, json=_created(), status=200)

    created = _api().create(image="i", resource_shape="s", request_id="r-1")

    assert created.joined
    assert len(responses.calls) == 2


@responses.activate
def test_a_504_without_starting_is_an_error():
    responses.add(
        responses.POST,
        NATIVE,
        json={"code": "RequestTimeout", "message": "readiness timed out"},
        status=504,
        headers={"X-Lepton-Reason": "POD_READY_TIMEOUT"},
    )
    with pytest.raises(SandboxAPIError) as error:
        _api().create(image="i", resource_shape="s")
    assert error.value.reason == "POD_READY_TIMEOUT"
    assert len(responses.calls) == 1


@responses.activate
def test_capacity_errors_carry_the_reason_and_retry_after():
    responses.add(
        responses.POST,
        NATIVE,
        json={"code": "ResourceExhausted", "message": "no warm sandbox"},
        status=429,
        headers={"X-Lepton-Reason": "POOL_CAPACITY_EXHAUSTED", "Retry-After": "30"},
    )
    with pytest.raises(SandboxAPIError) as error:
        _api().create(pool="warm")
    assert error.value.status_code == 429
    assert error.value.reason == "POOL_CAPACITY_EXHAUSTED"
    assert error.value.retry_after == 30


@responses.activate
def test_schema_errors_and_bad_tokens_read_well():
    responses.add(
        responses.GET,
        f"{URL}/sandboxes",
        json={
            "detail": [{"type": "x", "loc": ["query", "pageSize"], "msg": "too big"}]
        },
        status=422,
    )
    responses.add(
        responses.GET,
        f"{URL}/sandboxes/sb-1",
        json={"code": "INVALID_API_KEY", "message": "Invalid API key"},
        status=401,
    )
    with pytest.raises(SandboxAPIError) as schema:
        _api().list(page_size=1000)
    with pytest.raises(SandboxAPIError) as auth:
        _api().get("sb-1")
    assert schema.value.code == "VALIDATION_ERROR"
    assert "query.pageSize: too big" in str(schema.value)
    assert "was removed" in str(auth.value)


@responses.activate
def test_get_parses_the_sandbox():
    responses.add(responses.GET, f"{URL}/sandboxes/sb-1", json=_sandbox())

    box = _api().get("sb-1")

    assert box.state == "Running"
    assert box.expires_at == datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
    assert box.mounts[0].mount_path == "/mnt/d"
    assert box.mounts[0].read_only is True


@responses.activate
def test_list_sends_filters_and_list_all_reads_every_page():
    page = {
        "items": [_sandbox("a")],
        "pagination": {
            "page": 1,
            "pageSize": 200,
            "totalItems": 2,
            "totalPages": 2,
            "hasNextPage": True,
        },
    }
    last = {
        "items": [_sandbox("b")],
        "pagination": {
            "page": 2,
            "pageSize": 200,
            "totalItems": 2,
            "totalPages": 2,
            "hasNextPage": False,
        },
    }
    responses.add(responses.GET, f"{URL}/sandboxes", json=page)
    responses.add(responses.GET, f"{URL}/sandboxes", json=last)

    boxes = _api().list_all(states=["Running"], metadata={"team": "rl", "k": "a b"})

    assert [b.id for b in boxes] == ["a", "b"]
    first = parse_qs(urlparse(responses.calls[0].request.url).query)
    assert first == {
        "state": ["Running"],
        "metadata": ["team=rl&k=a+b"],
        "page": ["1"],
        "pageSize": ["200"],
    }
    assert parse_qs(urlparse(responses.calls[1].request.url).query)["page"] == ["2"]


@responses.activate
def test_delete_and_wait_for_deletion():
    responses.add(responses.DELETE, f"{URL}/sandboxes/sb-1", status=204)
    responses.add(
        responses.GET, f"{URL}/sandboxes/sb-1", json=_sandbox(state="Stopping")
    )
    responses.add(
        responses.GET,
        f"{URL}/sandboxes/sb-1",
        json={"code": "KUBERNETES::SANDBOX_NOT_FOUND", "message": "gone"},
        status=404,
    )
    api = _api()

    api.delete("sb-1")
    api.wait_for_deletion("sb-1", interval=0)

    assert len(responses.calls) == 3


@responses.activate
def test_renew_sends_utc_and_returns_the_time_set():
    responses.add(
        responses.POST,
        f"{URL}/sandboxes/sb-1/renew-expiration",
        json={"expiresAt": "2026-12-01T10:00:00Z"},
    )
    when = datetime(2026, 12, 1, 18, tzinfo=timezone(timedelta(hours=8)))

    ends = _api().renew("sb-1", when)

    assert _body(responses.calls[0]) == {"expiresAt": "2026-12-01T10:00:00Z"}
    assert ends == datetime(2026, 12, 1, 10, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match="timezone"):
        _api().renew("sb-1", datetime(2026, 12, 1))


@responses.activate
def test_update_metadata_sends_nulls_for_removal():
    responses.add(responses.PATCH, f"{URL}/sandboxes/sb-1/metadata", json=_sandbox())

    _api().update_metadata("sb-1", {"team": "eval", "old": None})

    assert _body(responses.calls[0]) == {"team": "eval", "old": None}
    with pytest.raises(ValueError):
        _api().update_metadata("sb-1", {})


@responses.activate
def test_endpoint_defaults_to_execd_and_hides_headers():
    responses.add(
        responses.GET,
        f"{URL}/sandboxes/sb-1/endpoints/44772",
        json={
            "endpoint": "exec.example",
            "headers": {"OpenSandbox-Secure-Access": "secret"},
        },
    )

    endpoint = _api().get_endpoint("sb-1")

    assert endpoint.url == "https://exec.example"
    assert endpoint.headers["OpenSandbox-Secure-Access"] == "secret"
    assert "secret" not in repr(endpoint)


@responses.activate
def test_redirects_are_not_followed():
    responses.add(
        responses.GET,
        f"{URL}/sandboxes/sb-1",
        status=302,
        headers={"Location": "https://elsewhere.example/steal"},
    )
    with pytest.raises(SandboxAPIError) as error:
        _api().get("sb-1")
    assert error.value.status_code == 302
    assert len(responses.calls) == 1


@responses.activate
def test_run_lifecycle_reads_the_token_and_url():
    run = {
        "metadata": {"name": "rl-42", "id": "rl-42"},
        "spec": {"api_tokens": [{"value": TOKEN}]},
        "status": {"state": "Active"},
    }
    responses.add(responses.GET, f"{BASE}/agent-sandbox-runs/rl-42", json=run)
    responses.add(responses.GET, f"{URL}/sandboxes/sb-1", json=_sandbox())
    client = APIClient(workspace_id="ws1", auth_token="tok", url=BASE)

    sandboxes = client.agent_sandbox_run.lifecycle("rl-42")
    sandboxes.get("sb-1")

    assert sandboxes.url == URL == lifecycle_url(BASE + "/")
    assert responses.calls[1].request.headers[SANDBOX_API_KEY_HEADER] == TOKEN
    assert TOKEN not in repr(sandboxes)


POLICY_URL = f"{URL}/sandboxes/sb-1/networkpolicy"


@responses.activate
def test_get_network_policy():
    responses.add(
        responses.GET,
        POLICY_URL,
        json={
            "status": "ok",
            "mode": "enforcing",
            "enforcementMode": "dns",
            "policy": {
                "defaultAction": "deny",
                "egress": [
                    {"action": "allow", "target": "pypi.org"},
                    {"action": "deny", "target": "", "ports": [22]},
                ],
            },
        },
    )

    result = _api().get_network_policy("sb-1")

    assert result.mode == "enforcing"
    assert result.enforcement_mode == "dns"
    assert result.policy.default_action == "deny"
    assert result.policy.egress[1].ports == [22]


@responses.activate
def test_network_policy_changes_send_the_documented_bodies():
    responses.add(responses.PUT, POLICY_URL, json={"status": "ok", "mode": "deny_all"})
    responses.add(
        responses.PATCH, POLICY_URL, json={"status": "ok", "mode": "enforcing"}
    )
    responses.add(
        responses.DELETE, POLICY_URL, json={"status": "ok", "mode": "enforcing"}
    )
    api = _api()

    api.replace_network_policy("sb-1", SandboxNetworkPolicy())
    api.add_network_rules(
        "sb-1",
        [
            SandboxNetworkRule(action="allow", target="10.0.0.0/8", ports=[443]),
            SandboxNetworkRule(action="deny", target="*.example.com"),
        ],
    )
    result = api.remove_network_rules("sb-1", ["pypi.org", ""])

    assert _body(responses.calls[0]) == {"egress": []}
    assert _body(responses.calls[1]) == [
        {"action": "allow", "target": "10.0.0.0/8", "ports": [443]},
        {"action": "deny", "target": "*.example.com"},
    ]
    assert _body(responses.calls[2]) == ["pypi.org", ""]
    assert result.policy is None


def test_network_rule_changes_need_content():
    with pytest.raises(ValueError):
        _api().add_network_rules("sb-1", [])
    with pytest.raises(ValueError):
        _api().remove_network_rules("sb-1", [])


@responses.activate
def test_diagnostics():
    responses.add(
        responses.GET,
        f"{URL}/sandboxes/sb-1/diagnostics/logs",
        json={
            "sandboxId": "sb-1",
            "kind": "logs",
            "scope": "container",
            "delivery": "inline",
            "contentType": "text/plain; charset=utf-8",
            "content": "hello\n",
            "contentLength": 6,
            "truncated": False,
        },
    )
    responses.add(
        responses.GET,
        f"{URL}/sandboxes/sb-1/diagnostics/events",
        json={
            "sandboxId": "sb-1",
            "kind": "events",
            "scope": "all",
            "content": "Pulled",
            "truncated": True,
            "warnings": ["partial"],
        },
    )
    responses.add(
        responses.GET,
        f"{URL}/sandboxes/sb-1/diagnostics/context",
        json={
            "sandboxId": "sb-1",
            "state": "Running",
            "backendType": "kubernetes",
            "backendIdentifiers": {"namespace": "ws-ws1", "podName": "p"},
        },
    )
    api = _api()

    logs = api.get_logs("sb-1", scope="container")
    events = api.get_events("sb-1")
    context = api.get_diagnostic_context("sb-1")

    assert parse_qs(urlparse(responses.calls[0].request.url).query) == {
        "scope": ["container"]
    }
    assert parse_qs(urlparse(responses.calls[1].request.url).query) == {
        "scope": ["all"]
    }
    assert logs.content == "hello\n" and logs.content_length == 6
    assert events.truncated and events.warnings == ["partial"]
    assert context.backend_identifiers["podName"] == "p"
