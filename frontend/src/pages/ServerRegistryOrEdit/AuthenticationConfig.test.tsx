// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { useState } from 'react';
import { afterEach, describe, expect, test, vi } from 'vitest';

import SERVICES from '@/services';
import AuthenticationConfig from './AuthenticationConfig';
import type { AuthenticationConfig as AuthConfigType } from './types';

vi.mock('@/services', () => ({
  default: { MCP: { getDiscover: vi.fn() } },
}));

vi.mock('@/services/request', () => ({
  default: { cancels: {} },
}));

const BEARER_HINT = 'Sent as "Authorization: Bearer <key>".';
const BASIC_HINT = 'Sent as "Authorization: Basic <key>". The key is base64-encoded if it isn\'t already.';
const CUSTOM_HINT =
  'Sent as "<Custom Header Name>: <key>", exactly as entered. Enter the full header value, including any scheme prefix (e.g. "ApiKey abc123").';

// Mirrors the parent form: AuthenticationConfig is controlled, so the parent must feed changes back in.
const ControlledAuthConfig = ({
  initialConfig,
  onChange,
}: {
  initialConfig: AuthConfigType;
  onChange: (config: AuthConfigType) => void;
}) => {
  const [config, setConfig] = useState(initialConfig);
  return (
    <AuthenticationConfig
      config={config}
      onChange={next => {
        onChange(next);
        setConfig(next);
      }}
      isEditMode
    />
  );
};

const renderAuthConfig = (initialConfig: AuthConfigType) => {
  const onChange = vi.fn();
  render(<ControlledAuthConfig initialConfig={initialConfig} onChange={onChange} />);
  return onChange;
};

// The API Key InputField has no id, so its label isn't associated with the input.
const queryApiKeyInput = () => screen.queryByPlaceholderText('...');

const clickButton = (name: string) => fireEvent.click(screen.getByRole('button', { name }));

afterEach(() => {
  cleanup();
});

describe('AuthenticationConfig', () => {
  test('switching from OAuth to API Key defaults source to admin and header format to bearer', () => {
    const onChange = renderAuthConfig({ type: 'oauth', clientId: 'client-1' });

    clickButton('API Key');

    expect(onChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ type: 'apiKey', source: 'admin', authorizationType: 'bearer' }),
    );
    expect(queryApiKeyInput()).not.toBeNull();
    expect((screen.getByRole('checkbox') as HTMLInputElement).checked).toBe(false);
    expect(screen.getByText(BEARER_HINT)).toBeTruthy();
  });

  test('switching to API Key keeps an existing source and header format', () => {
    const onChange = renderAuthConfig({ type: 'oauth', source: 'user', authorizationType: 'custom' });

    clickButton('API Key');

    expect(onChange).toHaveBeenLastCalledWith(
      expect.objectContaining({ type: 'apiKey', source: 'user', authorizationType: 'custom' }),
    );
    expect(queryApiKeyInput()).toBeNull();
    expect((screen.getByRole('checkbox') as HTMLInputElement).checked).toBe(true);
  });

  test('API Key hint follows the selected header format', () => {
    renderAuthConfig({ type: 'apiKey', source: 'admin', authorizationType: 'bearer' });

    expect(screen.getByText(BEARER_HINT)).toBeTruthy();

    clickButton('Basic');
    expect(screen.getByText(BASIC_HINT)).toBeTruthy();
    expect(screen.queryByText(BEARER_HINT)).toBeNull();

    clickButton('Custom');
    expect(screen.getByText(CUSTOM_HINT)).toBeTruthy();
    expect(screen.queryByText(BASIC_HINT)).toBeNull();
  });

  test('disables auth-type, DCR toggle, and OAuth endpoint inputs when canChangeEndpoints is false', () => {
    const onChange = vi.fn();
    render(
      <AuthenticationConfig
        config={{
          type: 'oauth',
          useDynamicRegistration: false,
          authorizationUrl: 'https://auth.example.com/authorize',
          tokenUrl: 'https://auth.example.com/token',
        }}
        onChange={onChange}
        isEditMode
        canChangeEndpoints={false}
      />,
    );

    expect(screen.getByRole('button', { name: 'No Auth' }).hasAttribute('disabled')).toBe(true);
    expect(screen.getByRole('button', { name: 'API Key' }).hasAttribute('disabled')).toBe(true);
    expect(screen.getByRole('button', { name: 'OAuth' }).hasAttribute('disabled')).toBe(true);
    expect(screen.getByRole('checkbox').hasAttribute('disabled')).toBe(true);
    expect(screen.getByDisplayValue('https://auth.example.com/authorize').hasAttribute('disabled')).toBe(true);
    expect(screen.getByDisplayValue('https://auth.example.com/token').hasAttribute('disabled')).toBe(true);
    expect(screen.getByText('Only owners can change the server URL or OAuth endpoints.')).toBeTruthy();
  });

  test('enables auth-type, DCR toggle, and OAuth endpoint inputs when canChangeEndpoints is true', () => {
    const onChange = vi.fn();
    render(
      <AuthenticationConfig
        config={{
          type: 'oauth',
          useDynamicRegistration: false,
          authorizationUrl: 'https://auth.example.com/authorize',
          tokenUrl: 'https://auth.example.com/token',
        }}
        onChange={onChange}
        isEditMode
        canChangeEndpoints
      />,
    );

    expect(screen.getByRole('button', { name: 'OAuth' }).hasAttribute('disabled')).toBe(false);
    expect(screen.getByRole('checkbox').hasAttribute('disabled')).toBe(false);
    expect(screen.getByDisplayValue('https://auth.example.com/authorize').hasAttribute('disabled')).toBe(false);
    expect(screen.getByDisplayValue('https://auth.example.com/token').hasAttribute('disabled')).toBe(false);
    expect(screen.queryByText('Only owners can change the server URL or OAuth endpoints.')).toBeNull();
  });

  test('discovery does not rewrite endpoint values or DCR flag when canChangeEndpoints is false', async () => {
    const getDiscover = vi.mocked(SERVICES.MCP.getDiscover);
    getDiscover.mockResolvedValueOnce({
      metadata: {
        authorizationEndpoint: 'https://discovered.example.com/authorize',
        tokenEndpoint: 'https://discovered.example.com/token',
        registrationEndpoint: 'https://discovered.example.com/register',
      },
    });
    const onChange = vi.fn();

    render(
      <AuthenticationConfig
        config={{
          type: 'oauth',
          useDynamicRegistration: false,
          authorizationUrl: '',
          tokenUrl: '',
        }}
        onChange={onChange}
        mcpUrl='https://mcp.example.com/mcp'
        isEditMode
        autoFillOnLoad
        canChangeEndpoints={false}
      />,
    );

    await act(async () => {
      await Promise.resolve();
    });

    expect(getDiscover).toHaveBeenCalledOnce();
    expect(onChange).not.toHaveBeenCalled();
    expect(screen.getByText('https://discovered.example.com/register')).toBeTruthy();
  });
});
