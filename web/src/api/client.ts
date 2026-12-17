import { useEffect, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import type { JobCheckItem, JobDetail, JobSummary, ProjectSummary, StatsResponse } from '../types';

async function fetchJson<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, init);
  if (!res.ok) {
    const body = await res.text();
    throw new Error(`${res.status}: ${body || res.statusText}`);
  }
  return res.json() as Promise<T>;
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
  getArtifact: (project: string, jobId: string, artifactPath: string) =>
    fetchJson<{ path: string; content: string; size: number }>(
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
