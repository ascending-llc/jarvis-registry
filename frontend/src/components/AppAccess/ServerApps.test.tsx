// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, test, vi } from 'vitest';
import type { ConsentClient } from '@/services/appAccess';
import ServerApps from './ServerApps';

const request = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock('@/services/request', () => ({ default: request }));
const { showToast } = vi.hoisted(() => ({ showToast: vi.fn() }));
vi.mock('@/contexts/GlobalContext', () => ({ useGlobal: () => ({ showToast }) }));

const app = (name: string): ConsentClient => ({
  clientId: `id-${name}`,
  category: 'mcp_dcr',
  displayName: name,
  appApproved: true,
  registrationExpired: false,
  sharedAcrossDevices: false,
  revokesTokens: true,
  registeredAt: 1795000000,
  resources: [{ type: 'mcp_server', path: '/aws', name: 'AWS' }],
});
const [atlas, cursor] = [app('Atlas'), app('Cursor')];
const list = (...clients: ConsentClient[]) => ({ clients });
const result = (status: string) => ({ results: [{ type: 'mcp_server', path: '/aws', status }] });
const toastOptions = { position: 'bottom-center' };

beforeEach(() => {
  vi.stubGlobal(
    'ResizeObserver',
    class {
      observe() {}
      disconnect() {}
    },
  );
  // Report the button as visible at once, as in a browser: the count loads before the drawer is opened.
  vi.stubGlobal(
    'IntersectionObserver',
    class {
      constructor(private callback: (entries: { isIntersecting: boolean }[]) => void) {}
      observe() {
        this.callback([{ isIntersecting: true }]);
      }
      disconnect() {}
    },
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.resetAllMocks();
});

const openDrawer = () => fireEvent.click(screen.getByRole('button', { name: /My apps/ }));

async function renderOpen() {
  render(<ServerApps path='/aws' title='AWS' disabled={false} />);
  await waitFor(() => expect(request.get).toHaveBeenCalled());
  openDrawer();
  await screen.findByText('Atlas');
}

async function confirmRevoke(name: string) {
  fireEvent.click(screen.getByRole('button', { name: `Revoke ${name}` }));
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: `Confirm revoke ${name}` }));
  });
}

test('opening the drawer shows apps approved after the page loaded', async () => {
  request.get.mockResolvedValueOnce(list()).mockResolvedValueOnce(list(atlas)).mockResolvedValueOnce(list(cursor));
  await renderOpen();
  fireEvent.click(screen.getByRole('button', { name: 'Close' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  openDrawer();
  expect(await screen.findByText('Cursor')).toBeTruthy();
  expect(screen.queryByText('Atlas')).toBeNull();
});

test.each([
  ['revoked', 'Atlas will ask for approval next time you use AWS.', 'success'],
  ['not_found', 'This approval was already removed.', 'info'],
])('a %s result removes only that row', async (status, message, type) => {
  request.get.mockResolvedValue(list(atlas, cursor));
  request.post.mockResolvedValue(result(status));
  await renderOpen();
  await confirmRevoke('Atlas');
  expect(screen.queryByText('Atlas')).toBeNull();
  expect(screen.getByText('Cursor')).toBeTruthy();
  expect(request.post.mock.calls).toEqual([
    ['/api/v1/consents/clients/id-Atlas/resources/revoke', { resources: [{ type: 'mcp_server', path: '/aws' }] }],
  ]);
  expect(showToast.mock.calls).toEqual([[message, type, toastOptions]]);
});

test('a refresh that finishes after a revoke does not bring the app back', async () => {
  let finishRefresh!: (value: unknown) => void;
  request.get.mockResolvedValueOnce(list(atlas));
  render(<ServerApps path='/aws' title='AWS' disabled={false} />);
  await screen.findByText('1');
  request.get.mockReturnValueOnce(
    new Promise(resolve => {
      finishRefresh = resolve;
    }),
  );
  openDrawer();
  request.post.mockResolvedValue(result('revoked'));
  await confirmRevoke('Atlas');
  await act(async () => finishRefresh(list(atlas)));
  expect(screen.queryByText('Atlas')).toBeNull();
});

test('a failed revoke offers a retry while the approval remains', async () => {
  request.get.mockResolvedValue(list(atlas));
  request.post.mockRejectedValueOnce({ httpStatus: 500 }).mockResolvedValueOnce(result('revoked'));
  await renderOpen();
  await confirmRevoke('Atlas');
  expect(screen.getByRole('alert').textContent).toContain("Couldn't revoke.");
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
  });
  expect(screen.queryByText('Atlas')).toBeNull();
});

test('a failed request whose revoke went through removes the row', async () => {
  request.get.mockResolvedValue(list(atlas));
  await renderOpen();
  request.get.mockResolvedValue(list());
  request.post.mockRejectedValueOnce({ detail: 'Network Error' });
  await confirmRevoke('Atlas');
  expect(screen.queryByText('Atlas')).toBeNull();
  expect(showToast.mock.calls).toEqual([['This app no longer has approval for this server.', 'info', toastOptions]]);
});

test('focus follows the row into its confirmation and back', async () => {
  request.get.mockResolvedValue(list(atlas));
  await renderOpen();
  fireEvent.click(screen.getByRole('button', { name: 'Revoke Atlas' }));
  const cancel = screen.getByRole('button', { name: 'Cancel' });
  expect(document.activeElement).toBe(cancel);
  fireEvent.click(cancel);
  expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Revoke Atlas' }));
});
