import React, { useCallback, useEffect, useMemo, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Eye } from 'lucide-react';
import { api, useBoardStream } from './api/client';
import { AnalyticsView } from './components/AnalyticsView';
import { BacklogView } from './components/BacklogView';
import { BoardView } from './components/BoardView';
import { ChecksView } from './components/ChecksView';
import { Header, type TabKey } from './components/Header';
import { JobDrawer, type DrawerTab } from './components/JobDrawer';
import { SearchModal } from './components/SearchModal';
import type { JobSummary, SearchHit } from './types';

export type ThemeMode = 'light' | 'dark';

const HIDDEN_PROJECTS_STORAGE_KEY = 'factory-kit-hidden-projects';

function loadHiddenProjects(): string[] {
  try {
    const raw = localStorage.getItem(HIDDEN_PROJECTS_STORAGE_KEY);
    if (!raw) return [];
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.filter((item): item is string => typeof item === 'string' && item.trim().length > 0);
  } catch {
    return [];
  }
}

function saveHiddenProjects(slugs: string[]): void {
  try {
    localStorage.setItem(HIDDEN_PROJECTS_STORAGE_KEY, JSON.stringify(slugs));
  } catch {
    // ignore storage failures
  }
}

export const App: React.FC = () => {
  const qc = useQueryClient();
  const connected = useBoardStream();
  const [selectedProject, setSelectedProject] = useState<string>('all');
  const [hiddenProjects, setHiddenProjects] = useState<string[]>(loadHiddenProjects);
  const [activeTab, setActiveTab] = useState<TabKey>('board');
  const [selectedJob, setSelectedJob] = useState<JobSummary | null>(null);
  const [drawerTarget, setDrawerTarget] = useState<{ tab: DrawerTab; artifact?: string } | null>(null);
  const [searchOpen, setSearchOpen] = useState<boolean>(false);
  const [theme, setTheme] = useState<ThemeMode>(() =>
    document.documentElement.classList.contains('dark') ? 'dark' : 'light',
  );

  const toggleTheme = useCallback(() => {
    setTheme((prev) => {
      const next: ThemeMode = prev === 'dark' ? 'light' : 'dark';
      document.documentElement.classList.toggle('dark', next === 'dark');
      localStorage.setItem('factory-kit-theme', next);
      return next;
    });
  }, []);

  const toggleHideProject = useCallback((slug: string) => {
    setHiddenProjects((prev) => {
      const exists = prev.includes(slug);
      const next = exists ? prev.filter((item) => item !== slug) : [...prev, slug];
      saveHiddenProjects(next);
      return next;
    });
  }, []);

  const showAllProjects = useCallback(() => {
    setHiddenProjects([]);
    saveHiddenProjects([]);
  }, []);

  const projectsQuery = useQuery({
    queryKey: ['projects'],
    queryFn: api.getProjects,
  });

  const projects = useMemo(() => projectsQuery.data?.projects ?? [], [projectsQuery.data]);
  const hiddenSet = useMemo(() => new Set(hiddenProjects), [hiddenProjects]);
  const visibleProjects = useMemo(
    () => projects.filter((p) => !hiddenSet.has(p.slug)),
    [projects, hiddenSet],
  );
  const activeExcluded = useMemo(
    () =>
      projects
        .filter((p) => hiddenSet.has(p.slug))
        .map((p) => p.slug)
        .sort(),
    [projects, hiddenSet],
  );

  useEffect(() => {
    if (selectedProject !== 'all' && hiddenSet.has(selectedProject)) {
      setSelectedProject('all');
    }
    if (selectedJob && hiddenSet.has(selectedJob.project)) {
      setSelectedJob(null);
    }
  }, [hiddenSet, selectedProject, selectedJob]);

  const allHidden = projects.length > 0 && visibleProjects.length === 0;
  const effectiveProject =
    selectedProject === 'all' && activeExcluded.length > 0 && visibleProjects.length === 1
      ? visibleProjects[0].slug
      : selectedProject;
  const effectiveExclude = effectiveProject === 'all' ? activeExcluded : [];

  const jobsQuery = useQuery({
    queryKey: ['jobs', effectiveProject, effectiveExclude],
    queryFn: () => api.getJobs({ project: effectiveProject, exclude: effectiveExclude }),
    enabled: !allHidden,
  });

  const checksQuery = useQuery({
    queryKey: ['checks', effectiveProject, effectiveExclude],
    queryFn: () => api.getChecks(effectiveProject, 'open', effectiveExclude),
    enabled: !allHidden,
  });

  const backlogQuery = useQuery({
    queryKey: ['backlog', effectiveProject, effectiveExclude],
    queryFn: () => api.getBacklog({ project: effectiveProject, exclude: effectiveExclude }),
    enabled: !allHidden,
  });

  const statsQuery = useQuery({
    queryKey: ['stats', effectiveProject, effectiveExclude],
    queryFn: () => api.getStats(effectiveProject, effectiveExclude),
    enabled: activeTab === 'analytics' && !allHidden,
  });

  const herdrStatusQuery = useQuery({
    queryKey: ['herdr-status'],
    queryFn: api.getHerdrStatus,
    refetchInterval: 10000,
  });

  const verifyQueueQuery = useQuery({
    queryKey: ['verify-queue'],
    queryFn: api.getVerifyQueue,
    refetchInterval: 10000,
  });

  const machinesQuery = useQuery({
    queryKey: ['machines'],
    queryFn: () => api.getMachines(false),
    refetchInterval: 10000,
  });

  const syncMut = useMutation({
    mutationFn: api.syncAll,
    onSuccess: () => void qc.invalidateQueries(),
  });

  const jobs = useMemo(
    () => (allHidden ? [] : (jobsQuery.data?.jobs ?? []).filter((j) => !hiddenSet.has(j.project))),
    [allHidden, jobsQuery.data, hiddenSet],
  );
  const checks = useMemo(
    () => (allHidden ? [] : (checksQuery.data?.checks ?? []).filter((c) => !hiddenSet.has(c.project))),
    [allHidden, checksQuery.data, hiddenSet],
  );
  const stats = useMemo(() => {
    if (allHidden || !statsQuery.data) return undefined;
    return {
      ...statsQuery.data,
      by_project: statsQuery.data.by_project.filter((p) => !hiddenSet.has(p.slug)),
    };
  }, [allHidden, statsQuery.data, hiddenSet]);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        setSearchOpen((prev) => !prev);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, []);

  const openJobById = useCallback(
    (project: string, jobId: string, target: { tab: DrawerTab; artifact?: string } | null = null) => {
      setDrawerTarget(target);
      const existing = jobs.find((j) => j.project === project && j.id === jobId);
      if (existing) {
        setSelectedJob(existing);
      } else {
        void api.getJobDetail(project, jobId).then((detail) => {
          setSelectedJob(detail);
        });
      }
    },
    [jobs],
  );

  const handleSelectSearchHit = useCallback(
    (hit: SearchHit) => {
      const targetTab: DrawerTab =
        hit.rel_path === 'spec.md'
          ? 'spec'
          : hit.rel_path === 'build.md'
            ? 'build'
            : hit.rel_path === 'verify.md'
              ? 'verify'
              : hit.rel_path.startsWith('round-') && hit.rel_path.endsWith('.md')
                ? 'reviews'
                : 'artifacts';
      openJobById(hit.project, hit.job_id, { tab: targetTab, artifact: hit.rel_path });
    },
    [openJobById],
  );

  return (
    <div className="min-h-screen bg-zinc-50 text-zinc-900 dark:bg-zinc-950 dark:text-zinc-100">
      <Header
        allProjects={projects}
        visibleProjects={visibleProjects}
        hiddenProjects={activeExcluded}
        onToggleHideProject={toggleHideProject}
        onShowAllProjects={showAllProjects}
        selectedProject={selectedProject}
        onSelectProject={setSelectedProject}
        activeTab={activeTab}
        onSelectTab={setActiveTab}
        openBacklogCount={allHidden ? 0 : (backlogQuery.data?.counts.open ?? 0)}
        openChecksCount={checks.length}
        connected={connected}
        syncing={syncMut.isPending}
        onSyncAll={() => syncMut.mutate()}
        theme={theme}
        onToggleTheme={toggleTheme}
        herdrStatus={herdrStatusQuery.data}
        verifyQueue={verifyQueueQuery.data}
        remoteMachines={machinesQuery.data}
        onRefreshMachines={() => void qc.fetchQuery({ queryKey: ['machines'], queryFn: () => api.getMachines(true) })}
        onOpenSearch={() => setSearchOpen(true)}
      />

      <main className="w-full px-4 py-5 sm:px-6">
        {allHidden ? (
          <div className="mx-auto mt-10 max-w-md rounded-xl border border-zinc-200 bg-white p-8 text-center shadow-2xs dark:border-zinc-800 dark:bg-zinc-900/50">
            <div className="mx-auto mb-3 inline-flex h-10 w-10 items-center justify-center rounded-full bg-zinc-100 text-zinc-500 dark:bg-zinc-800 dark:text-zinc-400">
              <Eye className="h-5 w-5" />
            </div>
            <h2 className="text-sm font-semibold text-zinc-900 dark:text-zinc-100">All projects are hidden</h2>
            <p className="mt-1 text-xs text-zinc-500 dark:text-zinc-400">
              All registered projects are currently hidden in this browser.
            </p>
            <button
              type="button"
              onClick={showAllProjects}
              className="mt-4 rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-medium text-white transition hover:bg-indigo-500"
            >
              Show all projects
            </button>
          </div>
        ) : (
          <>
            {activeTab === 'board' && (
              <BoardView
                jobs={jobs}
                onSelectJob={(j) => {
                  setDrawerTarget(null);
                  setSelectedJob(j);
                }}
                herdrAgents={herdrStatusQuery.data?.agents ?? []}
                verifyQueue={verifyQueueQuery.data}
              />
            )}
            {activeTab === 'backlog' && (
              <BacklogView
                backlog={backlogQuery.data}
                loading={backlogQuery.isLoading}
                herdrStatus={herdrStatusQuery.data}
                onOpenJob={openJobById}
              />
            )}
            {activeTab === 'checks' && <ChecksView checks={checks} />}
            {activeTab === 'analytics' && <AnalyticsView stats={stats} />}
          </>
        )}
      </main>

      <JobDrawer
        job={selectedJob}
        initialTarget={drawerTarget}
        onClose={() => {
          setSelectedJob(null);
          setDrawerTarget(null);
        }}
        herdrAgents={herdrStatusQuery.data?.agents ?? []}
      />

      <SearchModal
        open={searchOpen}
        onClose={() => setSearchOpen(false)}
        selectedProject={effectiveProject}
        excludeProjects={effectiveExclude}
        onSelectHit={handleSelectSearchHit}
      />
    </div>
  );
};
