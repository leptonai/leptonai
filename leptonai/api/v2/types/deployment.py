from enum import Enum
from pydantic import BaseModel, Field, StrictBool
from typing import Optional, List, Union, Dict, Any
from loguru import logger

from leptonai.config import compatible_field_validator, v2only_field_validator

from .affinity import LeptonResourceAffinity
from .common import Metadata, LeptonUserSecurityContext
from .auth import AuthConfig
from .ingress import LoadBalanceConfig

DEFAULT_STORAGE_VOLUME_NAME = "default"


class ReservationConfig(BaseModel):
    reservation_id: Optional[str] = None
    allow_burst_to_other_reservations: Optional[bool] = None


class EnvValue(BaseModel):
    secret_name_ref: Optional[str] = None


class EnvVar(BaseModel):
    name: str
    value: Optional[str] = None
    value_from: Optional[EnvValue] = None


class MountOptions(BaseModel):
    local_cache_size_mib: Optional[int] = None
    read_only: Optional[bool] = None


class Mount(BaseModel):
    path: Optional[str] = None
    from_: str = Field(..., alias="from")
    mount_path: str
    mount_options: Optional[MountOptions] = None
    read_only: Optional[bool] = None


class DataSourceAttachment(BaseModel):
    attach_with: Optional[str] = None
    mode: str
    profile_name: Optional[str] = None


class StorageAttachment(BaseModel):
    data_source_name: str
    attachments: List[DataSourceAttachment]


class ContainerPortExposeStrategy(str, Enum):
    HOST_PORT_MAPPING = "HostPortMapping"
    INGRESS_PROXY = "IngressProxy"


class ContainerPort(BaseModel):
    """
    The port spec of a Lepton Job.
    """

    name: Optional[str] = None
    container_port: int
    expose_strategies: Optional[List[ContainerPortExposeStrategy]] = None
    protocol: Optional[str] = None
    # Ingress routing hint on the new endpoint component ports ("http" or "grpc";
    # EndpointContainerPort.app_protocol). Carried through translation so an
    # image-only endpoint update does not drop the live value. Unused by the
    # legacy /deployments path.
    app_protocol: Optional[str] = None
    host_port: Optional[int] = None
    enable_load_balancer: Optional[bool] = None

    @compatible_field_validator("container_port")
    def validate_container_port(cls, v):
        if v is None or v <= 0 or v > 65535:
            raise ValueError("Invalid port number. Port must be between 1 and 65535.")
        return v

    @compatible_field_validator("protocol")
    def validate_protocol(cls, v):
        return _validate_protocol_value(v)


class ContainerPortStatus(BaseModel):
    name: Optional[str] = None
    container_port: int
    host_port: Optional[int] = None
    external_endpoint: Optional[str] = None
    protocol: Optional[str] = None

    @compatible_field_validator("protocol")
    def validate_protocol(cls, v):
        return _validate_protocol_value(v)


def _validate_protocol_value(v: Optional[str]):
    if v and v.lower() not in ["tcp", "udp", "sctp"]:
        raise ValueError(
            f"Invalid protocol: {v}. Protocol must be either TCP, UDP, or SCTP."
        )
    return v if v is None else v.upper()


class LeptonContainer(BaseModel):
    """
    The container spec of a Lepton Job.
    """

    image: Optional[str] = None
    ports: Optional[List[ContainerPort]] = None
    command: Optional[List[str]] = None


class LeptonMetrics(BaseModel):
    """
    The metrics spec of a Lepton Job.
    """

    disable_pulling_from_replica: Optional[bool] = None


