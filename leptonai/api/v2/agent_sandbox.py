# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Agent sandbox runs and pools.

A run fixes where its on-demand sandboxes run, how many may be live and until
when, and holds the API tokens of the sandbox lifecycle API. A pool keeps warm
sandbox Pods of one image and shape ready. Example::

    from datetime import timedelta
    from leptonai.api.v2 import APIClient
    from leptonai.api.v2.agent_sandbox import deadline_after
    from leptonai.api.v2.types.agent_sandbox import (
        AgentSandboxMetadata,
        AgentSandboxResourceClass,
        AgentSandboxRunSource,
        LeptonAgentSandboxRun,
        LeptonAgentSandboxRunUserSpec,
    )

    client = APIClient()
    run = client.agent_sandbox_run.create(
        LeptonAgentSandboxRun(
            metadata=AgentSandboxMetadata(name="rl-42"),
            spec=LeptonAgentSandboxRunUserSpec(
                source=AgentSandboxRunSource(system="rl-trainer", id="job-42"),
                dedicated_node_group="my-node-group",
                resource_classes=[AgentSandboxResourceClass(resource_shape="cpu.small")],
                max_concurrent=100,
                deadline=deadline_after(timedelta(hours=24)),
            ),
        )
    )
    sandboxes = client.agent_sandbox_run.lifecycle(run)
    created = sandboxes.create(image="python:3.12-slim", resource_shape="cpu.small")

Workspace API errors raise :class:`~leptonai.api.v2.api_resource.ClientError`
or :class:`~leptonai.api.v2.api_resource.ServerError`; ``error.response``
holds the response, with token values redacted.
"""

import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Generic, Iterable, List, Optional, Type, TypeVar, Union
from urllib.parse import quote

from pydantic import BaseModel

from .api_resource import APIResourse, ClientError
from .sandbox import SandboxLifecycleAPI, lifecycle_url
from .types.agent_sandbox import (
    AGENT_SANDBOX_API_TOKEN_ID_PATTERN,
    AgentSandboxInventory,
    AgentSandboxPriorityList,
    AgentSandboxRunAuditReport,
    AgentSandboxRunAPIToken,
    AgentSandboxRunDesired,
    AgentSandboxPoolDesired,
    LeptonAgentSandboxPool,
    LeptonAgentSandboxRun,
    agent_sandbox_api_token_id,
    check_agent_sandbox_api_token,
    generate_agent_sandbox_api_token,
)

RunLike = Union[str, LeptonAgentSandboxRun]
TimeLike = Union[int, datetime, timedelta]


def deadline_after(delta: timedelta) -> int:
    """Return the Unix milliseconds ``delta`` from now, for a run deadline."""
    return to_unix_ms(delta)


def to_unix_ms(value: TimeLike) -> int:
    """Convert Unix milliseconds, an aware datetime or a timedelta from now."""
    if isinstance(value, timedelta):
        value = datetime.now(timezone.utc) + value
    if isinstance(value, datetime):
        if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
            raise ValueError("Use a timezone-aware datetime, such as one in UTC.")
        return int(value.timestamp() * 1000)
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("Expected Unix milliseconds, a datetime or a timedelta.")
    return value


def dump_model(model: BaseModel) -> Dict[str, Any]:
    """Serialize a model for a request: aliases, JSON types, no unset fields."""
    return model.model_dump(mode="json", by_alias=True, exclude_none=True)


M = TypeVar("M", bound=BaseModel)


class _AgentSandboxObjectAPI(APIResourse, Generic[M]):
    """Calls shared by runs and pools."""

    _PATH: str
    _MODEL: Type[M]
    _KIND: str

    def _name(self, name_or_object: Union[str, M]) -> str:
        if isinstance(name_or_object, str):
            name = name_or_object
        else:
            metadata = getattr(name_or_object, "metadata", None)
            name = metadata.name if metadata else None
        if not name:
            raise ValueError(f"A {self._KIND} name is required.")
        return name

    def _path(self, name_or_object: Union[str, M]) -> str:
        return f"{self._PATH}/{quote(self._name(name_or_object), safe='')}"

    def _create(self, obj: M) -> M:
        metadata = getattr(obj, "metadata", None)
        if metadata is None or not metadata.name:
            raise ValueError(f"{self._KIND}.metadata.name is required.")
        if getattr(obj, "spec", None) is None:
            raise ValueError(f"{self._KIND}.spec is required.")
        body_metadata: Dict[str, Any] = {"name": metadata.name}
        if metadata.visibility:
            body_metadata["visibility"] = metadata.visibility
        body = {"metadata": body_metadata, "spec": dump_model(obj.spec)}
        return self.ensure_type(self._post(self._PATH, json=body), self._MODEL)

    def list_all(self) -> List[M]:
        """Return the objects you can see, sorted by name."""
        return self.ensure_list(self._get(self._PATH), self._MODEL)

    def get(self, name_or_object: Union[str, M]) -> M:
        return self.ensure_type(self._get(self._path(name_or_object)), self._MODEL)

    def delete(self, name_or_object: Union[str, M]) -> bool:
        """Delete it. Until the server has cleaned up its sandboxes,
        :meth:`get` still returns it with its current state."""
        return self.ensure_ok(self._delete(self._path(name_or_object)))

    def wait_for_state(
        self,
        name_or_object: Union[str, M],
        states: Iterable[str],
        *,
        timeout: float = 600,
        interval: float = 2,
    ) -> M:
        """Poll until ``status.state`` is one of ``states`` and return the
        object. Raises ``TimeoutError`` after ``timeout`` seconds."""
        wanted = {str(getattr(s, "value", s)) for s in states}
        deadline = time.monotonic() + timeout
        while True:
            obj = self.get(name_or_object)
            status = getattr(obj, "status", None)
            state = status.state if status else None
            if state in wanted:
                return obj
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"{self._KIND.capitalize()} {self._name(name_or_object)} is"
                    f" {state or 'unknown'} after {timeout:g}s, not"
                    f" {' or '.join(sorted(wanted))}."
                )
            time.sleep(interval)

    def wait_for_deletion(
        self,
        name_or_object: Union[str, M],
        *,
        timeout: float = 600,
        interval: float = 2,
    ) -> None:
        """Poll until it is gone. Raises ``TimeoutError`` after ``timeout``."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                self.get(name_or_object)
            except ClientError as e:
                if e.response.status_code == 404:
                    return
                raise
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"{self._KIND.capitalize()} {self._name(name_or_object)} still"
                    f" exists after {timeout:g}s."
                )
            time.sleep(interval)

    def list_sandboxes(
        self,
        name_or_object: Union[str, M],
        *,
        states: Optional[Iterable[str]] = None,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
    ) -> AgentSandboxInventory:
        """Return a page of its sandboxes, newest first.

        This reads with your workspace login, no run token. ``states`` keeps
        sandboxes in any of the given states; ``page_size`` is 1 to 500
        (default 100).
        """
        params: Dict[str, Any] = {}
        if states:
            params["state"] = list(states)
        if page is not None:
            params["page"] = page
        if page_size is not None:
            params["page_size"] = page_size
        response = self._get(f"{self._path(name_or_object)}/sandboxes", params=params)
        return self.ensure_type(response, AgentSandboxInventory)


