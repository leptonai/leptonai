# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""HTTP contract of AgentSandboxRunAPI."""

import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

os.environ.setdefault("LEPTON_CACHE_DIR", tempfile.mkdtemp())

import pytest
import responses

from leptonai.api.v2.agent_sandbox import deadline_after, to_unix_ms
from leptonai.api.v2.api_resource import ClientError
from leptonai.api.v2.client import APIClient
from leptonai.api.v2.types.agent_sandbox import (
    AgentSandboxMetadata,
    AgentSandboxResourceClass,
    AgentSandboxRunSource,
    LeptonAgentSandboxRun,
    LeptonAgentSandboxRunUserSpec,
    agent_sandbox_api_token_id,
    check_agent_sandbox_api_token,
    generate_agent_sandbox_api_token,
)

BASE = "https://gw.example/api/v2/workspaces/ws1"
RUNS = f"{BASE}/agent-sandbox-runs"
TOKEN = "tok-AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"


def _client():
    return APIClient(workspace_id="ws1", auth_token="tok", url=BASE)


def _run(name="rl-42", tokens=(TOKEN,), state="Active", resource_version="7"):
    return {
        "metadata": {
            "name": name,
            "id": name,
            "created_at": 1700000000000,
            "created_by": "me@example.com",
            "owner": "me@example.com",
            "last_modified_by": "",
            "last_modified_at": 0,
            "visibility": "public",
            "resource_version": resource_version,
        },
        "spec": {
            "source": {"system": "rl-trainer", "id": "job-42"},
            "dedicated_node_group": "dng-1",
            "resource_classes": [{"resource_shape": "cpu.small"}],
            "max_concurrent": 10,
            "max_on_demand": 10,
            "deadline": 1800000000000,
            "api_tokens": [{"value": t} for t in tokens],
            "labels": {"team": "rl"},
            "desired": "Active",
        },
        "status": {
            "resource_classes": [{
                "resource_shape": "cpu.small",
                "requests": {"cpu": "1"},
                "limits": {"cpu": "1", "memory": "2Gi"},
                "gpu_count": 0,
                "gpu_type": "",
            }],
            "observed_generation": 1,
            "state": state,
            "counts": {"live": 3},
            "conditions": [],
        },
    }


def _body(call):
    return json.loads(call.request.body)


def _new_run(**spec):
    values = dict(
        source=AgentSandboxRunSource(system="rl-trainer", id="job-42"),
        dedicated_node_group="dng-1",
        resource_classes=[AgentSandboxResourceClass(resource_shape="cpu.small")],
        max_concurrent=10,
        deadline=1800000000000,
    )
    values.update(spec)
    return LeptonAgentSandboxRun(
        metadata=AgentSandboxMetadata(name="rl-42"),
        spec=LeptonAgentSandboxRunUserSpec(**values),
    )


@responses.activate
def test_create_sends_only_set_fields():
    responses.add(responses.POST, RUNS, json=_run(), status=201)

    run = _client().agent_sandbox_run.create(_new_run())

    assert _body(responses.calls[0]) == {
        "metadata": {"name": "rl-42"},
        "spec": {
            "source": {"system": "rl-trainer", "id": "job-42"},
            "dedicated_node_group": "dng-1",
            "resource_classes": [{"resource_shape": "cpu.small"}],
            "max_concurrent": 10,
            "deadline": 1800000000000,
        },
    }
    assert run.metadata.resource_version == "7"
    assert run.status.counts.live == 3


@responses.activate
def test_create_sends_visibility_tokens_and_reservation():
    responses.add(responses.POST, RUNS, json=_run(), status=201)
    run = _new_run(api_tokens=[TOKEN], reservation_config={"reservation_id": "r-1"})
    run.metadata.visibility = "private"

    _client().agent_sandbox_run.create(run)

    body = _body(responses.calls[0])
    assert body["metadata"] == {"name": "rl-42", "visibility": "private"}
    assert body["spec"]["api_tokens"] == [{"value": TOKEN}]
    assert body["spec"]["reservation_config"] == {"reservation_id": "r-1"}


