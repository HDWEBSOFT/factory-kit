import React, { useEffect, useMemo, useState } from 'react';
import { useMutation, useQuery } from '@tanstack/react-query';
import {
  AlertTriangle,
  ArrowRight,
  BookOpen,
  Check,
  CheckCircle2,
  Circle,
  Copy,
  ExternalLink,
  FileText,
  Filter,
  Play,
  Search,
  Sparkles,
  Terminal,
  X,
} from 'lucide-react';
import { api } from '../api/client';
import type {
  BacklogIdeaSummary,
  BacklogItem,
  BacklogProjectSummary,
  BacklogResponse,
  HerdrAgentInfo,
  HerdrStatusResponse,
} from '../types';
import type { DrawerTab } from './JobDrawer';
import { MarkdownView } from './MarkdownView';

type BacklogFilter = 'open' | 'ready' | 'blocked' | 'done' | 'all';

interface BacklogViewProps {
  backlog?: BacklogResponse;
  loading: boolean;
  herdrStatus?: HerdrStatusResponse;
  onOpenJob: (project: string, jobId: string, target?: { tab: DrawerTab; artifact?: string } | null) => void;
}

function normPath(raw: string | null | undefined): string {
  if (!raw) return '';
  return raw.replace(/\/+$/, '');
}

function matchAgentsForProject(rootPath: string, agents: HerdrAgentInfo[]): HerdrAgentInfo[] {
  const root = normPath(rootPath);
  if (!root) return [];
  const matches = agents.filter((a) => {
    const cwd = normPath(a.foreground_cwd || a.cwd);
    return Boolean(cwd && (cwd === root || cwd.startsWith(`${root}/`)));
  });
  const rank = (a: HerdrAgentInfo): number => {
    const cwd = normPath(a.foreground_cwd || a.cwd);
    const inRoot = cwd === root ? 0 : 1;
    const statusRank = a.status === 'idle' || a.status === 'done' ? 0 : a.status === 'working' ? 1 : 2;
    return inRoot * 10 + statusRank;
  };
  return [...matches].sort((a, b) => rank(a) - rank(b));
}

function inferDrawerTarget(artifact: string | null): { tab: DrawerTab; artifact?: string } | null {
  if (!artifact) return null;
  if (artifact === 'spec.md') return { tab: 'spec', artifact };
  if (artifact === 'build.md') return { tab: 'build', artifact };
  if (artifact === 'verify.md') return { tab: 'verify', artifact };
  if (artifact.startsWith('round-') && artifact.endsWith('.md')) return { tab: 'reviews', artifact };
  return { tab: 'artifacts', artifact };
}

function stageBadgeClasses(stage: string | null): string {
  switch (stage) {
    case 'merged':
      return 'bg-emerald-100 text-emerald-800 dark:bg-emerald-500/20 dark:text-emerald-300';
    case 'pr-open':
      return 'bg-sky-100 text-sky-800 dark:bg-sky-500/20 dark:text-sky-300';
    case 'needs-human':
    case 'failed':
      return 'bg-amber-100 text-amber-800 dark:bg-amber-500/20 dark:text-amber-300';
    default:
      return 'bg-zinc-100 text-zinc-700 dark:bg-zinc-800 dark:text-zinc-300';
  }
}

