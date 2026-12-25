import React from 'react';
import { RefreshCw, Coins } from 'lucide-react';
import { formatTokens, formatUsd } from '../api/client';
import type { JobUsageDetail } from '../types';

interface UsagePanelProps {
  usage: JobUsageDetail | undefined;
  isSyncing: boolean;
  onSync: () => void;
  syncError?: string | null;
}

export const UsagePanel: React.FC<UsagePanelProps> = ({ usage, isSyncing, onSync, syncError }) => {
  const hasUsage = Boolean(usage && usage.total_tokens > 0);

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-1.5 text-zinc-600 dark:text-zinc-400">
          <Coins className="h-3.5 w-3.5 text-amber-500" />
          <span>LLM Token Usage & API-Equivalent Cost (Claude Code, Codex, Pi)</span>
        </div>
        <button
          type="button"
          onClick={onSync}
          disabled={isSyncing}
          className="inline-flex items-center gap-1.5 rounded-md border border-zinc-300 bg-white px-2.5 py-1 text-[11px] font-medium text-zinc-700 hover:bg-zinc-100 disabled:opacity-50 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200 dark:hover:bg-zinc-800"
        >
          <RefreshCw className={`h-3 w-3 ${isSyncing ? 'animate-spin' : ''}`} />
          {isSyncing ? 'Scanning…' : 'Scan Transcripts'}
        </button>
      </div>

      {syncError && (
        <div className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-[11px] text-rose-700 dark:border-rose-500/30 dark:bg-rose-500/10 dark:text-rose-300">
          {syncError}
        </div>
      )}

      {!hasUsage ? (
        <div className="rounded-lg border border-dashed border-zinc-300 bg-zinc-50/70 p-5 text-center dark:border-zinc-700 dark:bg-zinc-900/40">
          <p className="text-xs font-medium text-zinc-700 dark:text-zinc-300">No LLM token usage recorded yet.</p>
          <p className="mt-1 text-[11px] text-zinc-500">
            Click <strong>Scan Transcripts</strong> (or run <code className="font-mono">factory-kit usage --sync</code>) to
            collect local Claude Code, Codex, and Pi session logs.
          </p>
        </div>
      ) : (
        <>
          <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
            <div className="rounded-lg border border-zinc-200 bg-zinc-50 p-3 dark:border-zinc-800 dark:bg-zinc-900/60">
              <div className="text-zinc-500">Total Tokens</div>
              <div className="mt-1 font-mono text-sm font-semibold tabular-nums text-zinc-900 dark:text-zinc-100">
                {formatTokens(usage!.total_tokens)}
              </div>
              <div className="mt-0.5 text-[10px] text-zinc-500">{usage!.turn_count} LLM turns</div>
            </div>
            <div className="rounded-lg border border-zinc-200 bg-zinc-50 p-3 dark:border-zinc-800 dark:bg-zinc-900/60">
              <div className="text-zinc-500">Est. Cost (API-equiv)</div>
              <div className="mt-1 font-mono text-sm font-semibold tabular-nums text-emerald-600 dark:text-emerald-300">
                {formatUsd(usage!.estimated_cost_usd)}
              </div>
              <div className="mt-0.5 text-[10px] text-zinc-500">
                {usage!.runtimes.join(', ') || '—'}
              </div>
            </div>
            <div className="rounded-lg border border-zinc-200 bg-zinc-50 p-3 dark:border-zinc-800 dark:bg-zinc-900/60">
              <div className="text-zinc-500">Cache Hit Rate</div>
              <div className="mt-1 font-mono text-sm font-semibold tabular-nums text-sky-600 dark:text-sky-300">
                {usage!.cache_hit_rate}%
              </div>
              <div className="mt-0.5 text-[10px] text-zinc-500">
                read {formatTokens(usage!.cache_read_tokens)}
              </div>
            </div>
            <div className="rounded-lg border border-zinc-200 bg-zinc-50 p-3 dark:border-zinc-800 dark:bg-zinc-900/60">
              <div className="text-zinc-500">Output Tokens</div>
              <div className="mt-1 font-mono text-sm font-semibold tabular-nums text-zinc-900 dark:text-zinc-100">
                {formatTokens(usage!.output_tokens)}
              </div>
              <div className="mt-0.5 text-[10px] text-zinc-500">
                in {formatTokens(usage!.input_tokens)} · cw {formatTokens(usage!.cache_write_tokens)}
              </div>
            </div>
          </div>

          {usage!.unpriced_models.length > 0 && (
            <div className="rounded-lg border border-amber-200 bg-amber-50/80 px-3 py-2 text-[11px] text-amber-800 dark:border-amber-500/30 dark:bg-amber-500/10 dark:text-amber-300">
              Unpriced model(s): <span className="font-mono">{usage!.unpriced_models.join(', ')}</span>. Add custom
              rates under <code className="font-mono">[pricing."&lt;model&gt;"]</code> in{' '}
              <code className="font-mono">~/.factory-kit/config.toml</code>.
            </div>
          )}

          {usage!.by_model.length > 0 && (
            <div className="rounded-lg border border-zinc-200 bg-white p-3 dark:border-zinc-800 dark:bg-zinc-900/40">
              <h4 className="mb-2 text-[11px] font-semibold uppercase tracking-wider text-zinc-500 dark:text-zinc-400">
                By Model
              </h4>
              <div className="overflow-x-auto">
                <table className="w-full text-left text-[11px]">
                  <thead className="border-b border-zinc-200 text-zinc-500 dark:border-zinc-800">
                    <tr>
                      <th className="py-1.5 pr-2">Model</th>
                      <th className="py-1.5 pr-2">Runtime</th>
                      <th className="py-1.5 px-2 text-right">Input</th>
                      <th className="py-1.5 px-2 text-right">Cache W</th>
                      <th className="py-1.5 px-2 text-right">Cache R</th>
                      <th className="py-1.5 px-2 text-right">Output</th>
                      <th className="py-1.5 px-2 text-right">Total</th>
                      <th className="py-1.5 pl-2 text-right">Est. USD</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-zinc-200/60 font-mono tabular-nums dark:divide-zinc-800/60">
                    {usage!.by_model.map((m) => (
                      <tr key={`${m.runtime}:${m.model}`}>
                        <td className="py-1.5 pr-2 font-medium text-zinc-800 dark:text-zinc-200">{m.model}</td>
                        <td className="py-1.5 pr-2 text-zinc-500">{m.runtime}</td>
                        <td className="py-1.5 px-2 text-right">{formatTokens(m.input_tokens)}</td>
                        <td className="py-1.5 px-2 text-right text-zinc-500">{formatTokens(m.cache_write_tokens)}</td>
                        <td className="py-1.5 px-2 text-right text-sky-600 dark:text-sky-400">
                          {formatTokens(m.cache_read_tokens)}
                        </td>
                        <td className="py-1.5 px-2 text-right">{formatTokens(m.output_tokens)}</td>
                        <td className="py-1.5 px-2 text-right font-semibold">{formatTokens(m.total_tokens)}</td>
                        <td className="py-1.5 pl-2 text-right font-semibold text-emerald-600 dark:text-emerald-300">
                          {formatUsd(m.estimated_cost_usd)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}

          {usage!.by_role.length > 0 && (
            <div className="rounded-lg border border-zinc-200 bg-white p-3 dark:border-zinc-800 dark:bg-zinc-900/40">
              <h4 className="mb-2 text-[11px] font-semibold uppercase tracking-wider text-zinc-500 dark:text-zinc-400">
                By Role & Round
              </h4>
              <div className="overflow-x-auto">
                <table className="w-full text-left text-[11px]">
                  <thead className="border-b border-zinc-200 text-zinc-500 dark:border-zinc-800">
                    <tr>
                      <th className="py-1.5 pr-2">Role</th>
                      <th className="py-1.5 px-2">Round</th>
                      <th className="py-1.5 px-2">Model</th>
                      <th className="py-1.5 px-2 text-right">Turns</th>
                      <th className="py-1.5 px-2 text-right">Total Tok</th>
                      <th className="py-1.5 pl-2 text-right">Est. USD</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-zinc-200/60 font-mono tabular-nums dark:divide-zinc-800/60">
                    {usage!.by_role.map((r, idx) => (
                      <tr key={`${r.role}-${r.round}-${r.runtime}-${r.model}-${idx}`}>
                        <td className="py-1.5 pr-2 font-sans font-medium text-zinc-800 dark:text-zinc-200">{r.role}</td>
                        <td className="py-1.5 px-2 text-zinc-500">R{r.round}</td>
                        <td className="py-1.5 px-2 text-zinc-700 dark:text-zinc-300">
                          {r.model} <span className="text-zinc-400">({r.runtime})</span>
                        </td>
                        <td className="py-1.5 px-2 text-right text-zinc-500">{r.turn_count}</td>
                        <td className="py-1.5 px-2 text-right">{formatTokens(r.total_tokens)}</td>
                        <td className="py-1.5 pl-2 text-right font-semibold text-emerald-600 dark:text-emerald-300">
                          {formatUsd(r.estimated_cost_usd)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </>
      )}
    </div>
  );
};