def test_create_refuses_a_weak_token_before_sending():
    with pytest.raises(ValueError, match="distinct"):
        _client().agent_sandbox_run.create(_new_run(api_tokens=["a" * 40]))


@responses.activate
def test_list_and_get_parse_runs():
    responses.add(responses.GET, RUNS, json=[_run("a"), _run("b", tokens=["***"])])
    responses.add(responses.GET, f"{RUNS}/a", json=_run("a"))

    runs = _client().agent_sandbox_run.list_all()
    run = _client().agent_sandbox_run.get("a")

    assert [r.metadata.name for r in runs] == ["a", "b"]
    assert runs[1].spec.api_tokens[0].masked
    assert runs[1].spec.api_tokens[0].token_id is None
    assert run.spec.api_tokens[0].token_id == agent_sandbox_api_token_id(TOKEN)
    assert TOKEN not in repr(run.spec.api_tokens)


@responses.activate
def test_unknown_server_fields_and_states_are_tolerated():
    data = _run(state="SomethingNew")
    data["status"]["new_field"] = {"x": 1}
    responses.add(responses.GET, f"{RUNS}/a", json=data)

    assert _client().agent_sandbox_run.get("a").status.state == "SomethingNew"


@responses.activate
def test_update_sends_only_given_fields_without_if_match():
    responses.add(responses.PATCH, f"{RUNS}/rl-42", json=_run())

    _client().agent_sandbox_run.update(
        "rl-42", max_concurrent=5, max_on_demand=2, labels={"a": "b"}
    )

    call = responses.calls[0]
    assert _body(call) == {
        "spec": {"max_concurrent": 5, "max_on_demand": 2, "labels": {"a": "b"}}
    }
    assert "If-Match" not in call.request.headers


@responses.activate
def test_update_converts_deadline_and_desired():
    responses.add(responses.PATCH, f"{RUNS}/rl-42", json=_run())
    when = datetime(2026, 12, 31, tzinfo=timezone.utc)

    _client().agent_sandbox_run.update("rl-42", deadline=when, desired="Draining")

    assert _body(responses.calls[0]) == {
        "spec": {"deadline": int(when.timestamp() * 1000), "desired": "Draining"}
    }


def test_update_rejects_nothing_and_bad_values():
    api = _client().agent_sandbox_run
    with pytest.raises(ValueError, match="Nothing"):
        api.update("rl-42")
    with pytest.raises(ValueError):
        api.update("rl-42", desired="Open")
    with pytest.raises(ValueError, match="masked"):
        api.update("rl-42", api_tokens=["***"], resource_version="1")
    with pytest.raises(TypeError):
        api.update("rl-42", api_tokens=TOKEN, resource_version="1")
    with pytest.raises(ValueError, match="timezone"):
        api.update("rl-42", deadline=datetime(2026, 12, 31))


@responses.activate
def test_replacing_tokens_sends_if_match_of_the_given_run():
    responses.add(responses.PATCH, f"{RUNS}/rl-42", json=_run())
    run = LeptonAgentSandboxRun(**_run(resource_version="41"))

    _client().agent_sandbox_run.update(run, api_tokens=[TOKEN])

    assert len(responses.calls) == 1
    call = responses.calls[0]
    assert call.request.headers["If-Match"] == "41"
    assert _body(call) == {"spec": {"api_tokens": [{"value": TOKEN}]}}


@responses.activate
def test_replacing_tokens_by_name_reads_the_version_first():
    responses.add(responses.GET, f"{RUNS}/rl-42", json=_run(resource_version="9"))
    responses.add(responses.PATCH, f"{RUNS}/rl-42", json=_run())

    _client().agent_sandbox_run.update("rl-42", api_tokens=[])

    assert responses.calls[1].request.headers["If-Match"] == "9"
    assert _body(responses.calls[1]) == {"spec": {"api_tokens": []}}


@responses.activate
def test_stale_if_match_raises_conflict():
    responses.add(
        responses.PATCH,
        f"{RUNS}/rl-42",
        json={
            "code": "ResourceConflict",
            "message": "run changed since it was read; re-read and retry",
        },
        status=409,
    )
    with pytest.raises(ClientError) as error:
        _client().agent_sandbox_run.update(
            "rl-42", api_tokens=[TOKEN], resource_version="1"
        )
    assert error.value.response.status_code == 409


