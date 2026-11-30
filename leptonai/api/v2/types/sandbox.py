# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Types of the agent sandbox lifecycle API.

The lifecycle API serves the OpenSandbox protocol, whose JSON uses camelCase,
plus a Lepton create that uses snake_case. Field names here are snake_case;
aliases carry the wire names.
"""

from datetime import datetime
from enum import Enum
from typing import Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field

from .deployment import Mount

# The port of the sandbox's command execution daemon (execd).
SANDBOX_EXECD_PORT = 44772
# The port of the sandbox's egress sidecar.
SANDBOX_EGRESS_PORT = 18080
# The metadata label that holds a create's request ID.
SANDBOX_REQUEST_ID_METADATA = "lepton.ai/request-id"


class SandboxState(str, Enum):
    """Values of ``Sandbox.status.state``."""

    PENDING = "Pending"
    ALLOCATED = "Allocated"
    RUNNING = "Running"
    STOPPING = "Stopping"
    TERMINATED = "Terminated"
    FAILED = "Failed"


class _Wire(BaseModel):
    model_config = ConfigDict(populate_by_name=True)


class SandboxNetworkRule(_Wire):
    """An egress rule.

    ``target`` is a DNS name, ``*.`` and a DNS name, an IP address or a CIDR
    prefix. ``ports`` (1 to 256 ports) needs an IP or CIDR target, or no
    target for a rule on ports alone.
    """

    action: str
    target: Optional[str] = None
    ports: Optional[List[int]] = None


class SandboxNetworkPolicy(_Wire):
    """An egress policy: rules first, then ``default_action``.

    ``default_action`` is ``allow`` or ``deny``; omitted, it is ``deny``.
    """

    default_action: Optional[str] = Field(default=None, alias="defaultAction")
    egress: List[SandboxNetworkRule] = Field(default_factory=list)


class SandboxCreated(BaseModel):
    """A created sandbox, as the create returns it. It is ``Running``.

    Times are Unix milliseconds. ``joined`` is true when the create found
    the sandbox of an earlier create with the same request ID.
    """

    id: str
    state: Optional[str] = None
    resource_shape: Optional[str] = None
    pool: Optional[str] = None
    request_id: Optional[str] = None
    metadata: Dict[str, str] = Field(default_factory=dict)
    created_at: Optional[int] = None
    expires_at: Optional[int] = None
    mounts: Optional[List[Mount]] = None
    joined: bool = False


class SandboxImage(_Wire):
    uri: Optional[str] = None


class SandboxStatus(_Wire):
    # A SandboxState value.
    state: Optional[str] = None
    reason: Optional[str] = None
    message: Optional[str] = None
    last_transition_at: Optional[datetime] = Field(
        default=None, alias="lastTransitionAt"
    )


class SandboxAllocation(_Wire):
    """Where a pooled sandbox's Pod came from."""

    mode: Optional[str] = None
    pool_ref: Optional[str] = Field(default=None, alias="poolRef")
    state: Optional[str] = None


class SandboxMount(_Wire):
    from_: str = Field(alias="from")
    path: Optional[str] = None
    mount_path: Optional[str] = Field(default=None, alias="mountPath")
    read_only: Optional[bool] = Field(default=None, alias="readOnly")


class Sandbox(_Wire):
    """A sandbox as the lifecycle API reads it."""

    id: str
    image: Optional[SandboxImage] = None
    entrypoint: Optional[List[str]] = None
    metadata: Dict[str, str] = Field(default_factory=dict)
    status: Optional[SandboxStatus] = None
    created_at: Optional[datetime] = Field(default=None, alias="createdAt")
    expires_at: Optional[datetime] = Field(default=None, alias="expiresAt")
    allocation: Optional[SandboxAllocation] = None
    # The on-demand sandbox's own mounts.
    mounts: Optional[List[SandboxMount]] = None

    @property
    def state(self) -> Optional[str]:
        return self.status.state if self.status else None


class SandboxPagination(_Wire):
    page: int = 1
    page_size: int = Field(default=20, alias="pageSize")
    total_items: int = Field(default=0, alias="totalItems")
    total_pages: int = Field(default=0, alias="totalPages")
    has_next_page: bool = Field(default=False, alias="hasNextPage")


class SandboxList(_Wire):
    items: List[Sandbox] = Field(default_factory=list)
    pagination: SandboxPagination = Field(default_factory=SandboxPagination)


class SandboxEndpoint(_Wire):
    """Where to reach a sandbox port.

    Send requests to :attr:`url` with :attr:`headers`. The headers hold the
    sandbox's access credentials: do not log them.
    """

    endpoint: str
    headers: Dict[str, str] = Field(default_factory=dict)

    @property
    def url(self) -> str:
        if "://" in self.endpoint:
            return self.endpoint
        return "https://" + self.endpoint

    def __repr__(self) -> str:
        return f"SandboxEndpoint(endpoint={self.endpoint!r}, headers=<hidden>)"

    __str__ = __repr__


class SandboxNetworkPolicyStatus(_Wire):
    """The egress policy of a running sandbox, or the result of a change.

    ``mode`` is the sidecar's, such as ``allow_all``, ``enforcing`` or
    ``deny_all``. A read carries the ``policy``; a change may leave it out:
    read it again with ``get_network_policy``.
    """

    status: Optional[str] = None
    mode: Optional[str] = None
    enforcement_mode: Optional[str] = Field(default=None, alias="enforcementMode")
    policy: Optional[SandboxNetworkPolicy] = None
    reason: Optional[str] = None


class SandboxDiagnosticContext(_Wire):
    """Where a sandbox runs, for operators."""

    sandbox_id: Optional[str] = Field(default=None, alias="sandboxId")
    state: Optional[str] = None
    backend_type: Optional[str] = Field(default=None, alias="backendType")
    # namespace, workloadName, workloadUid, and podName when known.
    backend_identifiers: Dict[str, str] = Field(
        default_factory=dict, alias="backendIdentifiers"
    )


class SandboxDiagnosticContent(_Wire):
    """A sandbox's logs or Kubernetes events, as text.

    Token values in text the platform generates are masked; ``truncated``
    tells whether the text was cut to its size bound.
    """

    sandbox_id: Optional[str] = Field(default=None, alias="sandboxId")
    kind: Optional[str] = None
    scope: Optional[str] = None
    content_type: Optional[str] = Field(default=None, alias="contentType")
    content: str = ""
    content_length: Optional[int] = Field(default=None, alias="contentLength")
    truncated: bool = False
    warnings: List[str] = Field(default_factory=list)
