import { type ClientRevokeResult, type ConsentClient, listConsentClients, revokeClients } from '@/services/appAccess';

const MAX_CLIENTS = 100;

export interface RevokeOutcome {
  pending: ConsentClient[];
  removed: ConsentClient[];
}

// Retry only apps the user already confirmed that still have approvals, so apps newly connected in another window are not revoked.
export async function revokeAppAccess(clients: ConsentClient[], retry: boolean): Promise<RevokeOutcome> {
  const results: ClientRevokeResult[] = [];
  try {
    if (!retry) {
      results.push(...(await revokeClients({ all: true })));
    } else {
      for (let offset = 0; offset < clients.length; offset += MAX_CLIENTS) {
        const clientIds = clients.slice(offset, offset + MAX_CLIENTS).map(client => client.clientId);
        results.push(...(await revokeClients({ clientIds })));
      }
    }
  } catch {
    // The server may have stopped partway through the batch; only a successful re-read shows which approvals remain.
    const remaining = new Set((await listConsentClients()).map(client => client.clientId));
    return {
      pending: clients.filter(client => remaining.has(client.clientId)),
      removed: clients.filter(client => !remaining.has(client.clientId)),
    };
  }
  const byId = new Map(clients.map(client => [client.clientId, client]));
  const pending: ConsentClient[] = [];
  const removed: ConsentClient[] = [];
  for (const { clientId, status } of results) {
    const client = byId.get(clientId);
    if (!client) continue;
    if (status === 'revoked') removed.push(client);
    if (status === 'rejected') pending.push(client);
  }
  return { pending, removed };
}
