# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""The agent sandbox lifecycle API: create, read, renew and delete sandboxes.

This API does not take the workspace token. It is served at
``{workspace_url}/sandbox/v1`` and authenticates with one of a run's API
tokens in the ``OPEN-SANDBOX-API-KEY`` header; every call is scoped to that
run. Example::

    from leptonai.api.v2 import APIClient

    client = APIClient()
    sandboxes = client.agent_sandbox_run.lifecycle("rl-42")
    created = sandboxes.create(image="python:3.12-slim", resource_shape="cpu.small")
    endpoint = sandboxes.get_endpoint(created.id)
    sandboxes.delete(created.id)

To run commands in a sandbox, send requests to ``endpoint.url`` with
``endpoint.headers``, or use the OpenSandbox SDK against
``{gateway_host}/api/v2/workspaces/{workspace}/sandbox`` with the run token
as its API key and protocol ``https``.
"""

import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Union
from urllib.parse import quote, urlencode

import requests

from .types.affinity import LeptonResourceAffinity
from .types.deployment import Mount, QueueConfig
from .types.sandbox import (
    SANDBOX_EXECD_PORT,
    Sandbox,
    SandboxCreated,
    SandboxDiagnosticContent,
    SandboxDiagnosticContext,
    SandboxEndpoint,
    SandboxList,
    SandboxNetworkPolicy,
    SandboxNetworkPolicyStatus,
    SandboxNetworkRule,
)

SANDBOX_API_KEY_HEADER = "OPEN-SANDBOX-API-KEY"

# The server answers a create within about 110 seconds: ready, failed, or
# "still starting". Wait a little longer than that for the answer.
_CREATE_REQUEST_TIMEOUT = 180
_RESEND_BACKOFF = (1, 2, 5)


class SandboxAPIError(RuntimeError):
    """An error answered by the sandbox lifecycle API.

    Attributes:
        status_code: The HTTP status.
        code: The error code, such as ``KUBERNETES::SANDBOX_NOT_FOUND``,
            ``INVALID_API_KEY`` or ``ValidationError``. A schema error (422)
            has ``VALIDATION_ERROR`` and the server's ``detail``.
        message: The server's message.
        reason: The ``X-Lepton-Reason`` header, such as ``MAX_CONCURRENT``,
            ``RUN_NOT_ACTIVE`` or ``POOL_CAPACITY_EXHAUSTED``.
        sandbox_id: The ``X-Lepton-Sandbox-ID`` header: the sandbox a failed
            call concerns.
        retry_after: Seconds from ``Retry-After``, when the server gives it.
    """

    def __init__(
        self,
        status_code: int,
        code: Optional[str],
        message: str,
        *,
        reason: Optional[str] = None,
        sandbox_id: Optional[str] = None,
        retry_after: Optional[float] = None,
        detail: Any = None,
        response: Optional[requests.Response] = None,
    ):
        text = f"{status_code}"
        if code:
            text += f" {code}"
        if message:
            text += f": {message}"
        if reason:
            text += f" (reason {reason})"
        if status_code == 401:
            text += (
                ". The run token is not valid: it was removed, or its run was deleted."
            )
        super().__init__(text)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.reason = reason
        self.sandbox_id = sandbox_id
        self.retry_after = retry_after
        self.detail = detail
        self.response = response

    @classmethod
    def from_response(cls, response: requests.Response) -> "SandboxAPIError":
        code: Optional[str] = None
        message = ""
        detail: Any = None
        try:
            body = response.json()
        except ValueError:
            body = None
        if isinstance(body, dict):
            if "detail" in body and "code" not in body:
                code, detail = "VALIDATION_ERROR", body["detail"]
                message = _detail_text(detail)
            else:
                code = body.get("code")
                message = str(body.get("message") or "")
        retry_after: Optional[float] = None
        try:
            retry_after = float(response.headers.get("Retry-After", ""))
        except ValueError:
            pass
        return cls(
            response.status_code,
            code,
            message or (response.reason or ""),
            reason=response.headers.get("X-Lepton-Reason") or None,
            sandbox_id=response.headers.get("X-Lepton-Sandbox-ID") or None,
            retry_after=retry_after,
            detail=detail,
            response=response,
        )


class SandboxCreateTimeout(SandboxAPIError, TimeoutError):
    """A create still starting when its ``create_timeout`` ran out.

    The sandbox keeps starting. Call :meth:`SandboxLifecycleAPI.create` again
    with the same ``request_id`` to wait for it, or delete ``sandbox_id``.
    """

    def __init__(self, request_id: str, sandbox_id: Optional[str], waited: float):
        super().__init__(
            504,
            "STARTING",
            f"sandbox {sandbox_id or '(unknown)'} of request {request_id} is still"
            f" starting after {waited:.0f}s",
            sandbox_id=sandbox_id,
        )
        self.request_id = request_id


def _detail_text(detail: Any) -> str:
    if isinstance(detail, list) and detail and isinstance(detail[0], dict):
        first = detail[0]
        where = ".".join(str(p) for p in first.get("loc", []) if p != "body")
        return f"{where}: {first.get('msg', '')}".strip(": ")
    return "request validation failed"


def _seconds(value: Union[int, float, timedelta]) -> int:
    if isinstance(value, timedelta):
        return int(value.total_seconds())
    return int(value)


def _rfc3339(value: Union[datetime, timedelta]) -> str:
    if isinstance(value, timedelta):
        value = datetime.now(timezone.utc) + value
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise ValueError("Use a timezone-aware datetime, such as one in UTC.")
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _dump(model: Any) -> Any:
    return model.model_dump(mode="json", by_alias=True, exclude_none=True)


def lifecycle_url(workspace_url: str) -> str:
    """The lifecycle API's base URL for a workspace API URL."""
    return workspace_url.rstrip("/") + "/sandbox/v1"


