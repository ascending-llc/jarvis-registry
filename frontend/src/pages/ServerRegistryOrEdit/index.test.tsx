// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Link, MemoryRouter } from 'react-router-dom';
import { afterEach, expect, test, vi } from 'vitest';
import type { Server } from '@/services/server/type';
import { CONCURRENT_MODIFICATION_ERROR, CONCURRENT_MODIFICATION_MESSAGE } from '@/utils/concurrentModification';
import ServerRegistryOrEdit from './index';

const api = vi.hoisted(() => ({
  getServerDetail: vi.fn(),
  createServer: vi.fn(),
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

const oauthEndpoints = {
  authorizationEndpoint: 'https://login.example.com/authorize',
  tokenEndpoint: 'https://login.example.com/token',
};

test.each([
  null,
  oauthEndpoints,
])('a conflict preserves dynamic OAuth registration with discovery metadata %j', async metadata => {
  api.getServerDetail.mockResolvedValueOnce(native).mockResolvedValueOnce({
    ...native,
    title: 'Stored title',
    url: 'https://new.example.com/mcp',
    requiresOauth: true,
    oauth: null,
  });
  api.deleteServer.mockRejectedValueOnce(concurrentError);
  api.updateServer.mockResolvedValueOnce(native);
  getDiscover.mockResolvedValueOnce({ metadata });
  renderPage('?id=native');
  fireEvent.click(await screen.findByRole('button', { name: 'Delete MCP server' }));

  expect(
    (await screen.findByRole<HTMLInputElement>('checkbox', { name: /Use Dynamic Client Registration/ })).checked,
  ).toBe(true);
  expect(getDiscover).toHaveBeenCalledOnce();
  fireEvent.change(screen.getByDisplayValue('Stored title'), { target: { value: 'New title' } });
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: 'Update' }));
  });
  expect(api.updateServer).toHaveBeenCalledExactlyOnceWith(
    native.id,
    expect.objectContaining({ title: 'New title', requiresOauth: true, oauth: null }),
  );
});

test('choosing OAuth and editing the server URL still apply discovery defaults', async () => {
  api.getServerDetail.mockResolvedValueOnce(native);
  const registrationEndpoint = 'https://login.example.com/register';
  getDiscover
    .mockResolvedValueOnce({ metadata: { registrationEndpoint } })
    .mockResolvedValueOnce({ metadata: oauthEndpoints })
    .mockResolvedValueOnce({ metadata: { registrationEndpoint } });
  renderPage('?id=native');
  fireEvent.click(await screen.findByRole('button', { name: 'OAuth' }));
  expect(
    (await screen.findByRole<HTMLInputElement>('checkbox', { name: /Use Dynamic Client Registration/ })).checked,
  ).toBe(true);

  const url = screen.getByDisplayValue(native.url);
  fireEvent.change(url, { target: { value: 'https://other.example.com/mcp' } });
  expect(await screen.findByDisplayValue(oauthEndpoints.authorizationEndpoint)).toBeTruthy();
  expect(screen.getByDisplayValue(oauthEndpoints.tokenEndpoint)).toBeTruthy();
  expect(screen.getByRole<HTMLInputElement>('checkbox', { name: /Use Dynamic Client Registration/ }).checked).toBe(
    false,
  );
  fireEvent.change(url, { target: { value: native.url } });
  await screen.findByText(registrationEndpoint);
  expect(screen.getByRole<HTMLInputElement>('checkbox', { name: /Use Dynamic Client Registration/ }).checked).toBe(
    true,
  );
  expect(getDiscover).toHaveBeenCalledTimes(3);
});

const storedStaticOAuth = {
  clientId: 'weather-client',
  clientSecret: '****1234',
  authorizationUrl: '',
  tokenUrl: 'https://custom.example.com/token',
  scope: 'weather:read',
};
const discoveredMetadata = { ...oauthEndpoints, registrationEndpoint: 'https://login.example.com/register' };

