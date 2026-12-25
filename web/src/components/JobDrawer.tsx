import React, { useCallback, useEffect, useRef, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { X, ExternalLink, Check, AlertTriangle, RefreshCw, Link2 } from 'lucide-react';
import { api, formatDuration, formatTokens, formatUsd } from '../api/client';
import type { HerdrAgentInfo, JobSummary } from '../types';
import { AgentPanel } from './AgentPanel';
import { MarkdownView } from './MarkdownView';
import { UsagePanel } from './UsagePanel';

interface JobDrawerProps {
  job: JobSummary | null;
  onClose: () => void;
  herdrAgents?: HerdrAgentInfo[];
  initialTarget?: { tab: DrawerTab; artifact?: string } | null;
}

export type DrawerTab = 'overview' | 'usage' | 'agent' | 'spec' | 'build' | 'reviews' | 'verify' | 'artifacts' | 'checks';

const DRAWER_WIDTH_STORAGE_KEY = 'factory-kit-drawer-width';
const DEFAULT_DRAWER_WIDTH = 768;
const MIN_DRAWER_WIDTH = 420;

function getMaxDrawerWidth(): number {
  if (typeof window === 'undefined') return 1200;
  return Math.max(MIN_DRAWER_WIDTH, window.innerWidth - 48);
}

function clampDrawerWidth(width: number): number {
  return Math.min(getMaxDrawerWidth(), Math.max(MIN_DRAWER_WIDTH, Math.round(width)));
}

function loadInitialDrawerWidth(): number {
  try {
    const raw = localStorage.getItem(DRAWER_WIDTH_STORAGE_KEY);
    if (raw) {
      const parsed = Number(raw);
      if (Number.isFinite(parsed) && parsed > 0) {
        return clampDrawerWidth(parsed);
      }
    }
  } catch {
    // ignore storage failures
  }
  return clampDrawerWidth(DEFAULT_DRAWER_WIDTH);
}

function saveDrawerWidth(width: number): void {
  try {
    localStorage.setItem(DRAWER_WIDTH_STORAGE_KEY, String(width));
  } catch {
    // ignore storage failures
  }
}

export const JobDrawer: React.FC<JobDrawerProps> = ({ job, onClose, herdrAgents = [], initialTarget = null }) => {
  const qc = useQueryClient();
  const [tab, setTab] = useState<DrawerTab>('overview');
  const [selectedReview, setSelectedReview] = useState<string>('');
  const [selectedArtifact, setSelectedArtifact] = useState<string>('');
  const [selectedLogFile, setSelectedLogFile] = useState<string>('verify.log');
  const [liveLogText, setLiveLogText] = useState<string>('');
  const [liveLogMeta, setLiveLogMeta] = useState<{ source?: 'disk' | 'db'; truncated?: boolean }>({});
  const [showLinkInput, setShowLinkInput] = useState<boolean>(false);
  const [linkTaskId, setLinkTaskId] = useState<string>('');
  const [trackerFeedback, setTrackerFeedback] = useState<string | null>(null);
  const [usageSyncError, setUsageSyncError] = useState<string | null>(null);
  const [drawerWidth, setDrawerWidth] = useState<number>(loadInitialDrawerWidth);
  const [isResizing, setIsResizing] = useState<boolean>(false);
  const justResizedRef = useRef<boolean>(false);
  const resizeCleanupRef = useRef<(() => void) | null>(null);

  const detailQuery = useQuery({
    queryKey: ['job-detail', job?.project, job?.id],
    queryFn: () => api.getJobDetail(job!.project, job!.id),
    enabled: Boolean(job),
  });

  const detail = detailQuery.data;

  const decisionArtifact = useQuery({
    queryKey: ['artifact', job?.project, job?.id, 'decision.md'],
    queryFn: () => api.getArtifact(job!.project, job!.id, 'decision.md'),
    enabled: Boolean(job && tab === 'overview' && detail?.artifacts.includes('decision.md')),
  });

  const specArtifact = useQuery({
    queryKey: ['artifact', job?.project, job?.id, 'spec.md'],
    queryFn: () => api.getArtifact(job!.project, job!.id, 'spec.md'),
    enabled: Boolean(job && tab === 'spec' && detail?.artifacts.includes('spec.md')),
  });

  const buildArtifact = useQuery({
    queryKey: ['artifact', job?.project, job?.id, 'build.md'],
    queryFn: () => api.getArtifact(job!.project, job!.id, 'build.md'),
    enabled: Boolean(job && tab === 'build' && detail?.artifacts.includes('build.md')),
  });

  const verifyArtifact = useQuery({
    queryKey: ['artifact', job?.project, job?.id, 'verify.md'],
    queryFn: () => api.getArtifact(job!.project, job!.id, 'verify.md'),
    enabled: Boolean(job && tab === 'verify' && detail?.artifacts.includes('verify.md')),
  });

  const reviewArtifact = useQuery({
    queryKey: ['artifact', job?.project, job?.id, selectedReview],
    queryFn: () => api.getArtifact(job!.project, job!.id, selectedReview),
    enabled: Boolean(job && tab === 'reviews' && selectedReview),
  });

  const anyArtifact = useQuery({
    queryKey: ['artifact', job?.project, job?.id, selectedArtifact],
    queryFn: () => api.getArtifact(job!.project, job!.id, selectedArtifact),
    enabled: Boolean(job && tab === 'artifacts' && selectedArtifact),
  });

  const verifyMut = useMutation({
    mutationFn: ({ ac }: { ac: string }) => api.verifyCheck(job!.project, job!.id, ac),
    onSuccess: () => void qc.invalidateQueries(),
  });

  const failMut = useMutation({
    mutationFn: ({ ac }: { ac: string }) => api.failCheck(job!.project, job!.id, ac, 'Marked failed from dashboard'),
    onSuccess: () => void qc.invalidateQueries(),
  });

  const verifyAllMut = useMutation({
    mutationFn: () => api.verifyAllChecks(job!.project, job!.id),
    onSuccess: () => void qc.invalidateQueries(),
  });

  const trackerSyncMut = useMutation({
    mutationFn: (force: boolean) => api.syncJobTracker(job!.project, job!.id, { force }),
    onSuccess: (res) => {
      if (res.error_count > 0 && res.errors[0]) {
        setTrackerFeedback(`Error: ${res.errors[0].error}`);
      } else if (res.synced_count > 0) {
        setTrackerFeedback(`Synced (${res.synced_count} updated)`);
      } else {
        setTrackerFeedback('Already up to date');
      }
      void qc.invalidateQueries();
    },
    onError: (err) => {
      setTrackerFeedback(err instanceof Error ? err.message : 'Tracker sync failed');
    },
  });

  const trackerLinkMut = useMutation({
    mutationFn: (externalId: string) => api.linkJobTracker(job!.project, job!.id, externalId),
    onSuccess: (res) => {
      setShowLinkInput(false);
      setLinkTaskId('');
      setTrackerFeedback(`Linked to ${res.external_id}`);
      void qc.invalidateQueries();
    },
    onError: (err) => {
      setTrackerFeedback(err instanceof Error ? err.message : 'Failed to link task');
    },
  });

  const trackerModeMut = useMutation({
    mutationFn: (nextMode: 'auto' | 'manual') => api.setTrackerMode(job!.project, nextMode),
    onSuccess: (res) => {
      setTrackerFeedback(`Sync mode switched to ${res.sync_mode}`);
      void qc.invalidateQueries();
    },
    onError: (err) => {
      setTrackerFeedback(err instanceof Error ? err.message : 'Failed to change sync mode');
    },
  });

  const usageSyncMut = useMutation({
    mutationFn: () => api.syncJobUsage(job!.project, job!.id),
    onSuccess: () => {
      setUsageSyncError(null);
      void qc.invalidateQueries();
    },
    onError: (err) => {
      setUsageSyncError(err instanceof Error ? err.message : 'Failed to scan transcripts');
    },
  });

  useEffect(() => {
    setSelectedReview('');
    setSelectedArtifact('');
    setSelectedLogFile('verify.log');
    setLiveLogText('');
    setLiveLogMeta({});
    setShowLinkInput(false);
    setLinkTaskId('');
    setTrackerFeedback(null);
    setUsageSyncError(null);
    if (initialTarget) {
      setTab(initialTarget.tab);
      if (initialTarget.artifact) {
        if (initialTarget.tab === 'reviews') {
          setSelectedReview(initialTarget.artifact);
        } else if (initialTarget.tab === 'artifacts') {
          setSelectedArtifact(initialTarget.artifact);
        }
      }
    }
  }, [job?.project, job?.id, initialTarget]);

  useEffect(() => {
    if (!detail) return;
    const revFiles = detail.artifacts.filter((a) => a.startsWith('round-') && a.endsWith('.md'));
    if (revFiles.length > 0 && !selectedReview) {
      setSelectedReview(revFiles[revFiles.length - 1]);
    }
    if (detail.artifacts.length > 0 && (!selectedArtifact || !detail.artifacts.includes(selectedArtifact))) {
      setSelectedArtifact(detail.artifacts[0]);
    }
  }, [detail, selectedReview, selectedArtifact]);

  useEffect(() => {
    if (!job || tab !== 'verify') return;
    setLiveLogText('');
    setLiveLogMeta({});
    const es = new EventSource(
      `/api/jobs/${encodeURIComponent(job.project)}/${encodeURIComponent(job.id)}/logs/stream?file=${encodeURIComponent(selectedLogFile)}`,
    );
    es.addEventListener('log', (ev) => {
      try {
        const parsed = JSON.parse((ev as MessageEvent).data) as {
          chunk: string;
          source?: 'disk' | 'db';
          truncated?: boolean;
        };
        setLiveLogText((prev) => prev + parsed.chunk);
        setLiveLogMeta({ source: parsed.source, truncated: parsed.truncated });
      } catch {
        // ignore parse issues
      }
    });
    return () => es.close();
  }, [job, tab, selectedLogFile]);

  useEffect(() => {
    const onResize = () => {
      setDrawerWidth((prev) => clampDrawerWidth(prev));
    };
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, []);

  useEffect(() => {
    if (!job) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        onClose();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [job, onClose]);

  useEffect(() => {
    return () => {
      resizeCleanupRef.current?.();
      resizeCleanupRef.current = null;
    };
  }, []);

  const handleResizeStart = useCallback(
    (e: React.PointerEvent<HTMLDivElement>) => {
      e.preventDefault();
      e.stopPropagation();

      resizeCleanupRef.current?.();

      const startX = e.clientX;
      const startWidth = drawerWidth;
      let latestWidth = startWidth;
      const prevCursor = document.body.style.cursor;
      const prevUserSelect = document.body.style.userSelect;

      setIsResizing(true);
      document.body.style.cursor = 'col-resize';
      document.body.style.userSelect = 'none';

      const cleanup = () => {
        window.removeEventListener('pointermove', onPointerMove);
        window.removeEventListener('pointerup', onPointerEnd);
        window.removeEventListener('pointercancel', onPointerEnd);
        document.body.style.cursor = prevCursor;
        document.body.style.userSelect = prevUserSelect;
        setIsResizing(false);
        resizeCleanupRef.current = null;
      };

      const onPointerMove = (moveEvent: PointerEvent) => {
        latestWidth = clampDrawerWidth(startWidth + (startX - moveEvent.clientX));
        setDrawerWidth(latestWidth);
      };

      const onPointerEnd = () => {
        cleanup();
        saveDrawerWidth(latestWidth);
        justResizedRef.current = true;
        window.setTimeout(() => {
          justResizedRef.current = false;
        }, 0);
      };

      resizeCleanupRef.current = cleanup;
      window.addEventListener('pointermove', onPointerMove);
      window.addEventListener('pointerup', onPointerEnd);
      window.addEventListener('pointercancel', onPointerEnd);
    },
    [drawerWidth],
  );

  const resetDrawerWidth = useCallback(() => {
    const next = clampDrawerWidth(DEFAULT_DRAWER_WIDTH);
    setDrawerWidth(next);
    saveDrawerWidth(next);
  }, []);

  const handleResizeKeyDown = useCallback(
    (e: React.KeyboardEvent<HTMLDivElement>) => {
      if (e.key === 'ArrowLeft') {
        e.preventDefault();
        setDrawerWidth((prev) => {
          const next = clampDrawerWidth(prev + 32);
          saveDrawerWidth(next);
          return next;
        });
      } else if (e.key === 'ArrowRight') {
        e.preventDefault();
        setDrawerWidth((prev) => {
          const next = clampDrawerWidth(prev - 32);
          saveDrawerWidth(next);
          return next;
        });
      } else if (e.key === 'Enter' || e.key === '0') {
        e.preventDefault();
        resetDrawerWidth();
      }
    },
    [resetDrawerWidth],
  );

  if (!job) return null;

  const logFiles = detail?.artifacts.filter((a) => a.endsWith('.log')) ?? ['verify.log'];
  const reviewFiles = detail?.artifacts.filter((a) => a.startsWith('round-') && a.endsWith('.md')) ?? [];
  const boundAgent = job.runtime?.pane_id ? herdrAgents.find((a) => a.pane_id === job.runtime?.pane_id) : undefined;
  const agentNeedsAttention = boundAgent?.status === 'blocked' || job.stage === 'needs-human';

  return (
    <div
      className="fixed inset-0 z-50 flex justify-end bg-black/50 backdrop-blur-xs dark:bg-black/60"
      onClick={() => {
        if (justResizedRef.current) return;
        onClose();
      }}
    >
      <div
        className="relative flex h-full flex-col border-l border-zinc-200 bg-white shadow-2xl dark:border-zinc-800 dark:bg-zinc-950"
        style={{ width: `${drawerWidth}px`, maxWidth: '100vw' }}
        onClick={(e) => e.stopPropagation()}
      >
        <div
          role="separator"
          aria-orientation="vertical"
          aria-label="Resize task detail drawer"
          aria-valuemin={MIN_DRAWER_WIDTH}
          aria-valuemax={getMaxDrawerWidth()}
          aria-valuenow={drawerWidth}
          tabIndex={0}
          title="Drag to resize (double-click to reset)"
          onPointerDown={handleResizeStart}
          onDoubleClick={resetDrawerWidth}
          onKeyDown={handleResizeKeyDown}
          className="group absolute inset-y-0 -left-1.5 z-10 flex w-3 cursor-col-resize touch-none select-none items-center justify-center focus:outline-none"
        >
          <span
            className={`h-full w-0.5 transition-colors ${
              isResizing
                ? 'bg-indigo-500 dark:bg-indigo-400'
                : 'bg-transparent group-hover:bg-indigo-400/70 group-focus-visible:bg-indigo-500 dark:group-hover:bg-indigo-400/60'
            }`}
          />
          <span
            className={`pointer-events-none absolute h-10 w-1 rounded-full transition-colors ${
              isResizing
                ? 'bg-indigo-500 dark:bg-indigo-400'
                : 'bg-zinc-300 group-hover:bg-indigo-500 group-focus-visible:bg-indigo-500 dark:bg-zinc-700 dark:group-hover:bg-indigo-400'
            }`}
          />
        </div>
        <div className="flex items-start justify-between border-b border-zinc-200 px-5 py-4 dark:border-zinc-800">
          <div className="space-y-1">
            <div className="flex flex-wrap items-center gap-2">
              <span className="rounded bg-zinc-100 px-2 py-0.5 font-mono text-xs text-zinc-700 dark:bg-zinc-800 dark:text-zinc-200">
                {job.project}
              </span>
              <span className="font-mono text-xs font-semibold text-indigo-600 dark:text-indigo-300">{job.id}</span>
              <span className="rounded bg-indigo-50 px-2 py-0.5 text-xs text-indigo-700 dark:bg-indigo-500/15 dark:text-indigo-200">
                {job.stage}
              </span>
              {job.decision && (
                <span
                  className={`rounded px-2 py-0.5 text-xs font-medium ${
                    job.decision === 'APPROVE'
                      ? 'bg-emerald-50 text-emerald-700 dark:bg-emerald-500/15 dark:text-emerald-300'
                      : 'bg-amber-50 text-amber-800 dark:bg-amber-500/15 dark:text-amber-300'
                  }`}
                >
                  {job.decision}
                </span>
              )}
            </div>
            <h2 className="text-sm font-semibold text-zinc-900 dark:text-zinc-100">{job.title}</h2>
          </div>
          <button
            onClick={onClose}
            className="rounded-md p-1 text-zinc-500 hover:bg-zinc-100 hover:text-zinc-900 dark:text-zinc-400 dark:hover:bg-zinc-800 dark:hover:text-zinc-100"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <div className="flex flex-wrap gap-1 border-b border-zinc-200 px-5 py-2 text-xs dark:border-zinc-800">
          {(['overview', 'usage', 'agent', 'spec', 'build', 'reviews', 'verify', 'artifacts', 'checks'] as const).map((t) => (
            <button
              key={t}
              onClick={() => setTab(t)}
              className={`inline-flex items-center gap-1.5 rounded-md px-2.5 py-1 capitalize transition ${
                tab === t
                  ? 'bg-zinc-100 text-zinc-900 font-medium dark:bg-zinc-800 dark:text-zinc-100'
                  : 'text-zinc-600 hover:text-zinc-900 dark:text-zinc-400 dark:hover:text-zinc-200'
              }`}
            >
              {t === 'verify'
                ? 'Verify & Log'
                : t === 'usage'
                  ? detail?.usage_detail?.total_tokens
                    ? `Usage (${formatUsd(detail.usage_detail.estimated_cost_usd)})`
                    : 'Usage'
                  : t === 'artifacts'
                    ? `Artifacts (${detail?.artifacts.length ?? 0})`
                    : t === 'checks'
                      ? `Checks (${detail?.checks.length ?? job.total_checks})`
                      : t}
              {t === 'agent' && agentNeedsAttention && (
                <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-amber-500" />
              )}
            </button>
          ))}
        </div>

        <div className="flex-1 overflow-y-auto p-5 text-xs">
          {tab === 'overview' && (
            <div className="space-y-4">
              <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
                <div className="rounded-lg border border-zinc-200 bg-zinc-50 p-3 dark:border-zinc-800 dark:bg-zinc-900/60">
                  <div className="text-zinc-500">Active time</div>
                  <div className="mt-1 font-mono text-sm font-semibold tabular-nums">
                    {formatDuration(job.active_seconds)}
                  </div>
                </div>
                <div className="rounded-lg border border-zinc-200 bg-zinc-50 p-3 dark:border-zinc-800 dark:bg-zinc-900/60">
                  <div className="text-zinc-500">Wait time</div>
                  <div className="mt-1 font-mono text-sm font-semibold tabular-nums">
                    {formatDuration(job.wait_seconds)}
                  </div>
                </div>
                <div className="rounded-lg border border-zinc-200 bg-zinc-50 p-3 dark:border-zinc-800 dark:bg-zinc-900/60">
                  <div className="text-zinc-500">Verify</div>
                  <div className="mt-1 font-mono text-sm font-semibold">
                    {job.verify_status ?? '—'} ({formatDuration(job.verify_duration_s)})
                  </div>
                  {typeof job.verify?.machine === 'string' && job.verify.machine && (
                    <div className="mt-0.5 font-mono text-[10px] text-indigo-600 dark:text-indigo-400">
                      @{job.verify.machine}
                    </div>
                  )}
                </div>
                <div className="rounded-lg border border-zinc-200 bg-zinc-50 p-3 dark:border-zinc-800 dark:bg-zinc-900/60">
                  <div className="text-zinc-500">Rounds</div>
                  <div className="mt-1 font-mono text-sm font-semibold tabular-nums">{job.round}</div>
                </div>
              </div>

              {(detail?.usage_detail?.total_tokens ?? job.usage?.total_tokens ?? 0) > 0 && (
                <button
                  type="button"
                  onClick={() => setTab('usage')}
                  className="flex w-full flex-wrap items-center justify-between gap-2 rounded-lg border border-emerald-200/80 bg-emerald-50/50 px-3 py-2 text-left transition hover:border-emerald-300 dark:border-emerald-500/25 dark:bg-emerald-950/20 dark:hover:border-emerald-500/40"
                >
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-[11px] font-medium text-zinc-600 dark:text-zinc-400">LLM Usage:</span>
                    <span className="font-mono text-xs font-semibold tabular-nums text-zinc-900 dark:text-zinc-100">
                      {formatTokens(detail?.usage_detail?.total_tokens ?? job.usage?.total_tokens)} tok
                    </span>
                    <span className="font-mono text-xs font-semibold tabular-nums text-emerald-700 dark:text-emerald-300">
                      ~{formatUsd(detail?.usage_detail?.estimated_cost_usd ?? job.usage?.estimated_cost_usd)}
                    </span>
                  </div>
                  <span className="font-mono text-[10px] text-zinc-500">
                    {(detail?.usage_detail?.models ?? job.usage?.models ?? []).join(', ')} →
                  </span>
                </button>
              )}

              <div className="rounded-lg border border-zinc-200 bg-zinc-50 p-3 space-y-1.5 dark:border-zinc-800 dark:bg-zinc-900/40">
                <div>
                  <span className="text-zinc-500">Branch: </span>
                  <span className="font-mono text-zinc-800 dark:text-zinc-200">{job.branch || '—'}</span>
                </div>
                {job.idea && (
                  <div>
                    <span className="text-zinc-500">Idea slice: </span>
                    <span className="font-mono text-zinc-800 dark:text-zinc-200">
                      {job.idea.slug} ({job.idea.n}/{job.idea.m})
                    </span>
                  </div>
                )}
                {job.pr && (
                  <div className="flex items-center gap-1.5">
                    <span className="text-zinc-500">Pull Request: </span>
                    <a
                      href={job.pr}
                      target="_blank"
                      rel="noreferrer"
                      className="inline-flex items-center gap-1 text-sky-600 hover:underline dark:text-sky-400"
                    >
                      {job.pr} <ExternalLink className="h-3 w-3" />
                    </a>
                  </div>
                )}
                {((detail?.runtime?.profile && detail.runtime.profile !== 'inline') ||
                  (detail?.runtime?.routes &&
                    Object.values(detail.runtime.routes).some((rt) => rt && rt !== 'inline')) ||
                  (detail?.runtime?.dispatches && detail.runtime.dispatches.length > 0)) && (
                  <div className="pt-1.5 border-t border-zinc-200/70 dark:border-zinc-800 space-y-1.5">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="text-zinc-500">Routing:</span>
                      {detail?.runtime?.profile && (
                        <span className="rounded bg-indigo-100 px-1.5 py-0.5 font-mono text-[11px] font-medium text-indigo-700 dark:bg-indigo-500/20 dark:text-indigo-300">
                          {detail.runtime.profile}
                        </span>
                      )}
                      {detail?.runtime?.routes &&
                        Object.entries(detail.runtime.routes)
                          .filter(([, rt]) => rt && rt !== 'inline')
                          .map(([role, rt]) => (
                            <span
                              key={role}
                              className="rounded border border-zinc-200 bg-white px-1.5 py-0.5 font-mono text-[10px] text-zinc-700 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-300"
                            >
                              {role} → {rt}
                            </span>
                          ))}
                    </div>
                    {detail?.runtime?.dispatches && detail.runtime.dispatches.length > 0 && (
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="text-zinc-500">Dispatches:</span>
                        {detail.runtime.dispatches.slice(-6).map((d, idx) => (
                          <span
                            key={`${d.role}-${d.round}-${idx}`}
                            title={d.error || `${d.role} round ${d.round} via ${d.runtime} (${d.status})`}
                            className={`rounded px-1.5 py-0.5 font-mono text-[10px] ${
                              d.status === 'completed'
                                ? 'bg-emerald-100 text-emerald-700 dark:bg-emerald-500/20 dark:text-emerald-300'
                                : d.status === 'blocked'
                                  ? 'bg-amber-100 text-amber-700 dark:bg-amber-500/20 dark:text-amber-300'
                                  : 'bg-rose-100 text-rose-700 dark:bg-rose-500/20 dark:text-rose-300'
                            }`}
                          >
                            R{d.round} {d.role} ({d.runtime}
                            {d.machine ? `@${d.machine}` : ''}) · {formatDuration(d.duration_s ?? null)}
                          </span>
                        ))}
                      </div>
                    )}
                  </div>
                )}
                {(detail?.tracker || detail?.tracker_config?.provider !== 'none') && (
                  <div className="pt-1 border-t border-zinc-200/70 dark:border-zinc-800 space-y-1.5">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="text-zinc-500 capitalize">
                          {detail?.tracker?.provider || detail?.tracker_config?.provider || 'Tracker'}:
                        </span>
                        {detail?.tracker?.external_id ? (
                          detail.tracker.url ? (
                            <a
                              href={detail.tracker.url}
                              target="_blank"
                              rel="noreferrer"
                              className="inline-flex items-center gap-1 font-mono text-violet-600 hover:underline dark:text-violet-400"
                            >
                              #{detail.tracker.external_id} <ExternalLink className="h-3 w-3" />
                            </a>
                          ) : (
                            <span className="font-mono text-zinc-800 dark:text-zinc-200">
                              #{detail.tracker.external_id}
                            </span>
                          )
                        ) : (
                          <span className="text-zinc-400">Not synced yet</span>
                        )}
                        {detail?.tracker?.parent_external_id && (
                          <span className="text-zinc-500">
                            (ADR:{' '}
                            {detail.tracker.parent_url ? (
                              <a
                                href={detail.tracker.parent_url}
                                target="_blank"
                                rel="noreferrer"
                                className="font-mono text-violet-600 hover:underline dark:text-violet-400"
                              >
                                #{detail.tracker.parent_external_id}
                              </a>
                            ) : (
                              <span className="font-mono">#{detail.tracker.parent_external_id}</span>
                            )}
                            )
                          </span>
                        )}
                      </div>
                      <div className="flex items-center gap-1.5">
                        {detail?.tracker_config && detail.tracker_config.provider !== 'none' && (
                          <button
                            type="button"
                            disabled={trackerModeMut.isPending}
                            onClick={() =>
                              trackerModeMut.mutate(detail.tracker_config!.sync_mode === 'auto' ? 'manual' : 'auto')
                            }
                            title="Toggle tracker sync mode between Auto and Manual"
                            className={`rounded border px-2 py-0.5 text-[11px] font-medium transition disabled:opacity-50 ${
                              detail.tracker_config.sync_mode === 'auto'
                                ? 'border-emerald-300 bg-emerald-50 text-emerald-700 hover:bg-emerald-100 dark:border-emerald-500/40 dark:bg-emerald-500/15 dark:text-emerald-300'
                                : 'border-zinc-300 bg-white text-zinc-600 hover:bg-zinc-100 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-300 dark:hover:bg-zinc-800'
                            }`}
                          >
                            {detail.tracker_config.sync_mode === 'auto' ? 'Auto' : 'Manual'}
                          </button>
                        )}
                        <button
                          type="button"
                          onClick={() => setShowLinkInput((v) => !v)}
                          className="inline-flex items-center gap-1 rounded border border-zinc-300 bg-white px-2 py-0.5 text-[11px] text-zinc-700 hover:bg-zinc-100 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-300 dark:hover:bg-zinc-800"
                        >
                          <Link2 className="h-3 w-3" /> Link ID
                        </button>
                        {detail?.tracker_config?.enabled && (
                          <button
                            type="button"
                            disabled={trackerSyncMut.isPending}
                            onClick={() => trackerSyncMut.mutate(false)}
                            className="inline-flex items-center gap-1 rounded bg-violet-600 px-2 py-0.5 text-[11px] font-medium text-white hover:bg-violet-500 disabled:opacity-50"
                          >
                            <RefreshCw className={`h-3 w-3 ${trackerSyncMut.isPending ? 'animate-spin' : ''}`} />
                            {trackerSyncMut.isPending ? 'Syncing…' : 'Sync'}
                          </button>
                        )}
                      </div>
                    </div>
                    {showLinkInput && (
                      <form
                        className="flex items-center gap-1.5"
                        onSubmit={(e) => {
                          e.preventDefault();
                          const trimmed = linkTaskId.trim();
                          if (trimmed) trackerLinkMut.mutate(trimmed);
                        }}
                      >
                        <input
                          type="text"
                          value={linkTaskId}
                          onChange={(e) => setLinkTaskId(e.target.value)}
                          placeholder="Existing task/item ID (e.g. ClickUp or Monday item ID)"
                          className="flex-1 rounded border border-zinc-300 bg-white px-2 py-1 font-mono text-[11px] text-zinc-900 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-100"
                        />
                        <button
                          type="submit"
                          disabled={trackerLinkMut.isPending || !linkTaskId.trim()}
                          className="rounded bg-indigo-600 px-2.5 py-1 text-[11px] font-medium text-white hover:bg-indigo-500 disabled:opacity-50"
                        >
                          Save
                        </button>
                      </form>
                    )}
                    {(trackerFeedback || detail?.tracker?.last_error) && (
                      <div
                        className={`text-[11px] ${
                          trackerFeedback?.startsWith('Error') || detail?.tracker?.last_error
                            ? 'text-rose-600 dark:text-rose-400'
                            : 'text-emerald-600 dark:text-emerald-400'
                        }`}
                      >
                        {trackerFeedback || `Last sync error: ${detail?.tracker?.last_error}`}
                      </div>
                    )}
                  </div>
                )}
              </div>

              {decisionArtifact.data?.content && (
                <MarkdownView content={decisionArtifact.data.content} filename="decision.md" />
              )}

              {detail?.events && detail.events.length > 0 && (
                <div>
                  <h3 className="mb-2 text-xs font-semibold text-zinc-700 dark:text-zinc-300">Event timeline</h3>
                  <div className="space-y-1.5">
                    {detail.events.map((ev, idx) => (
                      <div
                        key={idx}
                        className="flex items-center justify-between gap-3 rounded border border-zinc-200 bg-zinc-50 px-3 py-1.5 dark:border-zinc-800/80 dark:bg-zinc-900/40"
                      >
                        <div className="flex items-center gap-2">
                          <span className="font-mono text-[11px] text-indigo-600 dark:text-indigo-300">{ev.event}</span>
                          <span className="truncate font-mono text-[10px] text-zinc-600 dark:text-zinc-400">
                            {JSON.stringify(ev.data)}
                          </span>
                        </div>
                        <span className="shrink-0 font-mono text-[10px] text-zinc-500">{ev.ts}</span>
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </div>
          )}

          {tab === 'usage' && (
            <UsagePanel
              usage={detail?.usage_detail}
              isSyncing={usageSyncMut.isPending}
              onSync={() => usageSyncMut.mutate()}
              syncError={usageSyncError}
            />
          )}

          {tab === 'agent' && <AgentPanel job={job} />}

          {tab === 'spec' &&
            (specArtifact.data?.content ? (
              <div className="space-y-2">
                {specArtifact.data.source === 'db' && (
                  <span className="inline-flex rounded bg-amber-50 px-2 py-0.5 font-mono text-[10px] text-amber-700 dark:bg-amber-500/15 dark:text-amber-300">
                    DB snapshot (not on disk)
                  </span>
                )}
                <MarkdownView content={specArtifact.data.content} filename="spec.md" />
              </div>
            ) : (
              <div className="rounded-lg border border-zinc-200 bg-zinc-50 p-4 text-zinc-500 dark:border-zinc-800 dark:bg-zinc-900/50">
                {detail?.artifacts.includes('spec.md') ? 'Loading...' : 'No spec.md found.'}
              </div>
            ))}

          {tab === 'build' &&
            (buildArtifact.data?.content ? (
              <div className="space-y-2">
                {buildArtifact.data.source === 'db' && (
                  <span className="inline-flex rounded bg-amber-50 px-2 py-0.5 font-mono text-[10px] text-amber-700 dark:bg-amber-500/15 dark:text-amber-300">
                    DB snapshot (not on disk)
                  </span>
                )}
                <MarkdownView content={buildArtifact.data.content} filename="build.md" />
              </div>
            ) : (
              <div className="rounded-lg border border-zinc-200 bg-zinc-50 p-4 text-zinc-500 dark:border-zinc-800 dark:bg-zinc-900/50">
                {detail?.artifacts.includes('build.md') ? 'Loading...' : 'No build.md found.'}
              </div>
            ))}

          {tab === 'reviews' && (
            <div className="space-y-3">
              {reviewFiles.length === 0 ? (
                <p className="text-zinc-500">No review reports recorded yet.</p>
              ) : (
                <>
                  <div className="flex flex-wrap gap-1.5">
                    {reviewFiles.map((rf) => (
                      <button
                        key={rf}
                        onClick={() => setSelectedReview(rf)}
                        className={`rounded border px-2 py-1 font-mono text-[11px] ${
                          selectedReview === rf
                            ? 'border-indigo-300 bg-indigo-50 text-indigo-700 dark:border-indigo-500/50 dark:bg-indigo-500/15 dark:text-indigo-200'
                            : 'border-zinc-200 bg-zinc-50 text-zinc-600 dark:border-zinc-800 dark:bg-zinc-900 dark:text-zinc-400'
                        }`}
                      >
                        {rf}
                      </button>
                    ))}
                  </div>
                  {reviewArtifact.data?.content ? (
                    <MarkdownView content={reviewArtifact.data.content} filename={selectedReview} />
                  ) : (
                    <div className="rounded-lg border border-zinc-200 bg-zinc-50 p-4 text-zinc-500 dark:border-zinc-800 dark:bg-zinc-900/50">
                      Loading...
                    </div>
                  )}
                </>
              )}
            </div>
          )}

          {tab === 'verify' && (
            <div className="space-y-4">
              {verifyArtifact.data?.content && (
                <MarkdownView content={verifyArtifact.data.content} filename="verify.md" />
              )}
              <div className="space-y-2">
                <div className="flex items-center justify-between gap-2">
                  <div className="flex items-center gap-2">
                    <span className="font-semibold text-zinc-700 dark:text-zinc-300">Live log tail</span>
                    {liveLogMeta.source === 'db' && (
                      <span className="rounded bg-amber-50 px-2 py-0.5 font-mono text-[10px] text-amber-700 dark:bg-amber-500/15 dark:text-amber-300">
                        DB snapshot{liveLogMeta.truncated ? ' (truncated)' : ''}
                      </span>
                    )}
                  </div>
                  <div className="flex gap-1.5">
                    {logFiles.map((lf) => (
                      <button
                        key={lf}
                        onClick={() => setSelectedLogFile(lf)}
                        className={`rounded border px-2 py-0.5 font-mono text-[11px] ${
                          selectedLogFile === lf
                            ? 'border-indigo-300 bg-indigo-50 text-indigo-700 dark:border-indigo-500/50 dark:bg-indigo-500/15 dark:text-indigo-200'
                            : 'border-zinc-200 bg-zinc-50 text-zinc-600 dark:border-zinc-800 dark:bg-zinc-900 dark:text-zinc-400'
                        }`}
                      >
                        {lf}
                      </button>
                    ))}
                  </div>
                </div>
                <pre className="max-h-96 overflow-auto whitespace-pre-wrap rounded-lg border border-zinc-300 bg-zinc-950 p-3 font-mono text-[11px] text-emerald-300/90 dark:border-zinc-800 dark:bg-black">
                  {liveLogText || 'Waiting for log output...'}
                </pre>
              </div>
            </div>
          )}

          {tab === 'artifacts' && (
            <div className="space-y-3">
              {!detail?.artifacts.length ? (
                <p className="text-zinc-500">No artifacts stored for this job yet.</p>
              ) : (
                <>
                  <div className="flex flex-wrap gap-1.5">
                    {detail.artifacts.map((af) => (
                      <button
                        key={af}
                        onClick={() => setSelectedArtifact(af)}
                        className={`rounded border px-2 py-1 font-mono text-[11px] ${
                          selectedArtifact === af
                            ? 'border-indigo-300 bg-indigo-50 text-indigo-700 dark:border-indigo-500/50 dark:bg-indigo-500/15 dark:text-indigo-200'
                            : 'border-zinc-200 bg-zinc-50 text-zinc-600 dark:border-zinc-800 dark:bg-zinc-900 dark:text-zinc-400'
                        }`}
                      >
                        {af}
                      </button>
                    ))}
                  </div>
                  {anyArtifact.data ? (
                    <div className="space-y-2">
                      <div className="flex flex-wrap items-center gap-2 text-[11px] text-zinc-500">
                        <span className="font-mono text-zinc-700 dark:text-zinc-300">{anyArtifact.data.path}</span>
                        <span>·</span>
                        <span>{anyArtifact.data.size.toLocaleString()} bytes</span>
                        {anyArtifact.data.source === 'db' && (
                          <span className="rounded bg-amber-50 px-2 py-0.5 font-mono text-[10px] text-amber-700 dark:bg-amber-500/15 dark:text-amber-300">
                            DB snapshot (not on disk)
                          </span>
                        )}
                        {anyArtifact.data.truncated && (
                          <span className="rounded bg-zinc-100 px-2 py-0.5 font-mono text-[10px] text-zinc-600 dark:bg-zinc-800 dark:text-zinc-300">
                            truncated
                          </span>
                        )}
                      </div>
                      {anyArtifact.data.path.endsWith('.md') ? (
                        <MarkdownView content={anyArtifact.data.content} filename={anyArtifact.data.path} />
                      ) : (
                        <pre className="max-h-[32rem] overflow-auto whitespace-pre-wrap rounded-lg border border-zinc-200 bg-zinc-50 p-3 font-mono text-[11px] text-zinc-800 dark:border-zinc-800 dark:bg-zinc-900/70 dark:text-zinc-200">
                          {anyArtifact.data.content}
                        </pre>
                      )}
                    </div>
                  ) : (
                    <div className="rounded-lg border border-zinc-200 bg-zinc-50 p-4 text-zinc-500 dark:border-zinc-800 dark:bg-zinc-900/50">
                      Loading...
                    </div>
                  )}
                </>
              )}
            </div>
          )}

          {tab === 'checks' && (
            <div className="space-y-3">
              {detail && detail.checks.some((c) => c.status === 'open') && (
                <div className="flex justify-end">
                  <button
                    onClick={() => verifyAllMut.mutate()}
                    disabled={verifyAllMut.isPending}
                    className="rounded-md bg-emerald-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-emerald-500"
                  >
                    Verify all open checks
                  </button>
                </div>
              )}
              {detail?.checks.length === 0 && <p className="text-zinc-500">No manual checks recorded.</p>}
              {detail?.checks.map((c) => (
                <div
                  key={c.ac}
                  className="rounded-lg border border-zinc-200 bg-zinc-50 p-3 space-y-2 dark:border-zinc-800 dark:bg-zinc-900/50"
                >
                  <div className="flex items-center justify-between">
                    <span className="font-mono font-semibold text-zinc-800 dark:text-zinc-200">{c.ac}</span>
                    <span
                      className={`rounded px-2 py-0.5 text-[10px] font-medium ${
                        c.status === 'verified'
                          ? 'bg-emerald-100 text-emerald-700 dark:bg-emerald-500/15 dark:text-emerald-300'
                          : c.status === 'failed'
                            ? 'bg-rose-100 text-rose-700 dark:bg-rose-500/15 dark:text-rose-300'
                            : 'bg-amber-100 text-amber-800 dark:bg-amber-500/15 dark:text-amber-300'
                      }`}
                    >
                      {c.status}
                    </span>
                  </div>
                  <p className="text-zinc-700 dark:text-zinc-300">{c.text}</p>
                  {c.how && (
                    <pre className="whitespace-pre-wrap rounded bg-zinc-100 p-2 font-mono text-[11px] text-zinc-600 dark:bg-zinc-950 dark:text-zinc-400">
                      {c.how}
                    </pre>
                  )}
                  {c.status !== 'verified' && (
                    <div className="flex gap-2">
                      <button
                        onClick={() => verifyMut.mutate({ ac: c.ac })}
                        className="inline-flex items-center gap-1 rounded bg-emerald-600 px-2.5 py-1 text-[11px] text-white hover:bg-emerald-500"
                      >
                        <Check className="h-3 w-3" /> Verified
                      </button>
                      <button
                        onClick={() => failMut.mutate({ ac: c.ac })}
                        className="inline-flex items-center gap-1 rounded bg-rose-600 px-2.5 py-1 text-[11px] text-white hover:bg-rose-500"
                      >
                        <AlertTriangle className="h-3 w-3" /> Failed
                      </button>
                    </div>
                  )}
                </div>
              ))}
            </div>
          )}
        </div>
      </div>
    </div>
  );
};
