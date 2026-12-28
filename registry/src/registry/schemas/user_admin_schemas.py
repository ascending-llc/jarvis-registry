"""Schemas for admin user-management endpoints."""

from pydantic import Field

from .case_conversion import APIBaseModel


class SoleOwnedResource(APIBaseModel):
    """A Registry resource whose only non-PUBLIC OWNER is the target user."""

    resourceType: str = Field(..., description="Registry resource type (e.g. mcpServer, workflow)")
    resourceId: str = Field(..., description="Resource document ObjectId")


class SoleOwnerConflictDetail(APIBaseModel):
    """Error detail returned with HTTP 409 when sole-owned resources block offboarding."""

    message: str = Field(..., description="Human-readable explanation of the ownership conflict")
    soleOwnedResources: list[SoleOwnedResource] = Field(
        ...,
        description="Registry resources where the target user is the sole non-PUBLIC OWNER",
    )


class SoleOwnerConflictResponse(APIBaseModel):
    """HTTP 409 response envelope for sole-owner offboarding conflicts."""

    detail: SoleOwnerConflictDetail


class OffboardUserResponse(APIBaseModel):
    """Summary counts of what the user offboarding cascade revoked or removed."""

    runsCancelled: int = Field(..., description="Active workflow runs armed with a CANCEL directive")
    schedulesDisabled: int = Field(..., description="Enabled workflow schedules disabled with USER_OFFBOARDED")
    tokensDeleted: int = Field(..., description="Token documents deleted from MongoDB")
    keysDeleted: int = Field(..., description="Key documents deleted from MongoDB")
    consentClientsRevoked: int = Field(..., description="Redis consent hashes removed across all client categories")
    ownershipsTransferred: int = Field(..., description="Sole-owned Registry resources granted OWNER to transfer_to")
    aclEntriesDeleted: int = Field(..., description="User-principal ACL entries deleted across all resource types")
    userDeleted: bool = Field(..., description="True if the users document existed and was deleted")
