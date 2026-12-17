import React, { useState } from 'react';
import ReactMarkdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { Code2, Eye } from 'lucide-react';

interface MarkdownViewProps {
  content: string;
  filename?: string;
}

export const MarkdownView: React.FC<MarkdownViewProps> = ({ content, filename }) => {
  const [raw, setRaw] = useState(false);

  return (
    <div className="overflow-hidden rounded-lg border border-zinc-200 bg-white dark:border-zinc-800 dark:bg-zinc-900/50">
      <div className="flex items-center justify-between border-b border-zinc-200 bg-zinc-50 px-3 py-1.5 dark:border-zinc-800 dark:bg-zinc-900/90">
        <span className="font-mono text-[11px] font-medium text-zinc-600 dark:text-zinc-400">
          {filename ?? 'markdown'}
        </span>
        <button
          type="button"
          onClick={() => setRaw((prev) => !prev)}
          className="inline-flex items-center gap-1 rounded border border-zinc-200 bg-white px-2 py-0.5 text-[11px] font-medium text-zinc-600 transition hover:bg-zinc-100 hover:text-zinc-900 dark:border-zinc-700 dark:bg-zinc-800 dark:text-zinc-300 dark:hover:bg-zinc-700 dark:hover:text-zinc-100"
        >
          {raw ? (
            <>
              <Eye className="h-3 w-3" /> Rendered
            </>
          ) : (
            <>
              <Code2 className="h-3 w-3" /> Raw
            </>
          )}
        </button>
      </div>

      {raw ? (
        <pre className="overflow-x-auto whitespace-pre-wrap p-4 font-mono text-xs leading-relaxed text-zinc-800 dark:text-zinc-200">
          {content}
        </pre>
      ) : (
        <div className="p-4 text-xs leading-relaxed text-zinc-800 dark:text-zinc-200">
          <ReactMarkdown
            remarkPlugins={[remarkGfm]}
            components={{
              h1: ({ children }) => (
                <h1 className="mb-3 border-b border-zinc-200 pb-1.5 text-base font-bold text-zinc-900 dark:border-zinc-800 dark:text-zinc-50">
                  {children}
                </h1>
              ),
              h2: ({ children }) => (
                <h2 className="mt-5 mb-2 border-b border-zinc-200/80 pb-1 text-sm font-semibold text-zinc-900 dark:border-zinc-800/80 dark:text-zinc-100">
                  {children}
                </h2>
              ),
              h3: ({ children }) => (
                <h3 className="mt-4 mb-1.5 text-xs font-semibold uppercase tracking-wide text-zinc-700 dark:text-zinc-300">
                  {children}
                </h3>
              ),
              h4: ({ children }) => (
                <h4 className="mt-3 mb-1 text-xs font-semibold text-zinc-800 dark:text-zinc-200">{children}</h4>
              ),
              p: ({ children }) => <p className="mb-2.5 last:mb-0">{children}</p>,
              ul: ({ className, children }) => {
                const isTask = className?.includes('contains-task-list');
                return (
                  <ul
                    className={`mb-2.5 space-y-1 ${isTask ? 'list-none pl-1' : 'list-disc pl-5'}`}
                  >
                    {children}
                  </ul>
                );
              },
              ol: ({ children }) => <ol className="mb-2.5 list-decimal space-y-1 pl-5">{children}</ol>,
              li: ({ className, children }) => {
                const isTaskItem = className?.includes('task-list-item');
                return (
                  <li className={isTaskItem ? 'flex items-start gap-2 list-none' : 'leading-relaxed'}>
                    {children}
                  </li>
                );
              },
              input: ({ type, checked }) => {
                if (type === 'checkbox') {
                  return (
                    <input
                      type="checkbox"
                      checked={Boolean(checked)}
                      readOnly
                      className="mt-0.5 h-3.5 w-3.5 shrink-0 rounded border-zinc-300 accent-emerald-600 dark:border-zinc-600 dark:accent-emerald-500"
                    />
                  );
                }
                return <input type={type} readOnly />;
              },
              blockquote: ({ children }) => (
                <blockquote className="my-2.5 border-l-2 border-indigo-400 bg-indigo-50/50 py-1 pl-3 text-zinc-700 dark:border-indigo-500/60 dark:bg-indigo-950/20 dark:text-zinc-300">
                  {children}
                </blockquote>
              ),
              hr: () => <hr className="my-4 border-zinc-200 dark:border-zinc-800" />,
              a: ({ href, children }) => (
                <a
                  href={href}
                  target="_blank"
                  rel="noreferrer"
                  className="font-medium text-sky-600 underline decoration-sky-400/50 underline-offset-2 hover:text-sky-700 dark:text-sky-400 dark:hover:text-sky-300"
                >
                  {children}
                </a>
              ),
              pre: ({ children }) => (
                <pre className="my-2.5 overflow-x-auto rounded-md border border-zinc-200 bg-zinc-950 p-3 font-mono text-[11px] leading-relaxed text-zinc-100 dark:border-zinc-800 dark:bg-black">
                  {children}
                </pre>
              ),
              code: ({ className, children }) => {
                const isBlock = Boolean(className && className.includes('language-'));
                if (isBlock) {
                  return <code className="font-mono">{children}</code>;
                }
                return (
                  <code className="rounded bg-zinc-100 px-1 py-0.5 font-mono text-[11px] text-indigo-700 dark:bg-zinc-800 dark:text-indigo-300">
                    {children}
                  </code>
                );
              },
              table: ({ children }) => (
                <div className="my-3 overflow-x-auto rounded-md border border-zinc-200 dark:border-zinc-800">
                  <table className="w-full border-collapse text-left text-xs">{children}</table>
                </div>
              ),
              thead: ({ children }) => (
                <thead className="border-b border-zinc-200 bg-zinc-50 text-zinc-700 dark:border-zinc-800 dark:bg-zinc-900 dark:text-zinc-300">
                  {children}
                </thead>
              ),
              tbody: ({ children }) => (
                <tbody className="divide-y divide-zinc-200 dark:divide-zinc-800/80">{children}</tbody>
              ),
              tr: ({ children }) => (
                <tr className="odd:bg-white even:bg-zinc-50/40 dark:odd:bg-transparent dark:even:bg-zinc-900/30">
                  {children}
                </tr>
              ),
              th: ({ children }) => <th className="px-3 py-1.5 font-semibold">{children}</th>,
              td: ({ children }) => <td className="px-3 py-1.5 tabular-nums">{children}</td>,
              strong: ({ children }) => (
                <strong className="font-semibold text-zinc-900 dark:text-zinc-100">{children}</strong>
              ),
            }}
          >
            {content}
          </ReactMarkdown>
        </div>
      )}
    </div>
  );
};
