import React, { useEffect, useRef, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { FileText, Search, X } from 'lucide-react';
import { api } from '../api/client';
import type { SearchHit } from '../types';

interface SearchModalProps {
  open: boolean;
  onClose: () => void;
  selectedProject: string;
  excludeProjects: string[];
  onSelectHit: (hit: SearchHit) => void;
}

function renderSnippet(snippet: string): React.ReactNode {
  const parts = snippet.split(/(\[\[.*?\]\])/g);
  return parts.map((part, idx) => {
    if (part.startsWith('[[') && part.endsWith(']]') && part.length > 4) {
      return (
        <mark
          key={idx}
          className="rounded bg-amber-200/80 px-0.5 text-zinc-900 dark:bg-amber-400/30 dark:text-amber-100"
        >
          {part.slice(2, -2)}
        </mark>
      );
    }
    return <React.Fragment key={idx}>{part}</React.Fragment>;
  });
}

export const SearchModal: React.FC<SearchModalProps> = ({
  open,
  onClose,
  selectedProject,
  excludeProjects,
  onSelectHit,
}) => {
  const [rawQuery, setRawQuery] = useState('');
  const [debouncedQuery, setDebouncedQuery] = useState('');
  const [activeIdx, setActiveIdx] = useState(0);
  const inputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (!open) return;
    setActiveIdx(0);
    window.setTimeout(() => inputRef.current?.focus(), 10);
  }, [open]);

  useEffect(() => {
    const id = window.setTimeout(() => {
      setDebouncedQuery(rawQuery.trim());
      setActiveIdx(0);
    }, 150);
    return () => window.clearTimeout(id);
  }, [rawQuery]);

  const searchQuery = useQuery({
    queryKey: ['artifact-search', debouncedQuery, selectedProject, excludeProjects],
    queryFn: () =>
      api.searchArtifacts({
        q: debouncedQuery,
        project: selectedProject,
        exclude: excludeProjects,
        limit: 30,
      }),
    enabled: open && debouncedQuery.length >= 2,
  });

  const hits = searchQuery.data?.results ?? [];

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.preventDefault();
        onClose();
      } else if (e.key === 'ArrowDown' && hits.length > 0) {
        e.preventDefault();
        setActiveIdx((i) => Math.min(hits.length - 1, i + 1));
      } else if (e.key === 'ArrowUp' && hits.length > 0) {
        e.preventDefault();
        setActiveIdx((i) => Math.max(0, i - 1));
      } else if (e.key === 'Enter' && hits[activeIdx]) {
        e.preventDefault();
        onSelectHit(hits[activeIdx]);
        onClose();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [open, hits, activeIdx, onClose, onSelectHit]);

  if (!open) return null;

  return (
    <div
      className="fixed inset-0 z-50 flex items-start justify-center bg-black/50 px-4 pt-16 backdrop-blur-xs dark:bg-black/65"
      onClick={onClose}
    >
      <div
        className="w-full max-w-2xl overflow-hidden rounded-xl border border-zinc-200 bg-white shadow-2xl dark:border-zinc-800 dark:bg-zinc-950"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center gap-2.5 border-b border-zinc-200 px-4 py-3 dark:border-zinc-800">
          <Search className="h-4 w-4 text-zinc-400" />
          <input
            ref={inputRef}
            type="text"
            value={rawQuery}
            onChange={(e) => setRawQuery(e.target.value)}
            placeholder="Search specs, reviews, verify logs, ADRs across projects…"
            className="flex-1 bg-transparent text-sm text-zinc-900 placeholder-zinc-400 focus:outline-none dark:text-zinc-100"
          />
          {rawQuery && (
            <button
              type="button"
              onClick={() => setRawQuery('')}
              className="rounded p-0.5 text-zinc-400 hover:bg-zinc-100 hover:text-zinc-700 dark:hover:bg-zinc-800 dark:hover:text-zinc-200"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          )}
          <kbd className="rounded border border-zinc-200 bg-zinc-50 px-1.5 py-0.5 font-mono text-[10px] text-zinc-500 dark:border-zinc-700 dark:bg-zinc-900 dark:text-zinc-400">
            ESC
          </kbd>
        </div>

        <div className="max-h-[60vh] overflow-y-auto p-2">
          {debouncedQuery.length < 2 ? (
            <div className="px-4 py-8 text-center text-xs text-zinc-500 dark:text-zinc-400">
              Type at least 2 characters to search persisted job artifacts (FTS5).
            </div>
          ) : searchQuery.isLoading ? (
            <div className="px-4 py-8 text-center text-xs text-zinc-500 dark:text-zinc-400">Searching…</div>
          ) : hits.length === 0 ? (
            <div className="px-4 py-8 text-center text-xs text-zinc-500 dark:text-zinc-400">
              No artifact matches for <span className="font-mono">"{debouncedQuery}"</span>.
            </div>
          ) : (
            <div className="space-y-1">
              {hits.map((hit, idx) => (
                <button
                  key={`${hit.project}/${hit.job_id}/${hit.rel_path}`}
                  type="button"
                  onMouseEnter={() => setActiveIdx(idx)}
                  onClick={() => {
                    onSelectHit(hit);
                    onClose();
                  }}
                  className={`w-full rounded-lg px-3 py-2.5 text-left transition ${
                    idx === activeIdx
                      ? 'bg-indigo-50/90 ring-1 ring-indigo-200 dark:bg-indigo-500/15 dark:ring-indigo-500/40'
                      : 'hover:bg-zinc-50 dark:hover:bg-zinc-900/70'
                  }`}
                >
                  <div className="flex flex-wrap items-center gap-1.5 text-[11px]">
                    <span className="rounded bg-zinc-100 px-1.5 py-0.5 font-mono text-zinc-700 dark:bg-zinc-800 dark:text-zinc-200">
                      {hit.project}
                    </span>
                    <span className="font-mono font-semibold text-indigo-600 dark:text-indigo-300">{hit.job_id}</span>
                    <span className="inline-flex items-center gap-1 rounded bg-zinc-100 px-1.5 py-0.5 font-mono text-[10px] text-zinc-600 dark:bg-zinc-800 dark:text-zinc-300">
                      <FileText className="h-2.5 w-2.5" />
                      {hit.rel_path}
                    </span>
                    <span className="ml-auto rounded bg-zinc-100 px-1.5 py-0.5 text-[10px] text-zinc-500 dark:bg-zinc-800 dark:text-zinc-400">
                      {hit.stage}
                    </span>
                  </div>
                  <div className="mt-1 truncate text-xs font-medium text-zinc-800 dark:text-zinc-200">
                    {hit.job_title}
                  </div>
                  {hit.snippet && (
                    <div className="mt-1 line-clamp-2 font-mono text-[11px] leading-relaxed text-zinc-600 dark:text-zinc-400">
                      {renderSnippet(hit.snippet)}
                    </div>
                  )}
                </button>
              ))}
            </div>
          )}
        </div>

        <div className="flex items-center justify-between border-t border-zinc-200 px-4 py-2 text-[10px] text-zinc-500 dark:border-zinc-800 dark:text-zinc-400">
          <span>
            {hits.length > 0
              ? `${hits.length} match${hits.length > 1 ? 'es' : ''} (${searchQuery.data?.backend ?? 'fts5'})`
              : 'SQLite FTS5 artifact index'}
          </span>
          <span>↑↓ navigate · ↵ open · Esc close</span>
        </div>
      </div>
    </div>
  );
};
