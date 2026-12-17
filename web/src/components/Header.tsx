import React from 'react';
import { Activity, CheckSquare, BarChart3, RefreshCw } from 'lucide-react';
import type { ProjectSummary } from '../types';

export type TabKey = 'board' | 'checks' | 'analytics';

interface HeaderProps {
  projects: ProjectSummary[];
  selectedProject: string;
  onSelectProject: (slug: string) => void;
  activeTab: TabKey;
  onSelectTab: (tab: TabKey) => void;
  openChecksCount: number;
  connected: boolean;
  syncing: boolean;
  onSyncAll: () => void;
}

export const Header: React.FC<HeaderProps> = ({
  projects,
  selectedProject,
  onSelectProject,
  activeTab,
  onSelectTab,
  openChecksCount,
  connected,
  syncing,
  onSyncAll,
}) => {
  return (
    <header className="sticky top-0 z-30 border-b border-zinc-800/80 bg-zinc-950/90 backdrop-blur">
      <div className="mx-auto flex max-w-[1440px] flex-wrap items-center justify-between gap-3 px-4 py-3">
        <div className="flex items-center gap-4">
          <div className="flex items-center gap-2">
            <span className="inline-flex h-7 w-7 items-center justify-center rounded-md bg-indigo-500/20 text-xs font-bold text-indigo-300 ring-1 ring-indigo-500/40">
              FK
            </span>
            <div>
              <h1 className="text-sm font-semibold tracking-tight text-zinc-100">Factory Kit</h1>
              <div className="flex items-center gap-1.5 text-[11px] text-zinc-400">
                <span className={`h-1.5 w-1.5 rounded-full ${connected ? 'bg-emerald-400' : 'bg-amber-400'}`} />
                <span>{connected ? 'Live watch' : 'Connecting...'}</span>
              </div>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-1 rounded-lg border border-zinc-800 bg-zinc-900/70 p-1">
            <button
              onClick={() => onSelectProject('all')}
              className={`rounded-md px-2.5 py-1 text-xs font-medium transition ${
                selectedProject === 'all' ? 'bg-zinc-800 text-zinc-100' : 'text-zinc-400 hover:text-zinc-200'
              }`}
            >
              All ({projects.reduce((acc, p) => acc + p.total_jobs, 0)})
            </button>
            {projects.map((p) => (
              <button
                key={p.slug}
                onClick={() => onSelectProject(p.slug)}
                className={`flex items-center gap-1.5 rounded-md px-2.5 py-1 text-xs font-medium transition ${
                  selectedProject === p.slug ? 'bg-zinc-800 text-zinc-100' : 'text-zinc-400 hover:text-zinc-200'
                }`}
              >
                <span>{p.name}</span>
                <span className="tabular-nums text-[10px] text-zinc-400">{p.total_jobs}</span>
                {p.active_jobs > 0 && (
                  <span className="rounded bg-indigo-500/20 px-1 text-[10px] font-semibold text-indigo-300">
                    {p.active_jobs} active
                  </span>
                )}
              </button>
            ))}
          </div>
        </div>

        <div className="flex items-center gap-2">
          <nav className="flex items-center gap-1 rounded-lg border border-zinc-800 bg-zinc-900/70 p-1">
            <button
              onClick={() => onSelectTab('board')}
              className={`flex items-center gap-1.5 rounded-md px-3 py-1.5 text-xs font-medium transition ${
                activeTab === 'board' ? 'bg-zinc-800 text-zinc-100' : 'text-zinc-400 hover:text-zinc-200'
              }`}
            >
              <Activity className="h-3.5 w-3.5" />
              Board
            </button>
            <button
              onClick={() => onSelectTab('checks')}
              className={`flex items-center gap-1.5 rounded-md px-3 py-1.5 text-xs font-medium transition ${
                activeTab === 'checks' ? 'bg-zinc-800 text-zinc-100' : 'text-zinc-400 hover:text-zinc-200'
              }`}
            >
              <CheckSquare className="h-3.5 w-3.5" />
              Checks
              {openChecksCount > 0 && (
                <span className="tabular-nums rounded-full bg-amber-500/20 px-1.5 py-0.5 text-[10px] font-semibold text-amber-300">
                  {openChecksCount}
                </span>
              )}
            </button>
            <button
              onClick={() => onSelectTab('analytics')}
              className={`flex items-center gap-1.5 rounded-md px-3 py-1.5 text-xs font-medium transition ${
                activeTab === 'analytics' ? 'bg-zinc-800 text-zinc-100' : 'text-zinc-400 hover:text-zinc-200'
              }`}
            >
              <BarChart3 className="h-3.5 w-3.5" />
              Analytics
            </button>
          </nav>

          <button
            onClick={onSyncAll}
            disabled={syncing}
            className="flex items-center gap-1.5 rounded-lg border border-zinc-700 bg-zinc-900 px-3 py-1.5 text-xs font-medium text-zinc-200 transition hover:bg-zinc-800 disabled:opacity-50"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${syncing ? 'animate-spin' : ''}`} />
            {syncing ? 'Syncing...' : 'Sync All'}
          </button>
        </div>
      </div>
    </header>
  );
};
