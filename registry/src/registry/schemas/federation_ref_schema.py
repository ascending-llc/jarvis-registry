"""Federation ownership exposed by the Registry resource APIs."""

from __future__ import annotations

from typing import TYPE_CHECKING

from registry_pkgs.models.enums import FederationProviderType
from registry_pkgs.models.federation_metadata import is_federated_resource

from .case_conversion import APIBaseModel

if TYPE_CHECKING:
    from registry_pkgs.models import A2AAgent, ExtendedMCPServer


class FederationRefOutput(APIBaseModel):
    id: str | None
    providerType: FederationProviderType | None


def build_federation_ref(resource: A2AAgent | ExtendedMCPServer) -> FederationRefOutput | None:
    if not is_federated_resource(resource):
        return None

    ref_id = resource.federationRefId
    metadata = resource.federationMetadata
    return FederationRefOutput(
        id=str(ref_id) if ref_id is not None else None,
        providerType=metadata.providerType if metadata is not None else None,
    )
