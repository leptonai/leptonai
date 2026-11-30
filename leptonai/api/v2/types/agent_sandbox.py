# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Types of the agent sandbox run and pool APIs.

A run groups the sandboxes of one job, such as an RL training run or an
evaluation. It fixes where on-demand sandboxes run (a dedicated node group and
its resource shapes), bounds how many may be live, sets a deadline, and holds
the API tokens that authenticate the sandbox lifecycle API.

A pool keeps warm sandbox Pods of one image and shape ready, so a sandbox
created from it starts in seconds.

The server decodes request bodies strictly and rejects unknown fields, so
requests are serialized without unset fields. Times are Unix milliseconds.
"""

import hashlib
import re
import secrets
from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .affinity import LeptonResourceAffinity
from .deployment import EnvVar, Mount, QueueConfig, ReservationConfig

# A run API token: 32 to 64 letters, digits, ".", "_", "~" or "-". A token
# added to a run also needs at least 12 distinct characters.
AGENT_SANDBOX_API_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9._~-]{32,64}$")
AGENT_SANDBOX_API_TOKEN_MIN_DISTINCT = 12
AGENT_SANDBOX_MAX_API_TOKENS = 8
# The ID of a token: 16 lowercase hex characters.
AGENT_SANDBOX_API_TOKEN_ID_PATTERN = re.compile(r"^[0-9a-f]{16}$")
# What the server shows instead of a token value to anyone but the run owner.
AGENT_SANDBOX_MASKED_TOKEN = "***"


def generate_agent_sandbox_api_token() -> str:
    """Return a new random run API token (43 URL-safe characters)."""
    return secrets.token_urlsafe(32)


def agent_sandbox_api_token_id(value: str) -> str:
    """Return the ID of a run API token.

    The ID is the first 16 hex characters of the SHA-256 of the value. Audit
    records and the token removal route use it, so a token value never has
    to appear in a URL or a log.
    """
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def check_agent_sandbox_api_token(value: str) -> None:
    """Raise ``ValueError`` if the server would refuse ``value`` as a new token."""
    if not AGENT_SANDBOX_API_TOKEN_PATTERN.match(value or ""):
        raise ValueError(
            "A run API token must be 32 to 64 letters, digits, '.', '_', '~' or '-'."
        )
    if len(set(value)) < AGENT_SANDBOX_API_TOKEN_MIN_DISTINCT:
        raise ValueError(
            "A run API token must hold at least"
            f" {AGENT_SANDBOX_API_TOKEN_MIN_DISTINCT} distinct characters."
        )


class AgentSandboxRunState(str, Enum):
    """Values of a run's ``status.state``."""

    PENDING = "Pending"
    ACTIVE = "Active"
    DRAINING = "Draining"
    CLOSING = "Closing"
    CLOSED = "Closed"
    CLEANUP_BLOCKED = "CleanupBlocked"


class AgentSandboxRunDesired(str, Enum):
    """Values of a run's ``spec.desired``. A run moves one way only:
    Active to Draining or Closed, and Draining to Closed."""

    ACTIVE = "Active"
    DRAINING = "Draining"
    CLOSED = "Closed"


class AgentSandboxMetadata(BaseModel):
    """Metadata of a run or a pool. ``id`` equals ``name``."""

    model_config = ConfigDict(populate_by_name=True)

    name: Optional[str] = None
    id_: Optional[str] = Field(default=None, alias="id")
    created_at: Optional[int] = None
    created_by: Optional[str] = None
    owner: Optional[str] = None
    last_modified_by: Optional[str] = None
    last_modified_at: Optional[int] = None
    # "public" (the default) or "private". Set at create only.
    visibility: Optional[str] = None
    # Runs only. Changes on every write; the If-Match value of an update.
    resource_version: Optional[str] = None


class AgentSandboxCondition(BaseModel):
    type: Optional[str] = None
    status: Optional[str] = None
    reason: Optional[str] = None
    message: Optional[str] = None
    last_transition_time: Optional[int] = None


class AgentSandboxRunSource(BaseModel):
    """The job a run belongs to. ``system`` is a DNS-1123 label such as
    ``rl-trainer``; ``id`` is 1 to 128 letters, digits, ``.``, ``_`` or ``-``."""

    system: str
    id: str


class AgentSandboxResourceClass(BaseModel):
    resource_shape: str


class AgentSandboxRunAPIToken(BaseModel):
    """A run API token.

    Its value authenticates the sandbox lifecycle API in the
    ``OPEN-SANDBOX-API-KEY`` header. Callers other than the run owner and
    workspace admins read ``"***"``. ``repr`` never shows the value.
    """

    value: str

    @property
    def masked(self) -> bool:
        return self.value == AGENT_SANDBOX_MASKED_TOKEN

    @property
    def token_id(self) -> Optional[str]:
        """The token's ID, or ``None`` when the value is masked."""
        return None if self.masked else agent_sandbox_api_token_id(self.value)

    def __repr__(self) -> str:
        shown = self.token_id or AGENT_SANDBOX_MASKED_TOKEN
        return f"AgentSandboxRunAPIToken(id={shown!r})"

    __str__ = __repr__