test.each([
  'initial load',
  'conflict reload',
])('switching from dynamic to static OAuth after %s uses the discovered endpoints', async load => {
  const server = { ...native, requiresOauth: true, oauth: null };
  api.getServerDetail.mockResolvedValue(server);
  if (load === 'conflict reload') {
    api.getServerDetail.mockResolvedValueOnce(native);
    api.deleteServer.mockRejectedValueOnce(concurrentError);
  }
  getDiscover.mockResolvedValueOnce({ metadata: discoveredMetadata });
  api.updateServer.mockResolvedValueOnce(server);
  renderPage('?id=native');
  if (load === 'conflict reload') fireEvent.click(await screen.findByRole('button', { name: 'Delete MCP server' }));

  await screen.findByText(discoveredMetadata.registrationEndpoint);
  const dynamic = screen.getByRole<HTMLInputElement>('checkbox', { name: /Use Dynamic Client Registration/ });
  expect(dynamic.checked).toBe(true);
  fireEvent.click(dynamic);
  fireEvent.change(screen.getByPlaceholderText('your-client-id-here'), { target: { value: 'weather-client' } });
  fireEvent.change(screen.getByPlaceholderText('your-client-secret-here'), { target: { value: 'test-credential' } });
  expect(api.updateServer).not.toHaveBeenCalled();
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: 'Update' }));
  });

  expect(getDiscover).toHaveBeenCalledOnce();
  expect(api.updateServer).toHaveBeenCalledExactlyOnceWith(
    native.id,
    expect.objectContaining({
      requiresOauth: true,
      oauth: expect.objectContaining({
        clientId: 'weather-client',
        clientSecret: 'test-credential',
        authorizationUrl: discoveredMetadata.authorizationEndpoint,
        tokenUrl: discoveredMetadata.tokenEndpoint,
      }),
    }),
  );
});

test('partial discovery leaves missing endpoints for manual entry and respects edits when switching back', async () => {
  api.getServerDetail.mockResolvedValue({ ...native, requiresOauth: true, oauth: null });
  getDiscover.mockResolvedValueOnce({ metadata: { tokenEndpoint: oauthEndpoints.tokenEndpoint } });
  renderPage('?id=native');
  const dynamic = await screen.findByRole('checkbox', { name: /Use Dynamic Client Registration/ });
  fireEvent.click(dynamic);
  fireEvent.click(screen.getByRole('button', { name: 'Update' }));
  expect(screen.getByText('Authorization URL is required')).toBeTruthy();
  expect(api.updateServer).not.toHaveBeenCalled();

  const customToken = 'https://custom.example.com/token';
  fireEvent.change(screen.getByDisplayValue(oauthEndpoints.tokenEndpoint), { target: { value: customToken } });
  fireEvent.click(dynamic);
  fireEvent.click(dynamic);
  expect(screen.getByDisplayValue(customToken)).toBeTruthy();
  expect(getDiscover).toHaveBeenCalledOnce();
});

test('editing only the title of a static OAuth server saves the discovered endpoint and keeps the configured one', async () => {
  api.getServerDetail.mockResolvedValueOnce({ ...native, requiresOauth: true, oauth: storedStaticOAuth });
  api.updateServer.mockResolvedValueOnce(native);
  getDiscover.mockResolvedValueOnce({ metadata: discoveredMetadata });
  renderPage('?id=native');

  await screen.findByText(discoveredMetadata.registrationEndpoint);
  fireEvent.change(screen.getByDisplayValue(native.title), { target: { value: 'New title' } });
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: 'Update' }));
  });
  expect(api.updateServer).toHaveBeenCalledExactlyOnceWith(
    native.id,
    expect.objectContaining({
      title: 'New title',
      requiresOauth: true,
      oauth: {
        clientId: storedStaticOAuth.clientId,
        authorizationUrl: discoveredMetadata.authorizationEndpoint,
        tokenUrl: storedStaticOAuth.tokenUrl,
        scope: storedStaticOAuth.scope,
      },
    }),
  );
});

