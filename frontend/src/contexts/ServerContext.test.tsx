// @vitest-environment jsdom
import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { afterEach, expect, test, vi } from 'vitest';
import { ServerProvider, useServer } from './ServerContext';

const lists = vi.hoisted(() => {
  const list = () => vi.fn(async (): Promise<unknown[]> => []);
  return { servers: list(), agents: list(), workflows: list(), models: list(), externalProviders: list() };
});

vi.mock('@/services', () => ({
  default: {
    SERVER: { getServers: async () => ({ servers: await lists.servers() }) },
    AGENT: { getAgentsList: async () => ({ agents: await lists.agents() }) },
    SKILL: { getSkillsList: async () => ({ skills: [] }) },
    MODEL: { getAllModelSources: lists.models, getGatewaySelection: async () => ({}) },
    FEDERATION: { getFederations: async () => ({ federations: [] }) },
    SKILL_SYNC_SOURCE: { getSkillSyncSources: async () => ({ sources: await lists.externalProviders() }) },
    WORKFLOW: { getWorkflowsList: async () => ({ workflows: await lists.workflows() }) },
  },
}));

afterEach(cleanup);

test('the dashboard list mappings preserve partial and null federation references', async () => {
  lists.servers.mockResolvedValueOnce([
    { id: 'server-1', federation: { id: 'fed-1', providerType: null } },
    { id: 'server-2', federation: null },
  ]);
  lists.agents.mockResolvedValueOnce([
    { id: 'agent-1', federation: { id: null, providerType: 'azure_ai_foundry' } },
    { id: 'agent-2', federation: null },
  ]);
  const { result } = renderHook(useServer, { wrapper: ServerProvider });
  await waitFor(() => {
    expect(result.current.servers.map(server => server.federation)).toEqual([
      { id: 'fed-1', providerType: null },
      null,
    ]);
    expect(result.current.agents.map(agent => agent.federation)).toEqual([
      { id: null, providerType: 'azure_ai_foundry' },
      null,
    ]);
  });
});

function pendingList() {
  let resolve!: (rows: { id: string }[]) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<{ id: string }[]>((onSuccess, onError) => {
    resolve = onSuccess;
    reject = onError;
  });
  return { promise, resolve, reject };
}

const collections = [
  ['servers', 'refreshServerData', 'serverLoading', 'serverError'],
  ['agents', 'refreshAgentData', 'agentLoading', 'agentError'],
  ['workflows', 'refreshWorkflowData', 'workflowLoading', 'workflowError'],
  ['models', 'refreshModelData', 'modelLoading', 'modelError'],
  ['externalProviders', 'refreshFederationData', 'federationsLoading', 'federationsError'],
] as const;

test.each(collections)('%s keeps the newer list when the older response arrives last', async (list, refresh) => {
  const older = pendingList();
  lists[list].mockReturnValueOnce(older.promise).mockResolvedValueOnce([{ id: 'fresh' }]);
  const { result } = renderHook(useServer, { wrapper: ServerProvider });
  await act(async () => {
    await result.current[refresh](true);
  });
  const ids = () => result.current[list].map(item => ('data' in item ? item.data.id : item.id));
  expect(ids()).toEqual(['fresh']);

  await act(async () => older.resolve([{ id: 'stale' }]));
  expect(ids()).toEqual(['fresh']);
});

test.each(
  collections,
)('%s ignores an older failure while its latest refresh is pending', async (list, refresh, loading, error) => {
  const older = pendingList();
  const latest = pendingList();
  lists[list].mockReturnValueOnce(older.promise).mockReturnValueOnce(latest.promise);
  const { result } = renderHook(useServer, { wrapper: ServerProvider });
  act(() => {
    void result.current[refresh]();
  });

  await act(async () => older.reject(new Error('Stale request failed')));
  expect(result.current[error]).toBeNull();
  expect(result.current[loading]).toBe(true);

  await act(async () => latest.resolve([]));
  expect(result.current[loading]).toBe(false);
});

test('changing the default model during a list refresh preserves both the selection and the refreshed list', async () => {
  const pending = pendingList();
  lists.models.mockReturnValueOnce(pending.promise);
  const { result } = renderHook(useServer, { wrapper: ServerProvider });
  act(() => {
    result.current.setModelSelection(current => ({ ...current, defaultWorkflowModelSourceId: 'new-default' }));
  });
  await act(async () => pending.resolve([{ id: 'fresh' }]));
  expect(result.current.models.map(model => model.id)).toEqual(['fresh']);
  expect(result.current.modelSelection.defaultWorkflowModelSourceId).toBe('new-default');
});
