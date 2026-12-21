"""
Server Service V1 - Business logic for Server Management API

This service handles all server-related operations using MongoDB and Beanie ODM.

ODM Schema:
- serverName: str (required)
- config: Dict[str, Any] (required) - stores all server configuration
- author: PydanticObjectId (required) - references user who created the server
- createdAt: datetime (auto-generated)
- updatedAt: datetime (auto-generated)
"""

import copy
import json
import logging
from datetime import UTC, datetime
from typing import Any

from beanie import PydanticObjectId
from bson import ObjectId
from pydantic import BaseModel, Field
from pymongo.asynchronous.client_session import AsyncClientSession

from registry_pkgs.core.egress import validate_egress_url
from registry_pkgs.core.exceptions import (
    ConcurrentModificationException,
    CredentialReentryRequiredException,
    EmbeddingReindexInProgressException,
    EndpointChangeForbiddenException,
    FederatedResourceReadOnlyException,
)
from registry_pkgs.core.upstream_errors import describe_upstream_failure
from registry_pkgs.database.guarded_write import guarded_set
from registry_pkgs.models import (
    ExtendedMCPServer,
    Token,
)
from registry_pkgs.models.enums import McpAuthMode
from registry_pkgs.models.extended_mcp_server import normalize_server_name
from registry_pkgs.models.federation_metadata import is_federated_resource
from registry_pkgs.models.mcp_resource_capture import (
    RESOURCE_CAPTURE_KEY,
    create_resource_capture,
    resource_capture_context,
)
from registry_pkgs.oauth.endpoint_binding import endpoint_fields_changed
from registry_pkgs.oauth.errors import (
    AuthenticationError,
    MissingUserIdError,
    OAuthReAuthRequiredError,
    OAuthTokenError,
)
from registry_pkgs.oauth.token_service import TokenService
from registry_pkgs.oauth.user_service import UserService
from registry_pkgs.vector.repositories.mcp_server_repository import MCPServerRepository

from ..constants import (
    REGISTRATION_CAPABILITIES_SKIPPED_FALLBACK,
    SYNC_MARKER_FIELDS,
    VECTOR_DELETE_SKIPPED_FALLBACK,
    VECTOR_SYNC_SKIPPED_FALLBACK,
)
from ..core.mcp_client import MCPServerData
from ..core.mcp_config import MCPTransport, network_transport
from ..core.mcp_downstream import DownstreamEraCache
from ..core.telemetry_decorators import track_tool_discovery
from ..schemas.server_api_schemas import (
    ServerCreateRequest,
    ServerUpdateRequest,
    flatten_custom_headers,
    mask_custom_headers,
    validate_static_client_oauth_endpoints,
)
from ..utils.crypto_utils import encrypt_auth_fields
from ..utils.mcp_headers import build_complete_headers_for_server
from ..utils.schema_converter import convert_dict_keys_to_snake
from ..utils.utils import generate_server_name_from_title
from .background_task_tracker import BackgroundTaskTracker, TrackerShutdownError
from .embedding_maintenance_watcher import EmbeddingMaintenanceWatcher, raise_if_reindex_active
from .vector_sync_helpers import VectorSyncBusyError, VectorSyncPlan, sync_pending_vectors

logger = logging.getLogger(__name__)


class PromptCatalogServer(BaseModel):
    """Lightweight server prompt catalog entry for native MCP prompt listing."""

    server_id: str
    server_name: str
    normalized_server_name: str
    prompts: list[Any]


class _PromptCatalogProjection(BaseModel):
    """Beanie projection loading only the fields needed to list prompts (omitting toolFunctions)."""

    id: PydanticObjectId = Field(alias="_id")
    # Loose types so one malformed document is skipped by list_prompt_catalog rather than failing the whole query.
    serverName: Any = None
    normalizedServerName: Any = None
    config: dict[str, Any] = Field(default_factory=dict)

    class Settings:
        projection = {
            "_id": 1,
            "serverName": 1,
            "normalizedServerName": 1,
            "config.type": 1,
            "config.prompts": 1,
        }


def _is_nonempty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value)


def _extract_config_field(server: ExtendedMCPServer, field: str, default: Any = None) -> Any:
    """Extract a field from server.config with fallback to default"""
    if not server or not server.config:
        return default
    return server.config.get(field, default)


def _capture_failure(error_message: str) -> MCPServerData:
    """A failed capture: nothing was retrieved."""
    return MCPServerData(None, None, None, None, error_message)


def _count(items: list[Any] | None) -> int:
    return len(items or [])


def _captured_listings(captured: MCPServerData, config: dict[str, Any]) -> dict[str, Any]:
    """Config fields to write from a capture. A listing that failed (None) is omitted, keeping the stored value."""
    listings = {
        "resources": captured.resources,
        "resourceTemplates": captured.resource_templates,
        "prompts": captured.prompts,
    }
    fields = {key: value for key, value in listings.items() if value is not None}
    if captured.resources is not None:
        fields[RESOURCE_CAPTURE_KEY] = create_resource_capture(config, captured.resources)
    return fields


def _get_current_utc_time() -> datetime:
    """Get current UTC time. Centralizes datetime.now(timezone.utc) calls."""
    return datetime.now(UTC)


def _convert_tool_list_to_functions(tool_list: list[dict[str, Any]], server_name: str) -> dict[str, Any]:
    """
    Convert tool_list array to toolFunctions object in OpenAI format.

    Example output:
    {
      "tavily_search_mcp_tavilysearchv1": {
        "type": "function",
        "function": {
          "name": "tavily_search_mcp_tavilysearchv1",
          "description": "Search the web",
          "parameters": {
            "type": "object",
            "properties": {...},
            "required": [...]
          }
        },
        "mcpToolName": "tavily_search"
      }
    }
    """
    if not tool_list:
        return {}

    tool_functions = {}
    for tool in tool_list:
        tool_name = tool.get("name")
        if not tool_name:
            continue

        # Create function name with server suffix (mcp_servername format)
        # Normalize: lowercase, replace spaces/hyphens with underscores
        normalized_server = server_name.lower().replace(" ", "_").replace("-", "_")
        function_key = f"{tool_name}_mcp_{normalized_server}"

        tool_functions[function_key] = {
            "type": "function",
            "function": {
                "name": function_key,
                "description": tool.get("description", ""),
                "parameters": tool.get("inputSchema", {"type": "object", "properties": {}, "required": []}),
            },
            "mcpToolName": tool_name,  # Store the original MCP tool name
        }

    return tool_functions


def _apply_capture(server: ExtendedMCPServer, captured: MCPServerData) -> None:
    """Apply a successful capture, including an empty tool list, to the loaded server."""
    tools = captured.tools or []
    tool_functions = _convert_tool_list_to_functions(tools, server.serverName)
    tool_names = [tool["name"] for tool in tools if tool.get("name")]
    known_names = set(tool_names)
    server.config["toolFunctions"] = tool_functions
    server.config["tools"] = ", ".join(tool_names)
    server.numTools = len(tool_functions)
    server.registryDisabledTools = [name for name in (server.registryDisabledTools or []) if name in known_names]
    if captured.capabilities:
        server.config["capabilities"] = json.dumps(captured.capabilities)
    server.config.update(_captured_listings(captured, server.config))


