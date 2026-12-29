// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, test, vi } from 'vitest';
import type { ConsentContext } from '@/services/consent';
import ResourceConsentPage from './ResourceConsentPage';

vi.mock('@/components/auth/AuthPageLayout', () => ({
  AuthPageLayout: ({ children }: { children: React.ReactNode }) => children,
}));

afterEach(cleanup);

const context = {
  client_name: 'Atlas',
  client_uri: null,
  ip_address: null,
  registered_at: null,
} as unknown as ConsentContext;

test.each([
  [{ httpStatus: 409, detail: 'Reconnect Atlas first.' }, 'Reconnect Atlas first.'],
  [{ httpStatus: 409 }, "This app's access was revoked. Reconnect it from your AI app, then try again."],
  [{ httpStatus: 500, detail: 'Internal server error' }, 'Authorization failed. Please retry your request.'],
])('approval error %o shows the right instruction', async (error, message) => {
  render(
    <MemoryRouter
      initialEntries={['/consent/server?nonce=n']}
      future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
    >
      <ResourceConsentPage
        getConsentContext={vi.fn().mockResolvedValue(context)}
        approveConsent={vi.fn().mockRejectedValue(error)}
        denyConsent={vi.fn()}
        getDescription={() => 'Description'}
      />
    </MemoryRouter>,
  );
  fireEvent.click(await screen.findByRole('button', { name: /approve|allow|authorize/i }));
  expect(await screen.findByText(message)).toBeTruthy();
});
