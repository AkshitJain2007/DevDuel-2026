import type { CreatePingInput, Quest, UserProfile } from '../types/app';

const API_BASE_URL = import.meta.env.VITE_API_BASE_URL?.replace(/\/$/, '');

export class ApiError extends Error {
  constructor(
    message: string,
    public readonly status: number,
  ) {
    super(message);
    this.name = 'ApiError';
  }
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  if (!API_BASE_URL) {
    throw new Error('VITE_API_BASE_URL is not configured. Add it to .env.local.');
  }

  const response = await fetch(`${API_BASE_URL}${path}`, {
    ...init,
    headers: {
      'Content-Type': 'application/json',
      ...init.headers,
    },
  });

  if (!response.ok) {
    const message = await response.text().catch(() => 'Request failed');
    throw new ApiError(message || 'Request failed', response.status);
  }

  if (response.status === 204) return undefined as T;
  return (await response.json()) as T;
}

/** Backend-ready API functions. Connect these to the final backend contract. */
export const api = {
  registerUser: (profile: UserProfile) =>
    request<UserProfile>('/users', {
      method: 'POST',
      body: JSON.stringify(profile),
    }),

  getPickrQuests: () => request<Quest[]>('/quests'),

  getPings: () => request<{ pending: Quest[]; completed: Quest[] }>('/pings'),

  createPing: (input: CreatePingInput) =>
    request<Quest>('/pings', {
      method: 'POST',
      body: JSON.stringify(input),
    }),

  completePing: (pingId: string) =>
    request<Quest>(`/pings/${encodeURIComponent(pingId)}/complete`, {
      method: 'POST',
    }),
};
