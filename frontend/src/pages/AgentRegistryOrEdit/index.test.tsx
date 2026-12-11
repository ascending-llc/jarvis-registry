// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Link, MemoryRouter } from 'react-router-dom';
import { afterEach, expect, test, vi } from 'vitest';
import type { Agent } from '@/services/agent/type';
import { CONCURRENT_MODIFICATION_ERROR, CONCURRENT_MODIFICATION_MESSAGE } from '@/utils/concurrentModification';
import AgentRegistryOrEdit from './index';

const api = vi.hoisted(() => ({
  getAgentDetail: vi.fn(),
  updateAgent: vi.fn(),
  deleteAgent: vi.fn(),
  refreshAgent: vi.fn(),
  getWellKnownAgentCards: vi.fn(),
}));
vi.mock('@/services', () => ({ default: { AGENT: api } }));
vi.mock('@/contexts/ServerContext', () => ({ useServer: () => ({ handleAgentUpdate: vi.fn() }) }));
const { showToast } = vi.hoisted(() => ({ showToast: vi.fn() }));
vi.mock('@/contexts/GlobalContext', () => ({ useGlobal: () => ({ showToast }) }));
vi.mock('@/components/ShareModal', () => ({
  default: ({ resourceId }: { resourceId: string }) => <div>Sharing {resourceId}</div>,
}));

const concurrentError = { httpStatus: 409, detail: { error: CONCURRENT_MODIFICATION_ERROR } };

const native = {
  id: 'native',
  name: 'Weather',
  path: 'weather',
  url: 'https://weather.example.com',
  description: 'Forecasts',
  enabled: true,
  tags: ['federated', 'azure', 'foundry'],
  federation: null,
  permissions: { VIEW: true, EDIT: true, DELETE: true, SHARE: true },
} satisfies Partial<Agent>;
const imported = {
  ...native,
  id: 'imported',
  tags: [],
  federation: { id: null, providerType: 'azure_ai_foundry' },
} satisfies Partial<Agent>;

function renderPage(search: string) {
  return render(
    <MemoryRouter
      initialEntries={[`/agent-edit${search}`]}
      future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
    >
      <Link to='/agent-edit?id=imported'>Open imported agent</Link>
      <AgentRegistryOrEdit />
    </MemoryRouter>,
  );
}

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

test('direct edit of a managed agent displays its owner and allows sharing only among configuration actions', async () => {
  api.getAgentDetail.mockResolvedValue(imported);
  const { container } = renderPage('?id=imported');
  await screen.findByText('Managed by its Azure AI Foundry federation. Changes come from federation sync.');
  expect(screen.getByRole('heading', { name: 'View Agent' })).toBeTruthy();
  expect(screen.getByDisplayValue('Weather').hasAttribute('disabled')).toBe(true);
  expect(container.querySelector('input:not(:disabled)')).toBeNull();
  expect(screen.getByRole('button', { name: 'JSONRPC' }).hasAttribute('disabled')).toBe(true);
  expect(screen.queryByRole('button', { name: /Save Changes|Delete agent/ })).toBeNull();
  const refresh = screen.getByRole('button', { name: 'Re-discover' });
  expect(refresh.hasAttribute('disabled')).toBe(true);
  fireEvent.click(refresh);
  expect(api.refreshAgent).not.toHaveBeenCalled();
  expect(api.getWellKnownAgentCards).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: 'Share agent' }));
  expect(screen.getByText('Sharing imported')).toBeTruthy();
});

test.each([
  { enabled: false, label: 'Inactive' },
  { enabled: true, label: 'Active' },
])('a managed agent with enabled=$enabled displays $label on direct navigation', async ({ enabled, label }) => {
  api.getAgentDetail.mockResolvedValue({ ...imported, enabled });
  renderPage('?id=imported');
  expect(await screen.findByText(label)).toBeTruthy();
});

test.each([false, true])('native agent with federation tags honors the requested view mode (%s)', async readOnly => {
  api.getAgentDetail.mockResolvedValue(native);
  renderPage(`?id=native&isReadOnly=${readOnly}`);
  const title = await screen.findByDisplayValue('Weather');
  expect(title.hasAttribute('disabled')).toBe(readOnly);
  expect(!!screen.queryByRole('button', { name: 'Save Changes' })).toBe(!readOnly);
  expect(!!screen.queryByRole('button', { name: 'Delete agent' })).toBe(!readOnly);
  expect(screen.queryByText(/Managed by its/)).toBeNull();
  expect(screen.getByTitle(readOnly ? 'Discover Disabled' : 'Test URL')).toBeTruthy();
  expect(screen.getByRole('button', { name: 'Re-discover' }).hasAttribute('disabled')).toBe(false);
});

