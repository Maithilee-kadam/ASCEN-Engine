"""Structured, validated Pydantic schemas for Layer 1: Project Execution Blueprint."""

from typing import Literal, Optional
from pydantic import BaseModel, Field


class EvidenceItem(BaseModel):
    subject: str
    file: str
    signal: str
    kind: Literal["confirmed", "inferred"] = "confirmed"


class TechnologyDetection(BaseModel):
    name: str
    category: str  # language | frontend_framework | backend_framework | mobile_framework | desktop_framework | ai_ml | data_science | cli | library | database | container | build_system | package_manager | runtime
    version: Optional[str] = None
    app_root: str = "."
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)
    status: Literal["confirmed", "inferred", "partial", "unknown"] = "confirmed"
    evidence: list[EvidenceItem] = Field(default_factory=list)


class RuntimeRequirement(BaseModel):
    runtime: str
    version: Optional[str] = None
    source: str = ""
    support_status: str = "unknown"
    image: Optional[str] = None
    image_status: str = "unknown"
    confirmed: bool = True


class EntryPointInfo(BaseModel):
    path: str
    kind: str
    app_root: str = "."
    evidence: str = ""


class ApplicationRoot(BaseModel):
    path: str
    name: str
    project_type: str
    technologies: list[str] = Field(default_factory=list)
    frameworks: list[str] = Field(default_factory=list)
    entry_points: list[str] = Field(default_factory=list)
    manifests: list[str] = Field(default_factory=list)


class DependencyGraphNode(BaseModel):
    id: str
    name: str
    kind: str  # service | database | external | app
    app_root: str = "."


class DependencyGraphEdge(BaseModel):
    source: str
    target: str
    kind: str  # api_call | compose_depends_on | database | workspace_dep
    evidence: str = ""


class DependencyGraph(BaseModel):
    nodes: list[DependencyGraphNode] = Field(default_factory=list)
    edges: list[DependencyGraphEdge] = Field(default_factory=list)


class ServiceCommand(BaseModel):
    stage: str
    command: str
    requires_network: bool = False
    confirmed: bool = True
    source: str = ""


class ServiceDefinition(BaseModel):
    name: str
    app_root: str = "."
    project_type: str = "unknown"
    runtime: str = "unknown"
    image: Optional[str] = None
    support_status: str = "unknown"
    manifests: list[str] = Field(default_factory=list)
    package_manager: Optional[str] = None
    build_system: Optional[str] = None
    lockfile_present: bool = False
    network_needed_for_install: bool = False
    ports: list[int] = Field(default_factory=list)
    startup_commands: list[ServiceCommand] = Field(default_factory=list)
    entry_points: list[str] = Field(default_factory=list)
    evidence: list[EvidenceItem] = Field(default_factory=list)


class ExpectedPort(BaseModel):
    port: int
    service: str
    source: str
    confirmed: bool = True


class PreviewCapability(BaseModel):
    supported: bool = False
    mode: Literal["web", "api", "static", "none"] = "none"
    reason: str = ""
    confirmed_ports: list[int] = Field(default_factory=list)


class UnsupportedComponent(BaseModel):
    component: str
    reason: str
    status: Literal["unsupported", "unknown", "partially_detected", "malformed"] = "unknown"
    files: list[str] = Field(default_factory=list)


class ProjectExecutionBlueprint(BaseModel):
    blueprint_version: str = "1.0"
    workspace_id: Optional[str] = None
    workspace_name: str
    detected_project_type: str
    technologies: list[TechnologyDetection] = Field(default_factory=list)
    frameworks: list[str] = Field(default_factory=list)
    runtime_requirements: list[RuntimeRequirement] = Field(default_factory=list)
    package_managers: list[str] = Field(default_factory=list)
    build_systems: list[str] = Field(default_factory=list)
    application_roots: list[ApplicationRoot] = Field(default_factory=list)
    entry_points: list[EntryPointInfo] = Field(default_factory=list)
    dependency_graph: DependencyGraph = Field(default_factory=DependencyGraph)
    services: list[ServiceDefinition] = Field(default_factory=list)
    startup_commands: list[ServiceCommand] = Field(default_factory=list)
    expected_ports: list[ExpectedPort] = Field(default_factory=list)
    preview_capability: PreviewCapability = Field(default_factory=PreviewCapability)
    detection_confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    confidence_level: Literal["high", "medium", "low"] = "low"
    evidence: list[EvidenceItem] = Field(default_factory=list)
    confirmed_facts: list[str] = Field(default_factory=list)
    inferred_values: list[str] = Field(default_factory=list)
    unsupported_or_ambiguous: list[UnsupportedComponent] = Field(default_factory=list)
