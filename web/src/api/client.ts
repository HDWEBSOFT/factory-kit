import { useEffect, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import type {
  BacklogResponse,
  HerdrStatusResponse,
  IdeaDocumentResponse,
  JobAgentResponse,
  JobCheckItem,
  JobDetail,
  JobSummary,
  JobUsageDetail,
  ProjectSummary,
  ProjectTrackerStatus,
  RemoteMachinesResponse,
  SearchResponse,
  StatsResponse,
  VerifyQueueState,
} from '../types';

let cachedCsrfToken: string | null = null;

async function getCsrfToken(): Promise<string> {
  if (cachedCsrfToken) return cachedCsrfToken;
  const meta = document.querySelector<HTMLMetaElement>('meta[name="factory-csrf"]');
  if (meta?.content) {
    cachedCsrfToken = meta.content;
    return cachedCsrfToken;
  }
  const res = await fetch('/api/csrf-token');
  if (res.ok) {
    const data = (await res.json()) as { token?: string };
    if (data.token) {
      cachedCsrfToken = data.token;
      return cachedCsrfToken;
    }
  }
  return '';
}

async function fetchJson<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, init);
  if (!res.ok) {
    const body = await res.text();
    try {
      const parsed = JSON.parse(body) as { detail?: string | { message?: string; code?: string } };
      if (typeof parsed.detail === 'string') {
        throw new Error(parsed.detail);
      }
      if (parsed.detail && typeof parsed.detail === 'object' && parsed.detail.message) {
        throw new Error(parsed.detail.message);
      }
    } catch (err) {
      if (err instanceof Error && err.message && !body.startsWith('{')) {
        throw err;
      }
      if (err instanceof Error && body.startsWith('{') && err.message !== body) {
        throw err;
      }
    }
    throw new Error(`${res.status}: ${body || res.statusText}`);
  }
  return res.json() as Promise<T>;
}

async function postAuthedJson<T>(url: string, body?: unknown): Promise<T> {
  const token = await getCsrfToken();
  return fetchJson<T>(url, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'X-Factory-Token': token,
    },
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
}

