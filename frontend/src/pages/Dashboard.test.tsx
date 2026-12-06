// @vitest-environment jsdom
import { cleanup, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, test, vi } from 'vitest';

import Dashboard from './Dashboard';

const mocks = vi.hoisted(() => ({
  scopes: [] as string[],
  server: {
    viewMode: 'external',
    activeFilter: 'all',
    servers: [],
    agents: [],
    workflows: [],
    externalProviders: [],
    searchTerm: '',
    committedQuery: '',
    setViewMode: vi.fn(),
    setSearchTerm: vi.fn(),
    setCommittedQuery: vi.fn(),
  },
}));

vi.mock('@/contexts/AuthContext', () => ({ useAuth: () => ({ user: { scopes: mocks.scopes } }) }));
vi.mock('@/contexts/GlobalContext', () => ({ useGlobal: () => ({ showToast: vi.fn() }) }));
vi.mock('@/contexts/ServerContext', () => ({ useServer: () => mocks.server }));
vi.mock('@/hooks/useSemanticSearch', () => ({ useSemanticSearch: () => ({}) }));

afterEach(cleanup);

test.each([
  { scopes: ['skills-write'], visible: true },
  { scopes: ['federations-write'], visible: true },
  { scopes: ['federations-read'], visible: false },
])('both external registration buttons respect scopes $scopes', ({ scopes, visible }) => {
  mocks.scopes = scopes;
  render(
    <MemoryRouter initialEntries={['/?tab=external']} future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
      <Dashboard />
    </MemoryRouter>,
  );

  expect(screen.getByText('No External Providers Available')).toBeTruthy();
  for (const name of ['Register', 'Register External']) {
    expect(Boolean(screen.queryByRole('button', { name }))).toBe(visible);
  }
});