export const BacklogView: React.FC<BacklogViewProps> = ({
  backlog,
  loading,
  herdrStatus,
  onOpenJob,
}) => {
  const [statusFilter, setStatusFilter] = useState<BacklogFilter>('open');
  const [searchQuery, setSearchQuery] = useState('');
  const [selectedIdeaKey, setSelectedIdeaKey] = useState<string | null>(null);
  const [showCompletedIdeas, setShowCompletedIdeas] = useState(false);
  const [selectedPaneByProject, setSelectedPaneByProject] = useState<Record<string, string>>({});
  const [copiedProject, setCopiedProject] = useState<string | null>(null);
  const [runFeedback, setRunFeedback] = useState<Record<string, { ok: boolean; msg: string }>>({});
  const [previewAdr, setPreviewAdr] = useState<{
    project: string;
    projectName: string;
    relPath: string;
    idea?: BacklogIdeaSummary;
  } | null>(null);

  const herdrAvailable = Boolean(herdrStatus?.available);
  const herdrAgents = herdrStatus?.agents ?? [];

  const adrQuery = useQuery({
    queryKey: ['idea-doc', previewAdr?.project, previewAdr?.relPath],
    queryFn: () => api.getIdeaDocument(previewAdr!.project, previewAdr!.relPath),
    enabled: Boolean(previewAdr),
  });

  useEffect(() => {
    if (!previewAdr) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setPreviewAdr(null);
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [previewAdr]);

  const runNextMut = useMutation({
    mutationFn: ({ project, paneId }: { project: string; paneId: string }) =>
      api.promptProjectAgent(project, paneId, '/factory next', false),
    onSuccess: (res, vars) => {
      setRunFeedback((prev) => ({
        ...prev,
        [vars.project]: { ok: true, msg: `Sent /factory next to ${res.pane_id}` },
      }));
      setTimeout(() => {
        setRunFeedback((prev) => {
          const next = { ...prev };
          delete next[vars.project];
          return next;
        });
      }, 4000);
    },
    onError: (err, vars) => {
      setRunFeedback((prev) => ({
        ...prev,
        [vars.project]: {
          ok: false,
          msg: err instanceof Error ? err.message : 'Failed to send prompt to Herdr agent',
        },
      }));
    },
  });

  const ideas = backlog?.ideas ?? [];
  const projects = backlog?.projects ?? [];
  const allItems = backlog?.items ?? [];
  const counts = backlog?.counts ?? { open: 0, done: 0, ready: 0, blocked: 0, total: 0 };

  const visibleIdeas = useMemo(
    () => (showCompletedIdeas ? ideas : ideas.filter((idea) => idea.open_count > 0)),
    [ideas, showCompletedIdeas],
  );

  const completedIdeasCount = useMemo(
    () => ideas.filter((idea) => idea.open_count === 0).length,
    [ideas],
  );

  const filteredItems = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return allItems.filter((item) => {
      if (statusFilter === 'open' && item.done) return false;
      if (statusFilter === 'done' && !item.done) return false;
      if (statusFilter === 'ready' && item.status !== 'next' && item.status !== 'ready') return false;
      if (statusFilter === 'blocked' && item.status !== 'blocked') return false;
      if (selectedIdeaKey) {
        const key = item.idea_slug ? `${item.project}:${item.idea_slug}` : '';
        if (key !== selectedIdeaKey) return false;
      }
      if (q) {
        const hay = [
          item.project,
          item.project_name,
          item.text,
          item.idea_slug ?? '',
          item.job_id ?? '',
          item.adr_path ?? '',
        ]
          .join(' ')
          .toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }, [allItems, statusFilter, selectedIdeaKey, searchQuery]);

  const itemsByProject = useMemo(() => {
    const map = new Map<string, BacklogItem[]>();
    for (const item of filteredItems) {
      const list = map.get(item.project) ?? [];
      list.push(item);
      map.set(item.project, list);
    }
    return map;
  }, [filteredItems]);

  const ideaMap = useMemo(() => {
    const m = new Map<string, BacklogIdeaSummary>();
    for (const idea of ideas) {
      m.set(`${idea.project}:${idea.rel_path}`, idea);
      m.set(`${idea.project}:${idea.slug}`, idea);
    }
    return m;
  }, [ideas]);

  const displayedProjects = useMemo(() => {
    if (selectedIdeaKey || searchQuery.trim()) {
      return projects.filter((p) => (itemsByProject.get(p.slug)?.length ?? 0) > 0);
    }
    if (statusFilter === 'open') {
      const withOpen = projects.filter((p) => p.open_count > 0);
      return withOpen.length > 0 ? withOpen : projects;
    }
    return projects.filter((p) => (itemsByProject.get(p.slug)?.length ?? 0) > 0 || projects.length === 1);
  }, [projects, itemsByProject, statusFilter, selectedIdeaKey, searchQuery]);

  const copyCommand = (projectSlug: string, cmd: string) => {
    void navigator.clipboard.writeText(cmd);
    setCopiedProject(projectSlug);
    setTimeout(() => setCopiedProject((prev) => (prev === projectSlug ? null : prev)), 1500);
  };

  if (loading && !backlog) {
    return (
      <div className="rounded-xl border border-zinc-200 bg-white p-10 text-center text-sm text-zinc-500 dark:border-zinc-800 dark:bg-zinc-900/40 dark:text-zinc-400">
        Loading backlogs...
      </div>
    );
  }

  return (
    <div className="space-y-5">
      {/* Filter & summary bar */}
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-zinc-200 bg-white p-3 shadow-2xs dark:border-zinc-800 dark:bg-zinc-900/50">
        <div className="flex flex-wrap items-center gap-1.5">
          {(
            [
              ['open', 'Open', counts.open],
              ['ready', 'Ready', counts.ready],
              ['blocked', 'Blocked', counts.blocked],
              ['done', 'Done', counts.done],
              ['all', 'All', counts.total],
            ] as const
          ).map(([key, label, count]) => {
            const active = statusFilter === key;
            return (
              <button
                key={key}
                type="button"
                onClick={() => setStatusFilter(key)}
                className={`inline-flex items-center gap-1.5 rounded-lg px-2.5 py-1.5 text-xs font-medium transition ${
                  active
                    ? 'bg-indigo-600 text-white shadow-2xs dark:bg-indigo-500'
                    : 'bg-zinc-100 text-zinc-700 hover:bg-zinc-200 dark:bg-zinc-800 dark:text-zinc-300 dark:hover:bg-zinc-700'
                }`}
              >
                <span>{label}</span>
                <span
                  className={`tabular-nums rounded-full px-1.5 py-0.25 text-[10px] font-semibold ${
                    active
                      ? 'bg-white/20 text-white'
                      : key === 'blocked' && count > 0
                        ? 'bg-amber-100 text-amber-800 dark:bg-amber-500/20 dark:text-amber-300'
                        : 'bg-white text-zinc-600 dark:bg-zinc-900 dark:text-zinc-400'
                  }`}
                >
                  {count}
                </span>
              </button>
            );
          })}

          {selectedIdeaKey && (
            <button
              type="button"
              onClick={() => setSelectedIdeaKey(null)}
              className="inline-flex items-center gap-1 rounded-lg border border-indigo-200 bg-indigo-50 px-2.5 py-1.5 text-xs font-medium text-indigo-700 hover:bg-indigo-100 dark:border-indigo-500/40 dark:bg-indigo-500/15 dark:text-indigo-300"
            >
              <Filter className="h-3 w-3" />
              <span>ADR: {selectedIdeaKey.split(':')[1]}</span>
              <X className="h-3 w-3" />
            </button>
          )}
        </div>

        <div className="relative min-w-[220px] flex-1 sm:max-w-xs">
          <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-zinc-400" />
          <input
            type="text"
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            placeholder="Filter backlog, ADR, job ID..."
            className="w-full rounded-lg border border-zinc-200 bg-zinc-50 py-1.5 pl-8 pr-7 text-xs text-zinc-800 placeholder-zinc-400 outline-none focus:border-indigo-400 focus:bg-white dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-100 dark:placeholder-zinc-500 dark:focus:border-indigo-500"
          />
          {searchQuery && (
            <button
              type="button"
              onClick={() => setSearchQuery('')}
              aria-label="Clear filter"
              className="absolute right-2 top-1/2 -translate-y-1/2 text-zinc-400 hover:text-zinc-700 dark:hover:text-zinc-200"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          )}
        </div>
      </div>

      {/* Active ADRs / Ideas strip */}
      {ideas.length > 0 && (
        <section className="space-y-2.5">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2">
              <BookOpen className="h-4 w-4 text-indigo-500" />
              <h2 className="text-xs font-semibold uppercase tracking-wider text-zinc-600 dark:text-zinc-400">
                Active ADRs &amp; Epics ({ideas.filter((i) => i.open_count > 0).length})
              </h2>
            </div>
            {completedIdeasCount > 0 && (
              <button
                type="button"
                onClick={() => setShowCompletedIdeas((prev) => !prev)}
                className="text-xs font-medium text-indigo-600 hover:text-indigo-500 dark:text-indigo-400 dark:hover:text-indigo-300"
              >
                {showCompletedIdeas ? 'Hide completed ADRs' : `Show ${completedIdeasCount} completed`}
              </button>
            )}
          </div>

          {visibleIdeas.length === 0 ? (
            <div className="rounded-lg border border-dashed border-zinc-200 px-4 py-3 text-xs text-zinc-500 dark:border-zinc-800 dark:text-zinc-400">
              No active ADRs with remaining slices. Click &ldquo;Show {completedIdeasCount} completed&rdquo; to browse past ADRs.
            </div>
          ) : (
            <div className="grid gap-2.5 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4">
              {visibleIdeas.map((idea) => {
                const ideaKey = `${idea.project}:${idea.slug}`;
                const isFiltered = selectedIdeaKey === ideaKey;
                const pct = idea.total_count > 0 ? Math.round((idea.done_count / idea.total_count) * 100) : 0;
                return (
                  <div
                    key={ideaKey}
                    className={`flex flex-col justify-between rounded-xl border p-3 transition ${
                      isFiltered
                        ? 'border-indigo-400 bg-indigo-50/50 dark:border-indigo-500/60 dark:bg-indigo-500/10'
                        : 'border-zinc-200 bg-white hover:border-zinc-300 dark:border-zinc-800 dark:bg-zinc-900/50 dark:hover:border-zinc-700'
                    }`}
                  >
                    <div className="space-y-1.5">
                      <div className="flex items-center justify-between gap-2">
                        <span className="rounded bg-zinc-100 px-1.5 py-0.5 font-mono text-[10px] font-medium text-zinc-700 dark:bg-zinc-800 dark:text-zinc-300">
                          {idea.project}
                        </span>
                        <span className="tabular-nums text-[11px] font-medium text-zinc-500 dark:text-zinc-400">
                          {idea.done_count}/{idea.total_count} slices
                        </span>
                      </div>
                      <button
                        type="button"
                        onClick={() => setSelectedIdeaKey((prev) => (prev === ideaKey ? null : ideaKey))}
                        className="block w-full text-left"
                        title="Filter backlog items by this ADR"
                      >
                        <div className="truncate font-mono text-xs font-semibold text-zinc-900 dark:text-zinc-100">
                          {idea.slug}
                        </div>
                        {idea.title && idea.title !== idea.slug && (
                          <div className="line-clamp-1 text-[11px] text-zinc-500 dark:text-zinc-400">{idea.title}</div>
                        )}
                      </button>
                    </div>

                    <div className="mt-3 space-y-2">
                      <div className="h-1.5 w-full overflow-hidden rounded-full bg-zinc-100 dark:bg-zinc-800">
                        <div
                          className={`h-full rounded-full transition-all ${
                            idea.open_count === 0 ? 'bg-emerald-500' : 'bg-indigo-500'
                          }`}
                          style={{ width: `${pct}%` }}
                        />
                      </div>
                      <div className="flex items-center justify-between gap-2 text-[11px]">
                        <span className="text-zinc-500 dark:text-zinc-400">
                          {idea.open_count > 0 ? `${idea.open_count} open` : 'Completed'}
                        </span>
                        {idea.exists && (
                          <button
                            type="button"
                            onClick={() =>
                              setPreviewAdr({
                                project: idea.project,
                                projectName: idea.project_name,
                                relPath: idea.rel_path,
                                idea,
                              })
                            }
                            className="inline-flex items-center gap-1 font-medium text-indigo-600 hover:text-indigo-500 dark:text-indigo-400 dark:hover:text-indigo-300"
                          >
                            <FileText className="h-3 w-3" /> Read ADR
                          </button>
                        )}
                      </div>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </section>
      )}

      {/* Project backlog sections */}
      {displayedProjects.length === 0 ? (
        <div className="rounded-xl border border-zinc-200 bg-white p-10 text-center text-sm text-zinc-500 dark:border-zinc-800 dark:bg-zinc-900/40 dark:text-zinc-400">
          No backlog items match the current filter.
        </div>
      ) : (
        <div className="space-y-4">
          {displayedProjects.map((proj: BacklogProjectSummary) => {
            const projItems = itemsByProject.get(proj.slug) ?? [];
            const matchedAgents = herdrAvailable ? matchAgentsForProject(proj.root_path, herdrAgents) : [];
            const chosenPaneId =
              selectedPaneByProject[proj.slug] &&
              matchedAgents.some((a) => a.pane_id === selectedPaneByProject[proj.slug])
                ? selectedPaneByProject[proj.slug]
                : (matchedAgents[0]?.pane_id ?? '');
            const chosenAgent = matchedAgents.find((a) => a.pane_id === chosenPaneId) ?? null;
            const feedback = runFeedback[proj.slug];

            return (
              <section
                key={proj.slug}
                className="overflow-hidden rounded-xl border border-zinc-200 bg-white shadow-2xs dark:border-zinc-800 dark:bg-zinc-900/50"
              >
                <div className="flex flex-wrap items-center justify-between gap-3 border-b border-zinc-200 bg-zinc-50/80 px-4 py-3 dark:border-zinc-800 dark:bg-zinc-900/80">
                  <div className="flex flex-wrap items-center gap-2">
                    <h3 className="text-sm font-semibold text-zinc-900 dark:text-zinc-100">{proj.name}</h3>
                    <span className="rounded bg-zinc-200/70 px-1.5 py-0.5 font-mono text-[11px] text-zinc-700 dark:bg-zinc-800 dark:text-zinc-300">
                      {proj.slug}
                    </span>
                    <span className="rounded-full bg-indigo-100 px-2 py-0.5 text-[11px] font-semibold text-indigo-700 dark:bg-indigo-500/20 dark:text-indigo-300">
                      {proj.open_count} open
                    </span>
                    {proj.blocked_count > 0 && (
                      <span className="rounded-full bg-amber-100 px-2 py-0.5 text-[11px] font-semibold text-amber-800 dark:bg-amber-500/20 dark:text-amber-300">
                        {proj.blocked_count} blocked
                      </span>
                    )}
                    <span className="text-[11px] text-zinc-500 dark:text-zinc-400">{proj.done_count} done</span>
                  </div>

                  <div className="flex flex-wrap items-center gap-2">
                    {proj.open_count > 0 && matchedAgents.length > 0 && (
                      <div className="flex items-center gap-1.5">
                        {matchedAgents.length > 1 && (
                          <select
                            value={chosenPaneId}
                            onChange={(e) =>
                              setSelectedPaneByProject((prev) => ({ ...prev, [proj.slug]: e.target.value }))
                            }
                            aria-label={`Select Herdr agent for ${proj.name}`}
                            className="rounded-lg border border-zinc-200 bg-white px-2 py-1 text-xs text-zinc-700 dark:border-zinc-700 dark:bg-zinc-950 dark:text-zinc-200"
                          >
                            {matchedAgents.map((ag) => (
                              <option key={ag.pane_id} value={ag.pane_id}>
                                {ag.name || ag.display_agent || ag.agent || ag.pane_id} ({ag.status})
                              </option>
                            ))}
                          </select>
                        )}
                        <button
                          type="button"
                          disabled={
                            runNextMut.isPending ||
                            !chosenAgent ||
                            chosenAgent.status === 'blocked' ||
                            chosenAgent.status === 'working'
                          }
                          title={
                            chosenAgent?.status === 'working'
                              ? `Agent ${chosenAgent.name || chosenAgent.pane_id} is currently working`
                              : chosenAgent?.status === 'blocked'
                                ? `Agent ${chosenAgent.name || chosenAgent.pane_id} is blocked waiting for approval`
                                : `Send /factory next to ${chosenAgent?.name || chosenAgent?.pane_id}`
                          }
                          onClick={() => {
                            if (!chosenPaneId) return;
                            runNextMut.mutate({ project: proj.slug, paneId: chosenPaneId });
                          }}
                          className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-2.5 py-1.5 text-xs font-medium text-white transition hover:bg-indigo-500 disabled:cursor-not-allowed disabled:opacity-50"
                        >
                          <Play className="h-3 w-3" />
                          <span>Run /factory next</span>
                          {chosenAgent && chosenAgent.status !== 'idle' && chosenAgent.status !== 'done' && (
                            <span className="rounded bg-white/20 px-1 text-[10px]">{chosenAgent.status}</span>
                          )}
                        </button>
                      </div>
                    )}

                    {proj.open_count > 0 && (
                      <button
                        type="button"
                        onClick={() => copyCommand(proj.slug, '/factory next')}
                        className="inline-flex items-center gap-1.5 rounded-lg border border-zinc-200 bg-white px-2.5 py-1.5 text-xs font-medium text-zinc-700 transition hover:bg-zinc-100 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-200 dark:hover:bg-zinc-800"
                        title="Copy /factory next command"
                      >
                        {copiedProject === proj.slug ? (
                          <>
                            <Check className="h-3.5 w-3.5 text-emerald-600 dark:text-emerald-400" />
                            <span>Copied</span>
                          </>
                        ) : (
                          <>
                            <Copy className="h-3.5 w-3.5" />
                            <span>Copy /factory next</span>
                          </>
                        )}
                      </button>
                    )}
                  </div>
                </div>

                {feedback && (
                  <div
                    className={`flex items-center gap-2 border-b px-4 py-2 text-xs ${
                      feedback.ok
                        ? 'border-emerald-200 bg-emerald-50 text-emerald-800 dark:border-emerald-500/30 dark:bg-emerald-500/10 dark:text-emerald-300'
                        : 'border-rose-200 bg-rose-50 text-rose-800 dark:border-rose-500/30 dark:bg-rose-500/10 dark:text-rose-300'
                    }`}
                  >
                    <Terminal className="h-3.5 w-3.5 shrink-0" />
                    <span>{feedback.msg}</span>
                  </div>
                )}

                {projItems.length === 0 ? (
                  <div className="px-4 py-6 text-center text-xs text-zinc-500 dark:text-zinc-400">
                    {proj.backlog_exists
                      ? 'No items in this project match the current filter.'
                      : 'No factory/backlog.md file found in this project.'}
                  </div>
                ) : (
                  <div className="divide-y divide-zinc-200/80 dark:divide-zinc-800/80">
                    {projItems.map((item) => {
                      const adrIdea = item.adr_path
                        ? ideaMap.get(`${item.project}:${item.adr_path}`) ??
                          (item.idea_slug ? ideaMap.get(`${item.project}:${item.idea_slug}`) : undefined)
                        : undefined;

                      return (
                        <div
                          key={item.id}
                          className={`px-4 py-3 transition ${
                            item.is_next
                              ? 'bg-indigo-50/40 dark:bg-indigo-500/5'
                              : item.done
                                ? 'bg-zinc-50/40 dark:bg-zinc-950/30'
                                : 'hover:bg-zinc-50/70 dark:hover:bg-zinc-900/70'
                          }`}
                        >
                          <div className="flex items-start justify-between gap-3">
                            <div className="min-w-0 flex-1 space-y-1.5">
                              {/* Top badges row */}
                              <div className="flex flex-wrap items-center gap-1.5">
                                {item.status === 'next' && (
                                  <span className="inline-flex items-center gap-1 rounded-full bg-indigo-600 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-white dark:bg-indigo-500">
                                    <Sparkles className="h-2.5 w-2.5" /> Next
                                  </span>
                                )}
                                {item.status === 'ready' && (
                                  <span className="inline-flex items-center gap-1 rounded-full bg-emerald-100 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-emerald-800 dark:bg-emerald-500/20 dark:text-emerald-300">
                                    <Circle className="h-2.5 w-2.5" /> Ready
                                  </span>
                                )}
                                {item.status === 'blocked' && (
                                  <span className="inline-flex items-center gap-1 rounded-full bg-amber-100 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-amber-800 dark:bg-amber-500/20 dark:text-amber-300">
                                    <AlertTriangle className="h-2.5 w-2.5" /> Blocked
                                  </span>
                                )}
                                {item.status === 'done' && (
                                  <span className="inline-flex items-center gap-1 rounded-full bg-zinc-100 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-zinc-600 dark:bg-zinc-800 dark:text-zinc-400">
                                    <CheckCircle2 className="h-2.5 w-2.5 text-emerald-600 dark:text-emerald-400" /> Done
                                  </span>
                                )}

                                {item.idea_slug && item.slice_n !== null && item.slice_m !== null && (
                                  <button
                                    type="button"
                                    onClick={() => {
                                      const k = `${item.project}:${item.idea_slug}`;
                                      setSelectedIdeaKey((prev) => (prev === k ? null : k));
                                    }}
                                    className="rounded bg-indigo-50 px-1.5 py-0.5 font-mono text-[11px] font-medium text-indigo-700 ring-1 ring-indigo-200/80 hover:bg-indigo-100 dark:bg-indigo-500/15 dark:text-indigo-300 dark:ring-indigo-500/30"
                                    title="Filter by this ADR"
                                  >
                                    {item.idea_slug} {item.slice_n}/{item.slice_m}
                                  </button>
                                )}

                                {item.adr_path && item.adr_exists && (
                                  <button
                                    type="button"
                                    onClick={() =>
                                      setPreviewAdr({
                                        project: item.project,
                                        projectName: item.project_name,
                                        relPath: item.adr_path!,
                                        idea: adrIdea,
                                      })
                                    }
                                    className="inline-flex items-center gap-1 rounded border border-zinc-200 bg-white px-1.5 py-0.5 text-[11px] font-medium text-zinc-700 hover:border-indigo-300 hover:text-indigo-700 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-300 dark:hover:border-indigo-500/50 dark:hover:text-indigo-300"
                                  >
                                    <BookOpen className="h-3 w-3" />
                                    <span>ADR</span>
                                  </button>
                                )}

                                {item.job_id && (
                                  <button
                                    type="button"
                                    onClick={() => onOpenJob(item.project, item.job_id!, null)}
                                    className="inline-flex items-center gap-1 rounded border border-sky-200 bg-sky-50 px-1.5 py-0.5 font-mono text-[11px] font-medium text-sky-700 hover:bg-sky-100 dark:border-sky-500/30 dark:bg-sky-500/10 dark:text-sky-300 dark:hover:bg-sky-500/20"
                                    title="Open job in drawer"
                                  >
                                    <ArrowRight className="h-3 w-3" />
                                    <span>{item.job_id}</span>
                                    {item.job_stage && (
                                      <span
                                        className={`rounded px-1 py-0.25 font-sans text-[10px] font-semibold ${stageBadgeClasses(item.job_stage)}`}
                                      >
                                        {item.job_stage}
                                      </span>
                                    )}
                                  </button>
                                )}

                                {item.ticket &&
                                  (item.ticket.url ? (
                                    <a
                                      href={item.ticket.url}
                                      target="_blank"
                                      rel="noreferrer"
                                      className="inline-flex items-center gap-1 rounded border border-violet-200 bg-violet-50 px-1.5 py-0.5 font-mono text-[11px] text-violet-700 hover:bg-violet-100 dark:border-violet-500/30 dark:bg-violet-500/10 dark:text-violet-300"
                                    >
                                      <span>
                                        {item.ticket.provider}:{item.ticket.external_id}
                                      </span>
                                      <ExternalLink className="h-2.5 w-2.5" />
                                    </a>
                                  ) : (
                                    <span className="rounded border border-violet-200 bg-violet-50 px-1.5 py-0.5 font-mono text-[11px] text-violet-700 dark:border-violet-500/30 dark:bg-violet-500/10 dark:text-violet-300">
                                      {item.ticket.provider}:{item.ticket.external_id}
                                    </span>
                                  ))}
                              </div>

                              {/* Item body */}
                              <p
                                className={`text-xs leading-relaxed ${
                                  item.done
                                    ? 'text-zinc-500 dark:text-zinc-400'
                                    : 'text-zinc-800 dark:text-zinc-200'
                                }`}
                              >
                                {item.text}
                              </p>

                              {/* Blockers */}
                              {item.blockers.length > 0 && (
                                <div className="flex flex-wrap items-center gap-1.5 pt-0.5">
                                  {item.blockers.map((b, idx) =>
                                    b.job_id ? (
                                      <button
                                        key={`${item.id}-blk-${idx}`}
                                        type="button"
                                        onClick={() => onOpenJob(item.project, b.job_id!, null)}
                                        className="inline-flex items-center gap-1 rounded-md border border-amber-200 bg-amber-50 px-2 py-0.5 text-[11px] text-amber-800 hover:bg-amber-100 dark:border-amber-500/30 dark:bg-amber-500/10 dark:text-amber-300"
                                      >
                                        <AlertTriangle className="h-3 w-3 shrink-0" />
                                        <span>{b.reason}</span>
                                      </button>
                                    ) : (
                                      <span
                                        key={`${item.id}-blk-${idx}`}
                                        className="inline-flex items-center gap-1 rounded-md border border-amber-200 bg-amber-50 px-2 py-0.5 text-[11px] text-amber-800 dark:border-amber-500/30 dark:bg-amber-500/10 dark:text-amber-300"
                                      >
                                        <AlertTriangle className="h-3 w-3 shrink-0" />
                                        <span>{b.reason}</span>
                                      </span>
                                    ),
                                  )}
                                </div>
                              )}

                              {/* Evidence links */}
                              {item.evidence.length > 0 && (
                                <div className="flex flex-wrap items-center gap-1.5 pt-0.5">
                                  {item.evidence.map((ev, idx) =>
                                    ev.job_id ? (
                                      <button
                                        key={`${item.id}-ev-${idx}`}
                                        type="button"
                                        onClick={() =>
                                          onOpenJob(item.project, ev.job_id!, inferDrawerTarget(ev.artifact))
                                        }
                                        className="inline-flex items-center gap-1 rounded border border-zinc-200 bg-zinc-50 px-1.5 py-0.5 font-mono text-[10px] text-zinc-600 hover:border-indigo-300 hover:text-indigo-700 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-400 dark:hover:border-indigo-500/50 dark:hover:text-indigo-300"
                                        title={`Inspect ${ev.label}`}
                                      >
                                        <FileText className="h-2.5 w-2.5 shrink-0" />
                                        <span>
                                          {ev.job_id}/{ev.artifact}
                                        </span>
                                      </button>
                                    ) : (
                                      <span
                                        key={`${item.id}-ev-${idx}`}
                                        className="inline-flex items-center gap-1 rounded border border-zinc-200 bg-zinc-50 px-1.5 py-0.5 font-mono text-[10px] text-zinc-500 dark:border-zinc-800 dark:bg-zinc-900 dark:text-zinc-500"
                                      >
                                        <FileText className="h-2.5 w-2.5 shrink-0" />
                                        <span>{ev.label}</span>
                                      </span>
                                    ),
                                  )}
                                </div>
                              )}
                            </div>

                            <span className="shrink-0 font-mono text-[10px] text-zinc-400 dark:text-zinc-600">
                              L{item.line}
                            </span>
                          </div>
                        </div>
                      );
                    })}
                  </div>
                )}
              </section>
            );
          })}
        </div>
      )}

      {/* ADR Preview Drawer */}
      {previewAdr && (
        <div className="fixed inset-0 z-50 flex justify-end bg-black/40 backdrop-blur-[1px]" onClick={() => setPreviewAdr(null)}>
          <div
            className="flex h-full w-full max-w-3xl flex-col border-l border-zinc-200 bg-white shadow-2xl dark:border-zinc-800 dark:bg-zinc-950"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-start justify-between gap-3 border-b border-zinc-200 px-5 py-4 dark:border-zinc-800">
              <div className="min-w-0 space-y-1">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="rounded bg-indigo-50 px-2 py-0.5 font-mono text-[11px] font-medium text-indigo-700 dark:bg-indigo-500/20 dark:text-indigo-300">
                    {previewAdr.project}
                  </span>
                  <span className="font-mono text-xs text-zinc-500 dark:text-zinc-400">
                    factory/{previewAdr.relPath}
                  </span>
                  {adrQuery.data?.status && (
                    <span className="rounded bg-zinc-100 px-1.5 py-0.5 text-[11px] font-medium text-zinc-700 dark:bg-zinc-800 dark:text-zinc-300">
                      {adrQuery.data.status}
                    </span>
                  )}
                </div>
                <h2 className="truncate text-base font-semibold text-zinc-900 dark:text-zinc-100">
                  {adrQuery.data?.title || previewAdr.idea?.title || previewAdr.relPath}
                </h2>
              </div>
              <button
                type="button"
                onClick={() => setPreviewAdr(null)}
                aria-label="Close ADR preview"
                className="rounded-lg p-1.5 text-zinc-500 hover:bg-zinc-100 hover:text-zinc-900 dark:text-zinc-400 dark:hover:bg-zinc-800 dark:hover:text-zinc-100"
              >
                <X className="h-4 w-4" />
              </button>
            </div>

            <div className="flex-1 overflow-y-auto p-5">
              {adrQuery.isLoading ? (
                <div className="py-10 text-center text-xs text-zinc-500 dark:text-zinc-400">Loading ADR...</div>
              ) : adrQuery.isError ? (
                <div className="rounded-lg border border-rose-200 bg-rose-50 p-4 text-xs text-rose-700 dark:border-rose-500/30 dark:bg-rose-500/10 dark:text-rose-300">
                  {adrQuery.error instanceof Error ? adrQuery.error.message : 'Failed to load ADR document'}
                </div>
              ) : adrQuery.data ? (
                <MarkdownView content={adrQuery.data.content} filename={`factory/${adrQuery.data.rel_path}`} />
              ) : null}
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