class AgentSandboxRunAPI(_AgentSandboxObjectAPI[LeptonAgentSandboxRun]):
    """Create, change and remove agent sandbox runs (``client.agent_sandbox_run``).

    :meth:`get` and :meth:`list_all` show token values to the run owner and
    workspace admins only; others read ``***``.
    """

    _PATH = "/agent-sandbox-runs"
    _MODEL = LeptonAgentSandboxRun
    _KIND = "run"

    def create(self, run: LeptonAgentSandboxRun) -> LeptonAgentSandboxRun:
        """Create a run and return it, with its token values.

        ``run.metadata`` takes ``name`` and, optionally, ``visibility``. See
        :class:`~leptonai.api.v2.types.agent_sandbox.LeptonAgentSandboxRunUserSpec`
        for the spec.
        """
        if run.spec is not None:
            for token in run.spec.api_tokens or []:
                check_agent_sandbox_api_token(token.value)
        return self._create(run)

    def update(
        self,
        name_or_run: RunLike,
        *,
        max_concurrent: Optional[int] = None,
        max_on_demand: Optional[int] = None,
        deadline: Optional[TimeLike] = None,
        labels: Optional[Dict[str, str]] = None,
        desired: Optional[Union[str, AgentSandboxRunDesired]] = None,
        api_tokens: Optional[Iterable[Union[str, AgentSandboxRunAPIToken]]] = None,
        resource_version: Optional[str] = None,
    ) -> LeptonAgentSandboxRun:
        """Change a run and return it.

        Only the given fields change; ``labels`` and ``api_tokens`` replace
        the whole map or list. ``deadline`` can only be extended. To add or
        remove one token, use :meth:`add_api_token` and
        :meth:`remove_api_token` instead of replacing the list.

        Replacing ``api_tokens`` is guarded by the run's
        ``metadata.resource_version``: pass the version of the run you read
        (or the run itself), else this reads it first. A run changed since
        that read answers 409; read it again and retry.
        """
        spec: Dict[str, Any] = {}
        if max_concurrent is not None:
            spec["max_concurrent"] = max_concurrent
        if max_on_demand is not None:
            spec["max_on_demand"] = max_on_demand
        if deadline is not None:
            spec["deadline"] = to_unix_ms(deadline)
        if labels is not None:
            spec["labels"] = dict(labels)
        if desired is not None:
            spec["desired"] = AgentSandboxRunDesired(desired).value
        if api_tokens is not None:
            if isinstance(api_tokens, (str, AgentSandboxRunAPIToken)):
                raise TypeError("api_tokens must be a list of tokens.")
            values = [
                t.value if isinstance(t, AgentSandboxRunAPIToken) else t
                for t in api_tokens
            ]
            if any(v == "***" for v in values):
                raise ValueError(
                    "api_tokens holds a masked value; only the run owner or a"
                    " workspace admin can read and change the tokens."
                )
            spec["api_tokens"] = [{"value": v} for v in values]
            if resource_version is None:
                resource_version = _resource_version(name_or_run) or _resource_version(
                    self.get(name_or_run)
                )
        if not spec:
            raise ValueError("Nothing to update.")
        headers = {"If-Match": resource_version} if resource_version else None
        response = self._patch(
            self._path(name_or_run), json={"spec": spec}, headers=headers
        )
        return self.ensure_type(response, LeptonAgentSandboxRun)

    def drain(self, name_or_run: RunLike) -> LeptonAgentSandboxRun:
        """Stop new sandboxes; live ones keep running. Cannot be undone."""
        return self.update(name_or_run, desired=AgentSandboxRunDesired.DRAINING)

    def close(self, name_or_run: RunLike) -> LeptonAgentSandboxRun:
        """Close a run: its sandboxes are deleted. Cannot be undone."""
        return self.update(name_or_run, desired=AgentSandboxRunDesired.CLOSED)

    def add_api_token(self, name_or_run: RunLike, token: Optional[str] = None) -> str:
        """Add a token to a run and return its value.

        Without ``token`` a random one is generated. Adding a token the run
        already has changes nothing. Only the run owner or a workspace admin
        may add tokens.
        """
        value = token if token is not None else generate_agent_sandbox_api_token()
        check_agent_sandbox_api_token(value)
        response = self._post(
            f"{self._path(name_or_run)}/api-tokens", json={"api_token": value}
        )
        self.ensure_ok(response)
        return value

    def remove_api_token(
        self, name_or_run: RunLike, token_or_id: str
    ) -> LeptonAgentSandboxRun:
        """Remove a token, given its value or its 16-character ID.

        Removing a token the run does not have changes nothing. Sandboxes
        stop accepting a removed token within seconds.
        """
        if not token_or_id:
            raise ValueError("A token or token ID is required.")
        token_id = (
            token_or_id
            if AGENT_SANDBOX_API_TOKEN_ID_PATTERN.match(token_or_id)
            else agent_sandbox_api_token_id(token_or_id)
        )
        response = self._delete(f"{self._path(name_or_run)}/api-tokens/{token_id}")
        return self.ensure_type(response, LeptonAgentSandboxRun)

    def get_api_token(self, name_or_run: RunLike) -> str:
        """Return a token value of the run, for the sandbox lifecycle API.

        Raises ``ValueError`` when the run has no token, or when you are
        neither its owner nor a workspace admin and so read masked values.
        """
        run = name_or_run
        if not (isinstance(run, LeptonAgentSandboxRun) and _unmasked_tokens(run)):
            run = self.get(name_or_run)
        tokens = _unmasked_tokens(run)
        if tokens:
            return tokens[0]
        if run.spec and run.spec.api_tokens:
            raise ValueError(
                f"The tokens of run {self._name(run)} are masked: only its owner"
                " or a workspace admin can read them."
            )
        raise ValueError(f"Run {self._name(run)} has no API token; add one.")

    def lifecycle(
        self,
        name_or_run: RunLike,
        token: Optional[str] = None,
        *,
        timeout: float = 60,
    ) -> SandboxLifecycleAPI:
        """Return the lifecycle API of a run, to create and manage its sandboxes.

        Without ``token`` this reads one of the run's tokens, which needs the
        run owner or a workspace admin.
        """
        if token is None:
            token = self.get_api_token(name_or_run)
        return SandboxLifecycleAPI(
            lifecycle_url(self._client.url), token, timeout=timeout
        )

    def available_priorities(self, name_or_run: RunLike) -> AgentSandboxPriorityList:
        """Return the priorities the run's on-demand sandboxes may use."""
        response = self._get(f"{self._path(name_or_run)}/available-priorities")
        return self.ensure_type(response, AgentSandboxPriorityList)

    def audit(
        self,
        name_or_run: RunLike,
        *,
        start: Optional[TimeLike] = None,
        end: Optional[TimeLike] = None,
        limit: Optional[int] = None,
    ) -> AgentSandboxRunAuditReport:
        """Return the run's audit report: sandbox lifecycle calls and token
        changes, oldest first. Only the run owner or a workspace admin may
        read it.

        ``start`` defaults to the run's creation and ``end`` to 31 days later
        or now; the window is at most 31 days. ``limit`` is 1 to 10000
        (default 1000); ``truncated`` tells whether entries were cut.
        A negative ``timedelta`` counts back from now.
        """
        params: Dict[str, Any] = {}
        if start is not None:
            params["start"] = to_unix_ms(start)
        if end is not None:
            params["end"] = to_unix_ms(end)
        if limit is not None:
            params["limit"] = limit
        response = self._get(f"{self._path(name_or_run)}/audit", params=params)
        return self.ensure_type(response, AgentSandboxRunAuditReport)


