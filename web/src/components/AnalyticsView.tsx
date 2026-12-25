import React from 'react';
import { formatDuration, formatTokens, formatUsd } from '../api/client';
import type { StatsResponse } from '../types';

export const AnalyticsView: React.FC<{ stats: StatsResponse | undefined }> = ({ stats }) => {
  if (!stats) return <div className="text-xs text-zinc-500">Loading analytics...</div>;

  const usage = stats.usage;

  return (
    <div className="space-y-6">
      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-6">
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
        <div className="rounded-xl border border-zinc-200 bg-white p-4 shadow-2xs dark:border-zinc-800 dark:bg-zinc-900/50">
          <div className="text-xs text-zinc-500 dark:text-zinc-400">LLM Cost (API-equiv)</div>
          <div className="mt-1 font-mono text-2xl font-semibold tabular-nums text-emerald-600 dark:text-emerald-300">
            {usage && usage.total_tokens > 0 ? formatUsd(usage.estimated_cost_usd) : '—'}
          </div>
          <div className="mt-1 text-[11px] text-zinc-500">
            {usage && usage.total_tokens > 0
              ? `${formatTokens(usage.total_tokens)} tok · ${usage.tracked_jobs} job(s)`
              : 'run factory-kit usage --sync'}
          </div>
        </div>
      </div>

      {usage && usage.by_model.length > 0 && (
        <div className="rounded-xl border border-zinc-200 bg-white p-4 shadow-2xs dark:border-zinc-800 dark:bg-zinc-900/50">
          <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
            <h3 className="text-xs font-semibold uppercase tracking-wider text-zinc-500 dark:text-zinc-400">
              LLM Token Usage by Model
            </h3>
            <span className="font-mono text-[11px] text-zinc-500">
              Cache hit: {usage.cache_hit_rate}% · Avg/job: {formatUsd(usage.avg_cost_per_tracked_job)}
            </span>
          </div>
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-zinc-200 text-zinc-500 dark:border-zinc-800">
                <tr>
                  <th className="py-2 pr-3">Model</th>
                  <th className="py-2 pr-3">Runtime</th>
                  <th className="py-2 px-2 text-right">Turns</th>
                  <th className="py-2 px-2 text-right">Input</th>
                  <th className="py-2 px-2 text-right">Cache Write</th>
                  <th className="py-2 px-2 text-right">Cache Read</th>
                  <th className="py-2 px-2 text-right">Output</th>
                  <th className="py-2 px-2 text-right">Total Tok</th>
                  <th className="py-2 pl-2 text-right">Est. USD</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-zinc-200/70 font-mono tabular-nums dark:divide-zinc-800/60">
                {usage.by_model.map((m) => (
                  <tr key={`${m.runtime}:${m.model}`}>
                    <td className="py-2 pr-3 font-medium text-zinc-800 dark:text-zinc-200">{m.model}</td>
                    <td className="py-2 pr-3 text-zinc-500 dark:text-zinc-400">{m.runtime}</td>
                    <td className="py-2 px-2 text-right text-zinc-500">{m.turn_count}</td>
                    <td className="py-2 px-2 text-right">{formatTokens(m.input_tokens)}</td>
                    <td className="py-2 px-2 text-right text-zinc-500">{formatTokens(m.cache_write_tokens)}</td>
                    <td className="py-2 px-2 text-right text-sky-600 dark:text-sky-400">
                      {formatTokens(m.cache_read_tokens)}
                    </td>
                    <td className="py-2 px-2 text-right">{formatTokens(m.output_tokens)}</td>
                    <td className="py-2 px-2 text-right font-semibold">{formatTokens(m.total_tokens)}</td>
                    <td className="py-2 pl-2 text-right font-semibold text-emerald-600 dark:text-emerald-300">
                      {formatUsd(m.estimated_cost_usd)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      <div className="grid gap-4 lg:grid-cols-2">
        <div className="rounded-xl border border-zinc-200 bg-white p-4 shadow-2xs dark:border-zinc-800 dark:bg-zinc-900/50">
          <h3 className="mb-3 text-xs font-semibold uppercase tracking-wider text-zinc-500 dark:text-zinc-400">
            By Project
          </h3>
          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-zinc-200 text-zinc-500 dark:border-zinc-800">
                <tr>
                  <th className="py-2">Project</th>
                  <th className="py-2">Stack</th>
                  <th className="py-2 text-right">Jobs</th>
                  <th className="py-2 text-right">1st-Round</th>
                  <th className="py-2 text-right">Avg Active</th>
                  <th className="py-2 text-right">Tokens</th>
                  <th className="py-2 text-right">Est. USD</th>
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
                    <td className="py-2 text-right font-mono text-zinc-600 dark:text-zinc-300">
                      {p.total_tokens ? formatTokens(p.total_tokens) : '—'}
                    </td>
                    <td className="py-2 text-right font-mono text-emerald-600 dark:text-emerald-300">
                      {p.total_tokens ? formatUsd(p.estimated_cost_usd) : '—'}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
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
