/** Axios 实例 + 拦截器 */
import axios from 'axios';
import { config } from '@/config';

const API_BASE_URL = config.apiBaseUrl;
export const API_PREFIX = '/api/v1';

const client = axios.create({
  baseURL: API_BASE_URL,
  headers: { 'Content-Type': 'application/json' },
});

// 请求拦截器 - 自动附带 token
client.interceptors.request.use((config) => {
  const token = localStorage.getItem('token');
  if (token) {
    config.headers.Authorization = `Bearer ${token}`;
  }
  return config;
});

// 只有已登录会话失效才跳转；登录表单自己的 401 留给页面展示。
client.interceptors.response.use(
  (response) => response,
  (error) => {
    if (error.response?.status === 401 && localStorage.getItem('token')) {
      localStorage.removeItem('token');
      window.location.href = '/';
    }
    return Promise.reject(error);
  }
);

export default client;
