"""Tests for missing authentication token handling in APIClient and CLI."""

import os
import tempfile
from unittest.mock import patch

# Never consult a developer's real workspace record while importing leptonai.
os.environ.setdefault("LEPTON_CACHE_DIR", tempfile.mkdtemp())

import pytest
import responses
from click.testing import CliRunner

from leptonai.api.v2.client import APIClient
from leptonai.api.v2.utils import WorkspaceConfigurationError, _mask_auth_token
from leptonai.api.v2.workspace_record import (
    LocalWorkspaceInfo,
    WorkspaceRecord,
    _LocalWorkspaceRecord,
)
from leptonai.cli import lep


STAG_URL = "https://gateway.stag.example/api/v2/workspaces/stagws02"
STAG_ORIGIN = "https://dashboard.stag.example"
WORKSPACE_INFO = {
    "build_time": "today",
    "git_commit": "0.1.2",
    "workspace_name": "stagws02",
    "workspace_tier": "basic",
    "workspace_state": "normal",
    "supported_shapes": {},
    "workspace_disk_usage_bytes": 0,
    "workloads": {
        "num_deployments": 0,
        "num_jobs": 0,
        "num_pods": 0,
        "num_secrets": 0,
        "num_image_pull_secrets": 0,
    },
    "resource_quota": {
        "limit": {"cpu": 0, "memory": 0, "accelerator_num": 0},
        "used": {"cpu": 0, "memory": 0, "accelerator_num": 0},
    },
}