def _tokens_from_strings(value: Any) -> Any:
    if isinstance(value, (list, tuple)):
        return [{"value": v} if isinstance(v, str) else v for v in value]
    return value


class LeptonAgentSandboxRunUserSpec(BaseModel):
    """The spec of a run.

    Required at create: ``source``, ``dedicated_node_group``,
    ``resource_classes`` (1 to 32 distinct shapes of the node group),
    ``max_concurrent`` and ``deadline`` (at most 30 days ahead).

    Fixed after create: ``source``, ``dedicated_node_group``,
    ``resource_classes``, ``image_pull_secrets`` and ``reservation_config``.
    On-demand sandboxes of the run use its image pull secrets and
    reservation; their priority, affinity and mounts are set per sandbox.

    Changeable: ``max_concurrent``, ``max_on_demand`` (0 to
    ``max_concurrent``; it defaults to ``max_concurrent``), ``deadline``
    (extend only), ``labels`` (at most 16, without a prefix), ``desired``
    and ``api_tokens`` (at most 8; only the run owner or a workspace admin may
    change them). Without ``api_tokens`` at create the server generates one.
    """

    source: Optional[AgentSandboxRunSource] = None
    dedicated_node_group: Optional[str] = None
    reservation_config: Optional[ReservationConfig] = None
    resource_classes: Optional[List[AgentSandboxResourceClass]] = None
    image_pull_secrets: Optional[List[str]] = None
    max_concurrent: Optional[int] = None
    max_on_demand: Optional[int] = None
    deadline: Optional[int] = None
    api_tokens: Optional[List[AgentSandboxRunAPIToken]] = None
    labels: Optional[Dict[str, str]] = None
    # An AgentSandboxRunDesired value.
    desired: Optional[str] = None

    @field_validator("api_tokens", mode="before")
    @classmethod
    def accept_token_strings(cls, value: Any) -> Any:
        return _tokens_from_strings(value)


class AgentSandboxResolvedResourceClass(BaseModel):
    """A resource class as the server resolved it at create."""

    resource_shape: Optional[str] = None
    # CPU and memory limits follow the node the sandbox lands on.
    is_adaptive: Optional[bool] = None
    requests: Optional[Dict[str, str]] = None
    limits: Optional[Dict[str, str]] = None
    gpu_count: Optional[int] = None
    gpu_type: Optional[str] = None


class AgentSandboxRunCounts(BaseModel):
    # Live sandboxes of the run, those being deleted excluded.
    live: Optional[int] = None


class LeptonAgentSandboxRunStatus(BaseModel):
    resource_classes: Optional[List[AgentSandboxResolvedResourceClass]] = None
    observed_generation: Optional[int] = None
    # An AgentSandboxRunState value.
    state: Optional[str] = None
    closed_at: Optional[int] = None
    counts: Optional[AgentSandboxRunCounts] = None
    conditions: Optional[List[AgentSandboxCondition]] = None


class LeptonAgentSandboxRun(BaseModel):
    metadata: Optional[AgentSandboxMetadata] = None
    spec: Optional[LeptonAgentSandboxRunUserSpec] = None
    status: Optional[LeptonAgentSandboxRunStatus] = None


class AgentSandboxPriority(BaseModel):
    name: str
    description: Optional[str] = None
    value: Optional[int] = None


class AgentSandboxPriorityList(BaseModel):
    """The priorities a run's on-demand sandboxes may use.

    An empty ``items`` means none is available. With items and an empty
    ``default``, a create must name a priority.
    """

    default: Optional[str] = None
    items: List[AgentSandboxPriority] = Field(default_factory=list)


class AgentSandboxPlacement(BaseModel):
    # Empty until known.
    pod: Optional[str] = None
    node: Optional[str] = None


class AgentSandboxInventoryItem(BaseModel):
    """One sandbox of a run or a pool, as the workspace API reports it."""

    id: str
    run: Optional[str] = None
    run_uid: Optional[str] = None
    # Pool inventory only: the run is gone, and ``run`` names the deleted run.
    orphaned: Optional[bool] = None
    state: Optional[str] = None
    reason: Optional[str] = None
    message: Optional[str] = None
    # "on-demand" or "pool".
    mode: Optional[str] = None
    # The pool's native name; empty for an on-demand sandbox.
    pool_ref: Optional[str] = None
    metadata: Optional[Dict[str, str]] = None
    # The priority and reservation the sandbox was placed with, when known.
    queue_config: Optional[QueueConfig] = None
    reservation_config: Optional[ReservationConfig] = None
    created_at: Optional[int] = None
    expires_at: Optional[int] = None
    placement: Optional[AgentSandboxPlacement] = None


class AgentSandboxInventory(BaseModel):
    """A page of a run's or a pool's sandboxes, newest first."""

    items: List[AgentSandboxInventoryItem] = Field(default_factory=list)
    # Sandboxes per state, before the state filter and paging.
    counts: Dict[str, int] = Field(default_factory=dict)
    # Sandboxes that match the state filter.
    total: int = 0
    page: int = 1
    page_size: int = 100


