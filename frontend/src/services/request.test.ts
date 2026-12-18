// @vitest-environment jsdom
import { afterEach, expect, test, vi } from 'vitest';

import request from './request';

const bare = 'jarvis_registry_csrf';
const host = '__Host-jarvis_registry_csrf';

function requestCsrfConfig() {
  return request.post(
    '/example',
    {},
    {
      adapter: async config => ({
        config,
        data: { cookie: config.xsrfCookieName, header: config.xsrfHeaderName },
        headers: {},
        status: 200,
        statusText: 'OK',
      }),
    },
  );
}

afterEach(() => {
  vi.restoreAllMocks();
});

test.each([
  ['', bare],
  [`${bare}=local`, bare],
  [`${host}=secure`, host],
  [`${bare}=old; ${host}=secure`, host],
  [`${host}=secure; ${bare}=old`, host],
  [`other=${host}=value; ${host}_suffix=value`, bare],
])('selects the CSRF cookie from "%s"', async (cookies, expected) => {
  vi.spyOn(document, 'cookie', 'get').mockReturnValue(cookies);

  expect(await requestCsrfConfig()).toEqual({ cookie: expected, header: 'X-Jarvis-CSRF' });
});

test('checks for the host cookie again after login', async () => {
  const cookies = vi.spyOn(document, 'cookie', 'get').mockReturnValue('');
  expect(await requestCsrfConfig()).toHaveProperty('cookie', bare);

  cookies.mockReturnValue(`${host}=secure`);
  expect(await requestCsrfConfig()).toHaveProperty('cookie', host);
});
