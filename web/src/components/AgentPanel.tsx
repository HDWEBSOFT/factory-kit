import React, { useEffect, useMemo, useRef, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import {
  AlertTriangle,
  Check,
  Copy,
  Crosshair,
  Link2,
  Send,
  Terminal,
  Unlink,
  XCircle,
} from 'lucide-react';
import { api } from '../api/client';
import type { HerdrAgentInfo, JobSummary } from '../types';

interface AgentPanelProps {
  job: JobSummary;
}

const STAGE_QUICK_PROMPTS: Record<string, Array<{ label: string; text: string }>> = {
  'needs-human': [
    { label: 'Approve & continue', text: 'Approved. Please proceed to the next step.' },
    { label: 'Re-run verify', text: 'Please re-run factory-kit verify and report the result.' },
    { label: 'Fix review findings', text: 'Please address all remaining review findings and re-verify.' },
  ],
  'spec-review': [
    { label: 'Approve spec', text: 'Spec looks good — proceed to build.' },
  ],
  'pr-open': [
    { label: 'Check CI & comments', text: 'Check PR CI status and review comments, then fix any issues.' },
  ],
};

function statusBadgeStyle(status: string): string {
  switch (status) {
    case 'blocked':
      return 'bg-amber-100 text-amber-800 ring-amber-300 dark:bg-amber-500/20 dark:text-amber-300 dark:ring-amber-500/40';
    case 'working':
      return 'bg-indigo-100 text-indigo-800 ring-indigo-300 dark:bg-indigo-500/20 dark:text-indigo-300 dark:ring-indigo-500/40';
    case 'done':
      return 'bg-emerald-100 text-emerald-800 ring-emerald-300 dark:bg-emerald-500/20 dark:text-emerald-300 dark:ring-emerald-500/40';
    case 'idle':
      return 'bg-zinc-100 text-zinc-700 ring-zinc-300 dark:bg-zinc-800 dark:text-zinc-300 dark:ring-zinc-700';
    default:
      return 'bg-zinc-100 text-zinc-600 ring-zinc-300 dark:bg-zinc-800 dark:text-zinc-400 dark:ring-zinc-700';
  }
}

function formatAgentOption(ag: HerdrAgentInfo): string {
  const name = ag.name ? `${ag.name} (${ag.agent})` : ag.display_agent || ag.agent || 'agent';
  const shortCwd = ag.foreground_cwd || ag.cwd;
  const tail = shortCwd ? shortCwd.split('/').slice(-2).join('/') : '';
  return `${ag.pane_id} · ${name} [${ag.status}]${tail ? ` — ${tail}` : ''}`;
}

export const AgentPanel: React.FC<AgentPanelProps> = ({ job }) => {
  const qc = useQueryClient();
  const [promptText, setPromptText] = useState('');
  const [forceSend, setForceSend] = useState(false);
  const [confirmCtrlC, setConfirmCtrlC] = useState(false);
  const [autoScroll, setAutoScroll] = useState(true);
  const [copied, setCopied] = useState(false);
  const [outputText, setOutputText] = useState('');
  const [streamErr, setStreamErr] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [actionNotice, setActionNotice] = useState<string | null>(null);
  const [selectedBindPane, setSelectedBindPane] = useState('');
  const consoleRef = useRef<HTMLPreElement | null>(null);

  const agentQuery = useQuery({
    queryKey: ['job-agent', job.project, job.id],
    queryFn: () => api.getJobAgent(job.project, job.id),
    refetchInterval: 4000,
  });

  const data = agentQuery.data;
  const boundPaneId = data?.binding_mode === 'bound' ? data.bound_pane_id : null;
  const liveAgent = data?.agent ?? null;
  const liveStatus = liveAgent?.status ?? 'unknown';

  useEffect(() => {
    setOutputText('');
    setStreamErr(null);
    setActionError(null);
    setActionNotice(null);
    setConfirmCtrlC(false);
  }, [job.project, job.id, boundPaneId]);

  useEffect(() => {
    if (!boundPaneId || !data?.herdr_available) return;
    const es = new EventSource(
      `/api/jobs/${encodeURIComponent(job.project)}/${encodeURIComponent(job.id)}/agent/stream?lines=180`,
    );
    es.addEventListener('output', (ev) => {
      try {
        const parsed = JSON.parse((ev as MessageEvent).data) as { text: string };
        setOutputText(parsed.text);
        setStreamErr(null);
      } catch {
        // ignore parse issues
      }
    });
    es.addEventListener('error', (ev) => {
      const msgEvent = ev as MessageEvent;
      if (msgEvent.data) {
        try {
          const parsed = JSON.parse(msgEvent.data) as { detail?: string };
          if (parsed.detail) setStreamErr(parsed.detail);
        } catch {
          // ignore
        }
      }
    });
    return () => es.close();
  }, [job.project, job.id, boundPaneId, data?.herdr_available]);

  useEffect(() => {
    if (autoScroll && consoleRef.current) {
      consoleRef.current.scrollTop = consoleRef.current.scrollHeight;
    }
  }, [outputText, autoScroll]);

  const bindMut = useMutation({
    mutationFn: (paneId: string | null) => api.bindJobAgent(job.project, job.id, paneId),
    onSuccess: () => {
      setActionError(null);
      setActionNotice('Pane binding updated.');
      void qc.invalidateQueries({ queryKey: ['job-agent', job.project, job.id] });
      void qc.invalidateQueries({ queryKey: ['jobs'] });
    },
    onError: (err: Error) => setActionError(err.message),
  });

  const promptMut = useMutation({
    mutationFn: ({ text, force }: { text: string; force: boolean }) =>
      api.promptJobAgent(job.project, job.id, text, force),
    onSuccess: () => {
      setPromptText('');
      setActionError(null);
      setActionNotice('Prompt sent to agent.');
      void qc.invalidateQueries({ queryKey: ['job-agent', job.project, job.id] });
    },
    onError: (err: Error) => setActionError(err.message),
  });

  const keysMut = useMutation({
    mutationFn: (keys: string[]) => api.sendJobAgentKeys(job.project, job.id, keys),
    onSuccess: (_res, keys) => {
      setConfirmCtrlC(false);
      setActionError(null);
      setActionNotice(`Sent keys: ${keys.join(' ')}`);
      void qc.invalidateQueries({ queryKey: ['job-agent', job.project, job.id] });
    },
    onError: (err: Error) => setActionError(err.message),
  });

  const focusMut = useMutation({
    mutationFn: () => api.focusJobAgent(job.project, job.id),
    onSuccess: () => {
      setActionError(null);
      setActionNotice('Focused pane in Herdr.');
    },
    onError: (err: Error) => setActionError(err.message),
  });

  const quickChips = useMemo(() => {
    return STAGE_QUICK_PROMPTS[job.stage] ?? [
      { label: 'Status update', text: 'Summarize current progress and next step.' },
    ];
  }, [job.stage]);

  const handleCopy = async () => {
    if (!outputText) return;
    try {
      await navigator.clipboard.writeText(outputText);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    } catch {
      // ignore clipboard errors
    }
  };

  const handleSendPrompt = () => {
    const trimmed = promptText.trim();
    if (!trimmed || promptMut.isPending) return;
    promptMut.mutate({ text: trimmed, force: forceSend });
  };

  if (agentQuery.isLoading) {
    return <div className="text-zinc-500">Checking Herdr agent status...</div>;
  }

  if (!data?.herdr_available) {
    return (
      <div className="rounded-xl border border-zinc-200 bg-zinc-50 p-4 text-zinc-600 dark:border-zinc-800 dark:bg-zinc-900/50 dark:text-zinc-400">
        <div className="flex items-center gap-2 font-semibold text-zinc-800 dark:text-zinc-200">
          <Terminal className="h-4 w-4 text-zinc-500" />
          Herdr is currently offline
        </div>
        <p className="mt-1.5 text-xs">
          Start Herdr (or run your `/factory` session inside a Herdr pane) to view live terminal output and interact with
          the agent from this dashboard.
        </p>
        {data?.herdr_error && (
          <p className="mt-2 font-mono text-[11px] text-zinc-500">{data.herdr_error}</p>
        )}
      </div>
    );
  }

  return (
    <div className="space-y-4">
      {/* Connection & Binding Bar */}
      <div className="rounded-xl border border-zinc-200 bg-zinc-50 p-3 dark:border-zinc-800 dark:bg-zinc-900/50">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-2">
            <Terminal className="h-4 w-4 text-indigo-600 dark:text-indigo-400" />
            {boundPaneId && liveAgent ? (
              <>
                <span className="font-mono text-xs font-semibold text-zinc-900 dark:text-zinc-100">
                  {liveAgent.pane_id}
                </span>
                <span className="text-zinc-500">·</span>
                <span className="text-xs text-zinc-700 dark:text-zinc-300">
                  {liveAgent.name || liveAgent.display_agent || liveAgent.agent || 'agent'}
                </span>
                <span
                  className={`rounded-full px-2 py-0.5 text-[10px] font-semibold uppercase ring-1 ${statusBadgeStyle(liveStatus)}`}
                >
                  {liveStatus}
                </span>
              </>
            ) : data.stale_binding ? (
              <span className="text-xs text-amber-700 dark:text-amber-300">
                Previously bound to <code className="font-mono">{data.bound_pane_id}</code> (pane no longer active)
              </span>
            ) : (
              <span className="text-xs text-zinc-600 dark:text-zinc-400">No Herdr pane bound to this job</span>
            )}
          </div>

          <div className="flex items-center gap-1.5">
            {boundPaneId && liveAgent && (
              <button
                type="button"
                onClick={() => focusMut.mutate()}
                disabled={focusMut.isPending}
                className="inline-flex items-center gap-1 rounded-md border border-zinc-300 bg-white px-2.5 py-1 text-[11px] font-medium text-zinc-700 hover:bg-zinc-100 dark:border-zinc-700 dark:bg-zinc-800 dark:text-zinc-200 dark:hover:bg-zinc-700"
              >
                <Crosshair className="h-3 w-3" /> Focus in Herdr
              </button>
            )}
            {(boundPaneId || data.stale_binding) && (
              <button
                type="button"
                onClick={() => bindMut.mutate(null)}
                disabled={bindMut.isPending}
                className="inline-flex items-center gap-1 rounded-md border border-zinc-200 bg-white px-2 py-1 text-[11px] text-zinc-500 hover:text-zinc-800 dark:border-zinc-800 dark:bg-zinc-900 dark:text-zinc-400 dark:hover:text-zinc-200"
              >
                <Unlink className="h-3 w-3" /> Unbind
              </button>
            )}
          </div>
        </div>

        {/* Inferred suggestion */}
        {data.binding_mode === 'inferred' && liveAgent && (
          <div className="mt-2.5 flex flex-wrap items-center justify-between gap-2 rounded-lg border border-indigo-200 bg-indigo-50/70 px-3 py-2 dark:border-indigo-500/30 dark:bg-indigo-500/10">
            <span className="text-[11px] text-indigo-800 dark:text-indigo-200">
              Detected matching pane by working directory: <code className="font-mono font-semibold">{liveAgent.pane_id}</code> (
              {liveAgent.agent} · {liveAgent.status})
            </span>
            <button
              type="button"
              onClick={() => bindMut.mutate(liveAgent.pane_id)}
              disabled={bindMut.isPending}
              className="inline-flex items-center gap-1 rounded-md bg-indigo-600 px-2.5 py-1 text-[11px] font-medium text-white hover:bg-indigo-500"
            >
              <Link2 className="h-3 w-3" /> Bind pane
            </button>
          </div>
        )}

        {/* Manual pane picker */}
        {(!boundPaneId || data.stale_binding) && data.available_agents.length > 0 && (
          <div className="mt-2.5 flex flex-wrap items-center gap-2">
            <select
              value={selectedBindPane}
              onChange={(e) => setSelectedBindPane(e.target.value)}
              className="min-w-0 flex-1 rounded-md border border-zinc-300 bg-white px-2.5 py-1.5 font-mono text-[11px] text-zinc-800 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-200"
            >
              <option value="">Select a live Herdr agent pane to bind...</option>
              {data.available_agents.map((ag) => (
                <option key={ag.pane_id} value={ag.pane_id}>
                  {formatAgentOption(ag)}
                </option>
              ))}
            </select>
            <button
              type="button"
              disabled={!selectedBindPane || bindMut.isPending}
              onClick={() => bindMut.mutate(selectedBindPane)}
              className="inline-flex items-center gap-1 rounded-md bg-indigo-600 px-3 py-1.5 text-[11px] font-medium text-white hover:bg-indigo-500 disabled:opacity-40"
            >
              <Link2 className="h-3 w-3" /> Bind
            </button>
          </div>
        )}
      </div>

      {/* Feedback alerts */}
      {actionError && (
        <div className="rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-700 dark:border-rose-500/30 dark:bg-rose-500/10 dark:text-rose-300">
          {actionError}
        </div>
      )}
      {actionNotice && !actionError && (
        <div className="rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-1.5 text-[11px] text-emerald-700 dark:border-emerald-500/30 dark:bg-emerald-500/10 dark:text-emerald-300">
          {actionNotice}
        </div>
      )}

      {/* Bound live console + interaction */}
      {boundPaneId && liveAgent && (
        <>
          {/* Live terminal output */}
          <div className="space-y-1.5">
            <div className="flex items-center justify-between">
              <span className="font-semibold text-zinc-700 dark:text-zinc-300">Live terminal output</span>
              <div className="flex items-center gap-2">
                <label className="flex cursor-pointer items-center gap-1 text-[11px] text-zinc-500 dark:text-zinc-400">
                  <input
                    type="checkbox"
                    checked={autoScroll}
                    onChange={(e) => setAutoScroll(e.target.checked)}
                    className="rounded border-zinc-300"
                  />
                  Auto-scroll
                </label>
                <button
                  type="button"
                  onClick={() => void handleCopy()}
                  className="inline-flex items-center gap-1 rounded border border-zinc-200 bg-white px-2 py-0.5 text-[11px] text-zinc-600 hover:text-zinc-900 dark:border-zinc-800 dark:bg-zinc-900 dark:text-zinc-400 dark:hover:text-zinc-200"
                >
                  {copied ? <Check className="h-3 w-3 text-emerald-500" /> : <Copy className="h-3 w-3" />}
                  {copied ? 'Copied' : 'Copy'}
                </button>
              </div>
            </div>
            <pre
              ref={consoleRef}
              className="max-h-80 overflow-auto whitespace-pre-wrap rounded-lg border border-zinc-300 bg-zinc-950 p-3 font-mono text-[11px] leading-relaxed text-zinc-200 dark:border-zinc-800 dark:bg-black"
            >
              {streamErr ? `[stream error] ${streamErr}` : outputText || 'Connecting to Herdr pane output...'}
            </pre>
          </div>

          {/* Blocked approval controls */}
          {liveStatus === 'blocked' && (
            <div className="space-y-2.5 rounded-xl border border-amber-300 bg-amber-50/80 p-3 dark:border-amber-500/40 dark:bg-amber-500/10">
              <div className="flex items-center gap-2 text-xs font-semibold text-amber-900 dark:text-amber-200">
                <AlertTriangle className="h-4 w-4 shrink-0" />
                Agent is blocked waiting for terminal approval or input
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <button
                  type="button"
                  disabled={keysMut.isPending}
                  onClick={() => keysMut.mutate(['y', 'enter'])}
                  className="inline-flex items-center gap-1 rounded-md bg-emerald-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-emerald-500"
                >
                  <Check className="h-3.5 w-3.5" /> Approve (y + Enter)
                </button>
                <button
                  type="button"
                  disabled={keysMut.isPending}
                  onClick={() => keysMut.mutate(['n', 'enter'])}
                  className="inline-flex items-center gap-1 rounded-md bg-rose-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-rose-500"
                >
                  <XCircle className="h-3.5 w-3.5" /> Deny (n + Enter)
                </button>
                <button
                  type="button"
                  disabled={keysMut.isPending}
                  onClick={() => keysMut.mutate(['enter'])}
                  className="rounded-md border border-zinc-300 bg-white px-2.5 py-1.5 text-xs font-medium text-zinc-700 hover:bg-zinc-100 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
                >
                  Enter
                </button>
                <button
                  type="button"
                  disabled={keysMut.isPending}
                  onClick={() => keysMut.mutate(['esc'])}
                  className="rounded-md border border-zinc-300 bg-white px-2.5 py-1.5 text-xs font-medium text-zinc-700 hover:bg-zinc-100 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200"
                >
                  Esc
                </button>
                {!confirmCtrlC ? (
                  <button
                    type="button"
                    onClick={() => setConfirmCtrlC(true)}
                    className="rounded-md border border-rose-300 bg-white px-2.5 py-1.5 text-xs font-medium text-rose-700 hover:bg-rose-50 dark:border-rose-500/40 dark:bg-zinc-900 dark:text-rose-300"
                  >
                    Ctrl+C
                  </button>
                ) : (
                  <button
                    type="button"
                    disabled={keysMut.isPending}
                    onClick={() => keysMut.mutate(['ctrl+c'])}
                    className="rounded-md bg-rose-700 px-2.5 py-1.5 text-xs font-semibold text-white hover:bg-rose-600"
                  >
                    Confirm Ctrl+C
                  </button>
                )}
              </div>
            </div>
          )}

          {/* Prompt composer */}
          <div className="space-y-2 rounded-xl border border-zinc-200 bg-zinc-50 p-3 dark:border-zinc-800 dark:bg-zinc-900/40">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="font-semibold text-zinc-700 dark:text-zinc-300">Send prompt to agent</span>
              {liveStatus === 'working' && (
                <div className="flex items-center gap-2">
                  <label className="flex cursor-pointer items-center gap-1 text-[11px] text-amber-700 dark:text-amber-300">
                    <input
                      type="checkbox"
                      checked={forceSend}
                      onChange={(e) => setForceSend(e.target.checked)}
                    />
                    Force while working
                  </label>
                  <button
                    type="button"
                    disabled={keysMut.isPending}
                    onClick={() => keysMut.mutate(['esc'])}
                    className="rounded border border-zinc-300 bg-white px-2 py-0.5 text-[11px] text-zinc-600 hover:text-zinc-900 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-300"
                  >
                    Send Esc
                  </button>
                </div>
              )}
            </div>

            {liveStatus !== 'blocked' && (
              <div className="flex flex-wrap gap-1.5">
                {quickChips.map((chip) => (
                  <button
                    key={chip.label}
                    type="button"
                    onClick={() => setPromptText(chip.text)}
                    className="rounded-full border border-zinc-200 bg-white px-2.5 py-0.5 text-[11px] text-zinc-600 transition hover:border-indigo-400 hover:text-indigo-700 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-300 dark:hover:border-indigo-500/60 dark:hover:text-indigo-300"
                  >
                    {chip.label}
                  </button>
                ))}
              </div>
            )}

            <textarea
              rows={3}
              value={promptText}
              onChange={(e) => setPromptText(e.target.value)}
              onKeyDown={(e) => {
                if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
                  e.preventDefault();
                  handleSendPrompt();
                }
              }}
              disabled={liveStatus === 'blocked'}
              placeholder={
                liveStatus === 'blocked'
                  ? 'Resolve the approval prompt above before sending a new prompt...'
                  : 'Type instruction or feedback for the agent (Cmd+Enter to send)...'
              }
              className="w-full rounded-lg border border-zinc-300 bg-white p-2.5 text-xs text-zinc-900 placeholder:text-zinc-400 focus:border-indigo-500 focus:outline-none disabled:opacity-50 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100"
            />
            <div className="flex items-center justify-between">
              <span className="text-[10px] text-zinc-500">Logged to factory/events.jsonl</span>
              <button
                type="button"
                disabled={
                  !promptText.trim() ||
                  promptMut.isPending ||
                  liveStatus === 'blocked' ||
                  (liveStatus === 'working' && !forceSend)
                }
                onClick={handleSendPrompt}
                className="inline-flex items-center gap-1.5 rounded-md bg-indigo-600 px-3 py-1.5 text-xs font-medium text-white transition hover:bg-indigo-500 disabled:opacity-40"
              >
                <Send className="h-3.5 w-3.5" />
                {promptMut.isPending ? 'Sending...' : 'Send prompt'}
              </button>
            </div>
          </div>
        </>
      )}
    </div>
  );
};
