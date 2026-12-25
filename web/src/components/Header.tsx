import React, { useEffect, useRef, useState } from 'react';
import { Activity, CheckSquare, BarChart3, ListTodo, RefreshCw, Sun, Moon, Eye, EyeOff, Check, Terminal, Cpu, Search, Server } from 'lucide-react';
import type { HerdrStatusResponse, ProjectSummary, RemoteMachinesResponse, VerifyQueueState } from '../types';
import type { ThemeMode } from '../App';

export type TabKey = 'board' | 'backlog' | 'checks' | 'analytics';

interface HeaderProps {
  allProjects: ProjectSummary[];
  visibleProjects: ProjectSummary[];
  hiddenProjects: string[];
  onToggleHideProject: (slug: string) => void;
  onShowAllProjects: () => void;
  selectedProject: string;
  onSelectProject: (slug: string) => void;
  activeTab: TabKey;
  onSelectTab: (tab: TabKey) => void;
  openBacklogCount: number;
  openChecksCount: number;
  connected: boolean;
  syncing: boolean;
  onSyncAll: () => void;
  theme: ThemeMode;
  onToggleTheme: () => void;
  herdrStatus?: HerdrStatusResponse;
  verifyQueue?: VerifyQueueState;
  remoteMachines?: RemoteMachinesResponse;
  onRefreshMachines?: () => void;
  onOpenSearch: () => void;
}

