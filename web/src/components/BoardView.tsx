import React, { useMemo, useState } from 'react';
import { ExternalLink, Search, ShieldAlert, CheckCircle2, Clock } from 'lucide-react';
import type { HerdrAgentInfo, JobSummary, VerifyQueueState } from '../types';
import { formatDuration, formatTokens, formatUsd } from '../api/client';

interface BoardViewProps {
  jobs: JobSummary[];
  onSelectJob: (job: JobSummary) => void;
  herdrAgents?: HerdrAgentInfo[];
  verifyQueue?: VerifyQueueState;
}

function agentPillClass(status: string): string {
  switch (status) {
    case 'blocked':
      return 'bg-amber-100 text-amber-800 ring-1 ring-amber-300 dark:bg-amber-500/20 dark:text-amber-300 dark:ring-amber-500/40';
    case 'working':
      return 'bg-indigo-100 text-indigo-700 ring-1 ring-indigo-200 dark:bg-indigo-500/20 dark:text-indigo-300 dark:ring-indigo-500/40';
    case 'done':
      return 'bg-emerald-100 text-emerald-700 dark:bg-emerald-500/15 dark:text-emerald-300';
    default:
      return 'bg-zinc-100 text-zinc-600 dark:bg-zinc-800 dark:text-zinc-400';
  }
}

const COLUMNS: Array<{ key: string; title: string; stages: string[] }> = [
  { key: 'spec', title: 'Spec', stages: ['spec', 'spec-review'] },
  { key: 'build', title: 'Build & Review', stages: ['build', 'review', 'approve'] },
  { key: 'needs-human', title: 'Needs Human', stages: ['needs-human', 'failed'] },
  { key: 'pr-open', title: 'PR Open', stages: ['pr-open'] },
  { key: 'merged', title: 'Merged', stages: ['merged'] },
];

function badgeClass(stage: string): string {
  switch (stage) {
    case 'merged':
      return 'bg-emerald-50 text-emerald-700 ring-emerald-200 dark:bg-emerald-500/15 dark:text-emerald-300 dark:ring-emerald-500/30';
    case 'pr-open':
      return 'bg-sky-50 text-sky-700 ring-sky-200 dark:bg-sky-500/15 dark:text-sky-300 dark:ring-sky-500/30';
    case 'needs-human':
    case 'failed':
      return 'bg-rose-50 text-rose-700 ring-rose-200 dark:bg-rose-500/15 dark:text-rose-300 dark:ring-rose-500/30';
    default:
      return 'bg-indigo-50 text-indigo-700 ring-indigo-200 dark:bg-indigo-500/15 dark:text-indigo-300 dark:ring-indigo-500/30';
  }
}

