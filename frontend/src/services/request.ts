import axios, { type AxiosError, type AxiosRequestConfig } from 'axios';

import { captureReturnPath, getBasePath } from '@/config';
import { APP_ROUTES, getBrowserPath, isLoginBrowserPath } from '@/routes';
import API from '@/services/api';
import type { GetTokenResponse } from './auth/type';

const CSRF_COOKIE_NAME = 'jarvis_registry_csrf';
const HOST_CSRF_COOKIE_NAME = `__Host-${CSRF_COOKIE_NAME}`;

function resolveCsrfCookieName(): string {
  // A sibling subdomain can set a bare cookie, so the host-bound name must win.
  const cookies = globalThis.document?.cookie ?? '';
  const hasHostCookie = cookies.split(';').some(cookie => cookie.trimStart().startsWith(`${HOST_CSRF_COOKIE_NAME}=`));
  return hasHostCookie ? HOST_CSRF_COOKIE_NAME : CSRF_COOKIE_NAME;
}

const cancelSources: Record<string, () => void> = {};
const service = axios.create({
  baseURL: getBasePath() || '/',
  timeout: 20000,
  xsrfHeaderName: 'X-Jarvis-CSRF',
});

if (import.meta.env.DEV && import.meta.env.MODE === 'development' && import.meta.env.VITE_MOCK_APP_ACCESS === 'true') {
  service.defaults.adapter = async config => {
    const { appAccessAdapter } = await import('@/mocks/appAccess');
    return appAccessAdapter(config);
  };
}

type RequestConfig = AxiosRequestConfig & {
  cancelTokenKey?: string;
  skipTokenBarrier?: boolean;
  __isRetry?: boolean;
  __isRefresh?: boolean;
  skipAuthRecovery?: boolean;
};

export type ValidationIssue = {
  loc: Array<string | number>;
  msg: string;
  type: string;
};

export type RequestErrorPayload = {
  detail?: string | ValidationIssue[];
  httpStatus?: number;
};

const withHttpStatus = (data: object, httpStatus?: number): object => ({
  ...data,
  httpStatus,
});

let tokenInitPromise: Promise<GetTokenResponse> | null = null;
let refreshTokenPromise: Promise<void> | null = null;

export const setTokenInitPromise = (promise: Promise<GetTokenResponse> | null) => {
  tokenInitPromise = promise;
};

service.interceptors.request.use(
  async (config: any) => {
    if (!config.skipTokenBarrier && tokenInitPromise) {
      await tokenInitPromise;
    }

    if (config.cancelTokenKey) {
      config.cancelToken = new axios.CancelToken(cancel => {
        cancelSources[config.cancelTokenKey || ''] = cancel;
      });
    }

    config.xsrfCookieName = resolveCsrfCookieName();
    config.headers = config.headers || {};
    config.headers['Content-Type'] = 'application/json; charset=utf-8';

    return config;
  },
  error => {
    return Promise.reject(error);
  },
);

service.interceptors.response.use(
  response => {
    const key = (response?.config as RequestConfig)?.cancelTokenKey || '';
    if (key && cancelSources[key]) delete cancelSources[key];
    return response;
  },
  (error: AxiosError) => {
    const key = (error.config as any)?.cancelTokenKey || '';
    if (key && cancelSources[key]) delete cancelSources[key];

    if (axios.isCancel(error)) {
      return Promise.resolve({
        data: { Code: -200, message: 'Cancel request', cause: 'Cancel request' },
      } as any);
    }
    const status = error.response?.status;
    const originalConfig = (error.config || {}) as RequestConfig;
    if (
      status === 401 &&
      !originalConfig.__isRetry &&
      !originalConfig.__isRefresh &&
      !originalConfig.skipAuthRecovery
    ) {
      if (!refreshTokenPromise) {
        refreshTokenPromise = service
          .post(API.refreshToken, undefined, { skipTokenBarrier: true, __isRefresh: true } as RequestConfig)
          .then(() => undefined)
          .catch(async () => {
            const isOnLoginPage = typeof window !== 'undefined' && isLoginBrowserPath(window.location.pathname);
            if (!isOnLoginPage) {
              try {
                await service.post(API.logout, undefined, {
                  skipTokenBarrier: true,
                  __isRefresh: true,
                } as RequestConfig);
              } catch (_error) {
                // ignore logout error
              }
              if (typeof window !== 'undefined') {
                window.location.href = `${getBrowserPath(APP_ROUTES.login)}?next=${encodeURIComponent(captureReturnPath())}`;
              }
            }
            throw {
              __refreshError: true,
              originalData: (error as AxiosError).response?.data,
            };
          })
          .finally(() => {
            refreshTokenPromise = null;
          });
      }
      return refreshTokenPromise.then(() =>
        service({
          ...(originalConfig || {}),
          __isRetry: true,
        } as RequestConfig),
      );
    }
    return Promise.reject(error);
  },
);

type RequestType = {
  url: string;
  method: string;
  data?: object;
  config?: RequestConfig;
  reTry?: boolean;
  withStatus?: boolean;
};
const request = async ({ url, method, data = {}, config = {}, withStatus = false }: RequestType) => {
  const body = method.toUpperCase() === 'GET' ? { params: data } : { data };
  try {
    const response = await service({ url, method, ...body, ...config });
    return withStatus ? { data: response.data, status: response.status } : response?.data;
  } catch (error) {
    if (error && typeof error === 'object' && '__refreshError' in error) {
      const originalData = (error as { originalData?: unknown }).originalData;
      if (originalData && typeof originalData === 'object' && !Array.isArray(originalData)) {
        throw withHttpStatus(originalData, 401);
      }
      throw {
        detail: typeof originalData === 'string' ? originalData : 'Not authenticated',
        httpStatus: 401,
      } satisfies RequestErrorPayload;
    }
    const axiosError = error as AxiosError;
    const responseData = axiosError.response?.data;
    const httpStatus = axiosError.response?.status;
    if (responseData && typeof responseData === 'object' && !Array.isArray(responseData)) {
      throw withHttpStatus(responseData, httpStatus);
    }
    if (responseData) {
      throw { detail: String(responseData), httpStatus } satisfies RequestErrorPayload;
    }
    throw { detail: axiosError.message || 'Network Error', httpStatus } satisfies RequestErrorPayload;
  }
};

const requestGet = (url: string, data?: object, config: RequestConfig = {}) =>
  request({ url, data, config, method: 'GET' });
const requestPut = (url: string, data?: object, config: RequestConfig = {}) =>
  request({ url, data, config, method: 'PUT' });
const requestPost = (url: string, data?: object, config: RequestConfig = {}) =>
  request({ url, data, config, method: 'POST' });
const requestPatch = (url: string, data?: object, config: RequestConfig = {}) =>
  request({ url, data, config, method: 'PATCH' });
const requestDelete = (url: string, data?: object, config: RequestConfig = {}) =>
  request({ url, data, config, method: 'DELETE' });

const Request = {
  get: requestGet,
  put: requestPut,
  post: requestPost,
  postWithStatus: <T>(url: string, data?: object, config: RequestConfig = {}): Promise<{ data: T; status: number }> =>
    request({ url, data, config, method: 'POST', withStatus: true }),
  patch: requestPatch,
  delete: requestDelete,
  cancels: cancelSources,
};

export default Request;
