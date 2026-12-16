// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, test, vi } from 'vitest';

import Login from './Login';

vi.mock('@/services', () => ({
  default: {
    AUTH: { getAuthProviders: async () => ({ providers: [{ name: 'google', display_name: 'Google' }] }) },
  },
}));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

test.each([
  '/api/v1/skill-sync-sources/oauth/callback',
  '/api/v1/mcp/github/oauth/callback',
])('hides the query of %s in the preview and preserves it through login', async path => {
  const location = { origin: 'https://registry.test', href: '' };
  vi.stubGlobal(
    'window',
    Object.create(window, { location: { value: location }, __RUNTIME_CONFIG__: { value: { BASE_PATH: '/gateway' } } }),
  );
  const next = `${path}?code=test%2Bcode&state=test%26state`;
  render(
    <MemoryRouter
      initialEntries={[`/login?next=${encodeURIComponent(next)}`]}
      future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
    >
      <Login />
    </MemoryRouter>,
  );

  expect(screen.getByText(`${location.origin}/gateway${path}`)).toBeTruthy();
  expect(screen.queryByText(/code=|state=/)).toBeNull();
  fireEvent.click(await screen.findByRole('button', { name: 'Continue with Google' }));
  expect(location.href).toBe(`/gateway/redirect/google?next=${encodeURIComponent(next)}`);
});
