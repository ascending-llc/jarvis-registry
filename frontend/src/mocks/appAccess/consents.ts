import type { ConsentClient, ConsentResource } from '@/services/appAccess';
import { servers } from './servers';

const scenario = new URLSearchParams(window.location.search).get('mockState');
const [aws, github] = servers.map(({ title, path }): ConsentResource => ({ type: 'mcp_server', path, name: title }));
const agent: ConsentResource = { type: 'a2a_agent', path: 'travel', name: 'Travel assistant' };

function app(
  clientId: string,
  displayName: string,
  date: string | null,
  resources: ConsentResource[],
  overrides: Partial<ConsentClient> = {},
): ConsentClient {
  return {
    clientId,
    displayName,
    resources,
    category: 'mcp_dcr',
    appApproved: true,
    registrationExpired: false,
    registeredAt: date ? Date.parse(date) / 1000 : null,
    revokesTokens: true,
    sharedAcrossDevices: false,
    ...overrides,
  };
}

let clients = [
  app('claude-code-1', 'Claude Code', '2026-11-03T06:14:00Z', [aws, github]),
  app('claude-code-2', 'Claude Code', '2026-10-08T02:02:00Z', [aws]),
  app('jarvis-registry-claude-desktop', 'Claude Desktop', null, [aws, agent], {
    category: 'claude_desktop',
    sharedAcrossDevices: true,
  }),
  app('codex-cli', 'Codex CLI', '2026-12-01T08:30:00Z', [aws]),
  app('cursor', 'Cursor', '2026-08-21T03:18:00Z', [aws, github]),
  app('user-generated', 'Interactive tokens', null, [aws, github, agent], {
    category: 'user_generated',
    appApproved: false,
    revokesTokens: false,
  }),
  app('mcp-client-a1b2c3', 'mcp-client-a1b2c3', null, [aws], { registrationExpired: true }),
];

if (scenario === 'empty') clients = [];
if (scenario === 'tokens') clients = clients.filter(client => !client.revokesTokens);

let failLoad = scenario === 'error';
let failBatch = scenario === 'partial';
let failRow = scenario === 'revokeError';
const pause = (ms: number) => new Promise(resolve => setTimeout(resolve, ms));

export async function listClients() {
  if (scenario === 'loading') return new Promise<never>(() => {});
  const shouldFail = failLoad;
  await pause(350);
  if (shouldFail) {
    failLoad = false;
    throw new Error('Could not load app approvals.');
  }
  return { clients: structuredClone(clients) };
}

export async function revokeApps(body: { all: true } | { clientIds: string[] }) {
  await pause(1100);
  const ids = 'all' in body ? clients.map(client => client.clientId) : body.clientIds;
  const results = ids.map(clientId => {
    const found = clients.some(client => client.clientId === clientId);
    if (!failBatch || !['cursor', 'codex-cli'].includes(clientId)) {
      clients = clients.filter(client => client.clientId !== clientId);
    }
    return { clientId, status: found ? 'revoked' : 'not_found' };
  });
  // Simulate a request interrupted after some approvals were deleted; the UI re-reads what remains.
  if (failBatch) {
    failBatch = false;
    throw new Error('The request was interrupted.');
  }
  return { results };
}

export async function revokeResources(clientId: string, body: { resources: Pick<ConsentResource, 'type' | 'path'>[] }) {
  await pause(800);
  if (failRow) {
    failRow = false;
    throw new Error('Could not revoke this approval.');
  }
  const client = clients.find(item => item.clientId === clientId);
  const results = body.resources.map(({ type, path }) => {
    const index = client?.resources.findIndex(item => item.type === type && item.path === path) ?? -1;
    if (client && index >= 0) client.resources.splice(index, 1);
    return { type, path, status: index < 0 ? 'not_found' : 'revoked' };
  });
  clients = clients.filter(item => item.appApproved || item.resources.length > 0);
  return { results };
}
