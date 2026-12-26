"""Tests for ExtendedMCPServer model structure and validation."""

from datetime import UTC, datetime

import pytest
from a2a.types import AgentCard, AgentSkill
from beanie import PydanticObjectId
from beanie.odm.actions import EventTypes
from langchain_core.documents import Document as LangChainDocument
from pydantic import ValidationError

from registry_pkgs.models.a2a_agent import A2AAgent
from registry_pkgs.models.enums import McpAuthMode
from registry_pkgs.models.extended_mcp_server import ExtendedMCPServer, normalize_server_name
from registry_pkgs.models.federation_metadata import (
    AgentCoreA2AFederationMetadata,
    AgentCoreMcpFederationMetadata,
    AzureFoundryFederationMetadata,
)
from registry_pkgs.models.mcp_resource_capture import RESOURCE_CAPTURE_KEY, create_resource_capture
from registry_pkgs.testing.federation_metadata import (
    make_agentcore_a2a_metadata,
    make_agentcore_mcp_metadata,
    make_azure_foundry_metadata,
)


class TestExtendedMCPServerStructure:
    """Test ExtendedMCPServer model structure matches design specification."""

    def test_required_fields(self):
        """Test that required fields are enforced."""
        # Use Pydantic's model_validate without triggering Beanie's Document.__init__
        with pytest.raises(ValidationError) as exc_info:
            ExtendedMCPServer.model_validate({}, strict=False)

        errors = exc_info.value.errors()
        required_fields = {error["loc"][0] for error in errors if error["type"] == "missing"}

        # These fields are required according to the model
        assert "serverName" in required_fields
        assert "normalizedServerName" in required_fields
        assert "config" in required_fields
        assert "author" in required_fields
        # path is now optional to support external systems that don't provide it

    def test_model_validate_coerces_stored_metadata_dict_to_concrete_model(self, monkeypatch):
        monkeypatch.setattr(ExtendedMCPServer, "get_pymongo_collection", classmethod(lambda cls: None))
        server = ExtendedMCPServer.model_validate(
            {
                "serverName": "agentcore-mcp",
                "normalizedServerName": "agentcore-mcp",
                "config": {"title": "AgentCore MCP", "enabled": True},
                "author": str(PydanticObjectId()),
                "path": "/agentcore/mcp/demo",
                "federationMetadata": make_agentcore_mcp_metadata(
                    legacyField="preserved",
                ).model_dump(mode="python"),
            }
        )

        assert isinstance(server.federationMetadata, AgentCoreMcpFederationMetadata)
        assert server.federationMetadata.model_extra == {"legacyField": "preserved"}

    def test_root_level_fields_not_in_config(self):
        """Verify registry-specific fields are stored at root level, not in config."""
        server_dict = {
            "serverName": "test-server",
            "config": {
                "title": "Test Server",
                "description": "Test description",
                "type": "streamable-http",
                "url": "http://test:8000",
                "tools": "tool1, tool2",
                "capabilities": "{}",
            },
            "author": str(PydanticObjectId()),
            "path": "/mcp/test",
            "tags": ["test", "demo"],
            "numTools": 2,
            "numStars": 5,
        }

        # Use model_construct to bypass Beanie's collection check
        server = ExtendedMCPServer.model_construct(**server_dict)

        # Root-level fields should NOT be in config
        assert "path" not in server.config
        assert "tags" not in server.config
        assert "numTools" not in server.config
        assert "numStars" not in server.config
        assert "lastConnected" not in server.config
        assert "lastError" not in server.config
        assert "errorMessage" not in server.config

        # Root-level fields should be accessible directly
        assert not hasattr(server, "status")
        assert server.path == "/mcp/test"
        assert server.tags == ["test", "demo"]
        assert server.numTools == 2
        assert server.numStars == 5

    def test_config_fields_structure(self):
        """Verify config object contains MCP-specific configuration."""
        config_data = {
            "title": "GitHub Server",
            "description": "GitHub integration",
            "type": "streamable-http",
            "url": "http://github-server:8011",
            "apiKey": {
                "key": "test_key",
                "source": "env",
                "authorization_type": "bearer",
            },
            "requiresOAuth": False,
            "capabilities": '{"experimental": {}}',
            "tools": "create_repo, list_issues",
            "toolFunctions": {
                "create_repo": {
                    "type": "function",
                    "function": {
                        "name": "create_repo",
                        "description": "Create a repository",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            },
            "initDuration": 170,
        }

        server_dict = {
            "serverName": "github",
            "config": config_data,
            "author": str(PydanticObjectId()),
            "path": "/mcp/github",
        }

        server = ExtendedMCPServer.model_construct(**server_dict)

        # Verify config fields are stored correctly
        assert server.config["title"] == "GitHub Server"
        assert server.config["description"] == "GitHub integration"
        assert server.config["type"] == "streamable-http"
        assert server.config["url"] == "http://github-server:8011"
        assert server.config["requiresOAuth"] is False
        assert server.config["capabilities"] == '{"experimental": {}}'
        assert server.config["tools"] == "create_repo, list_issues"
        assert "toolFunctions" in server.config
        assert server.config["initDuration"] == 170

    @pytest.mark.parametrize(
        ("config", "expected"),
        [
            ({"runtimeAccess": {"mode": "jwt"}, "oauth": {}}, McpAuthMode.AGENTCORE),
            ({"requiresOAuth": True}, McpAuthMode.OAUTH),
            ({"oauth": {}}, McpAuthMode.OAUTH),
            ({"apiKey": {}}, McpAuthMode.API_KEY),
            ({"apiKey": "invalid"}, McpAuthMode.NONE),
            ({}, McpAuthMode.NONE),
            (None, McpAuthMode.NONE),
        ],
    )
    def test_mcp_auth_mode(self, config, expected):
        server = ExtendedMCPServer.model_construct(
            serverName="test-server",
            config=config,
            author=PydanticObjectId(),
        )

        assert server.mcp_auth_mode == expected

    def test_default_values(self):
        """Test default values are set correctly."""
        server_dict = {
            "serverName": "test",
            "config": {"title": "Test", "type": "sse", "url": "http://test:8000"},
            "author": str(PydanticObjectId()),
            "path": "/mcp/test",
        }

        server = ExtendedMCPServer.model_construct(**server_dict)

        # Verify defaults (model_construct doesn't apply defaults, so we need to check field definitions)
        # These would be set by Pydantic during normal instantiation
        assert hasattr(server, "scope")
        assert not hasattr(server, "status")
        assert hasattr(server, "tags")

    def test_optional_monitoring_fields(self):
        """Test optional monitoring fields (lastConnected, lastError, errorMessage)."""
        now = datetime.now(UTC)

        server_dict = {
            "serverName": "test",
            "config": {"title": "Test", "type": "sse", "url": "http://test:8000"},
            "author": str(PydanticObjectId()),
            "path": "/mcp/test",
            "lastConnected": now,
            "lastError": now,
            "errorMessage": "Connection timeout",
        }

        server = ExtendedMCPServer.model_construct(**server_dict)

        assert server.lastConnected == now
        assert server.lastError == now
        assert server.errorMessage == "Connection timeout"

    def test_status_field_removed(self):
        """The deprecated health status field is no longer part of the model."""
        server = ExtendedMCPServer.model_construct(
            serverName="test",
            config={"title": "Test", "type": "sse", "url": "http://test:8000"},
            author=str(PydanticObjectId()),
            path="/mcp/test",
        )

        assert not hasattr(server, "status")

    def test_tags_array(self):
        """Test tags field accepts array of strings."""
        server_dict = {
            "serverName": "test",
            "config": {"title": "Test", "type": "sse", "url": "http://test:8000"},
            "author": str(PydanticObjectId()),
            "path": "/mcp/test",
            "tags": ["github", "git", "vcs"],
        }

        server = ExtendedMCPServer.model_construct(**server_dict)

        assert isinstance(server.tags, list)
        assert len(server.tags) == 3
        assert "github" in server.tags

    def test_beanie_settings(self):
        """Test Beanie document settings are configured correctly."""
        assert ExtendedMCPServer.Settings.name == "mcpservers"
        assert ExtendedMCPServer.Settings.keep_nulls is False
        assert ExtendedMCPServer.Settings.use_state_management is True

    def test_oauth_config_structure(self):
        """Test server with OAuth configuration in config object."""
        config_data = {
            "title": "OAuth Server",
            "description": "Server with OAuth",
            "type": "streamable-http",
            "url": "http://oauth-server:8000",
            "requiresOAuth": True,
            "oauth": {
                "client_id": "test_client",
                "authorization_url": "https://auth.example.com/authorize",
                "token_url": "https://auth.example.com/token",
                "scopes": ["read", "write"],
            },
            "capabilities": "{}",
            "tools": "tool1",
        }

        server_dict = {
            "serverName": "oauth-test",
            "config": config_data,
            "author": str(PydanticObjectId()),
            "path": "/mcp/oauth",
        }

        server = ExtendedMCPServer.model_construct(**server_dict)

        assert server.config["requiresOAuth"] is True
        assert "oauth" in server.config
        assert server.config["oauth"]["client_id"] == "test_client"
        assert "scopes" in server.config["oauth"]

    def test_numtools_field_alias(self):
        """Test numTools field accepts both numTools and its alias."""
        server_dict = {
            "serverName": "test",
            "config": {"title": "Test", "type": "sse", "url": "http://test:8000"},
            "author": str(PydanticObjectId()),
            "path": "/mcp/test",
            "numTools": 5,
        }

        server = ExtendedMCPServer.model_construct(**server_dict)

        assert server.numTools == 5

    def test_to_documents_includes_runtime_version_metadata(self):
        server = ExtendedMCPServer.model_construct(
            id=PydanticObjectId(),
            serverName="versioned-server",
            config={
                "title": "Versioned Server",
                "description": "desc",
                "type": "streamable-http",
                "url": "https://example.com/mcp",
                "toolFunctions": {
                    "ping_mcp_versioned_server": {
                        "type": "function",
                        "mcpToolName": "ping",
                        "function": {
                            "name": "ping_mcp_versioned_server",
                            "description": "Ping the server",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    }
                },
                "resources": [],
                "prompts": [],
            },
            author=PydanticObjectId(),
            path="/agentcore/mcp/versioned-server",
            federationId="arn:aws:bedrock-agentcore:us-east-1:1:runtime/versioned",
            federationMetadata=make_agentcore_mcp_metadata(runtime_version="7"),
        )

        docs = server.to_documents()
        assert docs
        assert docs[0].metadata.get("runtimeVersion") == "7"

    def test_tool_documents_use_downstream_mcp_tool_name_only(self):
        server = ExtendedMCPServer.model_construct(
            id=PydanticObjectId(),
            serverName="tool-server",
            config={
                "title": "Tool Server",
                "description": "desc",
                "type": "streamable-http",
                "url": "https://example.com/mcp",
                "toolFunctions": {
                    "scoped_tool_mcp_tool_server": {
                        "type": "function",
                        "mcpToolName": "downstream_tool",
                        "function": {
                            "name": "scoped_tool_mcp_tool_server",
                            "description": "desc",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    }
                },
                "resources": [],
                "prompts": [],
            },
            author=PydanticObjectId(),
            path="/mcp/tool-server",
        )

        docs = server.to_documents()
        tool_doc = next(doc for doc in docs if doc.metadata.get("entity_type") == "tool")

        # metadata: tool_name is the downstream MCP name
        assert tool_doc.metadata["tool_name"] == "downstream_tool"
        assert "original_mcp_name" not in tool_doc.metadata

        # content: server prefix is embedded so tool docs are self-contained for vector search
        assert tool_doc.page_content.startswith("tool-server | /mcp/tool-server |")

        result = ExtendedMCPServer.from_document(tool_doc)
        assert result["tool_name"] == "downstream_tool"
        assert result["match_context"] == tool_doc.page_content[:200]
        assert "original_mcp_name" not in result

    def test_tool_doc_content_includes_server_prefix(self):
        """Tool doc content must start with server context so vector search is self-contained."""
        server = ExtendedMCPServer.model_construct(
            id=PydanticObjectId(),
            serverName="github",
            config={
                "title": "GitHub MCP Server",
                "description": "GitHub integration",
                "type": "streamable-http",
                "url": "https://example.com/mcp",
                "toolFunctions": {
                    "search_code_mcp_github": {
                        "type": "function",
                        "mcpToolName": "search_code",
                        "function": {
                            "name": "search_code_mcp_github",
                            "description": "Search code in repositories",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    }
                },
                "resources": [],
                "prompts": [],
            },
            author=PydanticObjectId(),
            path="/mcp/github",
        )

        docs = server.to_documents()
        tool_doc = next(doc for doc in docs if doc.metadata.get("entity_type") == "tool")

        assert "github" in tool_doc.page_content
        assert "/mcp/github" in tool_doc.page_content
        assert "GitHub MCP Server" in tool_doc.page_content
        assert "search_code" in tool_doc.page_content

    def test_resource_doc_content_includes_server_prefix(self):
        """Resource doc content must include server context prefix."""
        server = ExtendedMCPServer.model_construct(
            id=PydanticObjectId(),
            serverName="github",
            config={
                "title": "GitHub MCP Server",
                "description": "GitHub integration",
                "type": "streamable-http",
                "url": "https://example.com/mcp",
                "toolFunctions": {},
                "resources": [
                    {
                        "uri": "github://repo/{owner}/{repo}",
                        "name": "repository",
                        "description": "GitHub repository",
                        "mimeType": "application/json",
                    }
                ],
                "prompts": [],
            },
            author=PydanticObjectId(),
            path="/mcp/github",
        )

        server.config[RESOURCE_CAPTURE_KEY] = create_resource_capture(server.config, server.config["resources"])
        docs = server.to_documents()
        resource_doc = next(doc for doc in docs if doc.metadata.get("entity_type") == "resource")

        assert "github" in resource_doc.page_content
        assert "/mcp/github" in resource_doc.page_content
        assert "repository" in resource_doc.page_content

    def test_prompt_doc_content_includes_server_prefix(self):
        """Prompt doc content must include server context prefix."""
        server = ExtendedMCPServer.model_construct(
            id=PydanticObjectId(),
            serverName="github",
            config={
                "title": "GitHub MCP Server",
                "description": "GitHub integration",
                "type": "streamable-http",
                "url": "https://example.com/mcp",
                "toolFunctions": {},
                "resources": [],
                "prompts": [
                    {
                        "name": "code_review",
                        "description": "Review code changes",
                        "arguments": [],
                    }
                ],
            },
            author=PydanticObjectId(),
            path="/mcp/github",
        )

        docs = server.to_documents()
        prompt_doc = next(doc for doc in docs if doc.metadata.get("entity_type") == "prompt")

        assert "github" in prompt_doc.page_content
        assert "/mcp/github" in prompt_doc.page_content
        assert "code_review" in prompt_doc.page_content

    def test_a2a_to_documents_includes_runtime_version_metadata(self):
        from registry_pkgs.models.a2a_agent import AgentConfig

        agent = A2AAgent.model_construct(
            id=PydanticObjectId(),
            path="agentcore-a2a-versioned-agent",  # Normalized path (no slashes)
            card=AgentCard(
                name="Versioned Agent",
                description="A test A2A agent",
                url="https://example.com/a2a",
                version="1.0.0",
                capabilities={"streaming": True},
                defaultInputModes=["text/plain"],
                defaultOutputModes=["application/json"],
                skills=[],
            ),
            config=AgentConfig(
                title="Versioned Agent",
                description="A test A2A agent",
                enabled=True,
                type="jsonrpc",
            ),
            tags=["agentcore"],
            author=PydanticObjectId(),
            federationMetadata=make_agentcore_a2a_metadata(runtime_version="11"),
        )

        docs = agent.to_documents()
        assert docs
        assert docs[0].metadata.get("runtimeVersion") == "11"

    @pytest.mark.parametrize(
        ("metadata", "expected_type"),
        [
            (
                make_agentcore_a2a_metadata().model_dump(mode="python"),
                AgentCoreA2AFederationMetadata,
            ),
            (
                make_azure_foundry_metadata(
                    createdAt=1_784_276_472,
                    legacyField="preserved",
                ).model_dump(mode="python"),
                AzureFoundryFederationMetadata,
            ),
        ],
    )
    def test_a2a_model_validate_coerces_stored_metadata_dict_to_concrete_model(
        self,
        monkeypatch,
        metadata,
        expected_type,
    ):
        monkeypatch.setattr(A2AAgent, "get_pymongo_collection", classmethod(lambda cls: None))
        agent = A2AAgent.model_validate(
            {
                "path": "federated-agent",
                "card": {
                    "name": "Federated Agent",
                    "description": "A federated agent",
                    "url": "https://example.com/a2a",
                    "version": "1",
                    "capabilities": {"streaming": True},
                    "defaultInputModes": ["text/plain"],
                    "defaultOutputModes": ["application/json"],
                    "skills": [],
                },
                "config": {
                    "title": "Federated Agent",
                    "description": "A federated agent",
                    "enabled": True,
                    "type": "jsonrpc",
                },
                "author": str(PydanticObjectId()),
                "federationMetadata": metadata,
            }
        )

        assert isinstance(agent.federationMetadata, expected_type)
        if isinstance(agent.federationMetadata, AzureFoundryFederationMetadata):
            assert agent.federationMetadata.createdAt is not None
            assert agent.federationMetadata.createdAt.tzinfo == UTC
            assert agent.federationMetadata.model_extra == {"legacyField": "preserved"}

    def test_a2a_model_validate_rejects_unknown_federation_provider(self):
        with pytest.raises(ValidationError):
            A2AAgent.model_validate(
                {
                    "path": "invalid-provider-agent",
                    "card": {
                        "name": "Invalid Provider Agent",
                        "description": "A federated agent",
                        "url": "https://example.com/a2a",
                        "version": "1",
                        "capabilities": {"streaming": True},
                        "defaultInputModes": ["text/plain"],
                        "defaultOutputModes": ["application/json"],
                        "skills": [],
                    },
                    "config": {
                        "title": "Invalid Provider Agent",
                        "enabled": True,
                        "type": "jsonrpc",
                    },
                    "author": str(PydanticObjectId()),
                    "federationMetadata": {
                        "providerType": "unknown-provider",
                        "runtimeArn": "invalid",
                    },
                }
            )

    def test_a2a_to_documents_includes_card_name_metadata(self):
        """card_name carries the protocol card name, distinct from config.title, on every doc."""
        from registry_pkgs.models.a2a_agent import AgentConfig

        agent = A2AAgent.model_construct(
            id=PydanticObjectId(),
            path="a2a1forfederationtesting",
            card=AgentCard(
                name="Calculator Agent",  # protocol card name
                description="A test A2A agent",
                url="https://example.com/a2a",
                version="1.0.0",
                capabilities={"streaming": True},
                defaultInputModes=["text/plain"],
                defaultOutputModes=["application/json"],
                skills=[
                    AgentSkill(
                        id="calc",
                        name="Calculate",
                        description="Performs calculations",
                        tags=["math"],
                    )
                ],
            ),
            config=AgentConfig(
                title="A2a1ForFederationTesting",  # user-provided title, differs from card.name
                description="A test A2A agent",
                type="jsonrpc",
                enabled=True,
            ),
            tags=["agentcore"],
            author=PydanticObjectId(),
        )

        docs = agent.to_documents()

        # One agent overview doc + one skill doc, both carrying card_name.
        assert len(docs) == 2
        for doc in docs:
            assert doc.metadata.get("card_name") == "Calculator Agent"
            # agent_name stays the user title for backward compatibility.
            assert doc.metadata.get("agent_name") == "A2a1ForFederationTesting"

    def test_a2a_from_document_extracts_card_name(self):
        """from_document surfaces card_name so /search can prefer it over agent_name."""
        doc = LangChainDocument(
            page_content="Agent: A2a1ForFederationTesting\nName: Calculator Agent",
            metadata={
                "agent_id": "agent-1",
                "agent_name": "A2a1ForFederationTesting",
                "card_name": "Calculator Agent",
                "path": "a2a1forfederationtesting",
                "entity_type": "agent",
                "enabled": True,
                "tags": [],
            },
        )

        result = A2AAgent.from_document(doc)

        assert result["card_name"] == "Calculator Agent"
        assert result["agent_name"] == "A2a1ForFederationTesting"

    def test_a2a_agent_uses_federation_metadata_for_remote_identity(self, monkeypatch):
        from registry_pkgs.models.a2a_agent import AgentConfig

        monkeypatch.setattr(A2AAgent, "get_pymongo_collection", classmethod(lambda cls: None))

        agent = A2AAgent.from_a2a_agent_card(
            card_data={
                "name": "Azure Agent",
                "description": "A federated Azure agent",
                "url": "https://example.projects.ai.azure.com",
                "version": "3",
                "capabilities": {"streaming": True},
                "defaultInputModes": ["text/plain"],
                "defaultOutputModes": ["application/json"],
                "skills": [],
            },
            path="azure-ai-foundry-a2a-azure-agent",  # Normalized path
            author=PydanticObjectId(),
            config=AgentConfig(
                title="Azure Agent",
                description="A federated Azure agent",
                type="http_json",
            ),
            federationMetadata=make_azure_foundry_metadata(
                runtime_arn="azure-agent",
                agent_name="azure-agent",
                agent_version="3",
                versionId="asst_abc123",
            ),
        )

        assert agent.federationRefId is None
        assert agent.federationMetadata.providerType == "azure_ai_foundry"
        assert agent.federationMetadata.versionId == "asst_abc123"

    def test_a2a_agent_coerces_well_known_dict_to_model(self, monkeypatch):
        from registry_pkgs.models.a2a_agent import AgentConfig

        monkeypatch.setattr(A2AAgent, "get_pymongo_collection", classmethod(lambda cls: None))

        agent = A2AAgent.from_a2a_agent_card(
            card_data={
                "name": "Agent With Well Known",
                "description": "A federated agent",
                "url": "https://example.com/agent",
                "version": "1",
                "capabilities": {"streaming": True},
                "defaultInputModes": ["text/plain"],
                "defaultOutputModes": ["application/json"],
                "skills": [],
            },
            path="agentcore-a2a-with-well-known",  # Normalized path
            author=PydanticObjectId(),
            config=AgentConfig(
                title="Agent With Well Known",
                description="A federated agent",
                url="https://example.com/.well-known/agent-card.json",
                type="http_json",
            ),
            wellKnown={"enabled": True},
        )

        assert agent.wellKnown is not None
        assert agent.wellKnown.enabled is True
        assert str(agent.config.url) == "https://example.com/.well-known/agent-card.json"


class TestFromServerInfoAuthorRequirement:
    """Regression: from_server_info must not silently fabricate an author ObjectId."""

    def test_raises_when_author_missing(self):
        with pytest.raises(ValueError, match="non-null 'author'"):
            ExtendedMCPServer.from_server_info(
                server_info={
                    "path": "/example",
                    "server_name": "example",
                    "config": {"title": "example"},
                },
                is_enabled=True,
            )

    def test_raises_when_author_is_none(self):
        with pytest.raises(ValueError, match="non-null 'author'"):
            ExtendedMCPServer.from_server_info(
                server_info={
                    "path": "/example",
                    "server_name": "example",
                    "author": None,
                },
                is_enabled=True,
            )


class TestFromServerInfoNormalizedServerName:
    """from_server_info must populate normalizedServerName from the resolved server_name (AS-1855)."""

    def test_populates_normalized_server_name_for_safe_name(self, monkeypatch):
        monkeypatch.setattr(ExtendedMCPServer, "get_pymongo_collection", classmethod(lambda cls: None))

        server = ExtendedMCPServer.from_server_info(
            server_info={
                "path": "/example",
                "server_name": "example-server",
                "author": PydanticObjectId(),
            },
            is_enabled=True,
        )

        assert server.normalizedServerName == "example-server"

    def test_populates_normalized_server_name_for_unsafe_name(self, monkeypatch):
        monkeypatch.setattr(ExtendedMCPServer, "get_pymongo_collection", classmethod(lambda cls: None))

        server = ExtendedMCPServer.from_server_info(
            server_info={
                "path": "/example",
                "server_name": "Example Server!!",
                "author": PydanticObjectId(),
            },
            is_enabled=True,
        )

        assert server.normalizedServerName == normalize_server_name("Example Server!!")
        assert server.normalizedServerName == "Example_Server"

    def test_falls_back_to_path_derived_server_name(self, monkeypatch):
        """When server_name is absent, from_server_info derives it from path; normalization must follow."""
        monkeypatch.setattr(ExtendedMCPServer, "get_pymongo_collection", classmethod(lambda cls: None))

        server = ExtendedMCPServer.from_server_info(
            server_info={
                "path": "/weird path/",
                "author": PydanticObjectId(),
            },
            is_enabled=True,
        )

        assert server.serverName == "weird path"
        assert server.normalizedServerName == normalize_server_name("weird path")


class TestExtendedMCPServerDisabledTools:
    """Tests for registryDisabledTools: is_tool_disabled() and tool_enabled doc metadata."""

    def _server(self, disabled):
        return ExtendedMCPServer.model_construct(
            id=PydanticObjectId(),
            serverName="tool-server",
            config={
                "title": "Tool Server",
                "description": "desc",
                "type": "streamable-http",
                "url": "https://example.com/mcp",
                "toolFunctions": {
                    "on_tool_mcp_tool_server": {
                        "type": "function",
                        "mcpToolName": "on_tool",
                        "function": {"name": "on_tool_mcp_tool_server", "description": "d", "parameters": {}},
                    },
                    "off_tool_mcp_tool_server": {
                        "type": "function",
                        "mcpToolName": "off_tool",
                        "function": {"name": "off_tool_mcp_tool_server", "description": "d", "parameters": {}},
                    },
                },
                "resources": [{"name": "res1", "uri": "x://res1"}],
                "prompts": [{"name": "prompt1"}],
            },
            author=PydanticObjectId(),
            path="/mcp/tool-server",
            registryDisabledTools=disabled,
        )

    def test_is_tool_disabled(self):
        server = self._server(["off_tool"])
        assert server.is_tool_disabled("off_tool") is True
        assert server.is_tool_disabled("on_tool") is False
        assert server.is_tool_disabled("unknown") is False

    def test_is_tool_disabled_handles_none(self):
        server = self._server([])
        server.registryDisabledTools = None  # defensive: model may carry None from a partial load
        assert server.is_tool_disabled("anything") is False

    def test_to_documents_sets_tool_enabled_per_tool(self):
        server = self._server(["off_tool"])
        docs = server.to_documents()
        tool_docs = {d.metadata["tool_name"]: d for d in docs if d.metadata.get("entity_type") == "tool"}

        assert tool_docs["off_tool"].metadata["tool_enabled"] is False
        assert tool_docs["on_tool"].metadata["tool_enabled"] is True

    def test_resource_and_prompt_docs_default_tool_enabled_true(self):
        server = self._server(["off_tool"])
        docs = server.to_documents()
        for d in docs:
            if d.metadata.get("entity_type") in ("resource", "prompt"):
                assert d.metadata["tool_enabled"] is True

    def test_to_documents_assigns_stable_unique_ids(self):
        server = self._server([])
        first = [d.id for d in server.to_documents()]
        second = [d.id for d in server.to_documents()]
        assert None not in first
        assert len(set(first)) == len(first)  # unique within one entity
        assert first == second  # deterministic across calls (upsert on re-insert)

    def test_to_documents_leaves_ids_none_without_entity_id(self):
        server = self._server([])
        server.id = None
        assert all(d.id is None for d in server.to_documents())


class TestDeterministicVectorDocIds:
    def test_helper_is_deterministic_unique_and_skips_without_id(self):
        from langchain_core.documents import Document

        from registry_pkgs.models.vector_doc_ids import assign_deterministic_doc_ids

        def _docs():
            return [Document(page_content=f"c{i}") for i in range(3)]

        first = assign_deterministic_doc_ids(_docs(), "MCP_Servers", "entity-1")
        second = assign_deterministic_doc_ids(_docs(), "MCP_Servers", "entity-1")
        assert [d.id for d in first] == [d.id for d in second]  # deterministic
        assert len({d.id for d in first}) == 3  # unique within one entity
        # A different entity id yields different ids.
        other = assign_deterministic_doc_ids(_docs(), "MCP_Servers", "entity-2")
        assert {d.id for d in first}.isdisjoint({d.id for d in other})
        # No entity id -> ids left untouched.
        assert all(d.id is None for d in assign_deterministic_doc_ids(_docs(), "MCP_Servers", None))

    def _agent(self):
        from registry_pkgs.models.a2a_agent import AgentConfig

        return A2AAgent.model_construct(
            id=PydanticObjectId(),
            path="a2a1forfederationtesting",
            card=AgentCard(
                name="Calculator Agent",
                description="A test A2A agent",
                url="https://example.com/a2a",
                version="1.0.0",
                capabilities={"streaming": True},
                defaultInputModes=["text/plain"],
                defaultOutputModes=["application/json"],
                skills=[AgentSkill(id="calc", name="Calculate", description="Performs calculations", tags=["math"])],
            ),
            config=AgentConfig(title="Calc", description="A test A2A agent", type="jsonrpc", enabled=True),
            tags=[],
            author=PydanticObjectId(),
        )

    def test_a2a_to_documents_assigns_stable_unique_ids(self):
        agent = self._agent()
        first = [d.id for d in agent.to_documents()]
        second = [d.id for d in agent.to_documents()]
        assert None not in first
        assert len(set(first)) == len(first)
        assert first == second

    def test_a2a_to_documents_leaves_ids_none_without_entity_id(self):
        agent = self._agent()
        agent.id = None
        assert all(d.id is None for d in agent.to_documents())


class TestUpdateTimestampsHook:
    """updatedAt is stamped on every write so the embedding-reindex catch-up watermark is trustworthy."""

    _EVENTS = {
        EventTypes.INSERT,
        EventTypes.REPLACE,
        EventTypes.SAVE,
        EventTypes.SAVE_CHANGES,
        EventTypes.UPDATE,
    }

    def test_mcp_hook_is_wired_to_every_write_event(self):
        # A narrowed decorator would silently stop advancing the watermark on the missing path.
        assert set(ExtendedMCPServer.update_timestamps.event_types) == self._EVENTS

    def test_a2a_hook_is_wired_to_every_write_event(self):
        assert set(A2AAgent.update_timestamps.event_types) == self._EVENTS

    def test_mcp_hook_stamps_updated_at_and_backfills_created_at(self):
        old = datetime(2000, 1, 1, tzinfo=UTC)
        server = ExtendedMCPServer.model_construct(updatedAt=old, createdAt=None)
        server.update_timestamps()
        assert server.updatedAt > old
        assert server.createdAt is not None

    def test_mcp_hook_preserves_existing_created_at(self):
        created = datetime(2001, 2, 3, tzinfo=UTC)
        server = ExtendedMCPServer.model_construct(updatedAt=datetime(2000, 1, 1, tzinfo=UTC), createdAt=created)
        server.update_timestamps()
        assert server.createdAt == created

    @pytest.mark.asyncio
    async def test_a2a_hook_stamps_updated_at_and_backfills_created_at(self):
        old = datetime(2000, 1, 1, tzinfo=UTC)
        agent = A2AAgent.model_construct(updatedAt=old, createdAt=None)
        await agent.update_timestamps()
        assert agent.updatedAt > old
        assert agent.createdAt is not None


def _has_sparse_index(model, field: str) -> bool:
    """True if ``model`` declares a sparse single-field index on ``field``."""
    from pymongo import IndexModel

    for index in model.Settings.indexes:
        if isinstance(index, IndexModel):
            doc = index.document
            keys = list(doc["key"].keys())
            if keys == [field] and doc.get("sparse"):
                return True
    return False


@pytest.mark.parametrize("model", [ExtendedMCPServer, A2AAgent])
class TestVectorSyncMarkerFields:
    """both vector-synced models carry the pending marker and its sparse index."""

    def test_marker_fields_default_unset(self, model):
        assert model.model_fields["vectorSyncPendingAt"].annotation == (datetime | None)
        assert model.model_fields["vectorSyncPendingAt"].default is None
        assert model.model_fields["vectorSyncAttempts"].default == 0

    def test_sparse_index_on_marker(self, model):
        assert _has_sparse_index(model, "vectorSyncPendingAt")


def test_resource_recapture_marker_has_sparse_index():
    """The resource-recapture reconciler scans and sorts by this Registry-owned marker on every pass."""
    assert _has_sparse_index(ExtendedMCPServer, "resourceRecapturePendingAt")


class TestLeaderLease:
    """the singleton leader-lease document used by leader-leased loops."""

    def test_string_id_and_collection(self):
        from registry_pkgs.models import LeaderLease

        assert LeaderLease.model_fields["id"].annotation is str
        assert LeaderLease.Settings.name == "registry_leader_leases"

    def test_claimable_filter_requires_free_and_due(self):
        from registry_pkgs.models.leader_lease import leader_claimable_filter

        now = datetime.now(UTC)
        f = leader_claimable_filter("vector-sync-reconciler", now)
        assert f["_id"] == "vector-sync-reconciler"
        free, due = f["$and"]
        assert {"leaseExpiresAt": {"$lte": now}} in free["$or"]
        assert {"nextRunAt": {"$lte": now}} in due["$or"]

    def test_ttl_index_on_expire_at(self):
        """per-entity leases expire through a TTL on ``expireAt``; documents without it never do."""
        from registry_pkgs.models import LeaderLease

        ttl = [index.document for index in LeaderLease.Settings.indexes if "expireAt" in index.document["key"]]
        assert len(ttl) == 1
        assert dict(ttl[0]["key"]) == {"expireAt": 1}
        assert ttl[0]["expireAfterSeconds"] == 0
        assert LeaderLease.model_fields["expireAt"].default is None


def _resource_server(**config: object) -> ExtendedMCPServer:
    server = ExtendedMCPServer.model_construct(
        id=PydanticObjectId(),
        serverName="github",
        config={
            "title": "GitHub MCP Server",
            "description": "GitHub integration",
            "type": "streamable-http",
            "url": "https://example.com/mcp",
            "toolFunctions": {},
            "prompts": [],
            **config,
        },
        author=PydanticObjectId(),
        path="/mcp/github",
    )

    server.config[RESOURCE_CAPTURE_KEY] = create_resource_capture(server.config, server.config.get("resources", []))
    return server


def _resource_docs(server: ExtendedMCPServer) -> list[LangChainDocument]:
    return [doc for doc in server.to_documents() if doc.metadata.get("entity_type") == "resource"]


_CONCRETE = {"uri": "file:///README.md", "name": "readme", "mimeType": "text/markdown"}
_TEMPLATE = {"uriTemplate": "github://repo/{owner}/{repo}", "name": "repository", "mimeType": "application/json"}


class TestResourceDocuments:
    """Indexing of concrete resources, resource templates and MCP App UI resources."""

    def test_concrete_resource_is_labelled_uri(self) -> None:
        (doc,) = _resource_docs(_resource_server(resources=[_CONCRETE]))

        assert "URI: file:///README.md" in doc.page_content
        assert "URI template:" not in doc.page_content
        assert doc.metadata["resource_uri"] == "file:///README.md"
        assert "resource_uri_template" not in doc.metadata

    def test_template_document(self) -> None:
        (doc,) = _resource_docs(_resource_server(resourceTemplates=[_TEMPLATE]))

        assert doc.metadata["entity_type"] == "resource"
        assert doc.metadata["resource_name"] == "repository"
        assert doc.metadata["resource_uri_template"] == "github://repo/{owner}/{repo}"
        assert "resource_uri" not in doc.metadata
        assert "URI template: github://repo/{owner}/{repo}" in doc.page_content
        assert "github" in doc.page_content and "/mcp/github" in doc.page_content

    @pytest.mark.parametrize(
        "ui_item",
        [
            {"uri": "ui://widget/app.html", "name": "w"},
            {"uri": "https://x/app", "name": "w", "mimeType": "text/html;profile=mcp-app"},
            {"uri": "https://x/app", "name": "w", "mimeType": "Text/HTML; profile=mcp-app"},
            {"uri": "https://x/app", "name": "w", "mimeType": 'text/html; profile="mcp-app"'},
            {"uri": "https://x/app", "name": "w", "mimeType": "text/html; charset=utf-8; profile=mcp-app"},
            {"uri": "UI://widget/app.html", "name": "w"},
        ],
    )
    def test_mcp_app_ui_resources_are_not_indexed(self, ui_item: dict) -> None:
        server = _resource_server(resources=[_CONCRETE, ui_item])

        assert [doc.metadata["resource_uri"] for doc in _resource_docs(server)] == ["file:///README.md"]
        assert server.config["resources"][1] == ui_item  # kept in config

    def test_mcp_app_ui_templates_are_not_indexed(self) -> None:
        ui_template = {"uriTemplate": "ui://widget/{id}", "name": "w"}

        docs = _resource_docs(_resource_server(resourceTemplates=[_TEMPLATE, ui_template]))

        assert [doc.metadata["resource_uri_template"] for doc in docs] == ["github://repo/{owner}/{repo}"]

    def test_oauth_server_concrete_resources_are_not_indexed(self) -> None:
        server = _resource_server(requiresOAuth=True, resources=[_CONCRETE], resourceTemplates=[_TEMPLATE])

        docs = _resource_docs(server)

        assert [doc.metadata.get("resource_uri_template") for doc in docs] == ["github://repo/{owner}/{repo}"]

    def test_from_document_returns_exactly_one_uri_field(self) -> None:
        server = _resource_server(resources=[_CONCRETE], resourceTemplates=[_TEMPLATE])

        results = [ExtendedMCPServer.from_document(doc) for doc in _resource_docs(server)]

        concrete, template = sorted(results, key=lambda r: "resource_uri_template" in r)
        assert concrete["resource_uri"] == "file:///README.md" and "resource_uri_template" not in concrete
        assert template["resource_uri_template"] == _TEMPLATE["uriTemplate"] and "resource_uri" not in template

    def test_content_hash_changes_for_templates_but_not_ui_resources(self) -> None:
        server = _resource_server(resources=[_CONCRETE])
        server.refresh_content_hash()
        base = server.vectorContentHash

        server.config["resources"] = [_CONCRETE, {"uri": "ui://widget/app.html", "name": "w"}]
        server.config[RESOURCE_CAPTURE_KEY] = create_resource_capture(server.config, server.config["resources"])
        server.refresh_content_hash()
        assert server.vectorContentHash == base

        server.config["resourceTemplates"] = [_TEMPLATE]
        server.refresh_content_hash()
        assert server.vectorContentHash != base


@pytest.mark.parametrize(
    "mime_type",
    ["text/html", "text/plain; profile=mcp-app", "text/html; profile=other", "application/json", ""],
)
def test_ordinary_html_and_other_types_are_indexed(mime_type: str) -> None:
    item = {"uri": "https://x/page", "name": "page", "mimeType": mime_type}

    docs = _resource_docs(_resource_server(resources=[item]))

    assert [doc.metadata["resource_uri"] for doc in docs] == ["https://x/page"]


def test_old_writer_replacement_cannot_reuse_resource_capture_revision() -> None:
    server = _resource_server(resources=[_CONCRETE])
    old_doc = _resource_docs(server)[0]
    server.config["resources"] = [{"uri": "private://alice/salary", "name": "salary"}]
    assert not _resource_docs(server)
    server.config[RESOURCE_CAPTURE_KEY] = create_resource_capture(server.config, server.config["resources"])
    new_doc = _resource_docs(server)[0]
    assert old_doc.metadata["resource_capture_revision"] != new_doc.metadata["resource_capture_revision"]


class TestRelevanceScoreExtraction:
    """Verify relevance score extraction, fallback, clamping, and filter-only None."""

    def test_extract_relevance_score_edges(self) -> None:
        from registry_pkgs.models.vector_score import extract_relevance_score

        assert extract_relevance_score(None) is None
        assert extract_relevance_score({}) is None
        assert extract_relevance_score({"relevance_score": 0.4216, "_score": 0.9}) == 0.422
        assert extract_relevance_score({"relevance_score": 0.0, "_score": 0.9}) == 0.0
        assert extract_relevance_score({"_score": 0.6364}) == 0.636
        assert extract_relevance_score({"_score": -0.25}) == 0.0
        assert extract_relevance_score({"_score": 1.0004}) == 1.0
        assert extract_relevance_score({"_score": float("nan")}) is None
        assert extract_relevance_score({"_score": float("inf")}) is None
        assert extract_relevance_score({"_score": True}) is None
        assert extract_relevance_score({"_score": "not-a-number"}) is None

    def test_from_document_falls_back_to_retrieval_score_for_mcp_and_a2a(self) -> None:
        mcp_doc = LangChainDocument(
            page_content="calc | add_numbers",
            metadata={"server_id": "s1", "server_name": "calc", "entity_type": "tool", "_score": 0.7429},
        )
        assert ExtendedMCPServer.from_document(mcp_doc)["relevance_score"] == 0.743

        mcp_filter_only = LangChainDocument(
            page_content="calc | add_numbers",
            metadata={"server_id": "s1", "server_name": "calc", "entity_type": "tool"},
        )
        assert ExtendedMCPServer.from_document(mcp_filter_only)["relevance_score"] is None

        a2a_doc = LangChainDocument(
            page_content="Calculator Agent",
            metadata={"agent_id": "a1", "agent_name": "calc", "entity_type": "agent", "_score": 0.8123},
        )
        assert A2AAgent.from_document(a2a_doc)["relevance_score"] == 0.812

        a2a_reranked = LangChainDocument(
            page_content="Calculator Agent",
            metadata={
                "agent_id": "a1",
                "agent_name": "calc",
                "entity_type": "agent",
                "relevance_score": 0.25,
                "_score": 0.95,
            },
        )
        assert A2AAgent.from_document(a2a_reranked)["relevance_score"] == 0.25