export const BoardView: React.FC<BoardViewProps> = ({ jobs, onSelectJob, herdrAgents = [], verifyQueue }) => {
  const [query, setQuery] = useState('');
  const [decisionFilter, setDecisionFilter] = useState('all');

  const agentByPane = useMemo(() => {
    const m = new Map<string, HerdrAgentInfo>();
    for (const ag of herdrAgents) {
      if (ag.pane_id) m.set(ag.pane_id, ag);
    }
    return m;
  }, [herdrAgents]);

  const queueStateByJob = useMemo(() => {
    const m = new Map<string, { state: 'active' | 'queued'; machine?: string }>();
    for (const e of verifyQueue?.active ?? []) m.set(`${e.project}:${e.job_id}`, { state: 'active' });
    for (const e of verifyQueue?.queued ?? []) m.set(`${e.project}:${e.job_id}`, { state: 'queued' });
    for (const [mid, rq] of Object.entries(verifyQueue?.remote_queues ?? {})) {
      for (const e of rq.active ?? []) m.set(`${e.project}:${e.job_id}`, { state: 'active', machine: mid });
      for (const e of rq.queued ?? []) m.set(`${e.project}:${e.job_id}`, { state: 'queued', machine: mid });
    }
    return m;
  }, [verifyQueue]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return jobs.filter((j) => {
      if (decisionFilter !== 'all' && j.decision !== decisionFilter) return false;
      if (!q) return true;
      return `${j.project} ${j.id} ${j.title} ${j.idea?.slug ?? ''} ${j.note}`.toLowerCase().includes(q);
    });
  }, [jobs, query, decisionFilter]);

  const activeJobs = useMemo(
    () => filtered.filter((j) => !['merged', 'failed'].includes(j.stage)),
    [filtered],
  );

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="relative flex-1 min-w-[240px] max-w-md">
          <Search className="pointer-events-none absolute left-3 top-2.5 h-4 w-4 text-zinc-400 dark:text-zinc-500" />
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Filter by job ID, title, idea slug..."
            className="w-full rounded-lg border border-zinc-200 bg-white py-2 pl-9 pr-3 text-xs text-zinc-900 placeholder:text-zinc-400 focus:border-indigo-500 focus:outline-none dark:border-zinc-800 dark:bg-zinc-900 dark:text-zinc-100 dark:placeholder:text-zinc-500 dark:focus:border-indigo-500/60"
          />
        </div>
        <div className="flex items-center gap-2 text-xs">
          <span className="text-zinc-500 dark:text-zinc-400">Gate:</span>
          {(['all', 'APPROVE', 'ESCALATE'] as const).map((d) => (
            <button
              key={d}
              onClick={() => setDecisionFilter(d)}
              className={`rounded-md border px-2.5 py-1 transition ${
                decisionFilter === d
                  ? 'border-indigo-300 bg-indigo-50 text-indigo-700 font-medium dark:border-indigo-500/50 dark:bg-indigo-500/15 dark:text-indigo-200'
                  : 'border-zinc-200 bg-white text-zinc-600 hover:text-zinc-900 dark:border-zinc-800 dark:bg-zinc-900 dark:text-zinc-400 dark:hover:text-zinc-200'
              }`}
            >
              {d === 'all' ? 'All' : d}
            </button>
          ))}
        </div>
      </div>

      {activeJobs.length > 0 && (
        <section className="rounded-xl border border-indigo-200 bg-indigo-50/70 p-3 dark:border-indigo-500/25 dark:bg-indigo-950/15">
          <div className="mb-2 flex items-center justify-between">
            <h2 className="text-xs font-semibold uppercase tracking-wider text-indigo-700 dark:text-indigo-300">
              In Flight ({activeJobs.length})
            </h2>
          </div>
          <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3 2xl:grid-cols-4">
            {activeJobs.map((job) => (
              <button
                key={`${job.project}:${job.id}`}
                onClick={() => onSelectJob(job)}
                className="flex flex-col gap-1.5 rounded-lg border border-zinc-200 bg-white p-3 text-left shadow-2xs transition hover:border-indigo-400 dark:border-zinc-800 dark:bg-zinc-900/90 dark:hover:border-indigo-500/50"
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="font-mono text-[11px] font-semibold text-zinc-700 dark:text-zinc-300">
                    [{job.project}] {job.id}
                  </span>
                  <span className={`rounded px-1.5 py-0.5 text-[10px] font-medium ring-1 ${badgeClass(job.stage)}`}>
                    {job.stage}
                  </span>
                </div>
                <p className="line-clamp-2 text-xs text-zinc-800 dark:text-zinc-200">{job.title}</p>
                <div className="mt-1 flex flex-wrap items-center gap-2 text-[10px] text-zinc-500 dark:text-zinc-400">
                  <span>round {job.round}</span>
                  {job.verify_status && (
                    <span
                      className={
                        job.verify_status === 'PASS'
                          ? 'text-emerald-600 dark:text-emerald-400'
                          : 'text-rose-600 dark:text-rose-400'
                      }
                    >
                      verify {job.verify_status}
                      {typeof job.verify?.machine === 'string' && job.verify.machine ? ` @${job.verify.machine}` : ''}
                    </span>
                  )}
                  {job.open_checks > 0 && (
                    <span className="text-amber-700 dark:text-amber-300">{job.open_checks} open checks</span>
                  )}
                  {job.usage && job.usage.total_tokens > 0 && (
                    <span
                      title={`LLM tokens (${job.usage.models.join(', ')})`}
                      className="font-mono text-emerald-700 dark:text-emerald-300"
                    >
                      {formatTokens(job.usage.total_tokens)} · ~{formatUsd(job.usage.estimated_cost_usd)}
                    </span>
                  )}
                  {(() => {
                    const paneId = job.runtime?.pane_id;
                    const ag = paneId ? agentByPane.get(paneId) : undefined;
                    if (!ag) return null;
                    return (
                      <span className={`inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] font-medium ${agentPillClass(ag.status)}`}>
                        {(ag.status === 'blocked' || ag.status === 'working') && (
                          <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-current" />
                        )}
                        {ag.status}
                      </span>
                    );
                  })()}
                  {(() => {
                    const q = queueStateByJob.get(`${job.project}:${job.id}`);
                    if (!q) return null;
                    return (
                      <span className="rounded bg-sky-100 px-1.5 py-0.5 text-[10px] font-medium text-sky-700 dark:bg-sky-500/20 dark:text-sky-300">
                        verify {q.state}
                        {q.machine ? ` @${q.machine}` : ''}
                      </span>
                    );
                  })()}
                </div>
              </button>
            ))}
          </div>
        </section>
      )}

      <div className="grid gap-3 lg:grid-cols-5">
        {COLUMNS.map((col) => {
          const colJobs = filtered.filter((j) => col.stages.includes(j.stage));
          return (
            <div
              key={col.key}
              className="flex flex-col rounded-xl border border-zinc-200 bg-zinc-100/70 dark:border-zinc-800/80 dark:bg-zinc-900/40"
            >
              <div className="flex items-center justify-between border-b border-zinc-200 px-3 py-2.5 dark:border-zinc-800/80">
                <span className="text-xs font-semibold text-zinc-800 dark:text-zinc-200">{col.title}</span>
                <span className="tabular-nums rounded bg-zinc-200/80 px-1.5 py-0.5 text-[11px] text-zinc-600 dark:bg-zinc-800 dark:text-zinc-400">
                  {colJobs.length}
                </span>
              </div>
              <div className="max-h-[70vh] space-y-2 overflow-y-auto p-2">
                {colJobs.length === 0 ? (
                  <p className="py-6 text-center text-[11px] text-zinc-400 dark:text-zinc-600">No jobs</p>
                ) : (
                  colJobs.map((job) => (
                    <div
                      key={`${job.project}:${job.id}`}
                      onClick={() => onSelectJob(job)}
                      className="cursor-pointer rounded-lg border border-zinc-200/90 bg-white p-2.5 shadow-2xs transition hover:border-zinc-400 dark:border-zinc-800/90 dark:bg-zinc-950/70 dark:hover:border-zinc-600"
                    >
                      <div className="mb-1 flex items-center justify-between gap-1.5">
                        <span className="rounded bg-zinc-100 px-1.5 py-0.5 font-mono text-[10px] text-zinc-700 dark:bg-zinc-800/90 dark:text-zinc-300">
                          {job.project}
                        </span>
                        <div className="flex items-center gap-1">
                          {job.decision === 'ESCALATE' ? (
                            <ShieldAlert className="h-3.5 w-3.5 text-amber-500 dark:text-amber-400" />
                          ) : job.decision === 'APPROVE' ? (
                            <CheckCircle2 className="h-3.5 w-3.5 text-emerald-600 dark:text-emerald-400" />
                          ) : null}
                          <span className="tabular-nums text-[10px] text-zinc-500">r{job.round}</span>
                        </div>
                      </div>
                      <div className="font-mono text-[11px] font-medium text-indigo-600 dark:text-indigo-300">{job.id}</div>
                      <p className="mt-0.5 line-clamp-2 text-xs text-zinc-800 dark:text-zinc-200">{job.title}</p>
                      <div className="mt-2 flex flex-wrap items-center justify-between gap-1 text-[10px] text-zinc-500">
                        <span className="flex items-center gap-1 tabular-nums">
                          <Clock className="h-3 w-3" />
                          {formatDuration(job.active_seconds)}
                        </span>
                        <div className="flex items-center gap-1.5">
                          {(() => {
                            const paneId = job.runtime?.pane_id;
                            const ag = paneId ? agentByPane.get(paneId) : undefined;
                            if (!ag) return null;
                            return (
                              <span className={`inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] font-medium ${agentPillClass(ag.status)}`}>
                                {(ag.status === 'blocked' || ag.status === 'working') && (
                                  <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-current" />
                                )}
                                {ag.status}
                              </span>
                            );
                          })()}
                          {(() => {
                            const q = queueStateByJob.get(`${job.project}:${job.id}`);
                            const verifyMachine =
                              q?.machine ||
                              (typeof job.verify?.machine === 'string' && job.verify.machine ? job.verify.machine : null);
                            if (!verifyMachine) return null;
                            return (
                              <span
                                title={q ? `Verify ${q.state} on ${verifyMachine}` : `Verified on ${verifyMachine}`}
                                className={`rounded px-1.5 py-0.5 font-mono text-[10px] ${
                                  q
                                    ? 'bg-sky-100 font-medium text-sky-700 dark:bg-sky-500/20 dark:text-sky-300'
                                    : 'bg-indigo-50 text-indigo-700 dark:bg-indigo-500/15 dark:text-indigo-300'
                                }`}
                              >
                                @{verifyMachine}
                              </span>
                            );
                          })()}
                          {job.open_checks > 0 && (
                            <span className="rounded bg-amber-100 px-1.5 py-0.5 text-amber-800 dark:bg-amber-500/15 dark:text-amber-300">
                              {job.open_checks} chk
                            </span>
                          )}
                          {job.usage && job.usage.total_tokens > 0 && (
                            <span
                              title={`LLM tokens (${job.usage.models.join(', ')})`}
                              className="rounded bg-emerald-50 px-1.5 py-0.5 font-mono text-[10px] text-emerald-700 dark:bg-emerald-500/15 dark:text-emerald-300"
                            >
                              ~{formatUsd(job.usage.estimated_cost_usd)}
                            </span>
                          )}
                          {job.tracker?.url && (
                            <a
                              href={job.tracker.url}
                              target="_blank"
                              rel="noreferrer"
                              onClick={(e) => e.stopPropagation()}
                              title={`${job.tracker.provider}: ${job.tracker.external_id}`}
                              className="inline-flex items-center gap-0.5 text-violet-600 hover:underline dark:text-violet-400"
                            >
                              {job.tracker.provider === 'clickup'
                                ? 'CU'
                                : job.tracker.provider === 'monday'
                                  ? 'MON'
                                  : job.tracker.provider}{' '}
                              <ExternalLink className="h-2.5 w-2.5" />
                            </a>
                          )}
                          {job.pr && (
                            <a
                              href={job.pr}
                              target="_blank"
                              rel="noreferrer"
                              onClick={(e) => e.stopPropagation()}
                              className="inline-flex items-center gap-0.5 text-sky-600 hover:underline dark:text-sky-400"
                            >
                              PR <ExternalLink className="h-2.5 w-2.5" />
                            </a>
                          )}
                        </div>
                      </div>
                    </div>
                  ))
                )}
              </div>
            </div>
          );
        })}
      </div>
    </div>
  );
};
