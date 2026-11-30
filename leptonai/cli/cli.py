from datetime import datetime
import time
from pathlib import Path

import click
import sys
import webbrowser

from leptonai.api.v2.utils import (
    WorkspaceUnauthorizedError,
    WorkspaceNotFoundError,
    WorkspaceForbiddenError,
    _get_full_workspace_api_url,
)
from .util import console, err_console
from .client import APIClient
from leptonai.api.v2.workspace_record import WorkspaceRecord
from loguru import logger
from rich.prompt import Prompt

import leptonai
from . import deployment, node
from . import job
from . import pod
from . import secret
from . import workspace
from . import ingress
from . import log
from . import raycluster
from . import template
from . import finetune
from . import slurm
from . import dynamo

from .util import click_group

CONTEXT_SETTINGS = dict(help_option_names=["-h", "--help"])
LOGIN_LOGO = """
                            [#76B900]N V I D I A[/]

                        [white] D G X  C L O U D[/]

        [#76B900]██╗     ███████╗██████╗ ████████╗ ██████╗ ███╗   ██╗[/]
        [#76B900]██║     ██╔════╝██╔══██╗╚══██╔══╝██╔═══██╗████╗  ██║[/]
        [#76B900]██║     █████╗  ██████╔╝   ██║   ██║   ██║██╔██╗ ██║[/]
        [#76B900]██║     ██╔══╝  ██╔═══╝    ██║   ██║   ██║██║╚██╗██║[/]
        [#76B900]███████╗███████╗██║        ██║   ╚██████╔╝██║ ╚████║[/]
        [#76B900]╚══════╝╚══════╝╚═╝        ╚═╝    ╚═════╝ ╚═╝  ╚═══╝[/]

"""


@click.version_option(leptonai.__version__, "-v", "--version")
@click_group(context_settings=CONTEXT_SETTINGS)
@click.pass_context
def lep(ctx):
    """
    Lep is the main entry point for the DGX Cloud Lepton commandline interface. It provides
    a set of commands to create and manage deployments, jobs, and pods on the
    DGX Cloud Lepton. It also provides a set of commands to manage resources on the
    cloud, such as workspaces, deployments, secrets, and storage. To install it, run

    `pip install -U leptonai`
    """
    if ctx.invoked_subcommand == "version":
        return

    try:
        check_lepton_version()
    except Exception:
        pass


# Add subcommands
deployment.add_command(lep)
job.add_command(lep)
pod.add_command(lep)
secret.add_command(lep)
workspace.add_command(lep)
node.add_command(lep)

ingress.add_command(lep)
log.add_command(lep)
raycluster.add_command(lep)
template.add_command(lep)
finetune.add_command(lep)
slurm.add_command(lep)
dynamo.add_command(lep)


@lep.command()
def version():
    """Show the version and exit."""
    click.echo(f"lep, version {leptonai.__version__}")


