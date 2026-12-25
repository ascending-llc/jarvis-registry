"""
Beanie ODM Models

Exports all Beanie document classes used by this project. Some of them are auto-generated from schemas of Jarvis Chat,
some of them extend the auto-generated class, some of them are newly written in this project.

Also exports two enum types `PrincipalType` and `ResourceType`, so that other modules don't need to import from `_generated`.
"""

from ._generated import (
    Key,
    PrincipalType,
    ResourceType,
    SkillSource,
    Token,
    User,
)
from .a2a_agent import A2AAgent
from .embedding_reindex_job import EmbeddingReindexJob
from .extended_access_role import RegistryAccessRole
from .extended_acl_entry import RegistryAclEntry
from .extended_group import ExtendedGroup, ExtendedGroupSource
from .extended_mcp_server import ExtendedMCPServer
from .extended_skill import ExtendedSkill
from .extended_skill_file import ExtendedSkillFile
from .federation import Federation
from .federation_metadata import (
    A2AFederationMetadata,
    AgentCoreA2AFederationMetadata,
    AgentCoreFederationMetadata,
    AgentCoreMcpFederationMetadata,
    AzureFoundryFederationMetadata,
    FederationMetadata,
)
from .federation_sync_job import FederationSyncJob
from .leader_lease import LeaderLease
from .model_gateway_selection import ModelGatewaySelection
from .model_source import ModelSource
from .skill_scan_job import SkillScanJob, SkillScanSummary, SkillScanToolSummary
from .skill_scan_result import ScanFinding, ScanLLMInfo, ScanUsage, SkillScanResult
from .skill_scan_toolset import SKILL_SCAN_TOOLSET_ID, SkillScanToolDescriptor, SkillScanToolset
from .skill_sync_job import SkillSyncJob
from .skill_sync_source import SkillSyncSource
from .token_type import TokenType
from .workflow import (
    NodeRun,
    ScheduleDisabledReason,
    WorkflowDefinition,
    WorkflowRun,
    WorkflowSchedule,
    WorkflowVersion,
)

__all__ = [
    "A2AAgent",
    "EmbeddingReindexJob",
    "RegistryAclEntry",
    "ExtendedMCPServer",
    "ExtendedSkill",
    "ExtendedSkillFile",
    "Federation",
    "A2AFederationMetadata",
    "AgentCoreA2AFederationMetadata",
    "AgentCoreFederationMetadata",
    "AgentCoreMcpFederationMetadata",
    "AzureFoundryFederationMetadata",
    "FederationMetadata",
    "FederationSyncJob",
    "LeaderLease",
    "ModelGatewaySelection",
    "ModelSource",
    "ScanFinding",
    "ScanLLMInfo",
    "ScanUsage",
    "SkillScanJob",
    "SkillScanResult",
    "SkillScanSummary",
    "SkillScanToolSummary",
    "SkillScanToolset",
    "SkillScanToolDescriptor",
    "SKILL_SCAN_TOOLSET_ID",
    "SkillSyncJob",
    "SkillSyncSource",
    "RegistryAccessRole",
    "NodeRun",
    "ScheduleDisabledReason",
    "WorkflowDefinition",
    "WorkflowRun",
    "WorkflowSchedule",
    "WorkflowVersion",
    "ExtendedGroup",
    "ExtendedGroupSource",
    "User",
    "Key",
    "Token",
    "TokenType",
    "PrincipalType",
    "ResourceType",
    "SkillSource",
]
