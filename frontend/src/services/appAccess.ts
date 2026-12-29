import API from './api';
import Request from './request';

export interface ConsentResource {
  type: 'mcp_server' | 'a2a_agent' | 'unknown';
  path: string;
  name: string | null;
}

export interface ConsentClient {
  clientId: string;
  category: 'mcp_dcr' | 'a2a_dcr' | 'claude_desktop' | 'registry_cli' | 'user_generated' | 'unknown';
  displayName: string;
  appApproved: boolean;
  registrationExpired: boolean;
  sharedAcrossDevices: boolean;
  revokesTokens: boolean;
  registeredAt: number | null;
  resources: ConsentResource[];
}

export interface ClientRevokeResult {
  clientId: string;
  status: 'revoked' | 'not_found' | 'rejected';
}

type ResourceResult = Pick<ConsentResource, 'type' | 'path'> & { status: 'revoked' | 'not_found' };

export async function listConsentClients(): Promise<ConsentClient[]> {
  const { clients }: { clients: ConsentClient[] } = await Request.get(API.getConsentClients);
  return clients;
}

export function hasServerAccess(client: ConsentClient, path: string): boolean {
  return client.resources.some(resource => resource.type === 'mcp_server' && resource.path === path);
}

export async function revokeServerAccess(clientId: string, path: string): Promise<ResourceResult['status']> {
  const { results }: { results: ResourceResult[] } = await Request.post(API.revokeClientResources(clientId), {
    resources: [{ type: 'mcp_server', path }],
  });
  const result = results.find(item => item.type === 'mcp_server' && item.path === path);
  if (!result || (result.status !== 'revoked' && result.status !== 'not_found')) {
    throw new Error('Unable to verify the server approval.');
  }
  return result.status;
}

export async function revokeClients(selection: { all: true } | { clientIds: string[] }): Promise<ClientRevokeResult[]> {
  const { results }: { results: ClientRevokeResult[] } = await Request.post(API.revokeConsentClients, selection);
  return results;
}
