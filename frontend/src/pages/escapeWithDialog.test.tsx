// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { type ComponentType, type ReactNode, useState } from 'react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, expect, test, vi } from 'vitest';
import RevokeAllDialog from '@/components/AppAccess/RevokeAllDialog';
import AgentRegistryOrEdit from './AgentRegistryOrEdit';
import ModelsPage from './Models';
import ServerRegistryOrEdit from './ServerRegistryOrEdit';

vi.mock('@/services/request', () => ({
  default: { get: vi.fn().mockResolvedValue({ clients: [], jobs: [] }), post: vi.fn() },
}));
vi.mock('@/components/Layout', () => ({ default: ({ children }: { children: ReactNode }) => children }));
vi.mock('@/contexts/AuthContext', () => ({ useAuth: () => ({ user: { scopes: ['models-write'] } }) }));
vi.mock('@/contexts/GlobalContext', () => ({ useGlobal: () => ({ showToast: vi.fn() }) }));
vi.mock('@/contexts/ServerContext', () => ({
  useServer: () => ({ models: [], modelStats: {}, modelSelection: {}, refreshModelData: vi.fn(), setModels: vi.fn() }),
}));

beforeEach(() => {
  vi.stubGlobal(
    'ResizeObserver',
    class {
      observe() {}
      disconnect() {}
    },
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function WithUserMenu({ Page }: { Page: ComponentType }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button type='button' onClick={() => setOpen(true)}>
        Open dialog
      </button>
      <Page />
      {open && <RevokeAllDialog onClose={() => setOpen(false)} />}
    </>
  );
}

const pressEscape = () =>
  act(async () => {
    fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' });
  });

test.each<[string, ComponentType, string, string]>([
  ['server', ServerRegistryOrEdit, '/edit', 'Register MCP Server'],
  ['agent', AgentRegistryOrEdit, '/edit', 'Register Agent'],
  ['model', ModelsPage, '/models?create=true', 'Add model'],
])('Escape closes the dialog first and only then leaves the %s page', async (_, Page, url, heading) => {
  render(
    <MemoryRouter
      initialEntries={['/', url]}
      initialIndex={1}
      future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
    >
      <Routes>
        <Route path='/' element={<div>Home</div>} />
        <Route path='*' element={<WithUserMenu Page={Page} />} />
      </Routes>
    </MemoryRouter>,
  );
  await screen.findByRole('heading', { name: heading });
  fireEvent.click(screen.getByText('Open dialog'));
  await screen.findByText('No apps to revoke');
  await pressEscape();
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(screen.getByRole('heading', { name: heading })).toBeTruthy();
  await pressEscape();
  expect(screen.queryByRole('heading', { name: heading })).toBeNull();
});