@lep.command()
@click.option(
    "--credentials",
    "-c",
    help="The credentials of the lepton login info.",
    default=None,
)
@click.option(
    "--workspace-url",
    "-u",
    help="The url of the workspace to login to.",
    default=None,
)
@click.option(
    "--workspace-origin-url",
    "-o",
    help="The origin url of the workspace to login to.",
    hidden=True,
    default=None,
)
@click.option(
    "--credentials-page-url",
    "-cu",
    help="The url of the credentials page.",
    default=None,
    hidden=True,
)
def login(
    credentials,
    workspace_url,
    workspace_origin_url,
    credentials_page_url,
):
    """
    Login to the DGX Cloud Lepton. This will open a browser window to the Lepton
    login page if credentials are not given. You will be redirected to a page with
    the credentials string. Copy the string and paste it into the terminal, and
    you will be logged in.
    """
    console.print(LOGIN_LOGO)
    need_further_login = False
    # Login info pending verification; persisted only after info() succeeds.
    pending_login = None
    if credentials:
        workspace_id, auth_token = credentials.split(":", 1)
        pending_login = dict(
            workspace_id=workspace_id,
            auth_token=auth_token,
            url=workspace_url,
            workspace_origin_url=workspace_origin_url,
            could_be_new_token=True,
        )
    else:
        if workspace_url or workspace_origin_url:
            console.print(
                "[bold red]Invalid usage:[/bold red] --workspace-url and"
                " --workspace-origin-url must be used together"
                " with --credentials.\n[white]Either provide credentials or remove"
                " these options to avoid misconfiguring local"
                " workspaces.[/white]\n[yellow]Example:[/yellow] [#76B900]lep login -c"
                " <workspace_id>:<auth_token> [--workspace-url <url>]"
                " [--workspace-origin-url <url>][/]\n"
            )
            sys.exit(1)
        if WorkspaceRecord.current():
            # Already logged in. Notify the user the login status.
            current_ws = WorkspaceRecord.current()
            # Note: Set LOGURU_LEVEL=TRACE to see these debug logs
            logger.trace(
                f"Current workspace info:\n  id: {current_ws.id_}\n  url:"
                f" {current_ws.url}\n  display_name: {current_ws.display_name}\n "
                " auth_token:"
                f" {current_ws.auth_token[:2]}****{current_ws.auth_token[-2:] if current_ws.auth_token else None}\n"
                f"  workspace_origin_url: {current_ws.workspace_origin_url}"
            )
        else:
            candidates = WorkspaceRecord.workspaces()
            if len(candidates) == 0:
                need_further_login = True
            elif len(candidates) == 1:
                # Only one workspace, so we will simply log in to that one.
                ws = candidates[0]
                pending_login = dict(
                    workspace_id=ws.id_,
                    auth_token=ws.auth_token,
                    url=ws.url,
                    workspace_origin_url=ws.workspace_origin_url,
                )
            else:
                # multiple workspaces. login to one of them.
                console.print("You have multiple workspaces. Please select one:")
                for i, ws in enumerate(candidates):
                    console.print(f"{i + 1}. {ws.id_} ({ws.display_name})")
                choice = None
                while not choice:
                    choice = input("choice: ")
                try:
                    choice = int(choice) - 1
                except ValueError:
                    console.print("Invalid choice. Please enter a number.")
                    sys.exit(1)
                chosen = candidates[choice]
                pending_login = dict(
                    workspace_id=chosen.id_,  # type: ignore
                    auth_token=chosen.auth_token,
                    url=chosen.url,
                    workspace_origin_url=chosen.workspace_origin_url,
                )
                console.print(
                    "[dim]Note: If you have multiple workspaces, you can pick the one"
                    " you want\nto log in via `lep workspace login -i"
                    " workspace_id`.[/dim]"
                )
    if need_further_login:
        # there is no credentials, and no current workspace. Will need to ask the
        # user to login interactively.
        # obtain credentials first.
        console.print(
            "\n[bold]Welcome to [#76B900]DGX Cloud Lepton[/][/bold]\n"
            "We will open a browser for you to obtain your login credentials.\n"
            "Please log in with your registered account.\n"
        )
        console.print(
            "[bold]Instructions:[/bold]\n1. A browser window will open to the workspace"
            " credentials page\n2. If you have multiple workspaces, select the one you"
            " want to log in to\n3. Create the credential and paste it here\n4. Please"
            " include the workspace ID before the token:"
            " [#76B900]<workspace_id>:<auth_token>[/]\n   (same format as shown after"
            " `lep login -c ...`)."
        )
        input("Press Enter to continue...")

        base_url_override_enabled = True
        if not credentials_page_url:
            base_url_override_enabled = False
            credentials_page_url = (
                "https://dashboard.dgxc-lepton.nvidia.com/credentials"
            )

        success = webbrowser.open(credentials_page_url)
        if not success:
            console.print(
                "It seems that you are running in a non-GUI environment. You can"
                " manually obtain credentials from"
                f" [green]{credentials_page_url}[/] and copy it"
                r" over, or use `lep login -c \[credentials]` to log in."  # noqa: W605
            )
        while not credentials:
            credentials = Prompt.ask(
                "\n[bold]Credential[/bold] ([#76B900]<workspace_id>:<auth_token>[/])",
                console=console,
            )
            if ":" not in credentials:
                credentials = None
                console.print(
                    "[red]A credential should be formatted as"
                    " <workspace_id>:<auth_token>[/]"
                )
        if base_url_override_enabled:
            parts = credentials.split(":", 2)
            workspace_id = parts[0]
            auth_token = parts[1]
            base_url = parts[2] if len(parts) == 3 else None
            print(f"base_url: {base_url}")
            pending_login = dict(
                workspace_id=workspace_id,
                auth_token=auth_token,
                url=base_url,
                could_be_new_token=True,
            )
        else:
            workspace_id, auth_token = credentials.split(":", 1)
            pending_login = dict(
                workspace_id=workspace_id,
                auth_token=auth_token,
                could_be_new_token=True,
            )

    # Verify workspace access first; the record is persisted only after the
    # verification succeeds, so a failed login does not pollute local records
    # or switch the current workspace.
    if pending_login is not None:
        if pending_login.get("url") is None:
            pending_login["url"] = _get_full_workspace_api_url(
                pending_login["workspace_id"]
            )
        api_client = APIClient(
            pending_login["workspace_id"],
            pending_login["auth_token"],
            pending_login["url"],
            pending_login.get("workspace_origin_url"),
        )
    else:
        api_client = WorkspaceRecord.client(client_type="cli")

    try:
        # Retry info() in case the new token is not yet propagated.
        retries = 20
        while True:
            try:
                if retries == 16:
                    console.print("[bold]Loading workspace...[/bold]")
                info = api_client.info()
                break
            except WorkspaceUnauthorizedError:
                retries -= 1
                if retries <= 0:
                    raise
                time.sleep(3)
                continue

    except WorkspaceUnauthorizedError as e:
        console.print("\n", e)
        current_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        console.print(f"""
        [bold]Invalid Workspace Access Detected[/]
        [white]Workspace ID:[/white] {e.workspace_id}

        [#76B900]If you are logging in with a fresh token, please wait for 2-3 minutes and try again.[/#76B900]

        [bold]To resolve this issue:[/bold]
            1. [#76B900]Verify your login credentials above.[/#76B900]

        [white]If using 'lep login' and encountering this error, you might be logging in with
        an invalid local credential.[/white]
            2. [white]To directly login, use:[/white]
                [#76B900]'lep login -c <workspace_id>:<auth_token>'[/#76B900]

            3. [white]Or list and remove the invalid local workspace credential with:[/white]
                [#76B900]'lep workspace list'[/#76B900]
                [#76B900]'lep workspace remove -i <workspace_id>'[/#76B900]
                [white]Then, log in again with:[/white]
                [#76B900]'lep login'[/#76B900]

            4. [#76B900]If the workspace was just created, please wait for 5 - 10 minutes.[/#76B900]
            [red]Contact us if the workspace remains unavailable after 10 minutes.[/red]
            (Current Time: [bold]{datetime.now().strftime("%Y-%m-%d %H:%M:%S")}[/bold])
        """)
        sys.exit(1)

    except WorkspaceNotFoundError as e:
        console.print("\n", e)

        current_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        console.print(f"""
        [red bold]Workspace Not Found[/]
        [red]Workspace ID:[/red] {e.workspace_id}

        [bold]To resolve this issue:[/bold]
        1. [green]If the workspace was just created, please wait for 10 minutes. [/green]
           [yellow]Contact us if the workspace remains unavailable after 10 minutes.[/yellow]
           (Current Time: [bold blue]{current_time}[/bold blue])
        2. [green]Please check the login info you just used above[/green]
        3. [yellow]Login to the workspace with valid credentials:[/yellow]
           [green]lep workspace login -i <valid_workspace_id> -t <valid_workspace_token>[/green]
        """)
        sys.exit(1)

    except WorkspaceForbiddenError as e:
        console.print("\n", e)

        console.print(f"""
        [red bold]Workspace Access Forbidden[/]
        [red]Workspace ID:[/red] {e.workspace_id}
        [red]Workspace URL:[/red] {e.workspace_url}

        [bold]If you have access to this workspace, to resolve this issue:[/bold]
        [yellow]Check that the workspace URL above matches the environment your token was issued from.[/yellow]
        If not, login again with the correct workspace URL:
           [green]lep workspace login -i <workspace_id> -t <auth_token> --workspace-url <workspace_url>[/green]
        """)
        sys.exit(1)

    if pending_login is not None:
        WorkspaceRecord.set_or_exit(**pending_login, client_type="cli")

    ws_name = info.workspace_name
    tier = info.workspace_tier

    indent = " " * 17  # match logo's left margin for alignment
    console.print(f"{indent}{'Workspace':>12}: [#76B900]{ws_name}[/]")
    console.print(f"{indent}{'Tier':>12}: {tier}")
    WorkspaceRecord.refresh_token_expires_at(
        skip_if_token_exists=True, client_type="cli"
    )
    version_info_list = api_client.version(info)
    if version_info_list is not None:
        version = ".".join(str(v) for v in version_info_list)
        console.print(f"{indent}{'Version':>12}: {version}\n")