# Spec to hold resource requirements
class ResourceRequirement(BaseModel):
    resource_shape: Optional[str] = None

    # resource requirements per replica
    cpu: Optional[float] = None
    memory: Optional[int] = None
    ephemeral_storage_in_gb: Optional[int] = None
    accelerator_type: Optional[str] = None
    accelerator_num: Optional[float] = None

    shared_memory_size: Optional[int] = None

    # Deprecated: Please use affinity.
    resourse_affinity: Optional[str] = None

    affinity: Optional[LeptonResourceAffinity] = None
    min_replicas: Optional[int] = None
    max_replicas: Optional[int] = None
    host_network: Optional[bool] = None

    @compatible_field_validator("resource_shape")
    def validate_resource_shape(cls, v):
        if v is None:
            return v
        v = v.lower()
        # due to the following message being a bit too noisy, we will comment it out
        # for now till a later time when the resource shapes are more constrained.
        # if v not in VALID_SHAPES:
        #     # We will check if the user passed in a valid shape, and if not, we will
        #     # print a warning.
        #     # However, we do not want to directly go to an error, because there might
        #     # be cases when the CLI and the cloud service is out of sync. For example
        #     # if the user environment has an older version of the CLI while the cloud
        #     # service has been updated to support more shapes, we want to allow the
        #     # user to use the new shapes. One can simply ignore the warning and proceed.
        #     warnings.warn(
        #         "It seems that you passed in a non-standard resource shape"
        #         f" {v}. Valid shapes supported by the CLI are:\n"
        #         f" {', '.join(VALID_SHAPES)}"
        #     )
        return v

    @compatible_field_validator("min_replicas")
    def validate_min_replicas(cls, min_replicas):
        if min_replicas is None:
            return min_replicas
        if min_replicas < 0:
            raise ValueError(
                f"min_replicas must be non-negative. Found {min_replicas}."
            )
        return min_replicas

    @v2only_field_validator("max_replicas")
    def validate_max_replicas(cls, max_replicas, values: "ValidationInfo"):  # type: ignore # noqa: F821
        if max_replicas is None:
            return max_replicas
        if max_replicas < 0:
            raise ValueError(
                f"max_replicas must be non-negative. Found {max_replicas}."
            )
        if "min_replicas" not in values.data:
            raise ValueError(
                "min_replicas must be specified if max_replicas is specified."
            )
        min_replicas = values.data["min_replicas"]
        if min_replicas > max_replicas:
            raise ValueError(
                "min_replicas must be smaller than max_replicas. Found"
                f" min_replicas={min_replicas}, max_replicas={max_replicas}."
            )
        return max_replicas


class ScaleDown(BaseModel):
    no_traffic_timeout: Optional[int] = None
    not_ready_timeout: Optional[int] = None

    @compatible_field_validator("no_traffic_timeout")
    def validate_no_traffic_timeout(cls, v):
        if v is not None and v < 0:
            raise ValueError(f"no_traffic_timeout must be non-negative. Found {v}.")
        return v

    @compatible_field_validator("not_ready_timeout")
    def validate_not_ready_timeout(cls, v):
        if v is not None and v < 0:
            raise ValueError(f"not_ready_timeout must be non-negative. Found {v}.")
        return v


class AutoscalerTargetThroughput(BaseModel):
    qpm: Optional[float] = None
    paths: Optional[List[str]] = None
    methods: Optional[List[str]] = None

    @compatible_field_validator("qpm")
    def validate_qpm(cls, v):
        if v is not None and v < 0:
            raise ValueError(f"qpm must be non-negative. Found {v}.")
        return v


class AutoScaler(BaseModel):
    scale_down: Optional[ScaleDown] = None
    target_gpu_utilization_percentage: Optional[int] = None
    target_throughput: Optional[AutoscalerTargetThroughput] = None

    @compatible_field_validator("target_gpu_utilization_percentage")
    def validate_target_gpu_utilization_percentage(cls, v):
        if v is not None and (v < 0 or v > 100):
            raise ValueError(
                "target_gpu_utilization_percentage must be between 0 and 100. Found"
                f" {v}."
            )
        return v


class TokenValue(BaseModel):
    token_name_ref: str


class TokenVar(BaseModel):
    value: Optional[str] = None
    value_from: Optional[TokenValue] = None


class HealthCheckReadiness(BaseModel):
    require_approval: Optional[bool] = None


class HealthCheckTCP(BaseModel):
    port: int


class HealthCheckLiveness(BaseModel):
    initial_delay_seconds: Optional[int] = None
    tcp: Optional[HealthCheckTCP] = None


class HealthCheck(BaseModel):
    readiness: Optional[HealthCheckReadiness] = None
    liveness: Optional[HealthCheckLiveness] = None


class LeptonLog(BaseModel):
    save_termination_logs: Optional[bool] = None
    enable_collection: Optional[bool] = None


class LeptonRoutingPolicy(BaseModel):
    enable_header_based_replica_routing: Optional[bool] = None


class QueueConfig(BaseModel):
    priority_class: Optional[str] = None
    can_be_preempted: Optional[bool] = None
    can_preempt: Optional[bool] = None


class SchedulingToggle(str, Enum):
    Required = "Required"
    Preferred = "Preferred"


class DeploymentSchedulingPolicy(BaseModel):
    replica_spread: Optional[SchedulingToggle] = None