@responses.activate
def test_drain_close_and_delete():
    responses.add(responses.PATCH, f"{RUNS}/rl-42", json=_run())
    responses.add(responses.DELETE, f"{RUNS}/rl-42", json={})
    api = _client().agent_sandbox_run

    api.drain("rl-42")
    api.close("rl-42")
    assert api.delete("rl-42") is True

    assert _body(responses.calls[0]) == {"spec": {"desired": "Draining"}}
    assert _body(responses.calls[1]) == {"spec": {"desired": "Closed"}}
    assert responses.calls[2].request.method == "DELETE"


@responses.activate
def test_add_api_token_uses_the_key_route():
    responses.add(responses.POST, f"{RUNS}/rl-42/api-tokens", json=_run())

    value = _client().agent_sandbox_run.add_api_token("rl-42", TOKEN)

    assert value == TOKEN
    assert _body(responses.calls[0]) == {"api_token": TOKEN}


@responses.activate
def test_add_api_token_generates_a_valid_token():
    responses.add(responses.POST, f"{RUNS}/rl-42/api-tokens", json=_run())

    value = _client().agent_sandbox_run.add_api_token("rl-42")

    check_agent_sandbox_api_token(value)
    assert _body(responses.calls[0]) == {"api_token": value}


def test_add_api_token_refuses_a_bad_token_before_sending():
    with pytest.raises(ValueError):
        _client().agent_sandbox_run.add_api_token("rl-42", "short")


@responses.activate
def test_remove_api_token_sends_the_id_never_the_value():
    token_id = agent_sandbox_api_token_id(TOKEN)
    responses.add(responses.DELETE, f"{RUNS}/rl-42/api-tokens/{token_id}", json=_run())
    api = _client().agent_sandbox_run

    api.remove_api_token("rl-42", TOKEN)
    api.remove_api_token("rl-42", token_id)

    for call in responses.calls:
        assert call.request.url.endswith(f"/api-tokens/{token_id}")
        assert TOKEN not in call.request.url


@responses.activate
def test_get_api_token():
    responses.add(responses.GET, f"{RUNS}/mine", json=_run("mine"))
    responses.add(responses.GET, f"{RUNS}/theirs", json=_run("theirs", ["***"]))
    responses.add(responses.GET, f"{RUNS}/empty", json=_run("empty", []))
    api = _client().agent_sandbox_run

    assert api.get_api_token("mine") == TOKEN
    with pytest.raises(ValueError, match="masked"):
        api.get_api_token("theirs")
    with pytest.raises(ValueError, match="no API token"):
        api.get_api_token("empty")


def test_get_api_token_of_a_run_object_needs_no_request():
    run = LeptonAgentSandboxRun(**_run())
    assert _client().agent_sandbox_run.get_api_token(run) == TOKEN


@responses.activate
def test_available_priorities():
    responses.add(
        responses.GET,
        f"{RUNS}/rl-42/available-priorities",
        json={
            "default": "mid-4000",
            "items": [
                {"name": "mid-4000", "description": "Mid", "value": 4000},
                {"name": "high-7000", "description": "High", "value": 7000},
            ],
        },
    )

    result = _client().agent_sandbox_run.available_priorities("rl-42")

    assert result.default == "mid-4000"
    assert [p.name for p in result.items] == ["mid-4000", "high-7000"]