test('a viewer can re-discover a card when the configured URL differs from the advertised URL', async () => {
  api.getAgentDetail.mockResolvedValue({
    ...native,
    config: { url: native.url },
    url: `${native.url}/rpc`,
    permissions: { VIEW: true, EDIT: false, DELETE: false, SHARE: false },
  });
  api.getWellKnownAgentCards.mockResolvedValue({ name: 'Updated forecast' });
  renderPage('?id=native&isReadOnly=true');

  const rediscover = await screen.findByRole('button', { name: 'Re-discover' });
  expect(api.getWellKnownAgentCards).not.toHaveBeenCalled();
  await act(async () => {
    fireEvent.click(rediscover);
  });

  expect(api.refreshAgent).not.toHaveBeenCalled();
  expect(api.getWellKnownAgentCards).toHaveBeenCalledExactlyOnceWith(native.url, expect.anything());
  expect(screen.getByText(/"name": "Updated forecast"/)).toBeTruthy();
});

test('an older detail request cannot open writes on the current agent', async () => {
  let resolveNative!: (detail: typeof native) => void;
  api.getAgentDetail
    .mockReturnValueOnce(
      new Promise(resolve => {
        resolveNative = resolve;
      }),
    )
    .mockResolvedValueOnce(imported);
  renderPage('?id=native');
  expect(screen.queryByRole('button', { name: /Save Changes|Delete agent/ })).toBeNull();
  fireEvent.click(screen.getByRole('link', { name: 'Open imported agent' }));
  await screen.findByText(/Managed by its Azure AI Foundry federation/);
  await act(async () => resolveNative(native));
  expect(screen.getByRole('heading', { name: 'View Agent' })).toBeTruthy();
  expect(screen.queryByRole('button', { name: /Save Changes|Delete agent/ })).toBeNull();
});

test('a pending edit keeps a neutral header and footer until the detail loads', async () => {
  let resolveNative!: (detail: typeof native) => void;
  api.getAgentDetail.mockReturnValueOnce(
    new Promise(resolve => {
      resolveNative = resolve;
    }),
  );
  renderPage('?id=native');
  expect(screen.getByRole('heading', { name: 'Agent' })).toBeTruthy();
  expect(screen.getByRole('button', { name: 'Cancel' })).toBeTruthy();
  expect(screen.queryByRole('button', { name: /Back|Save Changes|Delete agent/ })).toBeNull();
  await act(async () => resolveNative(native));
  expect(screen.getByRole('heading', { name: 'Edit Agent' })).toBeTruthy();
  expect(screen.getByRole('button', { name: 'Save Changes' })).toBeTruthy();
});

test('a pending view keeps its requested heading', () => {
  api.getAgentDetail.mockReturnValueOnce(new Promise(() => {}));
  renderPage('?id=native&isReadOnly=true');
  expect(screen.getByRole('heading', { name: 'View Agent' })).toBeTruthy();
  expect(screen.getByRole('button', { name: 'Back' })).toBeTruthy();
});

test('failed detail fetch shows the server error and does not expose write controls', async () => {
  api.getAgentDetail.mockRejectedValue({ detail: 'Agent not found' });
  renderPage('?id=native');
  const alert = await screen.findByRole('alert');
  expect(alert.textContent).toContain('Failed to fetch agent details');
  expect(alert.textContent).toContain('Agent not found');
  expect(screen.getByRole('heading', { name: 'Agent' })).toBeTruthy();
  expect(screen.getByRole('button', { name: 'Cancel' })).toBeTruthy();
  expect(screen.queryByRole('button', { name: /Back|Save Changes|Delete agent|Share agent/ })).toBeNull();
});

test('registration starts with an editable form', () => {
  renderPage('');
  expect(screen.getByRole('button', { name: 'Register Agent' })).toBeTruthy();
  expect(screen.getByRole('textbox', { name: /Title/ }).hasAttribute('disabled')).toBe(false);
  expect(api.getAgentDetail).not.toHaveBeenCalled();
});

test('a conflicted update restores the stored agent even if the discarded URL probe finishes later', async () => {
  let finishProbe!: (card: { description: string }) => void;
  api.getWellKnownAgentCards.mockReturnValueOnce(
    new Promise(resolve => {
      finishProbe = resolve;
    }),
  );
  api.getAgentDetail
    .mockResolvedValueOnce({ ...native, config: { type: 'jsonrpc' }, description: '' })
    .mockResolvedValueOnce({ ...native, description: 'Updated elsewhere' });
  api.updateAgent.mockRejectedValueOnce(concurrentError);
  renderPage('?id=native');

  fireEvent.change(await screen.findByDisplayValue(native.url), { target: { value: 'https://draft.example.com' } });
  expect(api.getWellKnownAgentCards).toHaveBeenCalledOnce();
  fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));
  await screen.findByDisplayValue('Updated elsewhere');
  await act(async () => finishProbe({ description: 'Discarded preview' }));

  expect(screen.getByDisplayValue('Updated elsewhere')).toBeTruthy();
  expect(screen.getByDisplayValue(native.url)).toBeTruthy();
  expect(screen.queryByDisplayValue('Discarded preview')).toBeNull();
  expect(api.updateAgent).toHaveBeenCalledOnce();
  expect(showToast.mock.calls).toEqual([[CONCURRENT_MODIFICATION_MESSAGE, 'info']]);
});