export const api = {
  getProjects: () => fetchJson<{ projects: ProjectSummary[] }>('/api/projects'),
  getJobs: (params: { project?: string; exclude?: string[]; stage?: string; decision?: string; q?: string }) => {
    const sp = new URLSearchParams();
    if (params.project && params.project !== 'all') sp.set('project', params.project);
    if (params.exclude && params.exclude.length > 0) sp.set('exclude', params.exclude.join(','));
    if (params.stage && params.stage !== 'all') sp.set('stage', params.stage);
    if (params.decision && params.decision !== 'all') sp.set('decision', params.decision);
    if (params.q) sp.set('q', params.q);
    return fetchJson<{ jobs: JobSummary[]; total: number }>(`/api/jobs?${sp.toString()}`);
  },
  getJobDetail: (project: string, jobId: string) =>
    fetchJson<JobDetail>(`/api/jobs/${encodeURIComponent(project)}/${encodeURIComponent(jobId)}`),
  syncJobUsage: (project: string, jobId: string) =>
    postAuthedJson<JobUsageDetail & { project: string; job_id: string }>(
      `/api/jobs/${encodeURIComponent(project)}/${encodeURIComponent(jobId)}/usage/sync`,
    ),
  getArtifact: (project: string, jobId: string, artifactPath: string) =>
    fetchJson<{ path: string; content: string; size: number; source?: 'disk' | 'db'; truncated?: boolean }>(
      `/api/jobs/${encodeURIComponent(project)}/${encodeURIComponent(jobId)}/artifacts/${artifactPath}`,
    ),
  getChecks: (project?: string, status: string = 'open', exclude?: string[]) => {
    const sp = new URLSearchParams({ status });
    if (project && project !== 'all') sp.set('project', project);
    if (exclude && exclude.length > 0) sp.set('exclude', exclude.join(','));
    return fetchJson<{ checks: JobCheckItem[] }>(`/api/checks?${sp.toString()}`);
  },
  verifyCheck: (project: string, jobId: string, ac: string, note?: string) =>
    fetchJson(`/api/checks/${encodeURIComponent(project)}/${encodeURIComponent(jobId)}/${encodeURIComponent(ac)}/verify`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ note: note || null }),
    }),
  failCheck: (project: string, jobId: string, ac: string, note?: string) =>
    fetchJson(`/api/checks/${encodeURIComponent(project)}/${encodeURIComponent(jobId)}/${encodeURIComponent(ac)}/fail`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ note: note || null }),
    }),
  verifyAllChecks: (project: string, jobId: string, note?: string) =>
    fetchJson(`/api/checks/${encodeURIComponent(project)}/${encodeURIComponent(jobId)}/verify-all`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ note: note || null }),
    }),
  getStats: (project?: string, exclude?: string[]) => {
    const sp = new URLSearchParams();
    if (project && project !== 'all') sp.set('project', project);
    if (exclude && exclude.length > 0) sp.set('exclude', exclude.join(','));
    return fetchJson<StatsResponse>(`/api/stats?${sp.toString()}`);
  },
  syncAll: () => fetchJson('/api/sync-all', { method: 'POST' }),
  getHerdrStatus: () => fetchJson<HerdrStatusResponse>('/api/herdr/status'),
  getVerifyQueue: () => fetchJson<VerifyQueueState>('/api/verify-queue'),
  getMachines: (refresh = false) =>
    fetchJson<RemoteMachinesResponse>(refresh ? '/api/machines?refresh=true' : '/api/machines'),
  getJobAgent: (project: string, jobId: string) =>
    fetchJson<JobAgentResponse>(`/api/jobs/${encodeURIComponent(project)}/${encodeURIComponent(jobId)}/agent`),
  bindJobAgent: (project: string, jobId: string, paneId: string | null) =>
    postAuthedJson<{ job_id: string; runtime: unknown }>(
      `/api/jobs/${encodeURIComponent(project)}/${encodeURIComponent(jobId)}/agent/bind`,
      { pane_id: paneId },
    ),
  promptJobAgent: (project: string, jobId: string, text: string, force = false) =>
    postAuthedJson<{ ok: boolean; pane_id: string; status_before: string }>(
      `/api/jobs/${encodeURIComponent(project)}/${encodeURIComponent(jobId)}/agent/prompt`,
      { text, force },
    ),
  sendJobAgentKeys: (project: string, jobId: string, keys: string[]) =>
    postAuthedJson<{ ok: boolean; pane_id: string; keys: string[] }>(
      `/api/jobs/${encodeURIComponent(project)}/${encodeURIComponent(jobId)}/agent/keys`,
      { keys },
    ),
  focusJobAgent: (project: string, jobId: string) =>
    postAuthedJson<{ ok: boolean; pane_id: string }>(
      `/api/jobs/${encodeURIComponent(project)}/${encodeURIComponent(jobId)}/agent/focus`,
    ),
  syncJobTracker: (project: string, jobId: string, opts?: { force?: boolean; dry_run?: boolean }) =>
    postAuthedJson<{
      project: string;
      provider: string;
      synced_count: number;
      unchanged_count: number;
      error_count: number;
      errors: Array<{ entity_type: string; entity_key: string; error: string }>;
    }>(`/api/jobs/${encodeURIComponent(project)}/${encodeURIComponent(jobId)}/tracker/sync`, opts ?? {}),
  linkJobTracker: (project: string, jobId: string, externalId: string, url?: string) =>
    postAuthedJson<{ external_id: string; url: string | null }>(
      `/api/jobs/${encodeURIComponent(project)}/${encodeURIComponent(jobId)}/tracker/link`,
      { external_id: externalId, url: url || null },
    ),
  setTrackerMode: (project: string, syncMode: 'auto' | 'manual') =>
    postAuthedJson<ProjectTrackerStatus>(
      `/api/projects/${encodeURIComponent(project)}/tracker/mode`,
      { sync_mode: syncMode },
    ),
  searchArtifacts: (params: { q: string; project?: string; exclude?: string[]; limit?: number }) => {
    const sp = new URLSearchParams({ q: params.q });
    if (params.project && params.project !== 'all') sp.set('project', params.project);
    if (params.exclude && params.exclude.length > 0) sp.set('exclude', params.exclude.join(','));
    if (params.limit) sp.set('limit', String(params.limit));
    return fetchJson<SearchResponse>(`/api/search?${sp.toString()}`);
  },
  getBacklog: (params: { project?: string; exclude?: string[]; status?: string; q?: string } = {}) => {
    const sp = new URLSearchParams();
    if (params.project && params.project !== 'all') sp.set('project', params.project);
    if (params.exclude && params.exclude.length > 0) sp.set('exclude', params.exclude.join(','));
    if (params.status && params.status !== 'all') sp.set('status', params.status);
    if (params.q) sp.set('q', params.q);
    const qs = sp.toString();
    return fetchJson<BacklogResponse>(qs ? `/api/backlog?${qs}` : '/api/backlog');
  },
  getIdeaDocument: (project: string, relPath: string) =>
    fetchJson<IdeaDocumentResponse>(
      `/api/projects/${encodeURIComponent(project)}/ideas/${relPath
        .split('/')
        .map((seg) => encodeURIComponent(seg))
        .join('/')}`,
    ),
  promptProjectAgent: (project: string, paneId: string, text: string, force = false) =>
    postAuthedJson<{ ok: boolean; pane_id: string; status_before: string }>(
      `/api/projects/${encodeURIComponent(project)}/agent/prompt`,
      { pane_id: paneId, text, force },
    ),
};

export function useBoardStream(): boolean {
  const qc = useQueryClient();
  const [connected, setConnected] = useState(false);

  useEffect(() => {
    const es = new EventSource('/api/events/stream');
    es.addEventListener('ready', () => setConnected(true));
    es.addEventListener('ping', () => setConnected(true));
    es.addEventListener('board.updated', () => {
      void qc.invalidateQueries();
    });
    es.addEventListener('runtime.updated', () => {
      void qc.invalidateQueries({ queryKey: ['herdr-status'] });
      void qc.invalidateQueries({ queryKey: ['verify-queue'] });
      void qc.invalidateQueries({ queryKey: ['machines'] });
      void qc.invalidateQueries({ queryKey: ['job-agent'] });
    });
    es.onerror = () => setConnected(false);
    return () => {
      es.close();
    };
  }, [qc]);

  return connected;
}

export function formatDuration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined) return '—';
  const s = Math.max(0, Math.floor(seconds));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  const remS = s % 60;
  if (m < 60) return `${m}m ${remS}s`;
  const h = Math.floor(m / 60);
  const remM = m % 60;
  return `${h}h ${remM}m`;
}

export function formatTokens(count: number | null | undefined): string {
  if (count === null || count === undefined) return '—';
  const n = Math.max(0, Math.round(count));
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}K`;
  return String(n);
}

export function formatUsd(amount: number | null | undefined): string {
  if (amount === null || amount === undefined) return '—';
  const v = Number(amount);
  if (!Number.isFinite(v) || v <= 0) return '$0.00';
  if (v < 0.01) return `$${v.toFixed(4)}`;
  return `$${v.toFixed(2)}`;
}