@responses.activate
def test_list_sandboxes_sends_filters_and_parses_items():
    responses.add(
        responses.GET,
        f"{RUNS}/rl-42/sandboxes",
        json={
            "items": [{
                "id": "sb-1",
                "run": "rl-42",
                "run_uid": "uid",
                "orphaned": False,
                "state": "Running",
                "reason": "",
                "message": "",
                "mode": "on-demand",
                "pool_ref": "",
                "metadata": {"a": "b"},
                "queue_config": {"priority_class": "mid-4000"},
                "reservation_config": {"reservation_id": "r-1"},
                "created_at": 1700000000000,
                "placement": {"pod": "p", "node": "n"},
            }],
            "counts": {"Running": 1, "Pending": 2},
            "total": 1,
            "page": 2,
            "page_size": 10,
        },
    )

    inventory = _client().agent_sandbox_run.list_sandboxes(
        "rl-42", states=["Running", "Pending"], page=2, page_size=10
    )

    query = parse_qs(urlparse(responses.calls[0].request.url).query)
    assert query == {
        "state": ["Running", "Pending"],
        "page": ["2"],
        "page_size": ["10"],
    }
    item = inventory.items[0]
    assert item.queue_config.priority_class == "mid-4000"
    assert item.reservation_config.reservation_id == "r-1"
    assert item.placement.node == "n"
    assert inventory.counts == {"Running": 1, "Pending": 2}


@responses.activate
def test_audit_converts_times_and_parses_entries():
    responses.add(
        responses.GET,
        f"{RUNS}/rl-42/audit",
        json={
            "run": "rl-42",
            "run_uid": "uid",
            "start": 1,
            "end": 2,
            "exec_access_available": False,
            "entries": [
                {
                    "timestamp": 1,
                    "type": "lifecycle",
                    "action": "create",
                    "sandbox_id": "sb-1",
                    "outcome": "success",
                    "http_status": 202,
                },
                {
                    "timestamp": 2,
                    "type": "token",
                    "operation": "update",
                    "user": "me",
                    "token_ids_added": ["0123456789abcdef"],
                    "token_ids_removed": [],
                },
            ],
            "truncated": False,
        },
    )
    start = datetime(2026, 11, 1, tzinfo=timezone.utc)

    report = _client().agent_sandbox_run.audit("rl-42", start=start, end=5, limit=10)

    query = parse_qs(urlparse(responses.calls[0].request.url).query)
    assert query == {
        "start": [str(int(start.timestamp() * 1000))],
        "end": ["5"],
        "limit": ["10"],
    }
    assert [e.type for e in report.entries] == ["lifecycle", "token"]
    assert report.entries[1].token_ids_added == ["0123456789abcdef"]


@responses.activate
def test_wait_for_state_polls_until_reached():
    responses.add(responses.GET, f"{RUNS}/rl-42", json=_run(state="Pending"))
    responses.add(responses.GET, f"{RUNS}/rl-42", json=_run(state="Active"))

    run = _client().agent_sandbox_run.wait_for_state(
        "rl-42", ["Active"], timeout=10, interval=0
    )

    assert run.status.state == "Active"
    assert len(responses.calls) == 2


@responses.activate
def test_wait_for_state_times_out():
    responses.add(responses.GET, f"{RUNS}/rl-42", json=_run(state="Pending"))
    with pytest.raises(TimeoutError, match="Pending"):
        _client().agent_sandbox_run.wait_for_state(
            "rl-42", ["Active"], timeout=0, interval=0
        )


@responses.activate
def test_wait_for_deletion_ends_on_404():
    responses.add(responses.GET, f"{RUNS}/rl-42", json=_run(state="Closing"))
    responses.add(
        responses.GET,
        f"{RUNS}/rl-42",
        json={"code": "ResourceNotFound", "message": "not found"},
        status=404,
    )

    _client().agent_sandbox_run.wait_for_deletion("rl-42", timeout=10, interval=0)

    assert len(responses.calls) == 2


@responses.activate
def test_error_bodies_do_not_leak_token_values():
    data = _run()
    responses.add(
        responses.PATCH,
        f"{RUNS}/rl-42",
        json={"code": "InvalidRequest", "message": json.dumps(data["spec"])},
        status=400,
    )
    with pytest.raises(ClientError) as error:
        _client().agent_sandbox_run.update("rl-42", max_concurrent=1)
    assert TOKEN not in str(error.value)


def test_time_helpers():
    assert to_unix_ms(123) == 123
    now = to_unix_ms(timedelta())
    assert abs(deadline_after(timedelta(hours=1)) - now - 3600_000) < 5000
    with pytest.raises(TypeError):
        to_unix_ms("tomorrow")


def test_generated_tokens_pass_the_server_rules():
    for _ in range(50):
        check_agent_sandbox_api_token(generate_agent_sandbox_api_token())
