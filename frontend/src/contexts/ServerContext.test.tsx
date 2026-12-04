// @vitest-environment jsdom
import { cleanup, renderHook, waitFor } from '@testing-library/react';
import { afterEach, expect, test, vi } from 'vitest';
import { ServerProvider, useServer } from './ServerContext';

vi.mock('@/services', () => ({
  default: {
    SERVER: {
      getServers: async () => ({
        servers: [
          { id: 'server-1', federation: { id: 'fed-1', providerType: null } },
          { id: 'server-2', federation: null },
        ],
      }),
    },
    AGENT: {
      getAgentsList: async () => ({
        agents: [
          { id: 'agent-1', federation: { id: null, providerType: 'azure_ai_foundry' } },
          { id: 'agent-2', federation: null },
        ],
      }),
    },
    SKILL: { getSkillsList: async () => ({ skills: [] }) },
    MODEL: { getAllModelSources: async () => [], getGatewaySelection: async () => ({}) },
    FEDERATION: { getFederations: async () => ({ federations: [] }) },
    SKILL_SYNC_SOURCE: { getSkillSyncSources: async () => ({ sources: [] }) },
    WORKFLOW: { getWorkflowsList: async () => ({ workflows: [] }) },
  },
}));

afterEach(cleanup);

test('the dashboard list mappings preserve partial and null federation references', async () => {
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