class AgentSandboxPoolAPI(_AgentSandboxObjectAPI[LeptonAgentSandboxPool]):
    """Create, resize and remove agent sandbox pools (``client.agent_sandbox_pool``).

    A pool keeps warm Pods of one image and resource shape on a node group.
    A sandbox created from it starts in seconds and inherits the pool's
    environment, mounts, priority and reservation.
    """

    _PATH = "/agent-sandbox-pools"
    _MODEL = LeptonAgentSandboxPool
    _KIND = "pool"

    def create(self, pool: LeptonAgentSandboxPool) -> LeptonAgentSandboxPool:
        """Create a pool and return it.

        ``pool.metadata`` takes ``name`` and, optionally, ``visibility``. See
        :class:`~leptonai.api.v2.types.agent_sandbox.LeptonAgentSandboxPoolUserSpec`
        for the spec. The pool is usable once its state is ``Ready``.
        """
        return self._create(pool)

    def update(
        self,
        name_or_pool: Union[str, LeptonAgentSandboxPool],
        *,
        pool_min: Optional[int] = None,
        pool_max: Optional[int] = None,
        buffer_min: Optional[int] = None,
        buffer_max: Optional[int] = None,
        desired: Optional[Union[str, AgentSandboxPoolDesired]] = None,
    ) -> LeptonAgentSandboxPool:
        """Resize a pool, or drain it with ``desired="Draining"``.

        Only the capacity and ``desired`` change after create. A draining
        pool cannot be resized or reactivated.
        """
        spec: Dict[str, Any] = {}
        for key, value in (
            ("pool_min", pool_min),
            ("pool_max", pool_max),
            ("buffer_min", buffer_min),
            ("buffer_max", buffer_max),
        ):
            if value is not None:
                spec[key] = value
        if desired is not None:
            spec["desired"] = AgentSandboxPoolDesired(desired).value
        if not spec:
            raise ValueError("Nothing to update.")
        response = self._patch(self._path(name_or_pool), json={"spec": spec})
        return self.ensure_type(response, LeptonAgentSandboxPool)

    def drain(
        self, name_or_pool: Union[str, LeptonAgentSandboxPool]
    ) -> LeptonAgentSandboxPool:
        """Stop the pool from serving new sandboxes and let its warm Pods go.
        Sandboxes already taken keep running. Cannot be undone."""
        return self.update(name_or_pool, desired=AgentSandboxPoolDesired.DRAINING)


def _resource_version(name_or_run: RunLike) -> Optional[str]:
    if isinstance(name_or_run, LeptonAgentSandboxRun) and name_or_run.metadata:
        return name_or_run.metadata.resource_version or None
    return None


def _unmasked_tokens(run: LeptonAgentSandboxRun) -> List[str]:
    tokens = (run.spec.api_tokens if run.spec else None) or []
    return [t.value for t in tokens if not t.masked]