test.each([
  native.url,
  `${native.url}/rpc`,
])('a conflicted save preserves a cleared Registry description when the card URL is %s', async cardUrl => {
  const detail = { ...native, url: cardUrl };
  const config = { url: native.url, type: 'jsonrpc', description: 'Registry description' };
  api.getAgentDetail
    .mockResolvedValueOnce({ ...detail, config })
    .mockResolvedValueOnce({ ...detail, config: { ...config, title: 'Stored title', description: '' } });
  api.updateAgent.mockRejectedValueOnce(concurrentError).mockResolvedValueOnce(undefined);
  api.getWellKnownAgentCards.mockResolvedValue({ description: 'Upstream preview' });
  renderPage('?id=native');

  fireEvent.change(await screen.findByDisplayValue(config.description), { target: { value: 'Local draft' } });
  fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));

  const title = await screen.findByDisplayValue('Stored title');
  expect(screen.getByRole<HTMLInputElement>('textbox', { name: 'Description' }).value).toBe('');
  expect(api.getWellKnownAgentCards).not.toHaveBeenCalled();
  expect(api.updateAgent).toHaveBeenCalledOnce();

  fireEvent.change(title, { target: { value: 'Renamed' } });
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));
  });
  expect(api.updateAgent).toHaveBeenNthCalledWith(
    2,
    native.id,
    expect.objectContaining({ title: 'Renamed', description: '', url: config.url }),
  );
});

test('a 409 reload preserves a cleared Registry title until the user enters a replacement', async () => {
  const config = { title: 'Registry title', description: 'Original description', type: 'jsonrpc', url: native.url };
  api.getAgentDetail
    .mockResolvedValueOnce({ ...native, config })
    .mockResolvedValueOnce({ ...native, config: { ...config, title: '', description: 'Updated elsewhere' } });
  api.updateAgent.mockRejectedValueOnce(concurrentError).mockResolvedValueOnce(undefined);
  renderPage('?id=native');

  const edit = { target: { value: 'My description' } };
  fireEvent.change(await screen.findByDisplayValue(config.description), edit);
  fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));

  const description = await screen.findByDisplayValue('Updated elsewhere');
  const title = screen.getByRole<HTMLInputElement>('textbox', { name: /Title/ });
  expect(title.value).toBe('');
  fireEvent.change(description, edit);
  fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));
  expect(screen.getByText('Title is required')).toBeTruthy();
  expect(api.updateAgent).toHaveBeenCalledOnce();

  fireEvent.change(title, { target: { value: 'New title' } });
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));
  });
  expect(api.updateAgent).toHaveBeenNthCalledWith(
    2,
    native.id,
    expect.objectContaining({ title: 'New title', description: 'My description' }),
  );
});

test.each([
  'Re-discover',
  'Delete agent',
])('%s conflict reloads the agent and discards the draft and preview', async action => {
  api.getAgentDetail.mockResolvedValueOnce(native).mockResolvedValueOnce({ ...native, name: 'New stored agent' });
  api.getWellKnownAgentCards.mockResolvedValueOnce({ name: 'Probe preview' });
  const mutation = action === 'Re-discover' ? api.refreshAgent : api.deleteAgent;
  mutation.mockRejectedValueOnce(concurrentError);
  const { container } = renderPage('?id=native');
  fireEvent.change(await screen.findByDisplayValue('Weather'), { target: { value: 'Draft name' } });
  fireEvent.click(screen.getByTitle('Test URL'));
  await screen.findByText(/"name": "Probe preview"/);
  showToast.mockClear();

  fireEvent.click(screen.getByRole('button', { name: action }));

  await screen.findByDisplayValue('New stored agent');
  expect(container.querySelector('pre')?.textContent).toContain('New stored agent');
  expect(container.querySelector('pre')?.textContent).not.toContain('Probe preview');
  expect(mutation).toHaveBeenCalledOnce();
  expect(showToast.mock.calls).toEqual([[CONCURRENT_MODIFICATION_MESSAGE, 'info']]);
});

test('a late agent detail response cannot reopen a deleted agent', async () => {
  let resolveOldDetail!: (data: typeof native) => void;
  api.getAgentDetail
    .mockResolvedValueOnce({ ...native, config: { type: 'jsonrpc' } })
    .mockReturnValueOnce(
      new Promise(resolve => {
        resolveOldDetail = resolve;
      }),
    )
    .mockRejectedValueOnce({ httpStatus: 404, detail: 'Agent not found' });
  api.refreshAgent.mockRejectedValueOnce(concurrentError);
  api.updateAgent.mockRejectedValueOnce(concurrentError);
  renderPage('?id=native');
  fireEvent.click(await screen.findByRole('button', { name: 'Re-discover' }));
  fireEvent.click(screen.getByRole('button', { name: 'Save Changes' }));
  expect(api.updateAgent).toHaveBeenCalledOnce();
  await screen.findByRole('alert');
  await act(async () => resolveOldDetail(native));
  expect(screen.getByRole('alert').textContent).toContain('Agent not found');
  expect(screen.queryByRole('button', { name: 'Save Changes' })).toBeNull();
});