async function reloadAfterStaticOAuthConflict(
  edit: () => void = () => fireEvent.change(screen.getByDisplayValue(native.title), { target: { value: 'My title' } }),
) {
  const server = { ...native, requiresOauth: true, oauth: storedStaticOAuth };
  api.getServerDetail.mockResolvedValueOnce(server).mockResolvedValueOnce({ ...server, title: 'Renamed elsewhere' });
  api.updateServer.mockRejectedValueOnce(concurrentError).mockResolvedValueOnce(server);
  getDiscover.mockResolvedValue({ metadata: discoveredMetadata });
  renderPage('?id=native');
  await screen.findByDisplayValue(discoveredMetadata.authorizationEndpoint);
  edit();
  fireEvent.click(screen.getByRole('button', { name: 'Update' }));

  await screen.findByDisplayValue('Renamed elsewhere');
  // A conflict reload behaves like a fresh load: discovery fills the endpoint the stored record lacks.
  await screen.findByDisplayValue(discoveredMetadata.authorizationEndpoint);
}

// What a fresh load of the stored static OAuth server sends for an edit that leaves authentication alone.
const reloadedStaticOAuth = {
  clientId: storedStaticOAuth.clientId,
  authorizationUrl: discoveredMetadata.authorizationEndpoint,
  tokenUrl: storedStaticOAuth.tokenUrl,
  scope: storedStaticOAuth.scope,
};

async function saveAgain() {
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: 'Update' }));
  });
  expect(api.updateServer).toHaveBeenCalledTimes(2);
  const [id, payload] = api.updateServer.mock.calls[1];
  expect(id).toBe(native.id);
  return payload;
}

test('a title retry after a static OAuth conflict saves what a fresh load would', async () => {
  await reloadAfterStaticOAuthConflict();
  expect(screen.getByDisplayValue(storedStaticOAuth.tokenUrl)).toBeTruthy();
  expect(api.getServerDetail).toHaveBeenCalledTimes(2);
  expect(api.updateServer).toHaveBeenCalledOnce();

  fireEvent.change(screen.getByDisplayValue('Renamed elsewhere'), { target: { value: 'My title' } });
  const payload = await saveAgain();
  expect(payload).toMatchObject({ title: 'My title', requiresOauth: true, apiKey: null });
  expect(payload.oauth).toEqual(reloadedStaticOAuth);
});

test('SSE can be reselected and saved after a static OAuth conflict', async () => {
  const selectSse = () => fireEvent.click(screen.getByRole('button', { name: 'SSE' }));
  await reloadAfterStaticOAuthConflict(selectSse);
  expect(api.updateServer.mock.calls[0][1].type).toBe('sse');

  selectSse();
  const payload = await saveAgain();
  expect(payload).toMatchObject({ type: 'sse', url: native.url, title: 'Renamed elsewhere', requiresOauth: true });
  expect(payload.oauth).toEqual(reloadedStaticOAuth);
});

test.each([
  ['scope', 'read write', 'weather:write'],
  ['clientId', 'your-client-id-here', 'new-client'],
  ['clientSecret', storedStaticOAuth.clientSecret, 'new-test-credential'],
  ['authorizationUrl', 'https://auth.example.com/oauth/authorize', 'https://new.example.com/authorize'],
  ['tokenUrl', 'https://auth.example.com/oauth/token', 'https://new.example.com/token'],
] as const)('reapplying %s after a static OAuth conflict saves it with the reloaded OAuth config', async (field, placeholder, value) => {
  const input = () => screen.getByPlaceholderText<HTMLInputElement>(placeholder);
  const edit = () => fireEvent.change(input(), { target: { value } });
  await reloadAfterStaticOAuthConflict(edit);

  expect(api.updateServer.mock.calls[0][1].oauth[field]).toBe(value);
  expect(input().value).toBe(field === 'clientSecret' ? '' : { ...storedStaticOAuth, ...reloadedStaticOAuth }[field]);
  edit();
  const payload = await saveAgain();
  expect(payload.oauth).toEqual({ ...reloadedStaticOAuth, [field]: value });
  expect(payload.requiresOauth).toBe(true);
});