@pytest.fixture(autouse=True)
def isolated_workspace(monkeypatch, tmp_path):
    for name in (
        "LEPTON_WORKSPACE_ID",
        "LEPTON_WORKSPACE_TOKEN",
        "LEPTON_WORKSPACE_URL",
        "LEPTON_WORKSPACE_ORIGIN_URL",
        "LEPTON_DEBUG_HEADERS",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(WorkspaceRecord, "_singleton_record", _LocalWorkspaceRecord())
    monkeypatch.setattr(
        WorkspaceRecord, "WORKSPACE_FILE", tmp_path / "workspace_info.yaml"
    )
    import leptonai.cli.util as cli_util

    monkeypatch.setattr(cli_util, "_client_singleton", None)


def test_mask_auth_token():
    assert _mask_auth_token(None) is None
    assert _mask_auth_token("") is None
    assert _mask_auth_token("nvapi-1234567898") == "nv****98"


def test_env_workspace_id_without_token_raises_configuration_error(monkeypatch):
    monkeypatch.setenv("LEPTON_WORKSPACE_ID", "exrb0zlza")

    with pytest.raises(WorkspaceConfigurationError) as exc_info:
        APIClient()

    err = exc_info.value
    assert err.workspace_id == "exrb0zlza"
    msg = str(err)
    assert "exrb0zlza" in msg
    assert "LEPTON_WORKSPACE_ID" in msg
    assert "LEPTON_WORKSPACE_TOKEN" in msg
    assert "lep login -c exrb0zlza:<auth_token>" in msg


def test_env_workspace_id_without_token_mentions_logged_in_workspace(monkeypatch):
    WorkspaceRecord._singleton_record = _LocalWorkspaceRecord(
        workspaces={
            "stagws02": LocalWorkspaceInfo(
                id="stagws02",
                url=STAG_URL,
                auth_token="nvapi-valid-token",
            )
        },
        current_workspace="stagws02",
    )
    monkeypatch.setenv("LEPTON_WORKSPACE_ID", "exrb0zlza")

    with pytest.raises(WorkspaceConfigurationError) as exc_info:
        APIClient()

    msg = str(exc_info.value)
    assert "exrb0zlza" in msg
    assert "LEPTON_WORKSPACE_ID" in msg
    assert "stagws02" in msg


def test_explicit_workspace_id_without_token_raises_configuration_error():
    with pytest.raises(WorkspaceConfigurationError) as exc_info:
        APIClient(workspace_id="exrb0zlza")

    err = exc_info.value
    assert err.workspace_id == "exrb0zlza"
    msg = str(err)
    assert "exrb0zlza" in msg
    assert "LEPTON_WORKSPACE_TOKEN" in msg


def test_credential_with_empty_token_raises_configuration_error():
    with pytest.raises(WorkspaceConfigurationError) as exc_info:
        APIClient(workspace_id="exrb0zlza:")

    assert exc_info.value.workspace_id == "exrb0zlza"


def test_whitespace_only_env_token_raises_configuration_error(monkeypatch):
    monkeypatch.setenv("LEPTON_WORKSPACE_ID", "exrb0zlza")
    monkeypatch.setenv("LEPTON_WORKSPACE_TOKEN", "   ")

    with pytest.raises(WorkspaceConfigurationError) as exc_info:
        APIClient()

    assert exc_info.value.workspace_id == "exrb0zlza"


def test_current_workspace_without_token_raises_configuration_error():
    WorkspaceRecord._singleton_record = _LocalWorkspaceRecord(
        workspaces={
            "ws-no-token": LocalWorkspaceInfo(
                id="ws-no-token",
                url="https://gateway.example/api/v2/workspaces/ws-no-token",
                auth_token=None,
            )
        },
        current_workspace="ws-no-token",
    )

    with pytest.raises(WorkspaceConfigurationError) as exc_info:
        APIClient()

    err = exc_info.value
    assert err.workspace_id == "ws-no-token"
    assert "ws-no-token" in str(err)
    assert "lep login -c ws-no-token:<auth_token>" in str(err)


def test_env_workspace_id_uses_cached_or_env_token(monkeypatch):
    WorkspaceRecord._singleton_record = _LocalWorkspaceRecord(
        workspaces={
            "stagws02": LocalWorkspaceInfo(
                id="stagws02",
                url=STAG_URL,
                auth_token="nvapi-cached",
            )
        },
        current_workspace="stagws02",
    )
    monkeypatch.setenv("LEPTON_WORKSPACE_ID", "stagws02")

    client = APIClient()
    assert client.workspace_id == "stagws02"
    assert client.auth_token == "nvapi-cached"

    monkeypatch.setenv("LEPTON_WORKSPACE_ID", "exrb0zlza")
    monkeypatch.setenv("LEPTON_WORKSPACE_TOKEN", "nvapi-from-env")
    client2 = APIClient()
    assert client2.workspace_id == "exrb0zlza"
    assert client2.auth_token == "nvapi-from-env"


@pytest.mark.parametrize(
    "endpoint_cmd",
    [
        ["endpoint", "list"],
        ["endpoint", "get", "-n", "cli-auth-repro"],
    ],
)
@responses.activate
def test_cli_endpoint_reports_missing_token_when_env_workspace_id_uncached(
    monkeypatch, endpoint_cmd
):
    monkeypatch.setenv("LEPTON_WORKSPACE_ID", "exrb0zlza")

    responses.get(STAG_URL + "/workspace", json=WORKSPACE_INFO)
    responses.get(STAG_URL, json={"display_name": "stagws02"})
    responses.get(STAG_URL + "/tokens", json=[])

    with patch("leptonai.cli.cli.check_lepton_version"):
        login_result = CliRunner().invoke(
            lep,
            [
                "login",
                "-c",
                "stagws02:nvapi-staging-token",
                "-u",
                STAG_URL,
                "--workspace-origin-url",
                STAG_ORIGIN,
            ],
        )
    assert login_result.exit_code == 0, login_result.output

    calls_after_login = len(responses.calls)

    with patch("leptonai.cli.cli.check_lepton_version"):
        result = CliRunner().invoke(lep, endpoint_cmd)

    assert result.exit_code == 1
    assert len(responses.calls) == calls_after_login
    assert "Workspace configuration error" in result.output
    assert "exrb0zlza" in result.output
    assert "LEPTON_WORKSPACE_ID" in result.output
    assert "stagws02" in result.output
    assert "NoneType" not in result.output
    assert "Unexpected error" not in result.output


def test_lep_login_without_credentials_handles_missing_token_on_current_workspace():
    WorkspaceRecord._singleton_record = _LocalWorkspaceRecord(
        workspaces={
            "ws-no-token": LocalWorkspaceInfo(
                id="ws-no-token",
                url="https://gateway.example/api/v2/workspaces/ws-no-token",
                auth_token=None,
            )
        },
        current_workspace="ws-no-token",
    )

    with patch("leptonai.cli.cli.check_lepton_version"):
        result = CliRunner().invoke(lep, ["login"])

    assert result.exit_code == 1
    assert "Workspace configuration error" in result.output
    assert "ws-no-token" in result.output
    assert "NoneType" not in result.output
    assert "Unexpected error" not in result.output
