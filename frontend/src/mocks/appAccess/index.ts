import { type AxiosAdapter, AxiosError, type InternalAxiosRequestConfig } from 'axios';

import API from '@/services/api';
import { listClients, revokeApps, revokeResources } from './consents';
import { servers, user } from './servers';

const responses: Record<string, unknown> = {
  [API.getAuthMe]: user,
  [API.getVersion]: { version: 'Local preview' },
  [API.getDiscover]: {
    metadata: {
      authorizationEndpoint: 'https://example.com/oauth/authorize',
      tokenEndpoint: 'https://example.com/oauth/token',
      registrationEndpoint: 'https://example.com/oauth/register',
    },
  },
  [API.getServers]: { servers, pagination: { page: 1, perPage: 100, total: servers.length, totalPages: 1 } },
  [API.getAgentsList]: { agents: [] },
  [API.getSkillsList]: { skills: [] },
  [API.getWorkflowsList]: { workflows: [] },
  [API.getFederations]: { federations: [] },
  [API.getSkillSyncSources]: { sources: [] },
  [API.getModelSources]: { modelSources: [], pagination: { totalPages: 0 } },
  [API.getModelGatewaySelection]: {
    defaultWorkflowModelSourceId: null,
    embeddingModelSourceId: null,
    skillScanModelSourceId: null,
  },
};

// In preview, every action that is not mocked fails locally, so writes are never forwarded to a real service.
function respond({ method, url = '', data }: InternalAxiosRequestConfig) {
  if (method === 'get') {
    if (url === API.getConsentClients) return listClients();
    if (Object.hasOwn(responses, url)) return responses[url];
    const server = servers.find(item => url === API.getServerDetail(item.id));
    if (server) return server;
  }
  if (method === 'post') {
    if (url === API.revokeConsentClients) return revokeApps(JSON.parse(data));
    const match = url.match(/^\/api\/v1\/consents\/clients\/([^/]+)\/resources\/revoke$/);
    if (match) return revokeResources(decodeURIComponent(match[1]), JSON.parse(data));
  }
  throw new Error('This action is unavailable in the local app access preview.');
}

export const appAccessAdapter: AxiosAdapter = async config => {
  try {
    return { config, data: await respond(config), status: 200, statusText: 'OK', headers: {} };
  } catch (error) {
    const detail = error instanceof Error ? error.message : 'Preview unavailable';
    throw new AxiosError(detail, AxiosError.ERR_BAD_RESPONSE, config, undefined, {
      config,
      data: { detail },
      status: 500,
      statusText: 'Internal Server Error',
      headers: {},
    });
  }
};
