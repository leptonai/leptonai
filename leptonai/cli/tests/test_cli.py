import os
import tempfile

# Set cache dir to a temp dir before importing anything from leptonai
tmpdir = tempfile.mkdtemp()
os.environ["LEPTON_CACHE_DIR"] = tmpdir

import unittest
from unittest.mock import patch

from click.testing import CliRunner
from loguru import logger

from leptonai import config, __version__
from leptonai.api.v2.spec_utils import make_mounts_from_strings
from leptonai.cli import lep as cli


logger.info(f"Using cache dir: {config.CACHE_DIR}")


class TestLepCli(unittest.TestCase):
    def test_version(self):
        runner = CliRunner()

        with patch("leptonai.cli.cli.check_lepton_version") as check_version:
            for arg in ("-v", "--version", "version"):
                with self.subTest(arg=arg):
                    result = runner.invoke(cli, [arg])
                    self.assertEqual(result.exit_code, 0, result.output)
                    self.assertEqual(result.output, f"lep, version {__version__}\n")
                    check_version.assert_not_called()

    def test_newer_version_notice_goes_to_stderr(self):
        from pathlib import Path
        from unittest.mock import MagicMock

        response = MagicMock()
        response.json.return_value = {"info": {"version": "999.0.0"}}
        check_file = Path(tempfile.mkdtemp()) / "latest_version_check"
        runner = CliRunner()
        with (
            patch("requests.get", return_value=response),
            patch.object(config, "VERSION_CHECK_FILE", check_file),
        ):
            result = runner.invoke(cli, ["workspace", "--help"])
        self.assertEqual(result.exit_code, 0, result.output)
        # stdout carries only the command's result, so scripts can capture it.
        self.assertNotIn("newer version", result.stdout)
        self.assertIn("A newer version of leptonai (999.0.0)", result.stderr)

    def test_reject_empty_string_option(self):
        runner = CliRunner()
        # Use a representative command that requires a string
        # For example: `lep secret create --name ""` should fail
        result = runner.invoke(cli, ["secret", "create", "--name", ""])  # type: ignore
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("empty", (result.output or "") + (result.stderr or ""))

    def test_make_mounts_rejects_named_volume_without_storage_name(self):
        with self.assertRaisesRegex(ValueError, "missing storage_name"):
            make_mounts_from_strings(["/hf-cache:/root/.cache/huggingface:node-nfs"])

    def test_make_mounts_accepts_named_volume_with_storage_name(self):
        mounts = make_mounts_from_strings(
            ["/hf-cache:/root/.cache/huggingface:node-nfs:my-nfs"]
        )

        self.assertIsNotNone(mounts)
        self.assertEqual(mounts[0].path, "/hf-cache")  # type: ignore[index]
        self.assertEqual(mounts[0].mount_path, "/root/.cache/huggingface")  # type: ignore[index]
        self.assertEqual(mounts[0].from_, "node-nfs:my-nfs")  # type: ignore[index]

    def test_job_create_rejects_reserved_environment_variable_names(self):
        reserved_names = (
            "LEPTON_WORKSPACE_ID",
            "LEPTON_DEPLOYMENT_NAME",
            "LEPTON_JOB_NAME",
            "LEPTON_RESOURCE_ACCELERATOR_TYPE",
        )

        for name in reserved_names:
            with (
                self.subTest(name=name),
                patch("leptonai.cli.job.APIClient") as mock_client,
                patch(
                    "leptonai.cli.util._get_valid_nodegroup_ids",
                    return_value=["ng-1"],
                ),
            ):
                result = CliRunner().invoke(
                    cli,
                    [
                        "job",
                        "create",
                        "--name",
                        "test-job",
                        "--resource-shape",
                        config.DEFAULT_RESOURCE_SHAPE,
                        "--node-group",
                        "ng-1",
                        "--env",
                        f"{name}=value",
                    ],
                )

                self.assertEqual(result.exit_code, 1, result.output)
                output = " ".join(result.output.split())
                self.assertIn("reserved environment variable name", output)
                self.assertIn(name, output)
                mock_client.return_value.job.create.assert_not_called()

    def test_job_create_rejects_invalid_environment_variable_name(self):
        with (
            patch("leptonai.cli.job.APIClient") as mock_client,
            patch("leptonai.cli.util._get_valid_nodegroup_ids", return_value=["ng-1"]),
        ):
            result = CliRunner().invoke(
                cli,
                [
                    "job",
                    "create",
                    "--name",
                    "test-job",
                    "--resource-shape",
                    config.DEFAULT_RESOURCE_SHAPE,
                    "--node-group",
                    "ng-1",
                    "--env",
                    "1INVALID=value",
                ],
            )

        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn("cannot start with a digit", result.output)
        mock_client.return_value.job.create.assert_not_called()


if __name__ == "__main__":
    unittest.main()
