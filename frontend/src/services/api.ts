const BASE_URL = '/api/v1';
const AUTH_BASE_URL = '/api/auth';
const MCP_BASE_URL = `${BASE_URL}/mcp`;
const CONSENT_CLIENTS_URL = `${BASE_URL}/consents/clients`;
const SERVER_BASE_URL = `${BASE_URL}/servers`;
const AGENT_BASE_URL = `${BASE_URL}/agents`;
const FEDERATION_BASE_URL = `${BASE_URL}/federations`;
const WORKFLOW_BASE_URL = `${BASE_URL}/workflows`;
const SKILL_BASE_URL = `${BASE_URL}/skills`;
const SKILL_SYNC_SOURCE_BASE_URL = `${BASE_URL}/skill-sync-sources`;
const MODEL_SOURCE_BASE_URL = `${BASE_URL}/model-sources`;
const MODEL_GATEWAY_SELECTION_BASE_URL = `${BASE_URL}/model-gateway/selection`;

const API = {
  // auth
  logout: '/redirect/logout',
  refreshToken: '/redirect/refresh',
  getAuthProviders: `${AUTH_BASE_URL}/providers`,
  getAuthMe: `${AUTH_BASE_URL}/me`,
  getToken: `${BASE_URL}/tokens/generate`,

  // mcp
  getServerStatusById: (id: string) => `${MCP_BASE_URL}/connection/status/${id}`,
  getOauthInitiate: (id: string) => `${MCP_BASE_URL}/${id}/oauth/initiate`,
  getOauthFlowStatus: (flowId: string) => `${MCP_BASE_URL}/oauth/status/${flowId}`,
  getOauthReinit: (id: string) => `${MCP_BASE_URL}/${id}/reinitialize`,
  cancelAuth: (id: string) => `${MCP_BASE_URL}/oauth/cancel/${id}`,
  revokeAuth: (id: string) => `${MCP_BASE_URL}/oauth/token/${id}`,
  getDiscover: `${MCP_BASE_URL}/oauth/discover`,

  // consent (as-1522 / as-1524 / as-1728)
  getDownstreamConsent: (nonce: string) => `${MCP_BASE_URL}/consent/downstream?nonce=${encodeURIComponent(nonce)}`,
  approveDownstreamConsent: `${MCP_BASE_URL}/consent/downstream`,
  denyDownstreamConsent: `${MCP_BASE_URL}/consent/downstream/deny`,
  getDownstreamErrorConsent: (nonce: string) =>
    `${MCP_BASE_URL}/consent/downstream-error?nonce=${encodeURIComponent(nonce)}`,
  approveDownstreamErrorConsent: `${MCP_BASE_URL}/consent/downstream-error`,
  denyDownstreamErrorConsent: `${MCP_BASE_URL}/consent/downstream-error/deny`,
  getServerConsent: (nonce: string) => `${MCP_BASE_URL}/consent/server?nonce=${encodeURIComponent(nonce)}`,
  approveServerConsent: `${MCP_BASE_URL}/consent/server`,
  denyServerConsent: `${MCP_BASE_URL}/consent/server/deny`,
  getAgentConsent: (nonce: string) => `${MCP_BASE_URL}/consent/agent?nonce=${encodeURIComponent(nonce)}`,
  approveAgentConsent: `${MCP_BASE_URL}/consent/agent`,
  denyAgentConsent: `${MCP_BASE_URL}/consent/agent/deny`,

  getConsentClients: CONSENT_CLIENTS_URL,
  revokeConsentClients: `${CONSENT_CLIENTS_URL}/revoke`,
  revokeClientResources: (clientId: string) =>
    `${CONSENT_CLIENTS_URL}/${encodeURIComponent(clientId)}/resources/revoke`,

  // server
  getSearch: `${BASE_URL}/search`,
  getVersion: '/api/version',
  getServers: `${SERVER_BASE_URL}`,
  getServerDetail: (id: string) => `${SERVER_BASE_URL}/${id}`,
  testServerUrl: `${SERVER_BASE_URL}/connection`,
  createServer: `${SERVER_BASE_URL}`,
  updateServer: (id: string) => `${SERVER_BASE_URL}/${id}`,
  deleteServer: (id: string) => `${SERVER_BASE_URL}/${id}`,
  toggleServerStatus: (id: string) => `${SERVER_BASE_URL}/${id}/toggle`,
  getServerTools: (id: string) => `${SERVER_BASE_URL}/${id}/tools`,
  updateServerTools: (id: string) => `${SERVER_BASE_URL}/${id}/tools`,
  refreshServer: (id: string) => `${SERVER_BASE_URL}/${id}/refresh`,

  // agent
  getAgentsList: `${AGENT_BASE_URL}`,
  getAgentState: `${AGENT_BASE_URL}/state`,
  getAgentDetail: (id: string) => `${AGENT_BASE_URL}/${id}`,
  createAgent: `${AGENT_BASE_URL}`,
  updateAgent: (id: string) => `${AGENT_BASE_URL}/${id}`,
  deleteAgent: (id: string) => `${AGENT_BASE_URL}/${id}`,
  toggleAgentState: (id: string) => `${AGENT_BASE_URL}/${id}/toggle`,
  getAgentSkills: (id: string) => `${AGENT_BASE_URL}/${id}/skills`,
  getWellKnownAgentCards: `${AGENT_BASE_URL}/.well-known/agent-cards`,
  refreshAgent: (id: string) => `${AGENT_BASE_URL}/${id}/refresh`,

  // federation
  getFederations: `${FEDERATION_BASE_URL}`,
  getFederationDetail: (id: string) => `${FEDERATION_BASE_URL}/${id}`,
  createFederation: `${FEDERATION_BASE_URL}`,
  updateFederation: (id: string) => `${FEDERATION_BASE_URL}/${id}`,
  deleteFederation: (id: string) => `${FEDERATION_BASE_URL}/${id}`,
  syncFederation: (id: string) => `${FEDERATION_BASE_URL}/${id}/sync`,
  getFederationSyncJob: (federationId: string, jobId: string) => `${FEDERATION_BASE_URL}/${federationId}/jobs/${jobId}`,

  // workflow
  getWorkflowsList: `${WORKFLOW_BASE_URL}`,
  getWorkflowDetail: (id: string) => `${WORKFLOW_BASE_URL}/${id}`,
  createWorkflow: `${WORKFLOW_BASE_URL}`,
  updateWorkflow: (id: string) => `${WORKFLOW_BASE_URL}/${id}`,
  deleteWorkflow: (id: string) => `${WORKFLOW_BASE_URL}/${id}`,
  toggleWorkflowState: (id: string) => `${WORKFLOW_BASE_URL}/${id}/toggle`,
  triggerWorkflowRun: (id: string) => `${WORKFLOW_BASE_URL}/${id}/runs`,
  getWorkflowRunsList: (id: string) => `${WORKFLOW_BASE_URL}/${id}/runs`,
  getWorkflowRunDetail: (id: string, runId: string) => `${WORKFLOW_BASE_URL}/${id}/runs/${runId}`,
  getWorkflowRunStatus: (id: string, runId: string) => `${WORKFLOW_BASE_URL}/${id}/runs/${runId}/status`,
  approveWorkflowRun: (id: string, runId: string) => `${WORKFLOW_BASE_URL}/${id}/runs/${runId}/approve`,
  replayWorkflowRun: (id: string, runId: string) => `${WORKFLOW_BASE_URL}/${id}/runs/${runId}/replay`,
  rerunWorkflowNode: (id: string, runId: string, nodeId: string) =>
    `${WORKFLOW_BASE_URL}/${id}/runs/${runId}/nodes/${nodeId}/rerun`,
  getWorkflowSchedules: (id: string) => `${WORKFLOW_BASE_URL}/${id}/schedules`,
  createWorkflowSchedule: (id: string) => `${WORKFLOW_BASE_URL}/${id}/schedules`,
  updateWorkflowSchedule: (id: string, scheduleId: string) => `${WORKFLOW_BASE_URL}/${id}/schedules/${scheduleId}`,
  toggleWorkflowSchedule: (id: string, scheduleId: string) =>
    `${WORKFLOW_BASE_URL}/${id}/schedules/${scheduleId}/toggle`,
  getWorkflowVersions: (id: string) => `${WORKFLOW_BASE_URL}/${id}/versions`,
  getWorkflowVersion: (id: string, version: number) => `${WORKFLOW_BASE_URL}/${id}/versions/${version}`,

  // skill
  getSkillsList: SKILL_BASE_URL,
  getSkillScan: (id: string) => `${SKILL_BASE_URL}/${id}/scan`,
  requestSkillScan: (id: string) => `${SKILL_BASE_URL}/${id}/scan`,
  getSkillDetail: (id: string) => `${SKILL_BASE_URL}/${id}`,
  getSkillFile: (id: string, filePath: string) =>
    `${SKILL_BASE_URL}/${id}/files/${filePath.split('/').map(encodeURIComponent).join('/')}`,
  createSkill: SKILL_BASE_URL,
  updateSkill: (id: string) => `${SKILL_BASE_URL}/${id}`,
  deleteSkill: (id: string) => `${SKILL_BASE_URL}/${id}`,
  toggleSkillState: (id: string) => `${SKILL_BASE_URL}/${id}/toggle`,

  // skill sync source
  getSkillSyncSources: SKILL_SYNC_SOURCE_BASE_URL,
  getSkillSyncSourceDetail: (id: string) => `${SKILL_SYNC_SOURCE_BASE_URL}/${id}`,
  createSkillSyncSource: SKILL_SYNC_SOURCE_BASE_URL,
  updateSkillSyncSource: (id: string) => `${SKILL_SYNC_SOURCE_BASE_URL}/${id}`,
  deleteSkillSyncSource: (id: string) => `${SKILL_SYNC_SOURCE_BASE_URL}/${id}`,
  syncSkillSyncSource: (id: string) => `${SKILL_SYNC_SOURCE_BASE_URL}/${id}/sync`,
  initiateSkillSyncSourceOauth: (id: string) => `${SKILL_SYNC_SOURCE_BASE_URL}/${id}/oauth/initiate`,
  skillSyncSourceOauthCallback: `${SKILL_SYNC_SOURCE_BASE_URL}/oauth/callback`,
  getSkillSyncJob: (sourceId: string, jobId: string) => `${SKILL_SYNC_SOURCE_BASE_URL}/${sourceId}/jobs/${jobId}`,

  // model sources
  getModelSources: MODEL_SOURCE_BASE_URL,
  getModelSourceDetail: (id: string) => `${MODEL_SOURCE_BASE_URL}/${id}`,
  createModelSource: MODEL_SOURCE_BASE_URL,
  updateModelSource: (id: string) => `${MODEL_SOURCE_BASE_URL}/${id}`,
  deleteModelSource: (id: string) => `${MODEL_SOURCE_BASE_URL}/${id}`,
  getModelGatewaySelection: MODEL_GATEWAY_SELECTION_BASE_URL,
  setSkillScanModel: `${MODEL_GATEWAY_SELECTION_BASE_URL}/skill-scan-model`,
  setDefaultWorkflowModel: `${MODEL_GATEWAY_SELECTION_BASE_URL}/default-workflow-model`,
  setEmbeddingModel: `${MODEL_GATEWAY_SELECTION_BASE_URL}/embedding-model`,
  getEmbeddingReindexJobs: `${MODEL_GATEWAY_SELECTION_BASE_URL}/embedding-model/reindex-jobs`,

  // acl (permissions)
  searchPrincipals: `${BASE_URL}/permissions/search-principals`,
  getResourceRoles: (resourceType: string) => `${BASE_URL}/permissions/${resourceType}/roles`,
  getResourcePermissions: (resourceType: string, resourceId: string) =>
    `${BASE_URL}/permissions/${resourceType}/${resourceId}`,
  updateResourcePermissions: (resourceType: string, resourceId: string) =>
    `${BASE_URL}/permissions/${resourceType}/${resourceId}`,
};

export default API;
