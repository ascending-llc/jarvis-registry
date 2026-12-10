// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, test, vi } from 'vitest';
import { GlobalProvider } from '@/contexts/GlobalContext';
import { ServerProvider } from '@/contexts/ServerContext';
import { CONCURRENT_MODIFICATION_ERROR, CONCURRENT_MODIFICATION_MESSAGE } from '@/utils/concurrentModification';

import Dashboard from './Dashboard';

const mocks = vi.hoisted(() => ({
  scopes: [] as string[],
  getServers: vi.fn(),
  getAgents: vi.fn(),
  getWorkflows: vi.fn(),
  toggle: vi.fn(),
}));

vi.mock('@/contexts/AuthContext', () => ({ useAuth: () => ({ user: { scopes: mocks.scopes } }) }));
vi.mock('@/services', () => ({
  default: {
    SERVER: { getServers: mocks.getServers, toggleServerStatus: mocks.toggle },
    AGENT: { getAgentsList: mocks.getAgents, toggleAgentState: mocks.toggle },
    WORKFLOW: { getWorkflowsList: mocks.getWorkflows, toggleWorkflowState: mocks.toggle },
    SKILL: { getSkillsList: async () => ({ skills: [] }) },
    MODEL: { getAllModelSources: async () => [], getGatewaySelection: async () => ({}) },
    FEDERATION: { getFederations: async () => ({ federations: [] }) },
    SKILL_SYNC_SOURCE: { getSkillSyncSources: async () => ({ sources: [] }) },
  },
}));
vi.mock('@/hooks/useSemanticSearch', () => ({ useSemanticSearch: () => ({}) }));

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function renderTab(tab: string) {
  render(
    <MemoryRouter initialEntries={[`/?tab=${tab}`]} future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
      <GlobalProvider>
        <ServerProvider>
          <Dashboard />
        </ServerProvider>
      </GlobalProvider>
    </MemoryRouter>,
  );
}

test.each([
  { scopes: ['skills-write'], visible: true },
  { scopes: ['federations-write'], visible: true },
  { scopes: ['federations-read'], visible: false },
])('both external registration buttons respect scopes $scopes', async ({ scopes, visible }) => {
  mocks.scopes = scopes;
  renderTab('external');

  expect(await screen.findByText('No External Providers Available')).toBeTruthy();
  for (const name of ['Register', 'Register External']) {
    expect(Boolean(screen.queryByRole('button', { name }))).toBe(visible);
  }
});

test.each([
  { tab: 'servers', getList: mocks.getServers, field: 'servers' },
  { tab: 'agents', getList: mocks.getAgents, field: 'agents' },
  { tab: 'workflow', getList: mocks.getWorkflows, field: 'workflows' },
])('$tab shows a failed conflict reload until a manual refresh succeeds', async ({ tab, getList, field }) => {
  const item = {
    id: 'one',
    name: 'Example',
    serverName: 'Example',
    path: '/example',
    enabled: false,
    permissions: { VIEW: true, EDIT: true },
  };
  getList
    .mockResolvedValueOnce({ [field]: [item] })
    .mockRejectedValueOnce({ httpStatus: 503, detail: 'Registry temporarily unavailable' })
    .mockResolvedValueOnce({ [field]: [{ ...item, enabled: true }] });
  mocks.toggle.mockRejectedValueOnce({ httpStatus: 409, detail: { error: CONCURRENT_MODIFICATION_ERROR } });
  renderTab(tab);

  fireEvent.click(await screen.findByRole('checkbox'));
  expect((await screen.findByRole('alert')).textContent).toContain('Registry temporarily unavailable');
  expect(screen.getByText(CONCURRENT_MODIFICATION_MESSAGE)).toBeTruthy();

  fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
  await waitFor(() => expect(screen.getByRole<HTMLInputElement>('checkbox').checked).toBe(true));
  expect(screen.queryByRole('alert')).toBeNull();
  expect(mocks.toggle).toHaveBeenCalledTimes(1);
});
