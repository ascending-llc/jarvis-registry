// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { BrowserRouter, Outlet, Route, Routes } from 'react-router-dom';
import { afterEach, expect, test, vi } from 'vitest';
import ProtectedRoute from '@/components/ProtectedRoute';
import SkillSyncSourceRouteBridge from '@/components/SkillSyncSourceRouteBridge';
import { GlobalProvider } from '@/contexts/GlobalContext';
import { ServerProvider } from '@/contexts/ServerContext';
import { APP_ROUTES } from '@/routes';
import { CONCURRENT_MODIFICATION_ERROR, CONCURRENT_MODIFICATION_MESSAGE } from '@/utils/concurrentModification';

import Dashboard from './Dashboard';
import OAuthCallback from './OAuthCallback';

const mocks = vi.hoisted(() => ({
  scopes: [] as string[] | null,
  getServers: vi.fn(),
  getAgents: vi.fn(),
  getWorkflows: vi.fn(),
  toggle: vi.fn(),
}));

vi.mock('@/contexts/AuthContext', () => ({ useAuth: () => ({ user: mocks.scopes && { scopes: mocks.scopes } }) }));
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
  mocks.scopes = [];
  window.history.replaceState(null, '', '/');
  vi.unstubAllGlobals();
  vi.useRealTimers();
  vi.clearAllMocks();
});

function renderPage(path: string) {
  vi.stubGlobal('__RUNTIME_CONFIG__', { BASE_PATH: '/gateway' });
  window.history.replaceState(null, '', `/gateway${path}`);
  return render(
    <BrowserRouter basename='/gateway' future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
      <GlobalProvider>
        <ServerProvider>
          <Routes>
            <Route path={APP_ROUTES.login} element={<p>Login</p>} />
            <Route
              element={
                <ProtectedRoute>
                  <Outlet />
                </ProtectedRoute>
              }
            >
              <Route path={APP_ROUTES.root} element={<Dashboard />} />
              <Route path={APP_ROUTES.skillSyncSources} element={<SkillSyncSourceRouteBridge list />} />
              <Route path={APP_ROUTES.oauthCallback} element={<OAuthCallback />} />
            </Route>
          </Routes>
        </ServerProvider>
      </GlobalProvider>
    </BrowserRouter>,
  );
}

test.each([
  { scopes: ['skills-write'], visible: false },
  { scopes: ['skill-sync-write'], visible: true },
  { scopes: ['federations-write'], visible: true },
  { scopes: ['federations-read'], visible: false },
])('both external registration buttons respect scopes $scopes', async ({ scopes, visible }) => {
  mocks.scopes = scopes;
  renderPage('/?tab=external');

  expect(await screen.findByText('No External Providers Available')).toBeTruthy();
  for (const name of ['Register', 'Register External']) {
    expect(Boolean(screen.queryByRole('button', { name }))).toBe(visible);
  }
});

test.each([
  ['invalid_callback', 'GitHub authorization callback is invalid or expired. Please connect GitHub again.'],
  [
    'account_mismatch',
    'This GitHub authorization was started by a different Jarvis Registry account. Sign in as that account, or start the connection again.',
  ],
  ['login_required', 'Sign in to Jarvis Registry, then connect GitHub again.'],
])('shows the GitHub %s message and clears only the error parameter', async (error, message) => {
  vi.useFakeTimers();
  await act(async () => {
    renderPage(`/skill-sync-sources?error=${error}`);
  });
  expect(window.location.search).toBe('?tab=external');
  act(() => {
    vi.advanceTimersByTime(10_000);
  });
  expect(screen.getByText(message).classList.contains('truncate')).toBe(false);
  fireEvent.click(screen.getByRole('button', { name: 'Dismiss notification' }));
  expect(screen.queryByText(message)).toBeNull();
});

test('leaves unrelated errors in the URL', async () => {
  renderPage('/?tab=external&error=unrelated');
  expect(await screen.findByText('No External Providers Available')).toBeTruthy();
  expect(window.location.search).toBe('?tab=external&error=unrelated');
});

test.each([
  ['/skill-sync-sources?error=login_required', 'Sign in to Jarvis Registry, then connect GitHub again.'],
  [
    '/oauth-callback?type=error&serverPath=a%26b&error=login_required',
    'Sign in to Jarvis Registry, then connect the MCP server again.',
  ],
])('preserves the oversized callback fallback through login for %s', async (target, message) => {
  mocks.scopes = null;
  const page = renderPage(target);
  await screen.findByText('Login');
  expect(window.location.pathname).toBe('/gateway/login');
  const next = new URLSearchParams(window.location.search).get('next') ?? '';
  expect(next).toBe(target);
  page.unmount();

  mocks.scopes = ['user-read', 'skill-sync-write'];
  renderPage(next);
  expect(await screen.findByText(message)).toBeTruthy();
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
  renderPage(`/?tab=${tab}`);

  fireEvent.click(await screen.findByRole('checkbox'));
  expect((await screen.findByRole('alert')).textContent).toContain('Registry temporarily unavailable');
  expect(screen.getByText(CONCURRENT_MODIFICATION_MESSAGE)).toBeTruthy();

  fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
  await waitFor(() => expect(screen.getByRole<HTMLInputElement>('checkbox').checked).toBe(true));
  expect(screen.queryByRole('alert')).toBeNull();
  expect(mocks.toggle).toHaveBeenCalledTimes(1);
});
