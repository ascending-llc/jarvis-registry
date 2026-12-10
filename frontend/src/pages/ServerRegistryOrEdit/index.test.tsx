// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Link, MemoryRouter } from 'react-router-dom';
import { afterEach, expect, test, vi } from 'vitest';
import type { Server } from '@/services/server/type';
import { CONCURRENT_MODIFICATION_ERROR, CONCURRENT_MODIFICATION_MESSAGE } from '@/utils/concurrentModification';
import ServerRegistryOrEdit from './index';

const api = vi.hoisted(() => ({
  getServerDetail: vi.fn(),
  updateServer: vi.fn(),
  deleteServer: vi.fn(),
  testServerUrl: vi.fn(),
}));
const { refreshServerData, handleServerUpdate } = vi.hoisted(() => ({
  refreshServerData: vi.fn(),
  handleServerUpdate: vi.fn(),
}));
const { getDiscover } = vi.hoisted(() => ({ getDiscover: vi.fn() }));
vi.mock('@/services', () => ({ default: { SERVER: api, MCP: { getDiscover } } }));
vi.mock('@/contexts/ServerContext', () => ({ useServer: () => ({ refreshServerData, handleServerUpdate }) }));
const { showToast } = vi.hoisted(() => ({ showToast: vi.fn() }));
vi.mock('@/contexts/GlobalContext', () => ({ useGlobal: () => ({ showToast }) }));
vi.mock('./McpPlaygroundModal', () => ({
  default: ({ serverName }: { serverName: string }) => <div>Playing {serverName}</div>,
}));

const concurrentError = { httpStatus: 409, detail: { error: CONCURRENT_MODIFICATION_ERROR } };

const native = {
  id: 'native',
  title: 'Weather',
  serverName: 'weather',
  path: '/weather',
  url: 'https://weather.example.com/mcp',
  description: 'Forecasts',
  type: 'streamable-http',
  tags: ['federated', 'aws', 'agentcore'],
  federation: null,
  permissions: { VIEW: true, EDIT: true, DELETE: true, SHARE: true },
} satisfies Partial<Server>;
const imported = {
  ...native,
  id: 'imported',
  tags: [],
  federation: { id: 'owner', providerType: 'aws_agentcore' },
} satisfies Partial<Server>;

function renderPage(search: string) {
  return render(
    <MemoryRouter
      initialEntries={[`/server-edit${search}`]}
      future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
    >
      <Link to='/server-edit?id=imported'>Open imported server</Link>
      <ServerRegistryOrEdit />
    </MemoryRouter>,
  );
}

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});

test('direct edit of a managed server displays its owner and preserves Share and Playground', async () => {
  api.getServerDetail.mockResolvedValue(imported);
  const { container } = renderPage('?id=imported');
  await screen.findByText('Managed by its AWS AgentCore federation. Changes come from federation sync.');
  expect(screen.getByRole('heading', { name: 'View MCP Server' })).toBeTruthy();
  expect(screen.getByDisplayValue('Weather').hasAttribute('disabled')).toBe(true);
  expect(container.querySelector('input:not(:disabled)')).toBeNull();
  expect(screen.getByRole('button', { name: 'OAuth' }).hasAttribute('disabled')).toBe(true);
  expect(screen.queryByRole('button', { name: /Update|Delete MCP server/i })).toBeNull();
  expect(screen.queryByTitle('Test URL')).toBeNull();
  expect(screen.getByRole('button', { name: /Share MCP server/i }).hasAttribute('disabled')).toBe(false);
  fireEvent.click(screen.getByRole('button', { name: 'Playground' }));
  expect(screen.getByText('Playing weather')).toBeTruthy();
});

test('a federation reference alone makes a server read-only without displaying a provider or granting SHARE', async () => {
  api.getServerDetail.mockResolvedValue({
    ...imported,
    federation: { id: 'owner', providerType: null },
    permissions: { ...imported.permissions, SHARE: false },
  });
  renderPage('?id=imported');
  await screen.findByText('Managed by its federation. Changes come from federation sync.');
  expect(screen.queryByRole('button', { name: /Update|Share MCP server|Delete MCP server/i })).toBeNull();
});

