// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, test, vi } from 'vitest';
import type { ConsentClient } from '@/services/appAccess';
import RevokeAllDialog from './RevokeAllDialog';

const request = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock('@/services/request', () => ({ default: request }));

const app = (name: string): ConsentClient => ({
  clientId: `id-${name}`,
  category: 'mcp_dcr',
  displayName: name,
  appApproved: true,
  registrationExpired: false,
  sharedAcrossDevices: false,
  revokesTokens: true,
  registeredAt: 1795000000,
  resources: [],
});
const [atlas, cursor] = [app('Atlas'), app('Cursor')];
const onClose = vi.fn();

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
  vi.resetAllMocks();
});

async function click(name: string) {
  const button = await screen.findByRole('button', { name });
  await act(async () => {
    fireEvent.click(button);
  });
}

test('nothing is revoked until the user confirms', async () => {
  request.get.mockResolvedValue({ clients: [atlas, cursor] });
  render(<RevokeAllDialog onClose={onClose} />);
  expect(await screen.findByText('2 apps will need to reconnect')).toBeTruthy();
  await click('Cancel');
  expect(onClose).toHaveBeenCalledTimes(1);
  expect(request.post).not.toHaveBeenCalled();
});

test('a partial failure lists what remains and retries only that', async () => {
  request.get.mockResolvedValueOnce({ clients: [atlas, cursor] }).mockResolvedValueOnce({ clients: [cursor] });
  request.post
    .mockRejectedValueOnce({ httpStatus: 500 })
    .mockResolvedValueOnce({ results: [{ clientId: cursor.clientId, status: 'revoked' }] });
  render(<RevokeAllDialog onClose={onClose} />);
  await click('Revoke all');
  expect(screen.getByText('1 of 2 apps were revoked')).toBeTruthy();
  await click('Try again');
  expect(screen.getByText('Revoked access for 2 apps')).toBeTruthy();
  const url = '/api/v1/consents/clients/revoke';
  expect(request.post.mock.calls).toEqual([
    [url, { all: true }],
    [url, { clientIds: [cursor.clientId] }],
  ]);
});

test('an unverified result asks for a reload instead of offering a retry', async () => {
  request.get.mockResolvedValueOnce({ clients: [atlas] }).mockRejectedValueOnce({ detail: 'Network Error' });
  request.post.mockRejectedValueOnce({ detail: 'Network Error' });
  render(<RevokeAllDialog onClose={onClose} />);
  await click('Revoke all');
  expect(screen.getByText("Couldn't verify the changes")).toBeTruthy();
  expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
  request.get.mockResolvedValueOnce({ clients: [] });
  await click('Reload list');
  expect(screen.getByText('No apps to revoke')).toBeTruthy();
});