@lep.command()
@click.option(
    "--purge", is_flag=True, help="Purge the credentials of the lepton login info."
)
def logout(purge):
    """
    Logout of the DGX Cloud Lepton.
    """
    try:
        WorkspaceRecord.logout(purge=purge)
        console.print("[green]Logged out[/]")
    except RuntimeError as e:
        console.print(f"[yellow]{e}[/]")


def check_lepton_version():
    """Notify user if a newer leptonai release is available on PyPI."""

    from leptonai.config import VERSION_CHECK_FILE, VERSION_CHECK_INTERVAL_SEC

    interval_sec = VERSION_CHECK_INTERVAL_SEC
    cache_file: Path = VERSION_CHECK_FILE

    def _read_last() -> float:
        try:
            return float(cache_file.read_text()) if cache_file.exists() else 0.0
        except Exception:
            return 0.0

    def _write_now() -> None:
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(str(time.time()))
        except Exception:
            pass

    if time.time() - _read_last() < interval_sec:
        return

    # Local package version
    try:
        from importlib.metadata import version as _v

        local_ver = _v("leptonai")
    except Exception:
        local_ver = getattr(leptonai, "__version__", "0.0.0")

    # Remote latest version
    try:
        import requests

        resp = requests.get(
            "https://pypi.org/pypi/leptonai/json",
            headers={"X-Lepton-Client": "cli"},
            timeout=2,
        )
        resp.raise_for_status()
        latest_ver = resp.json()["info"]["version"]
    except Exception:
        return  # silent if network / PyPI unreachable

    try:
        from packaging.version import Version

        logger.trace(f"Local version: {local_ver}, latest version: {latest_ver}")
        if Version(local_ver) < Version(latest_ver):
            # stderr, so the notice never mixes into a command's stdout result.
            err_console.print(
                f"[yellow]A newer version of leptonai ({latest_ver}) is available. You"
                f" are using {local_ver}. Run `pip install -U leptonai` to upgrade.[/]"
            )
    except Exception:
        pass

    _write_now()


if __name__ == "__main__":
    lep()
