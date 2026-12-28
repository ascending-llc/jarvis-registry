from fastapi import FastAPI

from .api.proxy_routes import router as proxy_router
from .api.redirect_routes import router as auth_provider_router
from .api.system_routes import router as system_router
from .api.v1.a2a.agent_routes import router as a2a_agent_router
from .api.v1.acl_routes import router as acl_router
from .api.v1.consent_management_routes import router as consent_management_router
from .api.v1.federation.federation_routes import router as federation_router
from .api.v1.mcp.connection_router import router as connection_router
from .api.v1.mcp.consent_routes import router as consent_router
from .api.v1.mcp.oauth_router import router as oauth_router
from .api.v1.meta_routes import router as meta_router
from .api.v1.model_source.model_source_routes import router as model_source_router
from .api.v1.search_routes import router as search_router
from .api.v1.server.server_routes import router as servers_router_v1
from .api.v1.skill.skill_routes import router as skill_router
from .api.v1.skill_sync.skill_sync_source_routes import router as skill_sync_source_router
from .api.v1.token_routes import router as token_router
from .api.v1.user_admin_routes import router as user_admin_router
from .api.v1.workflow.control_routes import router as workflow_control_router
from .api.v1.workflow.schedule_routes import router as workflow_schedule_router
from .api.v1.workflow.workflow_routes import router as workflow_router
from .core.config import settings


def register_routers(app: FastAPI) -> None:
    """Register all HTTP routers for the registry application."""
    app.include_router(meta_router, prefix="/api/auth", tags=["Authentication metadata"])
    app.include_router(token_router, prefix=f"/api/{settings.api_version}", tags=["Server Management"])
    app.include_router(servers_router_v1, prefix=f"/api/{settings.api_version}", tags=["Server Management V1"])
    app.include_router(a2a_agent_router, prefix=f"/api/{settings.api_version}", tags=["A2A Agent Management V1"])
    app.include_router(workflow_router, prefix=f"/api/{settings.api_version}", tags=["Workflow Management V1"])
    app.include_router(
        workflow_schedule_router,
        prefix=f"/api/{settings.api_version}",
        tags=["Workflow Schedule Management V1"],
    )
    app.include_router(search_router, prefix=f"/api/{settings.api_version}", tags=["Semantic Search"])
    app.include_router(oauth_router, prefix=f"/api/{settings.api_version}", tags=["MCP  Oauth Management"])
    app.include_router(consent_router, prefix=f"/api/{settings.api_version}", tags=["MCP Consent Management"])
    app.include_router(consent_management_router, prefix=f"/api/{settings.api_version}")
    app.include_router(connection_router, prefix=f"/api/{settings.api_version}", tags=["MCP  Connection Management"])
    app.include_router(acl_router, prefix=f"/api/{settings.api_version}", tags=["ACL Management"])
    app.include_router(
        federation_router,
        prefix=f"/api/{settings.api_version}",
        tags=["Federation Management"],
    )
    app.include_router(
        workflow_control_router,
        prefix=f"/api/{settings.api_version}",
        tags=["Workflow Control"],
    )
    app.include_router(system_router)
    app.include_router(auth_provider_router, tags=["Authentication"])
    app.include_router(skill_router, prefix=f"/api/{settings.api_version}", tags=["Skills Management"])
    app.include_router(
        skill_sync_source_router,
        prefix=f"/api/{settings.api_version}",
        tags=["Skill Sync Source Management"],
    )
    app.include_router(
        model_source_router,
        prefix=f"/api/{settings.api_version}",
        tags=["Model Source Management"],
    )
    app.include_router(
        user_admin_router,
        prefix=f"/api/{settings.api_version}",
    )
    app.include_router(proxy_router, prefix="/proxy", tags=["MCP Proxy"])