export const Header: React.FC<HeaderProps> = ({
  allProjects,
  visibleProjects,
  hiddenProjects,
  onToggleHideProject,
  onShowAllProjects,
  selectedProject,
  onSelectProject,
  activeTab,
  onSelectTab,
  openBacklogCount,
  openChecksCount,
  connected,
  syncing,
  onSyncAll,
  theme,
  onToggleTheme,
  herdrStatus,
  verifyQueue,
  remoteMachines,
  onRefreshMachines,
  onOpenSearch,
}) => {
  const [visibilityOpen, setVisibilityOpen] = useState(false);
  const [queueOpen, setQueueOpen] = useState(false);
  const [machinesOpen, setMachinesOpen] = useState(false);
  const visibilityRef = useRef<HTMLDivElement | null>(null);
  const queueRef = useRef<HTMLDivElement | null>(null);
  const machinesRef = useRef<HTMLDivElement | null>(null);
  const hiddenSet = new Set(hiddenProjects);
  const remoteQueueEntries = Object.entries(verifyQueue?.remote_queues ?? {});
  const remoteActiveCount = remoteQueueEntries.reduce((acc, [, rq]) => acc + (rq.active?.length ?? 0), 0);
  const remoteQueuedCount = remoteQueueEntries.reduce((acc, [, rq]) => acc + (rq.queued?.length ?? 0), 0);
  const activeVerifyCount = (verifyQueue?.active.length ?? 0) + remoteActiveCount;
  const queuedVerifyCount = (verifyQueue?.queued.length ?? 0) + remoteQueuedCount;
  const blockedAgentsCount = (herdrStatus?.agents ?? []).filter((a) => a.status === 'blocked').length;
  const machinesList = remoteMachines?.machines ?? [];
  const onlineMachinesCount = machinesList.filter((m) => m.online).length;

  useEffect(() => {
    if (!visibilityOpen && !queueOpen && !machinesOpen) return;

    const handleMouseDown = (e: MouseEvent) => {
      if (visibilityRef.current && !visibilityRef.current.contains(e.target as Node)) {
        setVisibilityOpen(false);
      }
      if (queueRef.current && !queueRef.current.contains(e.target as Node)) {
        setQueueOpen(false);
      }
      if (machinesRef.current && !machinesRef.current.contains(e.target as Node)) {
        setMachinesOpen(false);
      }
    };

    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        setVisibilityOpen(false);
        setQueueOpen(false);
        setMachinesOpen(false);
      }
    };

    document.addEventListener('mousedown', handleMouseDown);
    window.addEventListener('keydown', handleKeyDown);
    return () => {
      document.removeEventListener('mousedown', handleMouseDown);
      window.removeEventListener('keydown', handleKeyDown);
    };
  }, [visibilityOpen, queueOpen, machinesOpen]);

  return (
    <header className="sticky top-0 z-30 border-b border-zinc-200 bg-white/90 backdrop-blur dark:border-zinc-800/80 dark:bg-zinc-950/90">
      <div className="flex w-full flex-wrap items-center justify-between gap-3 px-4 py-3 sm:px-6">
        <div className="flex items-center gap-4">
          <div className="flex items-center gap-2">
            <span className="inline-flex h-7 w-7 items-center justify-center rounded-md bg-indigo-50 text-xs font-bold text-indigo-700 ring-1 ring-indigo-200 dark:bg-indigo-500/20 dark:text-indigo-300 dark:ring-indigo-500/40">
              FK
            </span>
            <div>
              <h1 className="text-sm font-semibold tracking-tight text-zinc-900 dark:text-zinc-100">Factory Kit</h1>
              <div className="flex items-center gap-1.5 text-[11px] text-zinc-500 dark:text-zinc-400">
                <span
                  className={`h-1.5 w-1.5 rounded-full ${
                    connected ? 'bg-emerald-500 dark:bg-emerald-400' : 'bg-amber-500 dark:bg-amber-400'
                  }`}
                />
                <span>{connected ? 'Live watch' : 'Connecting...'}</span>
              </div>
            </div>
          </div>

          <div ref={visibilityRef} className="relative flex items-center gap-1.5">
            <div className="flex flex-wrap items-center gap-1 rounded-lg border border-zinc-200 bg-zinc-100/80 p-1 dark:border-zinc-800 dark:bg-zinc-900/70">
              {visibleProjects.length > 1 && (
                <button
                  onClick={() => onSelectProject('all')}
                  className={`rounded-md px-2.5 py-1 text-xs font-medium transition ${
                    selectedProject === 'all'
                      ? 'bg-white text-zinc-900 shadow-2xs dark:bg-zinc-800 dark:text-zinc-100'
                      : 'text-zinc-600 hover:text-zinc-900 dark:text-zinc-400 dark:hover:text-zinc-200'
                  }`}
                >
                  All ({visibleProjects.reduce((acc, p) => acc + p.total_jobs, 0)})
                </button>
              )}
              {visibleProjects.length === 0 && allProjects.length > 0 && (
                <span className="px-2.5 py-1 text-xs text-zinc-500 dark:text-zinc-400">No projects shown</span>
              )}
              {visibleProjects.map((p) => {
                const isActive = visibleProjects.length === 1 || selectedProject === p.slug;
                return (
                  <button
                    key={p.slug}
                    onClick={() => onSelectProject(p.slug)}
                    className={`flex items-center gap-1.5 rounded-md px-2.5 py-1 text-xs font-medium transition ${
                      isActive
                        ? 'bg-white text-zinc-900 shadow-2xs dark:bg-zinc-800 dark:text-zinc-100'
                        : 'text-zinc-600 hover:text-zinc-900 dark:text-zinc-400 dark:hover:text-zinc-200'
                    }`}
                  >
                    <span>{p.name}</span>
                    <span className="tabular-nums text-[10px] text-zinc-500 dark:text-zinc-400">{p.total_jobs}</span>
                    {p.active_jobs > 0 && (
                      <span className="rounded bg-indigo-100 px-1 text-[10px] font-semibold text-indigo-700 dark:bg-indigo-500/20 dark:text-indigo-300">
                        {p.active_jobs} active
                      </span>
                    )}
                  </button>
                );
              })}
            </div>

            {allProjects.length > 0 && (
              <button
                type="button"
                onClick={() => setVisibilityOpen((prev) => !prev)}
                aria-label="Project visibility"
                aria-expanded={visibilityOpen}
                title="Show or hide projects"
                className={`inline-flex h-8 w-8 items-center justify-center rounded-lg border transition ${
                  visibilityOpen
                    ? 'border-indigo-300 bg-indigo-50 text-indigo-700 dark:border-indigo-500/50 dark:bg-indigo-500/15 dark:text-indigo-200'
                    : 'border-zinc-200 bg-white text-zinc-500 hover:bg-zinc-100 hover:text-zinc-900 dark:border-zinc-800 dark:bg-zinc-900 dark:text-zinc-400 dark:hover:bg-zinc-800 dark:hover:text-zinc-100'
                }`}
              >
                {hiddenProjects.length > 0 ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
              </button>
            )}

            {visibilityOpen && allProjects.length > 0 && (
              <div className="absolute left-0 top-full z-40 mt-2 w-64 rounded-xl border border-zinc-200 bg-white p-2 shadow-lg dark:border-zinc-800 dark:bg-zinc-900">
                <div className="mb-1.5 flex items-center justify-between px-2 py-1">
                  <span className="text-[11px] font-semibold uppercase tracking-wider text-zinc-500 dark:text-zinc-400">
                    Visible projects
                  </span>
                  {hiddenProjects.length > 0 && (
                    <button
                      type="button"
                      onClick={onShowAllProjects}
                      className="text-[11px] font-medium text-indigo-600 hover:text-indigo-500 dark:text-indigo-400 dark:hover:text-indigo-300"
                    >
                      Show all
                    </button>
                  )}
                </div>
                <div className="space-y-0.5">
                  {allProjects.map((p) => {
                    const isHidden = hiddenSet.has(p.slug);
                    return (
                      <button
                        key={p.slug}
                        type="button"
                        onClick={() => onToggleHideProject(p.slug)}
                        className={`flex w-full items-center justify-between gap-2 rounded-lg px-2 py-1.5 text-left text-xs transition hover:bg-zinc-100 dark:hover:bg-zinc-800/80 ${
                          isHidden ? 'text-zinc-400 dark:text-zinc-500' : 'text-zinc-800 dark:text-zinc-200'
                        }`}
                      >
                        <span className="flex min-w-0 items-center gap-2">
                          <span
                            className={`inline-flex h-4 w-4 shrink-0 items-center justify-center rounded border ${
                              isHidden
                                ? 'border-zinc-300 bg-transparent dark:border-zinc-700'
                                : 'border-indigo-600 bg-indigo-600 text-white dark:border-indigo-500 dark:bg-indigo-500'
                            }`}
                          >
                            {isHidden ? <EyeOff className="h-2.5 w-2.5" /> : <Check className="h-2.5 w-2.5" />}
                          </span>
                          <span className="truncate font-medium">{p.name}</span>
                        </span>
                        <span className="shrink-0 tabular-nums text-[11px] text-zinc-400 dark:text-zinc-500">
                          {p.total_jobs}
                        </span>
                      </button>
                    );
                  })}
                </div>
                <p className="mt-2 border-t border-zinc-200 px-2 pt-2 text-[11px] text-zinc-500 dark:border-zinc-800 dark:text-zinc-400">
                  Hides projects from this browser for clean screenshots.
                </p>
              </div>
            )}
          </div>
        </div>

        <div className="flex items-center gap-2">
          {herdrStatus && herdrStatus.enabled !== false && (
            <span
              title={
                herdrStatus.available
                  ? `${herdrStatus.version || 'Herdr'} connected (${herdrStatus.agents.length} live agents)`
                  : herdrStatus.error || 'Herdr offline'
              }
              className={`hidden items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-[11px] font-medium xl:inline-flex ${
                blockedAgentsCount > 0
                  ? 'border-amber-300 bg-amber-50 text-amber-800 dark:border-amber-500/40 dark:bg-amber-500/15 dark:text-amber-300'
                  : herdrStatus.available
                    ? 'border-emerald-200 bg-emerald-50/70 text-emerald-700 dark:border-emerald-500/30 dark:bg-emerald-500/10 dark:text-emerald-300'
                    : 'border-zinc-200 bg-zinc-50 text-zinc-500 dark:border-zinc-800 dark:bg-zinc-900 dark:text-zinc-500'
              }`}
            >
              <Terminal className="h-3 w-3" />
              {herdrStatus.available
                ? blockedAgentsCount > 0
                  ? `Herdr · ${blockedAgentsCount} blocked`
                  : `Herdr · ${herdrStatus.agents.length}`
                : 'Herdr offline'}
            </span>
          )}

          {machinesList.length > 0 && (
            <div ref={machinesRef} className="relative">
              <button
                type="button"
                onClick={() => setMachinesOpen((prev) => !prev)}
                title="Remote machines connected via herdr-core (hc)"
                className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1.5 text-[11px] font-medium transition ${
                  onlineMachinesCount > 0
                    ? 'border-emerald-200 bg-emerald-50/70 text-emerald-700 hover:bg-emerald-100/70 dark:border-emerald-500/30 dark:bg-emerald-500/10 dark:text-emerald-300 dark:hover:bg-emerald-500/20'
                    : 'border-zinc-200 bg-zinc-50 text-zinc-500 hover:bg-zinc-100 dark:border-zinc-800 dark:bg-zinc-900 dark:text-zinc-400 dark:hover:bg-zinc-800'
                }`}
              >
                <Server className="h-3 w-3" />
                <span
                  className={`h-1.5 w-1.5 rounded-full ${
                    onlineMachinesCount > 0 ? 'bg-emerald-500 dark:bg-emerald-400' : 'bg-zinc-400 dark:bg-zinc-600'
                  }`}
                />
                {machinesList.length === 1 ? (
                  <span>
                    {machinesList[0].id}
                    {(machinesList[0].verify_queue?.active?.length ?? 0) > 0
                      ? ` · ${machinesList[0].verify_queue.active.length}/${machinesList[0].verify_queue.max_concurrent}`
                      : machinesList[0].online
                        ? ''
                        : ` (${machinesList[0].status})`}
                  </span>
                ) : (
                  <span>
                    Remotes · {onlineMachinesCount}/{machinesList.length}
                  </span>
                )}
              </button>
              {machinesOpen && (
                <div className="absolute right-0 top-full z-40 mt-2 w-80 rounded-xl border border-zinc-200 bg-white p-3 text-xs shadow-lg dark:border-zinc-800 dark:bg-zinc-900">
                  <div className="mb-2 flex items-center justify-between">
                    <span className="font-semibold text-zinc-800 dark:text-zinc-200">Remote Machines (hc)</span>
                    {onRefreshMachines && (
                      <button
                        type="button"
                        onClick={onRefreshMachines}
                        className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[11px] text-indigo-600 hover:bg-indigo-50 dark:text-indigo-400 dark:hover:bg-indigo-500/15"
                      >
                        <RefreshCw className="h-3 w-3" /> Refresh
                      </button>
                    )}
                  </div>
                  <div className="space-y-2">
                    {machinesList.map((m) => {
                      const activeCnt = m.verify_queue?.active?.length ?? 0;
                      const queuedCnt = m.verify_queue?.queued?.length ?? 0;
                      const maxConc = m.verify_queue?.max_concurrent ?? m.verify_max_concurrent ?? 1;
                      return (
                        <div
                          key={m.id}
                          className="rounded-lg border border-zinc-200 bg-zinc-50/80 p-2.5 dark:border-zinc-800 dark:bg-zinc-950/70"
                        >
                          <div className="flex items-center justify-between gap-2">
                            <span className="flex items-center gap-1.5 font-mono font-semibold text-zinc-900 dark:text-zinc-100">
                              <span
                                className={`h-2 w-2 rounded-full ${
                                  m.online ? 'bg-emerald-500 dark:bg-emerald-400' : 'bg-rose-500 dark:bg-rose-400'
                                }`}
                              />
                              {m.id}
                            </span>
                            <span
                              className={`rounded px-1.5 py-0.5 text-[10px] font-medium ${
                                m.online
                                  ? 'bg-emerald-100 text-emerald-700 dark:bg-emerald-500/20 dark:text-emerald-300'
                                  : 'bg-zinc-200 text-zinc-600 dark:bg-zinc-800 dark:text-zinc-400'
                              }`}
                            >
                              {m.online ? 'online' : m.status}
                            </span>
                          </div>
                          <div className="mt-1.5 flex flex-wrap gap-1.5 font-mono text-[10px] text-zinc-500 dark:text-zinc-400">
                            <span>
                              verify {activeCnt}/{maxConc}
                              {queuedCnt > 0 ? ` (+${queuedCnt}q)` : ''}
                            </span>
                            {m.pytest_workers && <span>· pytest={m.pytest_workers}</span>}
                            {m.vitest_workers && <span>· vitest={m.vitest_workers}</span>}
                          </div>
                          {m.projects.length > 0 && (
                            <div className="mt-1.5 flex flex-wrap gap-1">
                              {m.projects.map((p) => (
                                <span
                                  key={p.slug}
                                  title={p.root_path || undefined}
                                  className={`rounded px-1.5 py-0.5 text-[10px] ${
                                    p.verify_default
                                      ? 'bg-indigo-100 font-medium text-indigo-700 dark:bg-indigo-500/20 dark:text-indigo-300'
                                      : 'bg-zinc-200/70 text-zinc-600 dark:bg-zinc-800 dark:text-zinc-400'
                                  }`}
                                >
                                  {p.slug}
                                  {p.verify_default ? ' · verify' : ''}
                                </span>
                              ))}
                            </div>
                          )}
                          {activeCnt > 0 && (
                            <div className="mt-1.5 space-y-1 border-t border-zinc-200/70 pt-1.5 dark:border-zinc-800">
                              {m.verify_queue.active.map((e) => (
                                <div key={e.token} className="font-mono text-[10px] text-emerald-700 dark:text-emerald-300">
                                  Running: [{e.project}] {e.job_id}
                                </div>
                              ))}
                            </div>
                          )}
                        </div>
                      );
                    })}
                  </div>
                </div>
              )}
            </div>
          )}

          {activeVerifyCount + queuedVerifyCount > 0 && verifyQueue && (
            <div ref={queueRef} className="relative">
              <button
                type="button"
                onClick={() => setQueueOpen((prev) => !prev)}
                className="inline-flex items-center gap-1.5 rounded-lg border border-indigo-200 bg-indigo-50 px-2.5 py-1.5 text-[11px] font-medium text-indigo-700 hover:bg-indigo-100 dark:border-indigo-500/40 dark:bg-indigo-500/15 dark:text-indigo-300"
              >
                <Cpu className="h-3 w-3 animate-pulse" />
                Verify: {activeVerifyCount}
                {remoteActiveCount === 0 ? `/${verifyQueue.max_concurrent}` : ' active'}
                {queuedVerifyCount > 0 ? ` · ${queuedVerifyCount} queued` : ''}
              </button>
              {queueOpen && (
                <div className="absolute right-0 top-full z-40 mt-2 w-72 rounded-xl border border-zinc-200 bg-white p-3 text-xs shadow-lg dark:border-zinc-800 dark:bg-zinc-900">
                  <div className="mb-2 flex items-center justify-between">
                    <span className="font-semibold text-zinc-800 dark:text-zinc-200">Verify Queue</span>
                    <span className="font-mono text-[10px] text-zinc-500">local max {verifyQueue.max_concurrent}</span>
                  </div>
                  {(verifyQueue.active.length > 0 || remoteActiveCount > 0) && (
                    <div className="mb-2 space-y-1">
                      <div className="text-[10px] font-semibold uppercase text-emerald-600 dark:text-emerald-400">
                        Running
                      </div>
                      {verifyQueue.active.map((e) => (
                        <div key={e.token} className="rounded bg-zinc-50 px-2 py-1 font-mono text-[11px] dark:bg-zinc-950">
                          [{e.project}] {e.job_id}
                        </div>
                      ))}
                      {remoteQueueEntries.map(([mid, rq]) =>
                        (rq.active ?? []).map((e) => (
                          <div
                            key={`${mid}:${e.token}`}
                            className="flex items-center justify-between gap-1 rounded bg-zinc-50 px-2 py-1 font-mono text-[11px] dark:bg-zinc-950"
                          >
                            <span className="truncate">
                              [{e.project}] {e.job_id}
                            </span>
                            <span className="shrink-0 text-[10px] text-indigo-600 dark:text-indigo-400">@{mid}</span>
                          </div>
                        )),
                      )}
                    </div>
                  )}
                  {(verifyQueue.queued.length > 0 || remoteQueuedCount > 0) && (
                    <div className="space-y-1">
                      <div className="text-[10px] font-semibold uppercase text-amber-600 dark:text-amber-400">
                        Queued
                      </div>
                      {verifyQueue.queued.map((e) => (
                        <div key={e.token} className="rounded bg-zinc-50 px-2 py-1 font-mono text-[11px] dark:bg-zinc-950">
                          [{e.project}] {e.job_id}
                        </div>
                      ))}
                      {remoteQueueEntries.map(([mid, rq]) =>
                        (rq.queued ?? []).map((e) => (
                          <div
                            key={`${mid}:${e.token}`}
                            className="flex items-center justify-between gap-1 rounded bg-zinc-50 px-2 py-1 font-mono text-[11px] dark:bg-zinc-950"
                          >
                            <span className="truncate">
                              [{e.project}] {e.job_id}
                            </span>
                            <span className="shrink-0 text-[10px] text-indigo-600 dark:text-indigo-400">@{mid}</span>
                          </div>
                        )),
                      )}
                    </div>
                  )}
                </div>
              )}
            </div>
          )}

          <nav className="flex items-center gap-1 rounded-lg border border-zinc-200 bg-zinc-100/80 p-1 dark:border-zinc-800 dark:bg-zinc-900/70">
            <button
              onClick={() => onSelectTab('board')}
              className={`flex items-center gap-1.5 rounded-md px-3 py-1.5 text-xs font-medium transition ${
                activeTab === 'board'
                  ? 'bg-white text-zinc-900 shadow-2xs dark:bg-zinc-800 dark:text-zinc-100'
                  : 'text-zinc-600 hover:text-zinc-900 dark:text-zinc-400 dark:hover:text-zinc-200'
              }`}
            >
              <Activity className="h-3.5 w-3.5" />
              Board
            </button>
            <button
              onClick={() => onSelectTab('backlog')}
              className={`flex items-center gap-1.5 rounded-md px-3 py-1.5 text-xs font-medium transition ${
                activeTab === 'backlog'
                  ? 'bg-white text-zinc-900 shadow-2xs dark:bg-zinc-800 dark:text-zinc-100'
                  : 'text-zinc-600 hover:text-zinc-900 dark:text-zinc-400 dark:hover:text-zinc-200'
              }`}
            >
              <ListTodo className="h-3.5 w-3.5" />
              Backlog
              {openBacklogCount > 0 && (
                <span className="tabular-nums rounded-full bg-indigo-100 px-1.5 py-0.5 text-[10px] font-semibold text-indigo-700 dark:bg-indigo-500/20 dark:text-indigo-300">
                  {openBacklogCount}
                </span>
              )}
            </button>
            <button
              onClick={() => onSelectTab('checks')}
              className={`flex items-center gap-1.5 rounded-md px-3 py-1.5 text-xs font-medium transition ${
                activeTab === 'checks'
                  ? 'bg-white text-zinc-900 shadow-2xs dark:bg-zinc-800 dark:text-zinc-100'
                  : 'text-zinc-600 hover:text-zinc-900 dark:text-zinc-400 dark:hover:text-zinc-200'
              }`}
            >
              <CheckSquare className="h-3.5 w-3.5" />
              Checks
              {openChecksCount > 0 && (
                <span className="tabular-nums rounded-full bg-amber-100 px-1.5 py-0.5 text-[10px] font-semibold text-amber-800 dark:bg-amber-500/20 dark:text-amber-300">
                  {openChecksCount}
                </span>
              )}
            </button>
            <button
              onClick={() => onSelectTab('analytics')}
              className={`flex items-center gap-1.5 rounded-md px-3 py-1.5 text-xs font-medium transition ${
                activeTab === 'analytics'
                  ? 'bg-white text-zinc-900 shadow-2xs dark:bg-zinc-800 dark:text-zinc-100'
                  : 'text-zinc-600 hover:text-zinc-900 dark:text-zinc-400 dark:hover:text-zinc-200'
              }`}
            >
              <BarChart3 className="h-3.5 w-3.5" />
              Analytics
            </button>
          </nav>

          <button
            type="button"
            onClick={onOpenSearch}
            title="Search artifacts across projects (Cmd+K)"
            className="flex items-center gap-1.5 rounded-lg border border-zinc-200 bg-white px-2.5 py-1.5 text-xs text-zinc-600 transition hover:bg-zinc-100 hover:text-zinc-900 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-300 dark:hover:bg-zinc-800"
          >
            <Search className="h-3.5 w-3.5" />
            <span className="hidden sm:inline">Search</span>
            <kbd className="rounded border border-zinc-200 bg-zinc-50 px-1 py-0.5 font-mono text-[10px] text-zinc-500 dark:border-zinc-700 dark:bg-zinc-800 dark:text-zinc-400">
              ⌘K
            </kbd>
          </button>

          <button
            onClick={onSyncAll}
            disabled={syncing}
            className="flex items-center gap-1.5 rounded-lg border border-zinc-200 bg-white px-3 py-1.5 text-xs font-medium text-zinc-700 transition hover:bg-zinc-100 disabled:opacity-50 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200 dark:hover:bg-zinc-800"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${syncing ? 'animate-spin' : ''}`} />
            {syncing ? 'Syncing...' : 'Sync All'}
          </button>

          <button
            type="button"
            onClick={onToggleTheme}
            aria-label={theme === 'dark' ? 'Switch to light theme' : 'Switch to dark theme'}
            title={theme === 'dark' ? 'Switch to light theme' : 'Switch to dark theme'}
            className="inline-flex h-8 w-8 items-center justify-center rounded-lg border border-zinc-200 bg-white text-zinc-600 transition hover:bg-zinc-100 hover:text-zinc-900 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-300 dark:hover:bg-zinc-800 dark:hover:text-zinc-100"
          >
            {theme === 'dark' ? <Sun className="h-4 w-4" /> : <Moon className="h-4 w-4" />}
          </button>
        </div>
      </div>
    </header>
  );
};
