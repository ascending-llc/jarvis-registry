import { afterEach, expect, test, vi } from 'vitest';
import type { ConsentClient } from '@/services/appAccess';
import { revokeAppAccess } from './revokeAppAccess';

const api = vi.hoisted(() => ({ listConsentClients: vi.fn(), revokeClients: vi.fn() }));
vi.mock('@/services/appAccess', () => api);

const client = (clientId: string) => ({ clientId }) as ConsentClient;
const [a, b] = [client('a'), client('b')];

afterEach(() => {
  vi.resetAllMocks();
});

test('the first attempt revokes everything and splits the results by status', async () => {
  const c = client('c');
  api.revokeClients.mockResolvedValue([
    { clientId: 'a', status: 'revoked' },
    { clientId: 'b', status: 'rejected' },
    { clientId: 'c', status: 'not_found' },
    { clientId: 'connected-later', status: 'revoked' },
  ]);
  expect(await revokeAppAccess([a, b, c], false)).toEqual({ pending: [b], removed: [a] });
  expect(api.revokeClients.mock.calls).toEqual([[{ all: true }]]);
  expect(api.listConsentClients).not.toHaveBeenCalled();
});

test('a retry sends only the given apps, in batches of 100', async () => {
  const clients = Array.from({ length: 101 }, (_, index) => client(`app-${index}`));
  api.revokeClients.mockImplementation(async ({ clientIds }: { clientIds: string[] }) =>
    clientIds.map(clientId => ({ clientId, status: 'revoked' })),
  );
  expect(await revokeAppAccess(clients, true)).toEqual({ pending: [], removed: clients });
  const ids = clients.map(item => item.clientId);
  expect(api.revokeClients.mock.calls).toEqual([[{ clientIds: ids.slice(0, 100) }], [{ clientIds: ids.slice(100) }]]);
});

test('a failed request re-reads the list and ignores apps the user did not confirm', async () => {
  api.revokeClients.mockRejectedValue(new Error('interrupted'));
  api.listConsentClients.mockResolvedValue([b, client('connected-later')]);
  expect(await revokeAppAccess([a, b], false)).toEqual({ pending: [b], removed: [a] });
});

test('rejects when the outcome cannot be verified', async () => {
  api.revokeClients.mockRejectedValue(new Error('interrupted'));
  api.listConsentClients.mockRejectedValue(new Error('offline'));
  await expect(revokeAppAccess([a], false)).rejects.toThrow('offline');
});
