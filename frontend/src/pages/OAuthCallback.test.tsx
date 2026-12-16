// @vitest-environment jsdom
import { act, cleanup, render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, expect, test, vi } from 'vitest';

import OAuthCallback from './OAuthCallback';

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

function renderCallback(query: string) {
  vi.useFakeTimers();
  render(
    <MemoryRouter
      initialEntries={[`/oauth-callback?serverPath=github&${query}`]}
      future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
    >
      <Routes>
        <Route path='/oauth-callback' element={<OAuthCallback />} />
        <Route path='/' element={<p>Dashboard</p>} />
      </Routes>
    </MemoryRouter>,
  );
}

test.each([
  [
    'account_mismatch',
    'This MCP server authorization was started by a different Jarvis Registry account. Sign in as that account, or start the connection again.',
  ],
  ['login_required', 'Sign in to Jarvis Registry, then connect the MCP server again.'],
  ['access_denied', 'access_denied'],
])('shows MCP error details and preserves the code for %s', (error, message) => {
  renderCallback(`type=error&error=${error}`);
  vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
  document.dispatchEvent(new Event('visibilitychange'));
  act(() => vi.advanceTimersByTime(6000));
  expect(screen.getByText(message, { selector: 'div' })).toBeTruthy();
  expect(screen.getByText(error, { selector: 'code' })).toBeTruthy();
});

test('success still returns to the dashboard after five seconds', () => {
  renderCallback('type=success');
  act(() => vi.advanceTimersByTime(4000));
  expect(screen.getByText('Authentication Successful')).toBeTruthy();
  act(() => vi.advanceTimersByTime(1000));
  expect(screen.getByText('Dashboard')).toBeTruthy();
});