class LeptonDeploymentUserSpec(BaseModel):
    container: Optional[LeptonContainer] = None
    resource_requirement: Optional[ResourceRequirement] = None
    auto_scaler: Optional[AutoScaler] = None
    api_tokens: Optional[List[TokenVar]] = None
    envs: Optional[List[EnvVar]] = None
    mounts: Optional[List[Mount]] = None
    storage_attachments: Optional[List[StorageAttachment]] = None
    reservation_config: Optional[ReservationConfig] = None
    image_pull_secrets: Optional[List[str]] = None
    health: Optional[HealthCheck] = None
    is_pod: Optional[bool] = None
    user_security_context: Optional[LeptonUserSecurityContext] = None
    log: Optional[LeptonLog] = None
    metrics: Optional[LeptonMetrics] = None
    routing_policy: Optional[LeptonRoutingPolicy] = None
    log: Optional[LeptonLog] = None
    queue_config: Optional[QueueConfig] = None
    scheduling_policy: Optional[DeploymentSchedulingPolicy] = None
    auth_config: Optional[AuthConfig] = None
    # Explicit opt-out from API-token authentication. None means unspecified;
    # false must remain distinct because it re-enables authentication on update.
    allow_unauthenticated_access: Optional[StrictBool] = None
    # Endpoint-level ingress switch on the new API. Preserve an explicit false
    # value in the legacy-shaped compatibility model: omission defaults to true
    # on create and would otherwise make an exported private endpoint reachable.
    ingress_enabled: Optional[bool] = None
    ingress_timeout_seconds: Optional[int] = None
    load_balance_config: Optional[Union[LoadBalanceConfig, Dict[str, Any]]] = None

    @compatible_field_validator("ingress_timeout_seconds")
    def validate_ingress_timeout_seconds(cls, v):
        if v is not None and (v < 300 or v > 3600):
            raise ValueError(
                "ingress_timeout_seconds must be between 300 and 3600 seconds."
            )
        return v


# Keep in sync with the backend's authoritative LeptonDeploymentState enum
# (deployment-operator/api/v1alpha1/leptondeployment_types.go). Any value missing
# here falls through to `_missing_` and collapses to Unknown, which previously hid
# real states such as "Error" from the CLI (shown as a cryptic "UNK").
class LeptonDeploymentState(str, Enum):
    Ready = "Ready"
    NotReady = "Not Ready"
    Starting = "Starting"
    Updating = "Updating"
    Scaling = "Scaling"
    Migrating = "Migrating"
    Stopping = "Stopping"
    Stopped = "Stopped"
    Deleting = "Deleting"
    Restarting = "Restarting"
    Error = "Error"
    # Backend represents the unknown state as an empty string ("").
    Unknown = "UNK"

    @classmethod
    def _missing_(cls, value):
        logger.trace(f"Unknown value: {value} for LeptonDeploymentState")
        return cls.Unknown


class DeploymentEndpoint(BaseModel):
    internal_endpoint: str
    external_endpoint: str
    custom_external_endpoint: Optional[List[str]] = None


class AutoscalerCondition(BaseModel):
    status: str
    type_: Optional[str] = Field(default=None, alias="type")
    last_transition_time: Optional[int] = None
    message: Optional[str] = None


class AutoScalerStatus(BaseModel):
    desired_replicas: Optional[int] = None
    last_transition_time: Optional[int] = None
    conditions: Optional[List[AutoscalerCondition]] = None


class LeptonDeploymentStatus(BaseModel):
    state: LeptonDeploymentState
    # The legacy backend preserves the real lifecycle state in `phase` while
    # collapsing Stopping/Stopped to state="Not Ready" for old clients. New API
    # translators populate the same distinction so callers can tell an
    # unhealthy running workload from one that is already stopped.
    phase: Optional[LeptonDeploymentState] = None
    endpoint: DeploymentEndpoint
    container_port_status: Optional[List[ContainerPortStatus]] = None
    autoscaler_status: Optional[AutoScalerStatus] = None
    # Bare public IP of the (single) pod, surfaced from the new devpod API's
    # status.public_ip. Legacy /deployments responses do not carry this field
    # (the CLI reads the per-replica public_ip there instead), so it stays None.
    public_ip: Optional[str] = None
    # Ready-replica count surfaced from the new endpoint API's
    # status.ready_replicas. Static (non-autoscaled) endpoints carry no
    # autoscaler_status, so the CLI list falls back to this to avoid reporting 0
    # running replicas. Legacy /deployments responses do not set it -> None.
    ready_replicas: Optional[int] = None
    is_system: Optional[bool] = None


class LeptonDeployment(BaseModel):
    metadata: Optional[Metadata] = None
    spec: Optional[LeptonDeploymentUserSpec] = None
    status: Optional[LeptonDeploymentStatus] = None