test('clearing a stored static OAuth endpoint after a conflict requires a replacement', async () => {
  await reloadAfterStaticOAuthConflict();
  fireEvent.change(screen.getByDisplayValue(storedStaticOAuth.tokenUrl), { target: { value: '' } });
  fireEvent.click(screen.getByRole('button', { name: 'Update' }));
  expect(screen.getByText('Token URL is required')).toBeTruthy();
  expect(screen.queryByText('Authorization URL is required')).toBeNull();
  expect(api.updateServer).toHaveBeenCalledOnce();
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

test('non-owner editors see read-only endpoints and masked headers, and omit headers on save', async () => {
  api.getServerDetail.mockResolvedValue({
    ...native,
    permissions: { VIEW: true, EDIT: true, DELETE: false, SHARE: false },
    headers: { 'X-Region': '********' },
    requiresOauth: true,
    oauth: {
      clientId: 'client-1',
      authorizationUrl: 'https://auth.example.com/authorize',
      tokenUrl: 'https://auth.example.com/token',
      scope: 'read',
    },
  });
  getDiscover.mockResolvedValue({
    metadata: {
      authorizationEndpoint: 'https://different.example.com/authorize',
      tokenEndpoint: 'https://different.example.com/token',
    },
  });
  api.updateServer.mockResolvedValue({ ...native, title: 'Renamed by Editor' });

  renderPage('?id=native');
  const titleInput = await screen.findByDisplayValue('Weather');
  expect(titleInput.hasAttribute('disabled')).toBe(false);
  expect(screen.getByDisplayValue(native.url).hasAttribute('disabled')).toBe(true);
  expect(screen.getByTitle('Test URL').hasAttribute('disabled')).toBe(true);
  expect(screen.getByRole('button', { name: 'API Key' }).hasAttribute('disabled')).toBe(true);
  expect((await screen.findByDisplayValue('https://auth.example.com/authorize')).hasAttribute('disabled')).toBe(true);
  expect(screen.getByDisplayValue('https://auth.example.com/token').hasAttribute('disabled')).toBe(true);
  expect(screen.getAllByText('Only owners can change the server URL or OAuth endpoints.').length).toBeGreaterThan(0);
  expect(screen.getByDisplayValue('X-Region').hasAttribute('disabled')).toBe(true);
  expect(screen.getByDisplayValue('********').hasAttribute('disabled')).toBe(true);
  expect(screen.getByRole('button', { name: 'Add Header' }).hasAttribute('disabled')).toBe(true);
  expect(screen.getByRole('button', { name: 'Delete' }).hasAttribute('disabled')).toBe(true);
  expect(screen.getByText('Only owners can change custom headers.')).toBeTruthy();

  fireEvent.change(titleInput, { target: { value: 'Renamed by Editor' } });
  fireEvent.click(screen.getByRole('button', { name: 'Update' }));

  await act(async () => {
    await Promise.resolve();
  });

  expect(api.updateServer).toHaveBeenCalledWith(
    native.id,
    expect.objectContaining({
      title: 'Renamed by Editor',
      url: native.url,
      oauth: expect.objectContaining({
        authorizationUrl: 'https://auth.example.com/authorize',
        tokenUrl: 'https://auth.example.com/token',
      }),
    }),
  );
  expect(api.updateServer.mock.calls[0][1]).not.toHaveProperty('headers');
});

test('shows credential re-entry error on API key field for 400 credential_reentry_required', async () => {
  api.getServerDetail.mockResolvedValue({
    ...native,
    apiKey: { source: 'admin', authorizationType: 'bearer', key: 'sk-***123' },
  });
  api.updateServer.mockRejectedValueOnce({
    httpStatus: 400,
    detail: {
      error: 'credential_reentry_required',
      message: "Re-enter stored credentials when changing a server's URL or OAuth endpoints",
      fields: ['apiKey.key'],
    },
  });

  renderPage('?id=native');
  const urlInput = await screen.findByDisplayValue(native.url);
  fireEvent.change(urlInput, { target: { value: 'https://new.example.com/mcp' } });
  fireEvent.click(screen.getByRole('button', { name: 'Update' }));

  expect(await screen.findByText("Re-enter this secret: the server's endpoint changed")).toBeTruthy();
  expect(showToast).toHaveBeenCalledWith(
    "Re-enter stored credentials when changing a server's URL or OAuth endpoints",
    'error',
  );
});

test('shows credential re-entry error on clientSecret field and clears it when re-entered', async () => {
  api.getServerDetail.mockResolvedValue({
    ...native,
    requiresOauth: true,
    oauth: {
      clientId: 'cid',
      clientSecret: 'sec***',
      authorizationUrl: 'https://auth.example.com/authorize',
      tokenUrl: 'https://auth.example.com/token',
      scope: 'read',
    },
  });
  getDiscover.mockResolvedValue({});
  api.updateServer.mockRejectedValueOnce({
    httpStatus: 400,
    detail: {
      error: 'credential_reentry_required',
      message: "Re-enter stored credentials when changing a server's URL or OAuth endpoints",
      fields: ['oauth.clientSecret'],
    },
  });

  renderPage('?id=native');
  const tokenInput = await screen.findByDisplayValue('https://auth.example.com/token');
  fireEvent.change(tokenInput, { target: { value: 'https://new-auth.example.com/token' } });
  fireEvent.click(screen.getByRole('button', { name: 'Update' }));

  expect(await screen.findByText("Re-enter this secret: the server's endpoint changed")).toBeTruthy();
  // Editing an unrelated auth field must not clear the clientSecret re-entry error while the masked value is untouched.
  fireEvent.change(screen.getByPlaceholderText('read write'), { target: { value: 'read write' } });
  expect(screen.getByText("Re-enter this secret: the server's endpoint changed")).toBeTruthy();
  const secretInput = screen.getByPlaceholderText('sec***');
  fireEvent.change(secretInput, { target: { value: 'new-client-secret' } });
  expect(screen.queryByText("Re-enter this secret: the server's endpoint changed")).toBeNull();
});

test('a legacy empty header name does not block a non-owner from editing the title', async () => {
  api.getServerDetail.mockResolvedValue({
    ...native,
    permissions: { VIEW: true, EDIT: true, DELETE: false, SHARE: false },
    headers: { '': '********' },
  });
  api.updateServer.mockResolvedValue(native);
  renderPage('?id=native');
  fireEvent.change(await screen.findByDisplayValue(native.title), { target: { value: 'New title' } });
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: 'Update' }));
  });
  expect(api.updateServer).toHaveBeenCalledExactlyOnceWith(native.id, expect.objectContaining({ title: 'New title' }));
  expect(api.updateServer.mock.calls[0][1]).not.toHaveProperty('headers');
});

