"""Tests for the `lep finetune list` filters."""

import os
import tempfile
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

os.environ.setdefault("LEPTON_CACHE_DIR", tempfile.mkdtemp())

import pytest
import responses
from click.testing import CliRunner

from leptonai.api.v2.client import APIClient
from leptonai.cli.finetune import finetune


def _invoke(args):
    client = SimpleNamespace(
        finetune=SimpleNamespace(list_all=Mock(return_value=[])),
        get_dashboard_base_url=lambda: None,
    )
    with patch("leptonai.cli.finetune.APIClient", return_value=client):
        result = CliRunner().invoke(finetune, ["list", *args])
    return result, client.finetune.list_all


def test_finetune_list_merges_labels_into_the_label_selector_query():
    result, list_all = _invoke(
        ["--query", "owner=alice", "-l", "team:research", "--label", "env"]
    )
    assert result.exit_code == 0, result.output
    assert list_all.call_args.kwargs["query"] == "owner=alice,team=research,env"


def test_finetune_list_without_labels_keeps_query_untouched():
    result, list_all = _invoke(["--status", "Running", "--status", "Queueing"])
    assert result.exit_code == 0, result.output
    kwargs = list_all.call_args.kwargs
    assert kwargs["query"] is None
    assert kwargs["status"] == ["Running", "Queueing"]
    assert kwargs["job_query_mode"] == "alive_only"


def test_finetune_list_accepts_shared_filter_names():
    result, list_all = _invoke([
        "--search",
        "llama",
        "-s",
        "Running",
        "--state",
        "Failed",
        "-u",
        "alice",
        "--created-by",
        "bob",
        "-ng",
        "h100",
    ])
    assert result.exit_code == 0, result.output
    kwargs = list_all.call_args.kwargs
    assert kwargs["q"] == "llama"
    assert kwargs["status"] == ["Running", "Failed"]
    assert kwargs["created_by"] == ["alice", "bob"]
    assert kwargs["node_groups"] == ["h100"]
    assert "No finetune jobs match the specified filters." in result.output


def test_finetune_list_keeps_legacy_q_flag():
    result, list_all = _invoke(["--q", "llama"])
    assert result.exit_code == 0, result.output
    assert list_all.call_args.kwargs["q"] == "llama"
    assert list_all.call_args.kwargs["created_by"] is None


def test_finetune_list_without_filters_does_not_print_empty_filter_message():
    result, _ = _invoke([])
    assert result.exit_code == 0, result.output
    assert "match the specified filters" not in result.output


@pytest.mark.parametrize(
    "args, expected_page, expected_size",
    [
        (["-ia"], 1, 500),
        (["--include-archived", "--page", "3"], 3, 500),
        (["-ia", "--page-size", "20"], 1, 20),
        (["-ia", "--page", "3", "--page-size", "20"], 3, 20),
        ([], None, None),
        (["--page", "3", "--page-size", "20"], 3, 20),
    ],
)
def test_finetune_list_pagination(args, expected_page, expected_size):
    result, list_all = _invoke([*args, "-u", "alice", "-l", "team:research"])
    assert result.exit_code == 0, result.output
    list_all.assert_called_once()
    kwargs = list_all.call_args.kwargs
    assert kwargs["page"] == expected_page
    assert kwargs["page_size"] == expected_size
    assert kwargs["created_by"] == ["alice"]
    assert kwargs["query"] == "team=research"
    assert kwargs["job_query_mode"] == (
        "alive_and_archive"
        if "-ia" in args or "--include-archived" in args
        else "alive_only"
    )


@responses.activate
@pytest.mark.parametrize("count", [0, 499, 500])
def test_finetune_archive_list_fetches_one_page_and_hints_only_when_full(count):
    base = "https://gw.example/api/v2/workspaces/ws1"
    responses.add(
        responses.GET,
        f"{base}/finetune/jobs",
        json={"finetune_jobs": [{"metadata": {"id": f"ft-{i}"}} for i in range(count)]},
        status=200,
    )
    client = APIClient(workspace_id="ws1", auth_token="tok", url=base)
    with (
        patch("leptonai.cli.finetune.APIClient", return_value=client),
        patch("leptonai.cli.finetune._print_finetune_jobs_table") as table,
    ):
        result = CliRunner().invoke(finetune, ["list", "-ia"])

    assert result.exit_code == 0, result.output
    assert len(responses.calls) == 1
    assert parse_qs(urlparse(responses.calls[0].request.url).query) == {
        "job_query_mode": ["alive_and_archive"],
        "page": ["1"],
        "page_size": ["500"],
    }
    assert len(table.call_args.args[0]) == count
    output = " ".join(result.output.split())
    if count == 500:
        assert "More matches may be available." in output
        assert "--page 2 --page-size 500" in output
    else:
        assert "next page" not in output


def test_finetune_archive_list_hint_uses_explicit_pagination():
    client = SimpleNamespace(
        finetune=SimpleNamespace(list_all=Mock(return_value=[Mock(), Mock()])),
        get_dashboard_base_url=lambda: None,
    )
    with (
        patch("leptonai.cli.finetune.APIClient", return_value=client),
        patch("leptonai.cli.finetune._print_finetune_jobs_table"),
    ):
        result = CliRunner().invoke(
            finetune, ["list", "-ia", "--page", "3", "--page-size", "2"]
        )
    assert result.exit_code == 0, result.output
    assert "--page 4 --page-size 2" in " ".join(result.output.split())


def _invoke_trainers(args):
    trainers = [
        SimpleNamespace(
            trainer_id="nemo-automodel", is_default=True, model_dump=lambda: {}
        ),
        SimpleNamespace(trainer_id="nemo-rl", is_default=False, model_dump=lambda: {}),
    ]
    client = SimpleNamespace(
        finetune=SimpleNamespace(list_trainers=Mock(return_value=trainers))
    )
    with patch("leptonai.cli.finetune.APIClient", return_value=client):
        return CliRunner().invoke(finetune, ["list-trainers", *args])


def test_finetune_list_trainers_filters_by_trainer_id():
    result = _invoke_trainers(["-q", "RL"])
    assert result.exit_code == 0, result.output
    assert "nemo-rl" in result.output
    assert "nemo-automodel" not in result.output


def test_finetune_list_trainers_reports_when_nothing_matches():
    result = _invoke_trainers(["--search", "missing"])
    assert result.exit_code == 0, result.output
    assert "No trainers match the specified filters." in result.output


def test_finetune_list_state_takes_the_dashboard_values():
    result, list_all = _invoke(["--status", "not-a-state"])
    assert result.exit_code == 2
    list_all.assert_not_called()
    result, list_all = _invoke(["-s", "running"])
    assert result.exit_code == 0, result.output
    assert list_all.call_args.kwargs["status"] == ["Running"]


def test_finetune_list_passes_creator_through_without_local_matching():
    # The dashboard sends created_by to the server and shows what it returns.
    from leptonai.api.v2.types.common import Metadata
    from leptonai.api.v2.types.finetune import LeptonFineTuneJob

    job = LeptonFineTuneJob(metadata=Metadata(id="j", name="j", created_by="malice@x"))
    client = SimpleNamespace(
        finetune=SimpleNamespace(list_all=Mock(return_value=[job])),
        get_dashboard_base_url=lambda: None,
    )
    with patch("leptonai.cli.finetune.APIClient", return_value=client):
        result = CliRunner().invoke(finetune, ["list", "-u", "alice"])
    assert result.exit_code == 0, result.output
    assert client.finetune.list_all.call_args.kwargs["created_by"] == ["alice"]
    assert "No finetune jobs match" not in result.output
