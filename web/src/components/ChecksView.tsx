import React, { useState } from 'react';
import { useMutation, useQueryClient } from '@tanstack/react-query';
import { Check, Copy, ExternalLink, AlertTriangle } from 'lucide-react';
import { api } from '../api/client';
import type { JobCheckItem } from '../types';

interface ChecksViewProps {
  checks: JobCheckItem[];
}

export const ChecksView: React.FC<ChecksViewProps> = ({ checks }) => {
  const qc = useQueryClient();
  const [copiedKey, setCopiedKey] = useState<string | null>(null);

  const verifyMut = useMutation({
    mutationFn: ({ project, jobId, ac }: { project: string; jobId: string; ac: string }) =>
      api.verifyCheck(project, jobId, ac),
    onSuccess: () => void qc.invalidateQueries(),
  });

  const failMut = useMutation({
    mutationFn: ({ project, jobId, ac }: { project: string; jobId: string; ac: string }) =>
      api.failCheck(project, jobId, ac, 'Failed manual check'),
    onSuccess: () => void qc.invalidateQueries(),
  });

  const verifyAllMut = useMutation({
    mutationFn: ({ project, jobId }: { project: string; jobId: string }) => api.verifyAllChecks(project, jobId),
    onSuccess: () => void qc.invalidateQueries(),
  });

  if (checks.length === 0) {
    return (
      <div className="rounded-xl border border-zinc-200 bg-white p-10 text-center text-sm text-zinc-500 dark:border-zinc-800 dark:bg-zinc-900/40 dark:text-zinc-400">
        All checks across registered projects are verified.
      </div>
    );
  }

  const grouped = new Map<string, JobCheckItem[]>();
  for (const c of checks) {
    const key = `${c.project}:${c.job_id}`;
    const list = grouped.get(key) ?? [];
    list.push(c);
    grouped.set(key, list);
  }

  return (
    <div className="grid items-start gap-4 xl:grid-cols-2">
      {Array.from(grouped.entries()).map(([groupKey, items]) => {
        const first = items[0];
        return (
          <div
            key={groupKey}
            className="rounded-xl border border-zinc-200 bg-white p-4 space-y-3 shadow-2xs dark:border-zinc-800 dark:bg-zinc-900/50"
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <span className="rounded bg-zinc-100 px-2 py-0.5 font-mono text-xs text-zinc-700 dark:bg-zinc-800 dark:text-zinc-200">
                  {first.project}
                </span>
                <span className="font-mono text-xs font-semibold text-indigo-600 dark:text-indigo-300">
                  {first.job_id}
                </span>
                {first.stage && (
                  <span className="rounded bg-zinc-100 px-1.5 py-0.5 text-[11px] text-zinc-600 dark:bg-zinc-800 dark:text-zinc-400">
                    {first.stage}
                  </span>
                )}
                {first.pr && (
                  <a
                    href={first.pr}
                    target="_blank"
                    rel="noreferrer"
                    className="inline-flex items-center gap-1 text-xs text-sky-600 hover:underline dark:text-sky-400"
                  >
                    PR <ExternalLink className="h-3 w-3" />
                  </a>
                )}
              </div>
              <button
                onClick={() => verifyAllMut.mutate({ project: first.project, jobId: first.job_id })}
                className="rounded-md bg-emerald-600 px-3 py-1 text-xs font-medium text-white hover:bg-emerald-500"
              >
                Verify all ({items.length})
              </button>
            </div>

            <div className="space-y-2">
              {items.map((c) => {
                const copyId = `${groupKey}:${c.ac}`;
                return (
                  <div
                    key={c.ac}
                    className="rounded-lg border border-zinc-200 bg-zinc-50 p-3 space-y-2 dark:border-zinc-800/90 dark:bg-zinc-950/70"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-mono text-xs font-semibold text-zinc-800 dark:text-zinc-200">{c.ac}</span>
                      <span className="rounded bg-amber-100 px-2 py-0.5 text-[10px] font-medium text-amber-800 dark:bg-amber-500/15 dark:text-amber-300">
                        {c.status}
                      </span>
                    </div>
                    <p className="text-xs text-zinc-700 dark:text-zinc-300">{c.text}</p>
                    {c.how && (
                      <div className="flex items-start justify-between gap-2 rounded border border-zinc-200 bg-zinc-100/80 p-2 dark:border-zinc-800 dark:bg-zinc-900">
                        <pre className="whitespace-pre-wrap font-mono text-[11px] text-zinc-600 dark:text-zinc-400">
                          {c.how}
                        </pre>
                        <button
                          onClick={() => {
                            void navigator.clipboard.writeText(c.how);
                            setCopiedKey(copyId);
                            setTimeout(() => setCopiedKey(null), 1500);
                          }}
                          className="shrink-0 rounded p-1 text-zinc-500 hover:bg-zinc-200 hover:text-zinc-800 dark:text-zinc-400 dark:hover:bg-zinc-800 dark:hover:text-zinc-200"
                          title="Copy verification steps"
                        >
                          {copiedKey === copyId ? (
                            <Check className="h-3.5 w-3.5 text-emerald-600 dark:text-emerald-400" />
                          ) : (
                            <Copy className="h-3.5 w-3.5" />
                          )}
                        </button>
                      </div>
                    )}
                    <div className="flex gap-2">
                      <button
                        onClick={() => verifyMut.mutate({ project: c.project, jobId: c.job_id, ac: c.ac })}
                        className="inline-flex items-center gap-1 rounded bg-emerald-600 px-2.5 py-1 text-xs text-white hover:bg-emerald-500"
                      >
                        <Check className="h-3 w-3" /> Verified
                      </button>
                      <button
                        onClick={() => failMut.mutate({ project: c.project, jobId: c.job_id, ac: c.ac })}
                        className="inline-flex items-center gap-1 rounded bg-rose-600 px-2.5 py-1 text-xs text-white hover:bg-rose-500"
                      >
                        <AlertTriangle className="h-3 w-3" /> Failed
                      </button>
                    </div>
                  </div>
                );
              })}
            </div>
          </div>
        );
      })}
    </div>
  );
};