test.each([false, true])('native server with federation tags honors the requested view mode (%s)', async readOnly => {
  api.getServerDetail.mockResolvedValue(native);
  renderPage(`?id=native&isReadOnly=${readOnly}`);
  const title = await screen.findByDisplayValue('Weather');
  expect(title.hasAttribute('disabled')).toBe(readOnly);
  expect(!!screen.queryByRole('button', { name: 'Update' })).toBe(!readOnly);
  expect(!!screen.queryByRole('button', { name: /Delete MCP server/i })).toBe(!readOnly);
  expect(screen.getByTitle('Test URL').hasAttribute('disabled')).toBe(readOnly);
  expect(screen.queryByText(/Managed by its/)).toBeNull();
});

test('switching from a pending server to one with a failed fetch never enables stale writes', async () => {
  let resolveNative!: (detail: typeof native) => void;
  api.getServerDetail
    .mockReturnValueOnce(
      new Promise(resolve => {
        resolveNative = resolve;
      }),
    )
    .mockRejectedValueOnce(new Error('unavailable'));
  renderPage('?id=native');
  expect(screen.queryByRole('button', { name: 'Update' })).toBeNull();
  fireEvent.click(screen.getByRole('link', { name: 'Open imported server' }));
  await screen.findByRole('alert');
  await act(async () => resolveNative(native));
  expect(screen.queryByRole('button', { name: /Update|Playground|Share MCP server|Delete MCP server/i })).toBeNull();
});

test('a pending edit keeps a neutral header until the detail loads', async () => {
  let resolveNative!: (detail: typeof native) => void;
  api.getServerDetail.mockReturnValueOnce(
    new Promise(resolve => {
      resolveNative = resolve;
    }),
  );
  renderPage('?id=native');
  expect(screen.getByRole('heading', { name: 'MCP Server' })).toBeTruthy();
  expect(screen.queryByRole('button', { name: /Update|Playground|Delete MCP server/i })).toBeNull();
  await act(async () => resolveNative(native));
  expect(screen.getByRole('heading', { name: 'Edit MCP Server' })).toBeTruthy();
  expect(screen.getByRole('button', { name: 'Update' })).toBeTruthy();
});

test('a pending view keeps its requested heading', () => {
  api.getServerDetail.mockReturnValueOnce(new Promise(() => {}));
  renderPage('?id=native&isReadOnly=true');
  expect(screen.getByRole('heading', { name: 'View MCP Server' })).toBeTruthy();
});

test('failed detail fetch shows the server error', async () => {
  api.getServerDetail.mockRejectedValue({ detail: 'Server not found' });
  renderPage('?id=native');
  const alert = await screen.findByRole('alert');
  expect(alert.textContent).toContain('Failed to fetch server details');
  expect(alert.textContent).toContain('Server not found');
  expect(screen.getByRole('heading', { name: 'MCP Server' })).toBeTruthy();
});

test('registration starts with an editable form', () => {
  renderPage('');
  expect(screen.getByRole('button', { name: 'Create' })).toBeTruthy();
  expect(screen.getByRole('textbox', { name: /Title/ }).hasAttribute('disabled')).toBe(false);
  expect(api.getServerDetail).not.toHaveBeenCalled();
});

test('an update conflict resets edited credentials and fields to their stored values', async () => {
  const apiKey = { source: 'admin', authorizationType: 'bearer', key: '****1234' };
  api.getServerDetail.mockResolvedValueOnce({ ...native, apiKey }).mockResolvedValueOnce({
    ...native,
    title: 'Updated elsewhere',
    apiKey: { ...apiKey, key: '****5678' },
  });
  api.updateServer.mockRejectedValueOnce(concurrentError);
  renderPage('?id=native');
  fireEvent.change(await screen.findByPlaceholderText('****1234'), { target: { value: 'draft-key' } });
  fireEvent.click(screen.getByRole('button', { name: 'Update' }));

  await screen.findByDisplayValue('Updated elsewhere');
  expect((screen.getByPlaceholderText('****5678') as HTMLInputElement).value).toBe('');
  expect(handleServerUpdate).not.toHaveBeenCalled();
  expect(api.updateServer).toHaveBeenCalledOnce();
  expect(showToast.mock.calls).toEqual([[CONCURRENT_MODIFICATION_MESSAGE, 'info']]);
});

