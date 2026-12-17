import React from 'react';
import { formatDuration } from '../api/client';
import type { StatsResponse } from '../types';

export const AnalyticsView: React.FC<{ stats: StatsResponse | undefined }> = ({ stats }) => {
  if (!stats) return <div className="text-xs text-zinc-500">Loading analytics...</div>;

  return (
    <div className="space-y-6">
      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-5">
        <div className="rounded-xl border border-zinc-200 bg-white p-4 shadow-2xs dark:border-zinc-800 dark:bg-zinc-900/50">
          <div className="text-xs text-zinc-500 dark:text-zinc-400">Total Jobs</div>
          <div className="mt-1 font-mono text-2xl font-semibold tabular-nums">{stats.total_jobs}</div>
          <div className="mt-1 text-[11px] text-zinc-500">{stats.merged_jobs} merged</div>
        </div>
        <div className="rounded-xl border border-zinc-200 bg-white p-4 shadow-2xs dark:border-zinc-800 dark:bg-zinc-900/50">
          <div className="text-xs text-zinc-500 dark:text-zinc-400">First-Round Pass</div>
          <div className="mt-1 font-mono text-2xl font-semibold tabular-nums text-emerald-600 dark:text-emerald-300">
            {stats.first_round_pass_rate}%
          </div>
          <div className="mt-1 text-[11px] text-zinc-500">merged in 1 review round</div>
        </div>
        <div className="rounded-xl border border-zinc-200 bg-white p-4 shadow-2xs dark:border-zinc-800 dark:bg-zinc-900/50">
          <div className="text-xs text-zinc-500 dark:text-zinc-400">Avg Active Time</div>
          <div className="mt-1 font-mono text-2xl font-semibold tabular-nums">
            {formatDuration(stats.avg_active_seconds)}
          </div>
          <div className="mt-1 text-[11px] text-zinc-500">excludes human wait</div>
        </div>
        <div className="rounded-xl border border-zinc-200 bg-white p-4 shadow-2xs dark:border-zinc-800 dark:bg-zinc-900/50">
          <div className="text-xs text-zinc-500 dark:text-zinc-400">Avg Verify Time</div>
          <div className="mt-1 font-mono text-2xl font-semibold tabular-nums">
            {formatDuration(stats.avg_verify_seconds)}
          </div>
          <div className="mt-1 text-[11px] text-zinc-500">deterministic CI suite</div>
        </div>
        <div className="rounded-xl border border-zinc-200 bg-white p-4 shadow-2xs dark:border-zinc-800 dark:bg-zinc-900/50">
          <div className="text-xs text-zinc-500 dark:text-zinc-400">Open Checks</div>
          <div className="mt-1 font-mono text-2xl font-semibold tabular-nums text-amber-600 dark:text-amber-300">
            {stats.open_checks}
          </div>
          <div className="mt-1 text-[11px] text-zinc-500">{stats.escalated_jobs} escalated jobs</div>
        </div>
      </div>

      <div className="grid gap-4 lg:grid-cols-2">
        <div className="rounded-xl border border-zinc-200 bg-white p-4 shadow-2xs dark:border-zinc-800 dark:bg-zinc-900/50">
          <h3 className="mb-3 text-xs font-semibold uppercase tracking-wider text-zinc-500 dark:text-zinc-400">
            By Project
          </h3>
          <table className="w-full text-left text-xs">
            <thead className="border-b border-zinc-200 text-zinc-500 dark:border-zinc-800">
              <tr>
                <th className="py-2">Project</th>
                <th className="py-2">Stack</th>
                <th className="py-2 text-right">Jobs</th>
                <th className="py-2 text-right">1st-Round</th>
                <th className="py-2 text-right">Avg Active</th>
                <th className="py-2 text-right">Avg Verify</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-zinc-200/70 tabular-nums dark:divide-zinc-800/60">
              {stats.by_project.map((p) => (
                <tr key={p.slug}>
                  <td className="py-2 font-medium text-zinc-800 dark:text-zinc-200">{p.name}</td>
                  <td className="py-2 font-mono text-zinc-500 dark:text-zinc-400">{p.stack}</td>
                  <td className="py-2 text-right">{p.total}</td>
                  <td className="py-2 text-right text-emerald-600 dark:text-emerald-300">{p.first_round_rate}%</td>
                  <td className="py-2 text-right font-mono">{formatDuration(p.avg_active_seconds)}</td>
                  <td className="py-2 text-right font-mono">{formatDuration(p.avg_verify_seconds)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>

        <div className="rounded-xl border border-zinc-200 bg-white p-4 shadow-2xs dark:border-zinc-800 dark:bg-zinc-900/50">
          <h3 className="mb-3 text-xs font-semibold uppercase tracking-wider text-zinc-500 dark:text-zinc-400">
            Top Risk-Gate Escalation Triggers
          </h3>
          {stats.escalation_triggers.length === 0 ? (
            <p className="text-xs text-zinc-500">No v2 escalation triggers recorded yet.</p>
          ) : (
            <div className="space-y-2">
              {stats.escalation_triggers.map((t) => (
                <div
                  key={t.trigger}
                  className="flex items-center justify-between gap-3 rounded border border-zinc-200/80 bg-zinc-50 px-3 py-2 text-xs dark:border-transparent dark:bg-zinc-950/60"
                >
                  <span className="text-zinc-700 dark:text-zinc-300">{t.trigger}</span>
                  <span className="tabular-nums font-mono font-semibold text-amber-600 dark:text-amber-300">
                    {t.count}
                  </span>
                </div>
              ))}
            </div>
          )}
        </div>
      </div>
    </div>
  );
};
