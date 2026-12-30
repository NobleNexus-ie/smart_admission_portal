import axios, { type AxiosError, type InternalAxiosRequestConfig } from 'axios';
import {
  clearAuth,
  getAccessToken,
  getRefreshToken,
  getUserRole,
  setTokens,
} from '@/lib/auth';

const API_URL = import.meta.env.VITE_API_URL || 'http://localhost:8000/api/v1';

export const apiClient = axios.create({
  baseURL: API_URL,
  headers: { 'Content-Type': 'application/json' },
});

apiClient.interceptors.request.use((config: InternalAxiosRequestConfig) => {
  const token = getAccessToken();
  if (token) {
    config.headers.Authorization = `Bearer ${token}`;
  }
  if (config.data instanceof FormData) {
    delete config.headers['Content-Type'];
  }
  return config;
});

let isRefreshing = false;
let failedQueue: Array<{
  resolve: (token: string) => void;
  reject: (err: unknown) => void;
}> = [];

function processQueue(error: unknown, token: string | null) {
  failedQueue.forEach((p) => {
    if (error) p.reject(error);
    else if (token) p.resolve(token);
  });
  failedQueue = [];
}

apiClient.interceptors.response.use(
  (response) => response,
  async (error: AxiosError) => {
    if (!error.response && error.message === 'Network Error') {
      const friendly = new Error(
        'Unable to connect to the server. Please check your internet connection and try again.',
      );
      (friendly as any).isNetworkError = true;
      return Promise.reject(friendly);
    }

    if (error.code === 'ECONNABORTED') {
      const friendly = new Error(
        'The request took too long. Please try again in a moment.',
      );
      (friendly as any).isNetworkError = true;
      return Promise.reject(friendly);
    }

    const original = error.config as (InternalAxiosRequestConfig & {
      _retry?: boolean;
    }) | undefined;

    if (error.response?.status === 500) {
      const friendly = new Error(
        'Something went wrong on our end. Please try again shortly.',
      );
      return Promise.reject(friendly);
    }

    if (error.response?.status !== 401 || !original) {
      return Promise.reject(error);
    }

    // Don't try refresh or redirect on auth endpoints themselves
    const reqUrl = original.url ?? '';
    if (
      reqUrl.includes('/auth/login') ||
      reqUrl.includes('/auth/staff/login') ||
      reqUrl.includes('/auth/refresh') ||
      reqUrl.includes('/auth/staff/refresh')
    ) {
      return Promise.reject(error);
    }

    const role = getUserRole();
    const responseData = error.response.data as
      | { error?: string; detail?: string }
      | undefined;
    const errMsg = String(responseData?.error ?? responseData?.detail ?? '').toLowerCase();
    const isDeletedAccount = errMsg.includes('no longer exists');

    if (original._retry || isDeletedAccount) {
      clearAuth();
      redirectToLogin(role);
      return Promise.reject(error);
    }

    if (isRefreshing) {
      return new Promise((resolve, reject) => {
        failedQueue.push({
          resolve: (token: string) => {
            original.headers.Authorization = `Bearer ${token}`;
            resolve(apiClient(original));
          },
          reject,
        });
      });
    }

    const refresh = getRefreshToken();
    if (!refresh) {
      clearAuth();
      redirectToLogin(role);
      return Promise.reject(error);
    }

    original._retry = true;
    isRefreshing = true;

    try {
      const refreshPath =
        role === 'staff' ? '/auth/staff/refresh' : '/auth/refresh';
      const { data } = await axios.post(`${API_URL}${refreshPath}`, {
        refresh_token: refresh,
      });
      const newAccess = data.access_token as string;
      const newRefresh = (data.refresh_token as string) || refresh;
      setTokens(newAccess, newRefresh);
      processQueue(null, newAccess);
      original.headers.Authorization = `Bearer ${newAccess}`;
      return apiClient(original);
    } catch (refreshError) {
      processQueue(refreshError, null);
      clearAuth();
      redirectToLogin(role);
      return Promise.reject(refreshError);
    } finally {
      isRefreshing = false;
    }
  },
);

function redirectToLogin(roleOverride?: string | null) {
  const role = roleOverride ?? getUserRole();
  const path = role === 'staff' ? '/staff/login' : '/login';
  if (
    window.location.pathname !== path &&
    window.location.pathname !== '/login' &&
    window.location.pathname !== '/staff/login'
  ) {
    window.location.href = path;
  }
}

export default apiClient;