test('renders custom headers security warning', async () => {
  api.getServerDetail.mockResolvedValue(native);
  renderPage('?id=native');
  expect(
    await screen.findByText(
      "Don't put credentials in custom headers. They are stored unencrypted. Only owners can see or change them.",
    ),
  ).toBeTruthy();
});

test.each(['edit', 'clear'])('owners can %s custom headers', async action => {
  api.getServerDetail.mockResolvedValue({ ...native, headers: { 'X-Region': 'west' } });
  api.updateServer.mockResolvedValue(native);
  renderPage('?id=native');
  const value = await screen.findByDisplayValue('west');
  expect(value.hasAttribute('disabled')).toBe(false);
  expect(screen.queryByText('Only owners can change custom headers.')).toBeNull();
  if (action === 'edit') {
    fireEvent.change(value, { target: { value: 'east' } });
  } else {
    fireEvent.click(screen.getByRole('button', { name: 'Delete' }));
  }
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: 'Update' }));
  });
  expect(api.updateServer).toHaveBeenCalledExactlyOnceWith(
    native.id,
    expect.objectContaining({ headers: action === 'edit' ? { 'X-Region': 'east' } : null }),
  );
});

test('registration submits custom headers', async () => {
  renderPage('');
  fireEvent.change(screen.getByLabelText(/Title/), { target: { value: native.title } });
  fireEvent.change(screen.getByLabelText(/Path/), { target: { value: native.path } });
  fireEvent.change(screen.getByLabelText(/MCP Server URL/), { target: { value: native.url } });
  fireEvent.click(screen.getByLabelText(/I trust this application/));
  fireEvent.click(screen.getByRole('button', { name: 'Add Header' }));
  fireEvent.change(screen.getByPlaceholderText('e.g. Authorization'), { target: { value: 'X-Region' } });
  fireEvent.change(screen.getByPlaceholderText('e.g. Bearer token...'), { target: { value: 'east' } });
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: 'Create' }));
  });
  expect(api.createServer).toHaveBeenCalledExactlyOnceWith(
    expect.objectContaining({ headers: { 'X-Region': 'east' } }),
  );
});

