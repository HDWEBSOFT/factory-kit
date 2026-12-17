import React, { useCallback, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { api, useBoardStream } from './api/client';
import { AnalyticsView } from './components/AnalyticsView';
import { BoardView } from './components/BoardView';
import { ChecksView } from './components/ChecksView';
import { Header, type TabKey } from './components/Header';
import { JobDrawer } from './components/JobDrawer';
import type { JobSummary } from './types';

export type ThemeMode = 'light' | 'dark';

export const App: React.FC = () => {
  const qc = useQueryClient();
  const connected = useBoardStream();
  const [selectedProject, setSelectedProject] = useState<string>('all');
  const [activeTab, setActiveTab] = useState<TabKey>('board');
  const [selectedJob, setSelectedJob] = useState<JobSummary | null>(null);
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

  const projectsQuery = useQuery({
    queryKey: ['projects'],
    queryFn: api.getProjects,
  });

  const jobsQuery = useQuery({
    queryKey: ['jobs', selectedProject],
    queryFn: () => api.getJobs({ project: selectedProject }),
  });

  const checksQuery = useQuery({
    queryKey: ['checks', selectedProject],
    queryFn: () => api.getChecks(selectedProject, 'open'),
  });

  const statsQuery = useQuery({
    queryKey: ['stats', selectedProject],
    queryFn: () => api.getStats(selectedProject),
    enabled: activeTab === 'analytics',
  });

  const syncMut = useMutation({
    mutationFn: api.syncAll,
    onSuccess: () => void qc.invalidateQueries(),
  });

  const projects = projectsQuery.data?.projects ?? [];
  const jobs = jobsQuery.data?.jobs ?? [];
  const checks = checksQuery.data?.checks ?? [];

  return (
    <div className="min-h-screen bg-zinc-50 text-zinc-900 dark:bg-zinc-950 dark:text-zinc-100">
      <Header
        projects={projects}
        selectedProject={selectedProject}
        onSelectProject={setSelectedProject}
        activeTab={activeTab}
        onSelectTab={setActiveTab}
        openChecksCount={checks.length}
        connected={connected}
        syncing={syncMut.isPending}
        onSyncAll={() => syncMut.mutate()}
        theme={theme}
        onToggleTheme={toggleTheme}
      />

      <main className="mx-auto max-w-[1440px] px-4 py-5">
        {activeTab === 'board' && <BoardView jobs={jobs} onSelectJob={setSelectedJob} />}
        {activeTab === 'checks' && <ChecksView checks={checks} />}
        {activeTab === 'analytics' && <AnalyticsView stats={statsQuery.data} />}
      </main>

      <JobDrawer job={selectedJob} onClose={() => setSelectedJob(null)} />
    </div>
  );
};
