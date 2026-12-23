export type SessionBootstrap = {
  authenticated: boolean;
  user: User | null;
  csrf_token: string;
  api_base: string;
  mount_path: string;
  authentication_mode: 'local_password' | 'trusted_header';
  features: { registration: boolean; local_password: boolean; demo: boolean };
};

export type User = {
  id: string;
  email: string;
  full_name: string;
  organization: string;
  job_title: string;
  phone: string;
  status: string;
  roles: string[];
  preferred_color_mode: 'light' | 'dark' | 'system';
  email_verified: boolean;
};

export class ApiError extends Error {
  status: number;
  reference?: string;
  code?: string;
  constructor(message: string, status: number, reference?: string, code?: string) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.reference = reference;
    this.code = code;
  }
}

let csrf = '';
let apiBase = document.querySelector<HTMLMetaElement>('meta[name="api-base"]')?.content || '/api/ui/v1';
export function setApiSession(value: SessionBootstrap) {
  csrf = value.csrf_token;
  apiBase = value.api_base || '/api/ui/v1';
}
export const apiBasePath = () => apiBase;

let sessionEnded: (() => void) | null = null;
/** Calls the handler when the server no longer accepts the session. Returns a function that stops it. */
export function onSessionEnded(handler: () => void) {
  sessionEnded = handler;
  return () => { if (sessionEnded === handler) sessionEnded = null; };
}

export async function api<T>(path: string, options: RequestInit = {}): Promise<T> {
  const headers = new Headers(options.headers);
  const isForm = typeof FormData !== 'undefined' && options.body instanceof FormData;
  if (!isForm && options.body !== undefined && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }
  if (csrf && options.method && !['GET', 'HEAD', 'OPTIONS'].includes(options.method.toUpperCase())) {
    headers.set('X-CSRF-Token', csrf);
  }
  headers.set('Accept', 'application/json');
  let response: Response;
  try {
    response = await fetch(`${apiBase}${path}`, {
      ...options,
      headers,
      credentials: 'same-origin',
      cache: 'no-store',
    });
  } catch {
    throw new ApiError('The server could not be reached. Check your connection and try again.', 0);
  }
  if (!response.ok) {
    // Sign-in requests answer 401 for a wrong password, which is not an ended session.
    if (response.status === 401 && !path.startsWith('/auth/')) sessionEnded?.();
    let message = 'The request could not be completed.';
    try {
      const body = await response.json() as { detail?: unknown; message?: unknown; reference_id?: unknown; code?: unknown };
      if (typeof body.detail === 'string') message = body.detail;
      else if (typeof body.message === 'string') message = body.message;
      const reference = typeof body.reference_id === 'string' ? body.reference_id : response.headers.get('X-Support-Reference') || undefined;
      throw new ApiError(message, response.status, reference, typeof body.code === 'string' ? body.code : undefined);
    } catch (error) {
      if (error instanceof ApiError) throw error;
      throw new ApiError(message, response.status, response.headers.get('X-Support-Reference') || undefined);
    }
  }
  if (response.status === 204) return undefined as T;
  return response.json() as Promise<T>;
}

export const post = <T>(path: string, body?: unknown) => api<T>(path, {
  method: 'POST',
  body: body instanceof FormData ? body : JSON.stringify(body ?? {}),
});
export const put = <T>(path: string, body: unknown) => api<T>(path, { method: 'PUT', body: JSON.stringify(body) });
export const patch = <T>(path: string, body: unknown) => api<T>(path, { method: 'PATCH', body: JSON.stringify(body) });
export const del = <T>(path: string) => api<T>(path, { method: 'DELETE' });

export async function preauthPost<T>(path: string, body: Record<string, unknown>): Promise<T> {
  const { csrf_token } = await api<{ csrf_token: string }>('/auth/preauth');
  return post<T>(path, { ...body, csrf_token });
}