def _build_config_from_request(data: ServerCreateRequest, server_name: str = None) -> dict[str, Any]:
    """
    Build config dictionary from ServerCreateRequest

    Important: Registry-specific fields (path, tags, scope, numStars, lastConnected, etc.)
    are stored at root level in MongoDB, NOT in config.
    Config stores MCP-specific configuration only (title, description, type, url, oauth, apiKey, etc.)
    """
    # Get all data with DB field names applied
    all_data = data.to_db_dict()

    # Canonical transport source is `type`.
    resolved_transport = all_data.get("type") or "streamable-http"

    # Build MCP-specific configuration (stored in config object)
    config = {
        "title": all_data.get("title"),
        "description": all_data.get("description", ""),
        "type": resolved_transport,
        "url": all_data.get("url"),
        "capabilities": "{}",  # Default empty JSON string
    }

    # Add optional MCP config fields (already mapped to DB field names)
    optional_fields = [
        "timeout",
        "initTimeout",
        "serverInstructions",
        "oauth",
        "customUserVars",
        "headers",
        "requiresOAuth",  # Note: already mapped from requiresOauth
    ]

    for field in optional_fields:
        if field in all_data and all_data[field] is not None:
            config[field] = all_data[field]

    # Convert toolList to toolFunctions in OpenAI format
    if data.toolList is not None:
        use_server_name = server_name or generate_server_name_from_title(data.title)
        config["toolFunctions"] = _convert_tool_list_to_functions(data.toolList, use_server_name)

        # Build tools string (comma-separated tool names)
        tool_names = [tool.get("name", "") for tool in data.toolList if tool.get("name")]
        if tool_names:
            config["tools"] = ", ".join(tool_names)
        else:
            config["tools"] = ""
    else:
        config["toolFunctions"] = {}
        config["tools"] = ""

    # Handle mutually exclusive authentication fields: oauth and apiKey
    # Only store one of them, with oauth taking priority
    if data.oauth is not None:
        # Normalize oauth sub-field keys to snake_case for DB storage
        config["oauth"] = convert_dict_keys_to_snake(config["oauth"])
    elif data.apiKey is not None:
        # When only apiKey is provided, store it
        config["apiKey"] = convert_dict_keys_to_snake(data.apiKey)

    # Always set enabled to False during registration (regardless of frontend input)
    config["enabled"] = False

    return config


def _update_config_from_request(
    config: dict[str, Any],
    data: ServerUpdateRequest,
    server_name: str | None = None,
    *,
    keep_stored_headers: bool = False,
) -> dict[str, Any]:
    """
    Update config dictionary from ServerUpdateRequest

    Important: Only updates MCP-specific config fields.
    Registry fields (path, tags, scope) are updated at root level separately.
    Note: enabled field is stored in config.
    """
    # Use to_db_dict() to get DB-compatible field names
    previous_resource_context = resource_capture_context(config)
    update_dict = data.to_db_dict(exclude_unset=True)

    # Save enabled field separately before removing it (we'll update config with it)
    enabled_value = update_dict.get("enabled")

    # Remove root-level registry fields from update_dict (these are handled at root level)
    # Note: enabled is removed here but will be added to config separately
    registry_fields = [
        "path",
        "tags",
        "serverName",
        "numStars",
        "enabled",
    ]
    for field in registry_fields:
        update_dict.pop(field, None)

    # Handle mutually exclusive authentication fields: oauth and apiKey
    if "oauth" in update_dict or "apiKey" in update_dict:
        existing_oauth = config.pop("oauth", {})
        existing_apikey = config.pop("apiKey", {})
        if "oauth" in update_dict:
            oauth_update = update_dict.pop("oauth")
            # If oauth is explicitly None, remove it (DCR - Direct Connection Required)
            if oauth_update is None:
                pass
            # Otherwise, merge/update oauth config
            elif oauth_update:
                # Normalize incoming camelCase keys to snake_case before merging/storing
                oauth_update = convert_dict_keys_to_snake(oauth_update)
                # Merge new oauth with existing oauth (upsert operation)
                if isinstance(existing_oauth, dict) and isinstance(oauth_update, dict):
                    existing_oauth.update(oauth_update)
                    config["oauth"] = existing_oauth
                else:
                    config["oauth"] = oauth_update

        if "apiKey" in update_dict:
            apikey_update = update_dict.pop("apiKey")

            # Only save if not None and not empty
            if apikey_update:
                apikey_update = convert_dict_keys_to_snake(apikey_update)
                existing_apikey = convert_dict_keys_to_snake(existing_apikey)
                if isinstance(existing_apikey, dict) and isinstance(apikey_update, dict):
                    existing_apikey.update(apikey_update)
                    config["apiKey"] = existing_apikey
                else:
                    config["apiKey"] = apikey_update

    if keep_stored_headers:
        update_dict.pop("headers", None)
    elif "headers" in update_dict:
        headers_update = update_dict.pop("headers")
        if headers_update:
            config["headers"] = headers_update
        else:
            config.pop("headers", None)

    # Update config with MCP-specific fields only
    # Note: Field names are already mapped to DB names via to_db_dict()
    mcp_config_fields = [
        "title",
        "url",
        "description",
        "type",
        "timeout",
        "initTimeout",
        "serverInstructions",
        "requiresOAuth",  # Already mapped from requiresOauth
        "oauth",
        "customUserVars",
        # Note: toolList is handled separately below, not directly stored in config
    ]
    for key, value in update_dict.items():
        if key in mcp_config_fields and value is not None:
            config[key] = value

    # Update enabled field in config if provided
    if enabled_value is not None:
        config["enabled"] = enabled_value

    # If toolList is updated, regenerate toolFunctions and tools string
    if "toolList" in update_dict and update_dict["toolList"] is not None:
        tool_list = update_dict["toolList"]

        # Convert to toolFunctions format
        if server_name:
            config["toolFunctions"] = _convert_tool_list_to_functions(tool_list, server_name)

        # Generate tools string
        tool_names = [tool.get("name", "") for tool in tool_list if tool.get("name")]
        if tool_names:
            config["tools"] = ", ".join(tool_names)
        else:
            config["tools"] = ""

    if resource_capture_context(config) != previous_resource_context:
        config["resources"] = []
        config.pop(RESOURCE_CAPTURE_KEY, None)
    return config