class AgentSandboxRunAuditEntry(BaseModel):
    """One entry of a run's audit report.

    ``type`` is ``lifecycle`` (a sandbox create, delete, renew, metadata
    change or endpoint read), ``token`` (a token added or removed) or
    ``exec`` (an access through the execution endpoint).
    """

    timestamp: int
    type: str
    # lifecycle
    action: Optional[str] = None
    sandbox_id: Optional[str] = None
    request_id: Optional[str] = None
    token_id: Optional[str] = None
    mode: Optional[str] = None
    outcome: Optional[str] = None
    http_status: Optional[int] = None
    error_code: Optional[str] = None
    expires_at: Optional[int] = None
    # token
    operation: Optional[str] = None
    user: Optional[str] = None
    role: Optional[str] = None
    token_ids_added: Optional[List[str]] = None
    token_ids_removed: Optional[List[str]] = None
    # exec
    port: Optional[int] = None
    method: Optional[str] = None
    path: Optional[str] = None
    status: Optional[int] = None
    duration_ms: Optional[int] = None


class AgentSandboxRunAuditReport(BaseModel):
    run: str
    run_uid: Optional[str] = None
    start: int
    end: int
    # False while no execution access log is available: then the report has
    # no exec entries, which does not mean there was no access.
    exec_access_available: bool = False
    entries: List[AgentSandboxRunAuditEntry] = Field(default_factory=list)
    truncated: bool = False


class AgentSandboxPoolState(str, Enum):
    """Values of a pool's ``status.state``."""

    PREPARING = "Preparing"
    READY = "Ready"
    DRAINING = "Draining"
    DRAINED = "Drained"
    FAILED = "Failed"


class AgentSandboxPoolDesired(str, Enum):
    """Values of a pool's ``spec.desired``; Active to Draining is one way."""

    ACTIVE = "Active"
    DRAINING = "Draining"


# The one service of a pool is named "main".
AGENT_SANDBOX_POOL_SERVICE = "main"


class AgentSandboxPoolService(BaseModel):
    name: str = AGENT_SANDBOX_POOL_SERVICE
    # Used exactly as written; give a digest for identical content.
    image: str
    # The command a sandbox from the pool runs when it gives none.
    command: Optional[List[str]] = None


class AgentSandboxPoolResources(BaseModel):
    resource_shape: str
    # Node selection within the pool's node group.
    affinity: Optional[LeptonResourceAffinity] = None


class LeptonAgentSandboxPoolUserSpec(BaseModel):
    """The spec of a pool.

    Required at create: ``dedicated_node_group``, ``services`` (exactly one,
    named ``main``), ``resources.resource_shape`` and ``pool_max`` (at most
    20,000).

    Only the capacity (``pool_min``, ``pool_max``, ``buffer_min``,
    ``buffer_max``) and ``desired`` change after create; they must satisfy
    ``0 <= pool_min <= pool_max`` and ``0 <= buffer_min <= buffer_max <=
    pool_max``. ``pool_min`` and ``buffer_min`` default to 0 and
    ``buffer_max`` to ``buffer_min``. The buffer is the number of idle warm
    Pods the pool keeps.
    """

    dedicated_node_group: Optional[str] = None
    services: Optional[List[AgentSandboxPoolService]] = None
    resources: Optional[AgentSandboxPoolResources] = None
    envs: Optional[List[EnvVar]] = None
    mounts: Optional[List[Mount]] = None
    image_pull_secrets: Optional[List[str]] = None
    queue_config: Optional[QueueConfig] = None
    reservation_config: Optional[ReservationConfig] = None
    pool_min: Optional[int] = None
    pool_max: Optional[int] = None
    buffer_min: Optional[int] = None
    buffer_max: Optional[int] = None
    # An AgentSandboxPoolDesired value.
    desired: Optional[str] = None


class AgentSandboxFrozenProfile(BaseModel):
    """The image and resources the server admitted at create; fixed."""

    is_adaptive: Optional[bool] = None
    image: Optional[str] = None
    requests: Optional[Dict[str, str]] = None
    limits: Optional[Dict[str, str]] = None
    gpu_count: Optional[int] = None
    gpu_type: Optional[str] = None


class AgentSandboxPoolSupply(BaseModel):
    total: Optional[int] = None
    allocated: Optional[int] = None
    available: Optional[int] = None
    observed_at: Optional[int] = None


class LeptonAgentSandboxPoolStatus(BaseModel):
    frozen_profile: Optional[AgentSandboxFrozenProfile] = None
    profile_hash: Optional[str] = None
    observed_generation: Optional[int] = None
    # An AgentSandboxPoolState value.
    state: Optional[str] = None
    # The name a sandbox create's poolRef extension takes; empty until set.
    native_pool_name: Optional[str] = None
    supply: Optional[AgentSandboxPoolSupply] = None
    conditions: Optional[List[AgentSandboxCondition]] = None


class LeptonAgentSandboxPool(BaseModel):
    metadata: Optional[AgentSandboxMetadata] = None
    spec: Optional[LeptonAgentSandboxPoolUserSpec] = None
    status: Optional[LeptonAgentSandboxPoolStatus] = None