test('a delete conflict refreshes the list and removes the edit form if the server was deleted', async () => {
  api.getServerDetail
    .mockResolvedValueOnce(native)
    .mockRejectedValueOnce({ httpStatus: 404, detail: 'Server not found' });
  api.deleteServer.mockRejectedValueOnce(concurrentError);
  renderPage('?id=native');
  fireEvent.click(await screen.findByRole('button', { name: 'Delete MCP server' }));

  expect((await screen.findByRole('alert')).textContent).toContain('Server not found');
  expect(screen.queryByRole('button', { name: /Update|Delete MCP server/ })).toBeNull();
  expect(refreshServerData).toHaveBeenCalledWith(true);
  expect(api.deleteServer).toHaveBeenCalledOnce();
  expect(showToast.mock.calls).toEqual([[CONCURRENT_MODIFICATION_MESSAGE, 'info']]);
});

test('a late OAuth discovery cannot restore credentials from the discarded draft', async () => {
  let finishDiscovery!: (result: { metadata: { authorizationEndpoint: string } }) => void;
  getDiscover.mockReturnValueOnce(
    new Promise(resolve => {
      finishDiscovery = resolve;
    }),
  );
  api.getServerDetail.mockResolvedValueOnce(native).mockResolvedValueOnce({ ...native, title: 'Updated elsewhere' });
  api.deleteServer.mockRejectedValueOnce(concurrentError);
  renderPage('?id=native');

  fireEvent.click(await screen.findByRole('button', { name: 'OAuth' }));
  expect(getDiscover).toHaveBeenCalledOnce();
  fireEvent.click(screen.getByRole('button', { name: 'Delete MCP server' }));
  await screen.findByDisplayValue('Updated elsewhere');
  await act(async () => finishDiscovery({ metadata: { authorizationEndpoint: 'https://draft.example.com/auth' } }));

  expect(screen.getByText('Choose this if your MCP server has no auth requirements.')).toBeTruthy();
  expect(screen.queryByDisplayValue('https://draft.example.com/auth')).toBeNull();
});

test('a late server detail response cannot reopen a deleted server', async () => {
  let resolveOldDetail!: (data: typeof native) => void;
  api.getServerDetail
    .mockResolvedValueOnce(native)
    .mockReturnValueOnce(
      new Promise(resolve => {
        resolveOldDetail = resolve;
      }),
    )
    .mockRejectedValueOnce({ httpStatus: 404, detail: 'Server not found' });
  api.deleteServer.mockRejectedValueOnce(concurrentError);
  api.updateServer.mockRejectedValueOnce(concurrentError);
  renderPage('?id=native');
  fireEvent.click(await screen.findByRole('button', { name: 'Delete MCP server' }));
  fireEvent.click(screen.getByRole('button', { name: 'Update' }));
  expect(api.updateServer).toHaveBeenCalledOnce();
  await screen.findByRole('alert');
  await act(async () => resolveOldDetail(native));
  expect(screen.getByRole('alert').textContent).toContain('Server not found');
  expect(screen.queryByRole('button', { name: 'Update' })).toBeNull();
});

test('a URL test from a discarded draft cannot replace the conflict notification', async () => {
  let resolveTest!: (result: { success: boolean; message: string }) => void;
  api.testServerUrl.mockReturnValueOnce(
    new Promise(resolve => {
      resolveTest = resolve;
    }),
  );
  api.getServerDetail
    .mockResolvedValueOnce(native)
    .mockResolvedValueOnce({ ...native, url: 'https://new.example.org/mcp' });
  api.updateServer.mockRejectedValueOnce(concurrentError);
  renderPage('?id=native');
  const url = await screen.findByDisplayValue(native.url);
  fireEvent.change(url, { target: { value: 'https://old-draft.example.org/mcp' } });
  fireEvent.click(screen.getByTitle('Test URL'));
  expect(api.testServerUrl).toHaveBeenCalledOnce();
  fireEvent.click(screen.getByRole('button', { name: 'Update' }));
  await screen.findByDisplayValue('https://new.example.org/mcp');
  await act(async () => resolveTest({ success: true, message: 'Old URL healthy' }));
  expect(showToast.mock.calls).toEqual([[CONCURRENT_MODIFICATION_MESSAGE, 'info']]);
});