class ServerServiceV1:
    """Service class for managing MCP servers with MongoDB"""

    def __init__(
        self,
        user_service: UserService,
        token_service: TokenService,
        oauth_service: Any,
        mcp_server_repo: MCPServerRepository,
        embedding_maintenance_watcher: EmbeddingMaintenanceWatcher | None = None,
        background_task_tracker: BackgroundTaskTracker | None = None,
        lease_owner: str = "registry-unowned",
        downstream_era_cache: DownstreamEraCache | None = None,
    ):
        """Initialize server service with search index manager."""
        self.downstream_era_cache = downstream_era_cache
        self.mcp_server_repo = mcp_server_repo
        self.user_service = user_service
        self.token_service = token_service
        self.oauth_service = oauth_service
        self._embedding_maintenance_watcher = embedding_maintenance_watcher
        self._task_tracker = background_task_tracker
        self._lease_owner = lease_owner
        logger.info("ServerServiceV1 initialized with search index manager")

    async def list_servers(
        self,
        query: str | None = None,
        enabled_only: bool = False,
        page: int = 1,
        per_page: int = 20,
        user_id: str | None = None,
        accessible_server_ids: list[str] | None = None,
    ) -> tuple[list[ExtendedMCPServer], int]:
        """
        List servers with filtering and pagination.

        Args:
            query: Free-text search across server_name, description, tags
            enabled_only: When True, return only enabled servers (config.enabled is True)
            page: Page number (min: 1)
            per_page: Items per page (min: 1, max: 100)
            user_id: Current user's ID (kept for compatibility but not used for filtering)
            accessible_server_ids: List of server ID strings the user has VIEW access to.

        Returns:
            Tuple of (servers list, total count)
        """
        # Validate and sanitize pagination
        page = max(1, page)
        per_page = max(1, min(100, per_page))
        skip = (page - 1) * per_page

        # Build filter conditions
        filters = []

        # Enabled filter (config.enabled is the source of truth for enablement)
        if enabled_only:
            filters.append({"config.enabled": True})

        # Text search across multiple fields (tags now at root level)
        if query:
            query_lower = query.lower()
            text_filter = {
                "$or": [
                    {"serverName": {"$regex": query, "$options": "i"}},
                    {"config.description": {"$regex": query, "$options": "i"}},
                    {"tags": query_lower},
                ]
            }
            filters.append(text_filter)

        # Access control filter (only applied when caller supplies an explicit list)
        if accessible_server_ids is not None:
            object_ids = [PydanticObjectId(sid) for sid in accessible_server_ids]
            filters.append({"_id": {"$in": object_ids}})

        # Combine all filters
        if filters:
            query_filter = {"$and": filters} if len(filters) > 1 else filters[0]
        else:
            query_filter = {}

        # Execute query with pagination
        total = await ExtendedMCPServer.find(query_filter).count()
        servers = (
            await ExtendedMCPServer.find(query_filter).sort([("createdAt", -1)]).skip(skip).limit(per_page).to_list()
        )
        return servers, total

    async def list_prompt_catalog(self, server_ids: list[str]) -> list[PromptCatalogServer]:
        """Return enabled, network-reachable servers with stored prompts for the given accessible IDs."""
        if not server_ids:
            return []

        object_ids = [PydanticObjectId(sid) for sid in server_ids if ObjectId.is_valid(sid)]
        if not object_ids:
            return []

        query_filter = {
            "_id": {"$in": object_ids},
            "config.enabled": True,
            "config.prompts.0": {"$exists": True},
        }
        docs = await ExtendedMCPServer.find(query_filter).project(_PromptCatalogProjection).to_list()

        catalog: list[PromptCatalogServer] = []
        for doc in docs:
            if not _is_nonempty_str(doc.serverName) or not _is_nonempty_str(doc.normalizedServerName):
                logger.warning(
                    "Skipping server in prompt catalog: missing serverName or normalizedServerName (server_id=%s)",
                    doc.id,
                )
                continue
            if network_transport(doc.config) is None:
                continue
            prompts = doc.config.get("prompts")
            if not isinstance(prompts, list) or not prompts:
                continue
            catalog.append(
                PromptCatalogServer(
                    server_id=str(doc.id),
                    server_name=doc.serverName,
                    normalized_server_name=doc.normalizedServerName,
                    prompts=prompts,
                )
            )
        return catalog

    async def get_server_by_id(
        self,
        server_id: str,
        *,
        session: AsyncClientSession | None = None,
    ) -> ExtendedMCPServer | None:
        """Load a server by ID without checking permissions. Callers must enforce access."""
        try:
            # Convert string ID to ObjectId
            obj_id = PydanticObjectId(server_id)
        except Exception:
            logger.warning(f"Invalid server ID format: {server_id}")
            return None

        return await ExtendedMCPServer.get(obj_id, session=session)

    async def get_server_by_path(self, path: str) -> ExtendedMCPServer | None:
        """
        Get a server by its path.

        Args:
            path: Server path (e.g., /github)

        Returns:
            Server document or None if not found
        """
        return await ExtendedMCPServer.find_one({"path": path})

    async def get_names_by_paths(self, paths: set[str]) -> dict[str, str]:
        """Resolve consent display names without fetching server credentials or tool definitions."""
        if not paths:
            return {}
        cursor = ExtendedMCPServer.get_pymongo_collection().find(
            {"path": {"$in": list(paths)}}, {"_id": 0, "path": 1, "serverName": 1}
        )
        return {server["path"]: server["serverName"] async for server in cursor}

    async def extract_server_path(self, request_path: str) -> str | None:
        """Return the longest registered path prefix that matches ``request_path``.

        Tries progressively shorter segments so a sub-path like ``/github/repos/list``
        resolves to the registered server at ``/github``.
        """
        segments = [s for s in request_path.split("/") if s]
        for i in range(len(segments), 0, -1):
            candidate_path = "/" + "/".join(segments[:i])
            if await self.get_server_by_path(candidate_path):
                return candidate_path
        return None

    async def create_server(
        self,
        data: ServerCreateRequest,
        user_id: str,
        skip_post_registration_checks: bool = False,
        session: AsyncClientSession | None = None,
        *,
        url_validated: bool = False,
    ) -> ExtendedMCPServer:
        """
        Create a new server.

        Args:
            data: Server creation data
            user_id: ID of the user creating the server

        Returns:
            Created server document

        Raises:
            ValueError: If path+url combination or server_name already exists,
                tags contain duplicates (case-insensitive), or the health check fails.
            Other exceptions propagate; the caller's transaction rolls back the insert.
        """
        # Guard first: block the Mongo write below when a reindex is in progress.
        raise_if_reindex_active(self._embedding_maintenance_watcher)

        if not url_validated and data.url is not None:
            await validate_egress_url(data.url)

        # Check if path+url combination already exists
        # Only reject if BOTH path AND url are the same (to allow same path for different services)
        existing_servers = await ExtendedMCPServer.find({"path": data.path}, session=session).to_list()
        for existing in existing_servers:
            existing_url = existing.config.get("url") if existing.config else None
            if existing_url == data.url:
                raise ValueError(f"Server with path '{data.path}' and URL '{data.url}' already exists")

        # Check if serverName already exists
        server_name = generate_server_name_from_title(data.title)
        normalized_name = normalize_server_name(server_name)
        existing_name = await ExtendedMCPServer.find_one(
            {"$or": [{"serverName": server_name}, {"normalizedServerName": normalized_name}]},
            session=session,
        )
        if existing_name:
            raise ValueError(f"Server with name '{server_name}' already exists")

        # Check for duplicate tags (case-insensitive)
        normalized_tags = [tag.lower() for tag in data.tags]
        if len(normalized_tags) != len(set(normalized_tags)):
            raise ValueError("Duplicate tags are not allowed (case-insensitive)")

        # Build MCP config dictionary (MCP-specific fields only)
        config = _build_config_from_request(data, server_name=server_name)

        # Encrypt sensitive authentication fields before storing
        config = encrypt_auth_fields(config)

        # Calculate numTools from toolFunctions
        tool_functions = config.get("toolFunctions", {})
        num_tools = len(tool_functions) if tool_functions else 0

        # Get author user reference - authentication required
        author = await self.user_service.get_user_by_user_id(user_id, session=session)

        if not author:
            raise ValueError(f"Authentication required: User {user_id} not found")

        # Create server document with registry fields at root level
        now = _get_current_utc_time()
        server = ExtendedMCPServer(
            serverName=server_name,
            normalizedServerName=normalized_name,
            config=config,
            author=author.id,  # Use PydanticObjectId instead of Link
            # Registry-specific root-level fields
            path=data.path,
            tags=[tag.lower() for tag in data.tags],  # Normalize tags to lowercase
            numTools=num_tools,  # Store calculated numTools at root level
            numStars=data.numStars,
            # Initialize error tracking fields as None
            lastError=None,
            errorMessage=None,
            # Timestamps
            createdAt=now,
            updatedAt=now,
        )

        await server.insert(session=session)
        logger.info(f"Created server: {server.serverName} (ID: {server.id}, Path: {data.path})")

        # Perform the required health check within the caller's transaction.
        if data.url and not skip_post_registration_checks:
            logger.info(f"Performing post-registration health check for {server.serverName}")

            try:
                # 1. Health check - REQUIRED
                from registry.core.mcp_client import perform_health_check

                config = server.config or {}
                url = config.get("url")
                transport = config.get("type")

                (
                    is_healthy,
                    status_msg,
                    response_time_ms,
                    _,
                ) = await perform_health_check(
                    url=url,
                    transport=transport,
                    server_id=str(server.id),
                    era_cache=self.downstream_era_cache,
                )
                logger.info(
                    f"Health check result for {server.serverName}: {status_msg} (response_time: {response_time_ms}ms)"
                )

                if not is_healthy:
                    # Health check failed - delete the server and reject registration
                    logger.error(f"Health check failed for {server.serverName}: {status_msg}")
                    await server.delete(session=session)
                    raise ValueError(f"Server registration rejected: Health check failed - {status_msg}")

                # Update server with health check results (root-level field)
                server.lastConnected = _get_current_utc_time()

                # Tools are populated when the server is enabled.
                config["toolFunctions"] = {}
                config["tools"] = ""

                logger.info(
                    f"Server {server.serverName} passed registration checks. Tools will be fetched when enabled."
                )

                # Update numTools at root level (0 since tools not fetched yet)
                server.numTools = 0

                server.config = config
                if not await guarded_set(server, expected={}, session=session):
                    raise RuntimeError("Server inserted in this transaction is missing")
            except ValueError:
                # Re-raise ValueError (our validation errors)
                raise
            except Exception as e:
                logger.error(
                    "Unexpected error during post-registration checks for server %s (ID: %s, Path: %s): %s",
                    server.serverName,
                    server.id,
                    server.path,
                    str(e),
                    exc_info=True,
                )
                raise
        return server

    def schedule_registration_capabilities(self, server: ExtendedMCPServer, user_id: str) -> None:
        """Fetch a committed registration's capabilities in the background."""
        self._spawn_background_task(
            self.fetch_registration_capabilities(server.id, user_id),
            f"registration-capabilities-server-{server.id}",
            fallback=REGISTRATION_CAPABILITIES_SKIPPED_FALLBACK,
        )

    async def fetch_registration_capabilities(self, server_id: PydanticObjectId, user_id: str) -> None:
        """Fetch capabilities using the configuration current when the background task starts."""
        try:
            server = await ExtendedMCPServer.get(server_id)
            if server is None or not server.config.get("url"):
                return
            snapshot = server.updatedAt
            if server.mcp_auth_mode is McpAuthMode.OAUTH:
                logger.info("Skipping registration capabilities fetch for OAuth server %s", server_id)
                return

            captured = await self.retrieve_from_server(
                server,
                include_capabilities=True,
                include_resources=True,
                include_prompts=True,
                user_id=user_id,
            )
            if captured.error_message is not None:
                logger.warning("Registration capabilities fetch failed for %s: %s", server.id, captured.error_message)
                return

            # The fetch can outlast the create route's reindex check, so check again before writing.
            raise_if_reindex_active(self._embedding_maintenance_watcher)

            listings = _captured_listings(captured, server.config)
            server.config["capabilities"] = json.dumps(captured.capabilities)
            server.config.update(listings)
            old_hash = server.vectorContentHash
            had_pending_sync = server.vectorSyncPendingAt is not None
            marker = self._mark_vector_sync_pending(server) if listings else None
            force_fields = SYNC_MARKER_FIELDS if marker is not None else ()
            if not await guarded_set(server, expected={"updatedAt": snapshot}, force_fields=force_fields):
                logger.info("Server %s changed or was deleted during registration capability discovery", server_id)
                return
            if marker is not None:
                self.schedule_vector_sync(
                    VectorSyncPlan(
                        doc=server, marker=marker, full_resync=had_pending_sync or server.vectorContentHash != old_hash
                    )
                )
        except EmbeddingReindexInProgressException:
            logger.info(
                "Skipping registration capabilities write for %s during an embedding reindex; %s",
                server_id,
                REGISTRATION_CAPABILITIES_SKIPPED_FALLBACK,
            )
        except Exception:
            logger.warning("Registration capabilities fetch failed for %s", server_id, exc_info=True)

    @staticmethod
    def _mark_vector_sync_pending(server: ExtendedMCPServer) -> datetime:
        """Stamp the pending marker so it commits atomically with the change, and reset the backoff.

        Returns the marker value to carry in the :class:`VectorSyncPlan` for compare-and-clear. Callers
        must set this before persisting the change.
        """
        marker = datetime.now(UTC)
        server.vectorSyncPendingAt = marker
        server.vectorSyncAttempts = 0
        return marker

    def _spawn_background_task(self, coro: Any, name: str, *, fallback: str = VECTOR_SYNC_SKIPPED_FALLBACK) -> None:
        """Spawn a post-commit task through the tracker; tolerate shutdown, and an unwired tracker in tests.

        After shutdown the spawn is refused — the Mongo write has already committed, so the request
        must still succeed. ``fallback`` names what repairs the skipped work: the reconciler heals a
        sync's marker that stays set, the orphan sweep removes a skipped delete's vectors, and a refresh
        fetches skipped registration capabilities.
        """
        if self._task_tracker is None:
            coro.close()
            logger.warning("No background task tracker wired for %s; %s", name, fallback)
            return
        try:
            self._task_tracker.spawn(coro, name=name)
        except TrackerShutdownError:
            logger.info("Background task %s not scheduled (shutting down); %s", name, fallback)

    def schedule_vector_sync(self, plan: VectorSyncPlan) -> None:
        """Run the immediate Weaviate sync for a committed write, tracked and marker-clearing.

        On success the pending marker is compare-and-cleared on its exact value; on failure (a raised
        exception, including a failed result dict from the shared helper) it is logged at ``warning``
        and left for the reconciler. Transactional writes call this only after the commit (see the
        route layer); non-transactional writes call it from the service.
        """
        if self.mcp_server_repo is None:
            return
        server = plan.doc

        async def _sync_task() -> None:
            try:
                await sync_pending_vectors(
                    ExtendedMCPServer, self.mcp_server_repo, server.id, owner=self._lease_owner, plan=plan
                )
            except VectorSyncBusyError:
                logger.info("Vector sync already running for %s; pending work remains queued", server.id)
            except Exception:
                logger.warning(
                    "Vector sync failed for server %s; marker left for the reconciler", server.id, exc_info=True
                )

        self._spawn_background_task(_sync_task(), f"vector-sync-server-{server.id}")

    def schedule_vector_delete(self, entity_id: str, name: str | None = None) -> None:
        """Remove an MCP server's Weaviate docs, tracked, after its Mongo delete commits.

        Called by the route only once the delete transaction has committed, so a rolled-back delete
        removes no vectors. A lost, refused or failed delete leaves an orphan, which the orphan sweep
        removes. Failures are logged at ``warning`` and never surfaced to the request.
        """
        if self.mcp_server_repo is None:
            return

        async def _delete_task() -> None:
            try:
                await self.mcp_server_repo.delete_by_server_id(entity_id, name)
            except Exception:
                logger.warning("Vector delete failed for server %s", entity_id, exc_info=True)

        self._spawn_background_task(
            _delete_task(), f"vector-delete-server-{entity_id}", fallback=VECTOR_DELETE_SKIPPED_FALLBACK
        )

    async def update_server(
        self,
        server_id: str,
        data: ServerUpdateRequest,
        user_id: str | None = None,
        session: AsyncClientSession | None = None,
        *,
        can_change_endpoints: bool,
    ) -> tuple[ExtendedMCPServer, VectorSyncPlan]:
        """
        Update a server.

        Args:
            server_id: Server document ID
            data: Update data (partial)
            user_id: Current user's ID (kept for compatibility but not used)

        Returns:
            ``(updated server, vector-sync plan)``. The caller schedules the plan with
            ``schedule_vector_sync`` **after** its transaction commits, so the immediate task never
            lands before the marker it must clear (a pre-commit task would re-embed, and a rolled-back
            update would leave uncleared vectors). The marker is set in the same guarded write.

        Raises:
            ValueError: If server not found
        """
        # Guard first: block the Mongo write below when a reindex is in progress.
        raise_if_reindex_active(self._embedding_maintenance_watcher)

        server = await self.get_server_by_id(server_id, session=session)

        if not server:
            raise ValueError("Server not found")
        snapshot = server.updatedAt
        if is_federated_resource(server):
            raise FederatedResourceReadOnlyException(
                "This MCP server is managed by its federation and cannot be updated"
            )

        previous_config = server.config or {}
        previous_url = previous_config.get("url")
        previous_type = previous_config.get("type", "streamable-http")

        # Check for duplicate tags if tags are being updated
        if data.tags is not None:
            normalized_tags = [tag.lower() for tag in data.tags]
            if len(normalized_tags) != len(set(normalized_tags)):
                raise ValueError("Duplicate tags are not allowed (case-insensitive)")

        # Update root-level registry fields
        if data.path is not None:
            server.path = data.path
        if data.tags is not None:
            server.tags = [tag.lower() for tag in data.tags]

        headers_changed = False
        if not can_change_endpoints and "headers" in data.model_fields_set:
            # Accept only the masked view: accepting the real values would confirm an editor's guesses.
            masked = mask_custom_headers(previous_config.get("headers")) or {}
            headers_changed = flatten_custom_headers(data.headers) != masked

        # Merging even a masked echo would invalidate the resource capture before permission checks.
        updated_config = _update_config_from_request(
            copy.deepcopy(previous_config),
            data,
            server_name=server.serverName,
            keep_stored_headers=not can_change_endpoints,
        )
        changed = endpoint_fields_changed(previous_config, updated_config)

        forbidden = changed + (["headers"] if headers_changed else [])
        if forbidden and not can_change_endpoints:
            raise EndpointChangeForbiddenException(forbidden)

        # Check the merged config so a partial oauth update cannot clear a stored endpoint, while a body
        # that omits endpoints already stored still passes. Untouched oauth configs are not re-checked.
        if data.oauth is not None:
            validate_static_client_oauth_endpoints(updated_config.get("oauth"))

        if changed:
            missing_credentials: list[str] = []
            updated_apikey = updated_config.get("apiKey")
            if (
                isinstance(updated_apikey, dict)
                and updated_apikey.get("key")
                and not (isinstance(data.apiKey, dict) and "key" in data.apiKey)
            ):
                missing_credentials.append("apiKey.key")

            updated_oauth = updated_config.get("oauth")
            if (
                isinstance(updated_oauth, dict)
                and updated_oauth.get("client_secret")
                and not (
                    isinstance(data.oauth, dict) and ("client_secret" in data.oauth or "clientSecret" in data.oauth)
                )
            ):
                missing_credentials.append("oauth.clientSecret")

            if missing_credentials:
                raise CredentialReentryRequiredException(missing_credentials)

        # Resolve DNS only when the URL actually changes, and only after owner and credential-reentry
        # checks pass so non-owners cannot use egress errors to probe internal host resolution.
        if data.url is not None and data.url != previous_url:
            await validate_egress_url(data.url)

        if updated_config.get("url") != previous_url or updated_config.get("type", "streamable-http") != previous_type:
            updated_config.pop("requiresInit", None)

        # Encrypt sensitive authentication fields if they were updated
        if data.oauth is not None or data.apiKey is not None:
            updated_config = encrypt_auth_fields(updated_config)

        # If toolFunctions was updated, recalculate numTools
        if "toolFunctions" in updated_config:
            tool_functions = updated_config.get("toolFunctions", {})
            server.numTools = len(tool_functions) if tool_functions else 0

        server.config = updated_config

        old_hash = server.vectorContentHash
        had_pending_sync = server.vectorSyncPendingAt is not None
        marker = self._mark_vector_sync_pending(server)
        if not await guarded_set(
            server, expected={"updatedAt": snapshot}, force_fields=SYNC_MARKER_FIELDS, session=session
        ):
            raise ConcurrentModificationException(
                "This MCP server was modified or deleted during update; reload and retry"
            )

        if changed or server.mcp_auth_mode is not McpAuthMode.OAUTH:
            # registryOAuth is bound to the old endpoint config (or no longer applies). It is excluded
            # from Beanie writes and needs an explicit unset in this transaction.
            await ExtendedMCPServer.get_pymongo_collection().update_one(
                {"_id": server.id}, {"$unset": {"registryOAuth": ""}}, session=session
            )
            server.registryOAuth = None

        plan = VectorSyncPlan(
            doc=server, marker=marker, full_resync=had_pending_sync or server.vectorContentHash != old_hash
        )
        return server, plan

    async def delete_server(
        self,
        server_id: str,
        user_id: str | None = None,
        session: AsyncClientSession | None = None,
    ) -> str:
        """
        Delete a server. Returns the server name so the route can schedule the vector delete
        after the transaction commits.

        Args:
            server_id: Server document ID
            user_id: Current user's ID (kept for compatibility but not used)

        Raises:
            ValueError: If server not found
        """
        # Guard before the Mongo delete: the reindex sweep rebuilds from Mongo, so a delete mid-sweep
        # could leave the deleted server in the new generation. Block it (503) until the reindex ends.
        raise_if_reindex_active(self._embedding_maintenance_watcher)
        try:
            obj_id = PydanticObjectId(server_id)
        except Exception:
            raise ValueError("Server not found")

        server = await ExtendedMCPServer.get(obj_id, session=session)

        if not server:
            raise ValueError("Server not found")
        if is_federated_resource(server):
            raise FederatedResourceReadOnlyException(
                "This MCP server is managed by its federation and cannot be deleted"
            )

        # The vector delete is scheduled by the route after the transaction commits, so a rolled-back
        # delete (ACL or commit failure) removes no vectors. A lost delete leaves an orphan for the sweep.
        await server.delete(session=session)
        logger.info(f"Deleted server: {server.serverName} (ID: {server.id})")
        return server.serverName

    async def toggle_server_status(
        self,
        server_id: str,
        enabled: bool,
        user_id: str | None = None,
    ) -> ExtendedMCPServer:
        """
        Toggle server enabled/disabled status.
        When enabling, fetch tools and sync to vector DB (upsert).
        When disabling, remove from vector DB.

        Args:
            server_id: Server document ID
            enabled: Enable (True) or disable (False)
            user_id: Current user's ID (required for OAuth servers)

        Returns:
            Updated server document

        Raises:
            ValueError: If server not found or user_id missing for OAuth server
            OAuthReAuthRequiredError: the user must authorize this server before it can be enabled.
        """
        # Guard before the Mongo write: the vector sync would fail during a reindex while Mongo
        # already changed, so block the toggle (503) until the reindex ends.
        raise_if_reindex_active(self._embedding_maintenance_watcher)
        server = await self.get_server_by_id(server_id)

        if not server:
            raise ValueError("Server not found")

        snapshot = server.updatedAt
        if enabled:
            captured = await self.retrieve_from_server(
                server, include_capabilities=False, include_resources=True, include_prompts=True, user_id=user_id
            )
            if captured.tools is None:
                raise ValueError("Failed to fetch tools from server; server status unchanged")
            _apply_capture(server, captured)

        server.config["enabled"] = enabled

        old_hash = server.vectorContentHash
        had_pending_sync = server.vectorSyncPendingAt is not None
        marker = self._mark_vector_sync_pending(server)
        if not await guarded_set(server, expected={"updatedAt": snapshot}, force_fields=SYNC_MARKER_FIELDS):
            raise ConcurrentModificationException(
                "This MCP server was modified or deleted during toggle; reload and retry"
            )
        logger.info(f"Toggled server {server.serverName} (ID: {server.id}) enabled to {enabled}")

        # When enabling, always force a full sync — Weaviate may be empty even if the content hash
        # hasn't changed (e.g. after a collection reset or a previous failed sync). Toggle is not in a
        # route transaction, so schedule from here.
        effective_old_hash = None if enabled else old_hash
        plan = VectorSyncPlan(
            doc=server, marker=marker, full_resync=had_pending_sync or server.vectorContentHash != effective_old_hash
        )
        self.schedule_vector_sync(plan)
        return server

    async def get_server_tools(
        self,
        server_id: str,
        user_id: str | None = None,
    ) -> tuple[ExtendedMCPServer, dict[str, Any]]:
        """
        Get server tools in toolFunctions format.

        Args:
            server_id: Server document ID
            user_id: Current user's ID (kept for compatibility but not used)

        Returns:
            Tuple of (server, toolFunctions dict)

        Raises:
            ValueError: If server not found
        """
        server = await self.get_server_by_id(server_id)

        if not server:
            raise ValueError("Server not found")

        tool_functions = _extract_config_field(server, "toolFunctions", {})
        return server, tool_functions

    async def update_disabled_tools(
        self,
        server_id: str,
        disabled_tools: list[str],
        user_id: str | None = None,
    ) -> ExtendedMCPServer:
        """Full-replace the server's disabled-tools list.

        Silently drops any submitted name that isn't a current tool (validated against the cached
        config["toolFunctions"] snapshot, no live downstream call). Looks up the tools whose status
        flipped once, then patches tool_enabled in up to two groups or rebuilds the server's vectors
        if the document count does not match.
        """
        # Guard before the Mongo write: the scheduled tool_enabled push would fail during a reindex
        # while Mongo already changed, so block it (503) until the reindex ends.
        raise_if_reindex_active(self._embedding_maintenance_watcher)
        server = await self.get_server_by_id(server_id)
        if not server:
            raise ValueError("Server not found")

        snapshot = server.updatedAt
        tool_functions = _extract_config_field(server, "toolFunctions", {})
        known_tool_names = {td.get("mcpToolName", key) for key, td in tool_functions.items()}

        new_disabled = set(disabled_tools) & known_tool_names
        previous_disabled = set(server.registryDisabledTools or [])
        if new_disabled == previous_disabled:
            return server

        had_pending_sync = server.vectorSyncPendingAt is not None
        old_hash = server.vectorContentHash
        server.registryDisabledTools = sorted(new_disabled)
        marker = self._mark_vector_sync_pending(server)
        if not await guarded_set(server, expected={"updatedAt": snapshot}, force_fields=SYNC_MARKER_FIELDS):
            raise ConcurrentModificationException(
                "This MCP server was modified or deleted while updating its disabled tools; reload and retry"
            )

        self._schedule_tool_enabled_sync(
            VectorSyncPlan(
                doc=server, marker=marker, full_resync=had_pending_sync or server.vectorContentHash != old_hash
            ),
            new_disabled,
            previous_disabled,
        )
        return server

    def _schedule_tool_enabled_sync(
        self,
        plan: VectorSyncPlan,
        new_disabled: set[str],
        previous_disabled: set[str],
    ) -> None:
        """Queue tool deltas through the same entity lease as all other vector writes.

        Existing pending work promotes this plan to a full rebuild. If the marker changes before
        execution, the coordinator also rebuilds instead of applying obsolete deltas.
        """
        self.schedule_vector_sync(
            VectorSyncPlan(
                doc=plan.doc,
                marker=plan.marker,
                full_resync=plan.full_resync,
                tool_updates=(
                    (tuple(sorted(new_disabled - previous_disabled)), False),
                    (tuple(sorted(previous_disabled - new_disabled)), True),
                ),
            )
        )

    @track_tool_discovery
    async def retrieve_from_server(
        self,
        server: ExtendedMCPServer,
        include_capabilities: bool = True,
        include_resources: bool = True,
        include_prompts: bool = True,
        user_id: str | None = None,
    ) -> MCPServerData:
        """
        Consolidated method to retrieve tools, resources, resource templates, prompts, and optionally
        capabilities from a server.
        Args:
            server: Server document
            include_capabilities: Whether to retrieve capabilities (default: True)
            include_resources: Whether to retrieve resources (default: True)
            include_prompts: Whether to retrieve prompts (default: True)
            user_id: User ID for OAuth token retrieval (required for OAuth servers)

        Returns:
            MCPServerData. On failure only ``error_message`` is set. On success ``error_message`` is None;
            ``capabilities`` is None when ``include_capabilities=False``. A listing that failed on its own or was
            not requested is None (keep the stored value); ``include_resources`` gates resource templates too.

            For OAuth servers, ``resources/list`` is never called and ``resources`` is always []: the token
            belongs to one user, so the concrete resources would be that user's data shown to every viewer.
            Resource templates and prompts describe the server and are kept.

        Raises:
            OAuthReAuthRequiredError: the user must authorize this server before tools can be fetched.
        """
        config = server.config or {}
        url = config.get("url")

        if not url:
            return _capture_failure("No URL configured")

        if server.mcp_auth_mode is McpAuthMode.OAUTH and not user_id:
            return _capture_failure("OAuth server requires user_id for token retrieval")

        # Get transport type
        try:
            transport_type = MCPTransport(config.get("type"))
            # Build complete headers with all authentication (OAuth, apiKey, custom)
            # This consolidates all auth logic in one place
            try:
                # Non-interactive: nobody here can hand an auth URL to the user, so don't
                # create an OAuth flow that would be orphaned in Redis
                headers = await build_complete_headers_for_server(
                    self.oauth_service,
                    server,
                    user_id,
                    interactive=False,
                )
            except OAuthReAuthRequiredError:
                # Must stay ahead of the AuthenticationError handler (it is a subclass)
                raise
            except (OAuthTokenError, MissingUserIdError) as e:
                # OAuth token errors or missing user ID
                logger.error(f"Authentication error for server {server.serverName}: {e}")
                return _capture_failure(f"Authentication error: {e}")
            except AuthenticationError as e:
                # Other authentication errors
                logger.error(f"Authentication error for server {server.serverName}: {e}")
                return _capture_failure(f"Authentication error: {e}")

            oauth = server.mcp_auth_mode is McpAuthMode.OAUTH
            fetch_resources = include_resources and not oauth

            items_to_retrieve = []
            if include_capabilities:
                items_to_retrieve.append("capabilities")
            items_to_retrieve.append("tools")
            if fetch_resources:
                items_to_retrieve.append("resources")
            if include_resources:
                items_to_retrieve.append("resource templates")
            if include_prompts:
                items_to_retrieve.append("prompts")

            logger.info(f"Retrieving {', '.join(items_to_retrieve)} from {url} for server {server.serverName}")

            # Use the mcp_client with pre-built headers (pure transport layer)
            from registry.core.mcp_client import (
                get_tools_and_capabilities_from_server,
            )

            result = await get_tools_and_capabilities_from_server(
                url,
                headers=headers,
                transport_type=transport_type,
                include_resources=fetch_resources,
                include_resource_templates=include_resources,
                include_prompts=include_prompts,
                server_id=str(server.id) if server.id else None,
                era_cache=self.downstream_era_cache,
            )
            if result.requires_init is not None:
                server.config["requiresInit"] = result.requires_init

            if result.tools is None or (include_capabilities and result.capabilities is None):
                error_msg = result.error_message or (
                    "Failed to retrieve tools and capabilities from MCP server"
                    if include_capabilities
                    else "Failed to retrieve tools from MCP server"
                )
                logger.warning(f"{error_msg} for {server.serverName}")
                return _capture_failure(error_msg)

            captured = MCPServerData(
                tools=result.tools,
                # Backstop: an OAuth server's concrete resources must overwrite (clear) the stored list.
                resources=[] if oauth else result.resources,
                prompts=result.prompts,
                capabilities=result.capabilities if include_capabilities else None,
                error_message=None,
                requires_init=result.requires_init,
                resource_templates=result.resource_templates,
            )
            logger.info(
                f"Retrieved {len(captured.tools)} tools, {_count(captured.resources)} resources, "
                f"{_count(captured.resource_templates)} resource templates, {_count(captured.prompts)} prompts"
                f"{', and capabilities' if include_capabilities else ''} from {server.serverName}"
            )
            return captured

        except OAuthReAuthRequiredError:
            raise
        except Exception as e:
            error_msg = f"Error: {describe_upstream_failure(e)}"
            logger.error(f"Retrieval error for server {server.serverName}: {e}")
            return _capture_failure(error_msg)

    async def retrieve_tools_and_capabilities_from_server(
        self,
        server: ExtendedMCPServer,
        user_id: str | None = None,
    ) -> MCPServerData:
        """
        Retrieve tools, resources, resource templates, prompts, and capabilities from a server using the MCP client.

        This is a best-effort attempt - failures are logged but don't prevent registration.
        Tools can be fetched on-demand later.

        Args:
            server: Server document
            user_id: User ID for OAuth token retrieval (required for OAuth servers)

        Returns:
            MCPServerData, as described on ``retrieve_from_server``. Empty results are acceptable for registration.
        """
        return await self.retrieve_from_server(
            server,
            include_capabilities=True,
            include_resources=True,
            include_prompts=True,
            user_id=user_id,
        )

    async def refresh_server_capabilities(
        self,
        server_id: str,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        """
        Refresh server capabilities (prompts, resources, tools).

        Fetches the latest capabilities from the MCP server and updates MongoDB.
        Automatically triggers sync to Weaviate vector database.

        Args:
            server_id: Server document ID
            user_id: Current user's ID (required for OAuth servers)

        Returns:
            Capabilities refresh result dictionary with keys:
            - server: Updated server document
            - status: "success" or "failed"
            - status_message: Human-readable status message
            - write_conflicted: On failure, whether the server changed before the error could be recorded
            - last_checked: Timestamp of the refresh attempt
            - response_time_ms: Response time (always None for MCP connections)

        Raises:
            ValueError: If server not found
            OAuthReAuthRequiredError: the user must authorize this server first. This is a
                per-user problem, so lastError/errorMessage are not written and nothing is saved.
        """
        # Guard before refetch/save: refresh rewrites the server + its vectors, so block it (503)
        # during a reindex to keep the sweep's source of truth stable.
        raise_if_reindex_active(self._embedding_maintenance_watcher)
        server = await self.get_server_by_id(server_id)

        if not server:
            raise ValueError("Server not found")

        snapshot = server.updatedAt
        now = _get_current_utc_time()

        # Use the same validation as registration: retrieve tools, resources, prompts, and capabilities
        # This is a more comprehensive health check than just HTTP GET
        captured = await self.retrieve_tools_and_capabilities_from_server(server, user_id)
        tool_list = captured.tools
        capabilities = captured.capabilities
        tool_error = captured.error_message

        if tool_list is None or capabilities is None:
            # Capabilities refresh failed
            logger.error(f"Capabilities refresh failed for {server.serverName}: {tool_error}")

            server.lastError = now
            server.errorMessage = tool_error or "Failed to retrieve capabilities"
            # Do NOT update lastConnected on failure - only update on success

            error_recorded = await guarded_set(server, expected={"updatedAt": snapshot})
            if not error_recorded:
                logger.info(
                    "Server %s changed or was deleted during refresh; not recording the refresh error", server_id
                )

            return {
                "server": server,
                "status": "failed",
                "write_conflicted": not error_recorded,
                "status_message": tool_error or "Failed to retrieve capabilities",
                "last_checked": now,
                "response_time_ms": None,
            }

        # Capabilities refresh succeeded
        logger.info(
            f"Capabilities refresh succeeded for {server.serverName}: retrieved {len(tool_list)} tools, "
            f"{_count(captured.resources)} resources, {_count(captured.resource_templates)} resource templates, "
            f"{_count(captured.prompts)} prompts, and capabilities"
        )

        server.lastError = None
        server.errorMessage = None
        # ONLY update lastConnected on success
        server.lastConnected = now

        _apply_capture(server, captured)
        old_hash = server.vectorContentHash
        had_pending_sync = server.vectorSyncPendingAt is not None
        marker = self._mark_vector_sync_pending(server)
        if not await guarded_set(server, expected={"updatedAt": snapshot}, force_fields=SYNC_MARKER_FIELDS):
            raise ConcurrentModificationException(
                "This MCP server was modified or deleted during refresh; reload and retry"
            )
        plan = VectorSyncPlan(
            doc=server, marker=marker, full_resync=had_pending_sync or server.vectorContentHash != old_hash
        )
        self.schedule_vector_sync(plan)

        # Return capabilities refresh result
        return {
            "server": server,
            "status": "success",
            "status_message": (
                f"Successfully refreshed capabilities (retrieved {len(tool_list)} tools, {_count(captured.resources)} "
                f"resources, {_count(captured.resource_templates)} resource templates, {_count(captured.prompts)} prompts)"
            ),
            "last_checked": now,
            "response_time_ms": None,  # We don't track response time for MCP connections
        }

    async def get_stats(self) -> dict[str, Any]:
        """
        Get system-wide statistics (Admin only).

        This method uses MongoDB aggregation pipelines to gather statistics about:
        - Servers (total, by scope, by status, by transport)
        - Tokens (total, by type, active/expired)
        - Active users (users with active tokens)
        - Total tools across all servers

        Returns:
            Dictionary containing all statistics
        """

        stats = {}

        # 1. Server Statistics
        try:
            # Use facet to get multiple aggregations in one query
            # Note: root-level registry fields are not part of config.
            server_pipeline = [
                {
                    "$facet": {
                        "total": [{"$count": "count"}],
                        "by_transport": [{"$group": {"_id": "$config.type", "count": {"$sum": 1}}}],
                        "total_tools": [
                            {
                                "$addFields": {
                                    "toolCount": {
                                        "$cond": {
                                            "if": {"$isArray": "$config.tool_list"},
                                            "then": {"$size": "$config.tool_list"},
                                            "else": 0,
                                        }
                                    }
                                }
                            },
                            {"$group": {"_id": None, "total": {"$sum": "$toolCount"}}},
                        ],
                    }
                }
            ]

            # Use Beanie's aggregate method directly
            server_results = await ExtendedMCPServer.aggregate(server_pipeline).to_list()

            if server_results and len(server_results) > 0:
                result = server_results[0]

                # Total servers
                stats["total_servers"] = result["total"][0]["count"] if result["total"] else 0

                # Servers by transport
                servers_by_transport = {}
                for item in result.get("by_transport", []):
                    transport = item["_id"] or "unknown"
                    servers_by_transport[transport] = item["count"]
                stats["servers_by_transport"] = servers_by_transport

                # Total tools
                stats["total_tools"] = result["total_tools"][0]["total"] if result["total_tools"] else 0
            else:
                # No servers found
                stats["total_servers"] = 0
                stats["servers_by_transport"] = {}
                stats["total_tools"] = 0

        except Exception as e:
            logger.exception(f"Error gathering server statistics: {e}")
            stats["total_servers"] = 0
            stats["servers_by_scope"] = {}
            stats["servers_by_transport"] = {}
            stats["total_tools"] = 0

        # 2. Token Statistics
        try:
            now = _get_current_utc_time()

            token_pipeline = [
                {
                    "$facet": {
                        "total": [{"$count": "count"}],
                        "by_type": [{"$group": {"_id": "$type", "count": {"$sum": 1}}}],
                        "by_expiry": [
                            {
                                "$group": {
                                    "_id": {
                                        "$cond": [
                                            {"$gt": ["$expiresAt", now]},
                                            "active",
                                            "expired",
                                        ]
                                    },
                                    "count": {"$sum": 1},
                                }
                            }
                        ],
                    }
                }
            ]

            # Use Beanie's aggregate method directly
            token_results = await Token.aggregate(token_pipeline).to_list()

            if token_results and len(token_results) > 0:
                result = token_results[0]

                # Total tokens
                stats["total_tokens"] = result["total"][0]["count"] if result["total"] else 0

                # Tokens by type
                tokens_by_type = {}
                for item in result.get("by_type", []):
                    token_type = item["_id"] or "unknown"
                    tokens_by_type[token_type] = item["count"]
                stats["tokens_by_type"] = tokens_by_type

                # Active/Expired tokens
                active_count = 0
                expired_count = 0
                for item in result.get("by_expiry", []):
                    if item["_id"] == "active":
                        active_count = item["count"]
                    elif item["_id"] == "expired":
                        expired_count = item["count"]

                stats["active_tokens"] = active_count
                stats["expired_tokens"] = expired_count
            else:
                # No tokens found
                stats["total_tokens"] = 0
                stats["tokens_by_type"] = {}
                stats["active_tokens"] = 0
                stats["expired_tokens"] = 0

        except Exception as e:
            logger.exception(f"Error gathering token statistics: {e}")
            stats["total_tokens"] = 0
            stats["tokens_by_type"] = {}
            stats["active_tokens"] = 0
            stats["expired_tokens"] = 0

        # 3. Active Users Statistics
        try:
            now = _get_current_utc_time()

            # Count unique users with active tokens
            active_users_pipeline = [
                {"$match": {"expiresAt": {"$gt": now}}},
                {"$group": {"_id": "$userId"}},
                {"$count": "count"},
            ]

            # Use Beanie's aggregate method directly
            active_users_results = await Token.aggregate(active_users_pipeline).to_list()

            stats["active_users"] = active_users_results[0]["count"] if active_users_results else 0

        except Exception as e:
            logger.exception(f"Error gathering active users statistics: {e}")
            stats["active_users"] = 0

        logger.info(
            f"Generated system statistics: {stats['total_servers']} servers,"
            f" {stats['total_tokens']} tokens, {stats['active_users']} active users"
        )

        return stats