test('re-entering an unchanged short secret (<=6 chars) submits it after credential_reentry_required', async () => {
  api.getServerDetail.mockResolvedValue({
    ...native,
    apiKey: { source: 'admin', authorizationType: 'bearer', key: 'abc123' },
  });
  api.updateServer
    .mockRejectedValueOnce({
      httpStatus: 400,
      detail: {
        error: 'credential_reentry_required',
        message: "Re-enter stored credentials when changing a server's URL or OAuth endpoints",
        fields: ['apiKey.key'],
      },
    })
    .mockResolvedValueOnce({ ...native, url: 'https://new.example.com/mcp' });

  renderPage('?id=native');
  const urlInput = await screen.findByDisplayValue(native.url);
  fireEvent.change(urlInput, { target: { value: 'https://new.example.com/mcp' } });
  fireEvent.click(screen.getByRole('button', { name: 'Update' }));

  expect(await screen.findByText("Re-enter this secret: the server's endpoint changed")).toBeTruthy();

  // Re-enter the exact same <=6 char secret (which backend returns unmasked, equal to originalData).
  const keyInput = screen.getByPlaceholderText('abc123');
  fireEvent.change(keyInput, { target: { value: 'abc123' } });
  expect(screen.queryByText("Re-enter this secret: the server's endpoint changed")).toBeNull();

  fireEvent.click(screen.getByRole('button', { name: 'Update' }));
  await act(async () => {
    await Promise.resolve();
  });

  expect(api.updateServer).toHaveBeenLastCalledWith(
    native.id,
    expect.objectContaining({
      url: 'https://new.example.com/mcp',
      apiKey: expect.objectContaining({ key: 'abc123' }),
    }),
  );
});

test('non-owner can save title-only edits on a static OAuth server with discovery-backed empty endpoints', async () => {
  api.getServerDetail.mockResolvedValue({
    ...native,
    permissions: { VIEW: true, EDIT: true, DELETE: false, SHARE: false },
    requiresOauth: true,
    oauth: {
      clientId: 'client-1',
      authorizationUrl: '',
      tokenUrl: 'https://auth.example.com/token',
      scope: 'read',
    },
  });
  getDiscover.mockResolvedValue({
    metadata: {
      authorizationEndpoint: 'https://discovered.example.com/authorize',
      tokenEndpoint: 'https://discovered.example.com/token',
    },
  });
  api.updateServer.mockResolvedValue({ ...native, title: 'Updated Title' });

  renderPage('?id=native');
  const titleInput = await screen.findByDisplayValue('Weather');
  fireEvent.change(titleInput, { target: { value: 'Updated Title' } });
  fireEvent.click(screen.getByRole('button', { name: 'Update' }));

  await act(async () => {
    await Promise.resolve();
  });

  expect(screen.queryByText('Authorization URL is required')).toBeNull();
  expect(api.updateServer).toHaveBeenCalledWith(
    native.id,
    expect.objectContaining({
      title: 'Updated Title',
      oauth: expect.objectContaining({
        authorizationUrl: '',
        tokenUrl: 'https://auth.example.com/token',
      }),
    }),
  );
});