class SandboxLifecycleAPI(object):
    """Calls of the lifecycle API for one run.

    Get one with ``client.agent_sandbox_run.lifecycle(run)``, or build it
    from the workspace URL and a run token::

        SandboxLifecycleAPI(lifecycle_url(workspace_url), token)

    Args:
        url: The lifecycle API base URL, ending in ``/sandbox/v1``.
        api_key: A run API token.
        timeout: Request timeout in seconds of every call except create.
        session: A ``requests.Session`` to reuse.
    """

    def __init__(
        self,
        url: str,
        api_key: str,
        *,
        timeout: float = 60,
        session: Optional[requests.Session] = None,
    ):
        if not url:
            raise ValueError("The lifecycle API URL is required.")
        if not api_key:
            raise ValueError("A run API token is required.")
        self.url = url.rstrip("/")
        self._api_key = api_key
        self._timeout = timeout
        self._session = session or requests.Session()

    def __repr__(self) -> str:
        return f"SandboxLifecycleAPI(url={self.url!r}, api_key='***')"

    def _send(self, method: str, path: str, **kwargs) -> requests.Response:
        headers = {
            SANDBOX_API_KEY_HEADER: self._api_key,
            "Accept": "application/json",
            "User-Agent": "leptonai",
        }
        kwargs.setdefault("timeout", self._timeout)
        # A followed redirect would send the token to another host.
        return self._session.request(
            method, self.url + path, headers=headers, allow_redirects=False, **kwargs
        )

    def _call(self, method: str, path: str, **kwargs) -> requests.Response:
        response = self._send(method, path, **kwargs)
        if response.status_code >= 300:
            raise SandboxAPIError.from_response(response)
        return response

    @staticmethod
    def _sandbox_path(sandbox_id: str) -> str:
        if not sandbox_id:
            raise ValueError("A sandbox ID is required.")
        return "/sandboxes/" + quote(sandbox_id, safe="")

    def create(
        self,
        *,
        image: Optional[str] = None,
        resource_shape: Optional[str] = None,
        pool: Optional[str] = None,
        entrypoint: Optional[List[str]] = None,
        env: Optional[Dict[str, str]] = None,
        timeout: Optional[Union[int, timedelta]] = None,
        metadata: Optional[Dict[str, str]] = None,
        mounts: Optional[List[Mount]] = None,
        queue_config: Optional[QueueConfig] = None,
        affinity: Optional[LeptonResourceAffinity] = None,
        network_policy: Optional[SandboxNetworkPolicy] = None,
        request_id: Optional[str] = None,
        create_timeout: float = 900,
    ) -> SandboxCreated:
        """Create a sandbox and return it once it is ``Running``.

        An on-demand sandbox needs ``image`` and ``resource_shape`` (one of
        the run's shapes); ``mounts``, ``queue_config`` (its priority),
        ``affinity`` (nodes within the run's node group) and
        ``network_policy`` are optional. A pooled sandbox names ``pool`` and
        takes the pool's image, shape, mounts, priority and placement.

        ``timeout`` is the sandbox's lifetime, at least 60 seconds; without
        it, or past the run's deadline, the sandbox ends at the deadline.
        ``entrypoint`` defaults to the pool's command, or to an idle process.

        ``request_id`` makes the create idempotent: sending it again returns
        the same sandbox (``joined`` is then true). Without one, a random ID
        is used. A sandbox still starting when the server answers (after
        about 110 seconds, such as during a long image pull) is waited for
        by sending the create again, until ``create_timeout`` seconds pass;
        then :class:`SandboxCreateTimeout` is raised and the sandbox keeps
        starting.

        Raises :class:`SandboxAPIError`; for example ``reason``
        ``MAX_CONCURRENT`` or ``MAX_ON_DEMAND`` (the run is at capacity) or
        ``POOL_CAPACITY_EXHAUSTED`` (no warm Pod; ``retry_after`` says when
        to try again).
        """
        if pool:
            given = [
                name
                for name, value in (
                    ("image", image),
                    ("mounts", mounts),
                    ("queue_config", queue_config),
                    ("affinity", affinity),
                    ("network_policy", network_policy),
                )
                if value
            ]
            if given:
                raise ValueError(
                    f"A pooled sandbox takes {', '.join(given)} from its pool;"
                    " leave them out."
                )
        elif not image or not resource_shape:
            raise ValueError(
                "An on-demand sandbox needs image and resource_shape; a pooled"
                " sandbox needs pool."
            )
        if timeout is not None and _seconds(timeout) < 60:
            raise ValueError("timeout must be at least 60 seconds.")
        request_id = request_id or str(uuid.uuid4())
        body: Dict[str, Any] = {"request_id": request_id}
        if resource_shape:
            body["resource_shape"] = resource_shape
        if pool:
            body["pool"] = pool
        if image:
            body["image"] = {"uri": image}
        if entrypoint is not None:
            body["entrypoint"] = list(entrypoint)
        if env:
            body["env"] = dict(env)
        if timeout is not None:
            body["timeout"] = _seconds(timeout)
        if metadata:
            body["metadata"] = dict(metadata)
        if mounts:
            body["mounts"] = [_dump(m) for m in mounts]
        if queue_config is not None:
            body["queue_config"] = _dump(queue_config)
        if affinity is not None:
            body["affinity"] = _dump(affinity)
        if network_policy is not None:
            body["network_policy"] = _dump(network_policy)

        started = time.monotonic()
        sandbox_id: Optional[str] = None
        failures = 0
        while True:
            try:
                response = self._send(
                    "POST",
                    "/lepton/sandboxes",
                    json=body,
                    timeout=_CREATE_REQUEST_TIMEOUT,
                )
            except (requests.ConnectionError, requests.Timeout):
                # The request ID makes a resend safe: it joins the same sandbox.
                if time.monotonic() - started >= create_timeout:
                    raise SandboxCreateTimeout(
                        request_id, sandbox_id, time.monotonic() - started
                    ) from None
                time.sleep(_RESEND_BACKOFF[min(failures, len(_RESEND_BACKOFF) - 1)])
                failures += 1
                continue
            if response.status_code in (200, 201):
                created = SandboxCreated(**response.json())
                created.joined = response.status_code == 200
                return created
            error = SandboxAPIError.from_response(response)
            if response.status_code == 504 and error.reason == "STARTING":
                sandbox_id = error.sandbox_id or sandbox_id
                if time.monotonic() - started >= create_timeout:
                    raise SandboxCreateTimeout(
                        request_id, sandbox_id, time.monotonic() - started
                    )
                continue
            raise error

    def get(self, sandbox_id: str) -> Sandbox:
        """Return a sandbox of the run."""
        return Sandbox(**self._call("GET", self._sandbox_path(sandbox_id)).json())

    def list(
        self,
        *,
        states: Optional[Iterable[str]] = None,
        metadata: Optional[Dict[str, str]] = None,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
    ) -> SandboxList:
        """Return a page of the run's sandboxes, newest first.

        ``states`` keeps sandboxes in any of them; ``metadata`` keeps those
        whose metadata holds every given pair. ``page_size`` is 1 to 200
        (default 20).
        """
        params: Dict[str, Any] = {}
        if states:
            params["state"] = list(states)
        if metadata:
            params["metadata"] = urlencode(metadata)
        if page is not None:
            params["page"] = page
        if page_size is not None:
            params["pageSize"] = page_size
        return SandboxList(**self._call("GET", "/sandboxes", params=params).json())

    def list_all(
        self,
        *,
        states: Optional[Iterable[str]] = None,
        metadata: Optional[Dict[str, str]] = None,
    ) -> List[Sandbox]:
        """Return all the run's sandboxes, reading every page."""
        items: List[Sandbox] = []
        page = 1
        while True:
            result = self.list(
                states=states, metadata=metadata, page=page, page_size=200
            )
            items.extend(result.items)
            if not result.pagination.has_next_page:
                return items
            page += 1

    def delete(self, sandbox_id: str) -> None:
        """Delete a sandbox. It reads ``Stopping`` until it is gone."""
        self._call("DELETE", self._sandbox_path(sandbox_id))

    def wait_for_deletion(
        self, sandbox_id: str, *, timeout: float = 300, interval: float = 2
    ) -> None:
        """Poll until the sandbox is gone. Raises ``TimeoutError``."""
        started = time.monotonic()
        while True:
            try:
                self.get(sandbox_id)
            except SandboxAPIError as e:
                if e.status_code == 404:
                    return
                raise
            if time.monotonic() - started >= timeout:
                raise TimeoutError(
                    f"Sandbox {sandbox_id} still exists after {timeout:g}s."
                )
            time.sleep(interval)

    def renew(
        self, sandbox_id: str, expires_at: Union[datetime, timedelta]
    ) -> datetime:
        """Set when a sandbox ends and return the time set.

        ``expires_at`` is a timezone-aware time, or a timedelta from now. It
        may be earlier than the current end, and is cut to the run's
        deadline.
        """
        response = self._call(
            "POST",
            self._sandbox_path(sandbox_id) + "/renew-expiration",
            json={"expiresAt": _rfc3339(expires_at)},
        )
        value = response.json()["expiresAt"]
        return datetime.fromisoformat(value.replace("Z", "+00:00"))

    def update_metadata(
        self, sandbox_id: str, changes: Dict[str, Optional[str]]
    ) -> Sandbox:
        """Set metadata labels; ``None`` removes one. Others stay."""
        if not changes:
            raise ValueError("No metadata change.")
        response = self._call(
            "PATCH", self._sandbox_path(sandbox_id) + "/metadata", json=dict(changes)
        )
        return Sandbox(**response.json())

    def get_endpoint(
        self, sandbox_id: str, port: int = SANDBOX_EXECD_PORT
    ) -> SandboxEndpoint:
        """Return where to reach a port of the sandbox, with the headers to
        send. The default port is the command execution daemon's."""
        response = self._call(
            "GET", f"{self._sandbox_path(sandbox_id)}/endpoints/{int(port)}"
        )
        return SandboxEndpoint(**response.json())

    def get_network_policy(self, sandbox_id: str) -> SandboxNetworkPolicyStatus:
        """Return a sandbox's egress policy, as last confirmed by its sidecar."""
        response = self._call("GET", self._sandbox_path(sandbox_id) + "/networkpolicy")
        return SandboxNetworkPolicyStatus(**response.json())

    def replace_network_policy(
        self, sandbox_id: str, policy: SandboxNetworkPolicy
    ) -> SandboxNetworkPolicyStatus:
        """Replace a running sandbox's egress policy.

        Without ``default_action`` the default is ``deny``; an empty policy
        denies all egress. Include every rule you want to keep.
        """
        response = self._call(
            "PUT",
            self._sandbox_path(sandbox_id) + "/networkpolicy",
            json=_dump(policy),
        )
        return SandboxNetworkPolicyStatus(**response.json())

    def add_network_rules(
        self, sandbox_id: str, rules: Iterable[SandboxNetworkRule]
    ) -> SandboxNetworkPolicyStatus:
        """Put rules ahead of a running sandbox's existing ones.

        A rule for a target that already has one replaces it. The default
        action stays.
        """
        body = [_dump(r) for r in rules]
        if not body:
            raise ValueError("Give at least one rule.")
        response = self._call(
            "PATCH", self._sandbox_path(sandbox_id) + "/networkpolicy", json=body
        )
        return SandboxNetworkPolicyStatus(**response.json())

    def remove_network_rules(
        self, sandbox_id: str, targets: Iterable[str]
    ) -> SandboxNetworkPolicyStatus:
        """Remove the rules of these targets; ``""`` removes the rules on
        ports alone. Unknown targets are ignored; the default action stays."""
        body = list(targets)
        if not body:
            raise ValueError("Give at least one target.")
        response = self._call(
            "DELETE", self._sandbox_path(sandbox_id) + "/networkpolicy", json=body
        )
        return SandboxNetworkPolicyStatus(**response.json())

    def get_diagnostic_context(self, sandbox_id: str) -> SandboxDiagnosticContext:
        """Return where a sandbox runs: namespace, workload and Pod names."""
        response = self._call(
            "GET", self._sandbox_path(sandbox_id) + "/diagnostics/context"
        )
        return SandboxDiagnosticContext(**response.json())

    def get_logs(self, sandbox_id: str, scope: str = "all") -> SandboxDiagnosticContent:
        """Return a sandbox's container output. ``scope`` is ``all`` or
        ``container``. Right after a sandbox starts, its logs may take some
        seconds to appear."""
        return self._diagnostic(sandbox_id, "logs", scope)

    def get_events(
        self, sandbox_id: str, scope: str = "all"
    ) -> SandboxDiagnosticContent:
        """Return a sandbox's Kubernetes events, such as scheduling and image
        pull events. ``scope`` is ``all`` or ``runtime``."""
        return self._diagnostic(sandbox_id, "events", scope)

    def _diagnostic(
        self, sandbox_id: str, kind: str, scope: str
    ) -> SandboxDiagnosticContent:
        response = self._call(
            "GET",
            f"{self._sandbox_path(sandbox_id)}/diagnostics/{kind}",
            params={"scope": scope},
        )
        return SandboxDiagnosticContent(**response.json())
