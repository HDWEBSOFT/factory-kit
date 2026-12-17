import React, { useMemo, useState } from 'react';
import { ExternalLink, Search, ShieldAlert, CheckCircle2, Clock } from 'lucide-react';
import type { JobSummary } from '../types';
import { formatDuration } from '../api/client';

interface BoardViewProps {
  jobs: JobSummary[];
  onSelectJob: (job: JobSummary) => void;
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
      return 'bg-emerald-500/15 text-emerald-300 ring-emerald-500/30';
    case 'pr-open':
      return 'bg-sky-500/15 text-sky-300 ring-sky-500/30';
    case 'needs-human':
    case 'failed':
      return 'bg-rose-500/15 text-rose-300 ring-rose-500/30';
    default:
      return 'bg-indigo-500/15 text-indigo-300 ring-indigo-500/30';
  }
}

export const BoardView: React.FC<BoardViewProps> = ({ jobs, onSelectJob }) => {
  const [query, setQuery] = useState('');
  const [decisionFilter, setDecisionFilter] = useState('all');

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
          <Search className="pointer-events-none absolute left-3 top-2.5 h-4 w-4 text-zinc-500" />
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Filter by job ID, title, idea slug..."
            className="w-full rounded-lg border border-zinc-800 bg-zinc-900 py-2 pl-9 pr-3 text-xs text-zinc-100 placeholder:text-zinc-500 focus:border-indigo-500/60 focus:outline-none"
          />
        </div>
        <div className="flex items-center gap-2 text-xs">
          <span className="text-zinc-400">Gate:</span>
          {(['all', 'APPROVE', 'ESCALATE'] as const).map((d) => (
            <button
              key={d}
              onClick={() => setDecisionFilter(d)}
              className={`rounded-md border px-2.5 py-1 transition ${
                decisionFilter === d
                  ? 'border-indigo-500/50 bg-indigo-500/15 text-indigo-200'
                  : 'border-zinc-800 bg-zinc-900 text-zinc-400 hover:text-zinc-200'
              }`}
            >
              {d === 'all' ? 'All' : d}
            </button>
          ))}
        </div>
      </div>

      {activeJobs.length > 0 && (
        <section className="rounded-xl border border-indigo-500/25 bg-indigo-950/15 p-3">
          <div className="mb-2 flex items-center justify-between">
            <h2 className="text-xs font-semibold uppercase tracking-wider text-indigo-300">
              In Flight ({activeJobs.length})
            </h2>
          </div>
          <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
            {activeJobs.map((job) => (
              <button
                key={`${job.project}:${job.id}`}
                onClick={() => onSelectJob(job)}
                className="flex flex-col gap-1.5 rounded-lg border border-zinc-800 bg-zinc-900/90 p-3 text-left transition hover:border-indigo-500/50"
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="font-mono text-[11px] font-semibold text-zinc-300">
                    [{job.project}] {job.id}
                  </span>
                  <span className={`rounded px-1.5 py-0.5 text-[10px] font-medium ring-1 ${badgeClass(job.stage)}`}>
                    {job.stage}
                  </span>
                </div>
                <p className="line-clamp-2 text-xs text-zinc-200">{job.title}</p>
                <div className="mt-1 flex flex-wrap items-center gap-2 text-[10px] text-zinc-400">
                  <span>round {job.round}</span>
                  {job.verify_status && (
                    <span className={job.verify_status === 'PASS' ? 'text-emerald-400' : 'text-rose-400'}>
                      verify {job.verify_status}
                    </span>
                  )}
                  {job.open_checks > 0 && <span className="text-amber-300">{job.open_checks} open checks</span>}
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
            <div key={col.key} className="flex flex-col rounded-xl border border-zinc-800/80 bg-zinc-900/40">
              <div className="flex items-center justify-between border-b border-zinc-800/80 px-3 py-2.5">
                <span className="text-xs font-semibold text-zinc-200">{col.title}</span>
                <span className="tabular-nums rounded bg-zinc-800 px-1.5 py-0.5 text-[11px] text-zinc-400">
                  {colJobs.length}
                </span>
              </div>
              <div className="max-h-[70vh] space-y-2 overflow-y-auto p-2">
                {colJobs.length === 0 ? (
                  <p className="py-6 text-center text-[11px] text-zinc-600">No jobs</p>
                ) : (
                  colJobs.map((job) => (
                    <div
                      key={`${job.project}:${job.id}`}
                      onClick={() => onSelectJob(job)}
                      className="cursor-pointer rounded-lg border border-zinc-800/90 bg-zinc-950/70 p-2.5 transition hover:border-zinc-600"
                    >
                      <div className="mb-1 flex items-center justify-between gap-1.5">
                        <span className="rounded bg-zinc-800/90 px-1.5 py-0.5 font-mono text-[10px] text-zinc-300">
                          {job.project}
                        </span>
                        <div className="flex items-center gap-1">
                          {job.decision === 'ESCALATE' ? (
                            <ShieldAlert className="h-3.5 w-3.5 text-amber-400" />
                          ) : job.decision === 'APPROVE' ? (
                            <CheckCircle2 className="h-3.5 w-3.5 text-emerald-400" />
                          ) : null}
                          <span className="tabular-nums text-[10px] text-zinc-500">r{job.round}</span>
                        </div>
                      </div>
                      <div className="font-mono text-[11px] font-medium text-indigo-300">{job.id}</div>
                      <p className="mt-0.5 line-clamp-2 text-xs text-zinc-200">{job.title}</p>
                      <div className="mt-2 flex flex-wrap items-center justify-between gap-1 text-[10px] text-zinc-500">
                        <span className="flex items-center gap-1 tabular-nums">
                          <Clock className="h-3 w-3" />
                          {formatDuration(job.active_seconds)}
                        </span>
                        <div className="flex items-center gap-1.5">
                          {job.open_checks > 0 && (
                            <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-amber-300">
                              {job.open_checks} chk
                            </span>
                          )}
                          {job.pr && (
                            <a
                              href={job.pr}
                              target="_blank"
                              rel="noreferrer"
                              onClick={(e) => e.stopPropagation()}
                              className="inline-flex items-center gap-0.5 text-sky-400 hover:underline"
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
