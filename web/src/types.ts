export interface ProjectSummary {
  slug: string;
  name: string;
  root_path: string;
  stack: string;
  forge: string;
  base_branch: string;
  tracker_provider?: string;
  tracker_enabled?: boolean;
  total_jobs: number;
  active_jobs: number;
  needs_human: number;
  open_checks: number;
  last_synced_at: string | null;
}

export interface JobDispatchEntry {
  role: string;
  round: number;
  runtime: string;
  kind?: string;
  machine?: string | null;
  profile?: string;
  status: string;
  pane_id?: string | null;
  pane_closed?: boolean;
  duration_s?: number;
  started_at?: string;
  finished_at?: string;
  commits_pulled?: number;
  error?: string;
}

export interface JobRuntime {
  kind?: string;
  session?: string;
  workspace_id?: string;
  tab_id?: string;
  pane_id?: string;
  agent_name?: string | null;
  updated_at?: string;
  profile?: string;
  routes?: Record<string, string>;
  dispatches?: JobDispatchEntry[];
}

export interface JobTrackerInfo {
  provider: string;
  external_id: string;
  url: string | null;
  parent_external_id: string | null;
  parent_url: string | null;
  last_synced_at: string | null;
  last_error: string | null;
}

export interface ProjectTrackerStatus {
  project: string;
  provider: string;
  enabled: boolean;
  list_id: string;
  sync_mode: string;
  sync_on: string[];
  collapse_single_slice: boolean;
  token_configured: boolean;
  token_env: string;
  linked_adrs: number;
  linked_jobs: number;
  error_count: number;
}

export interface HerdrAgentInfo {
  pane_id: string;
  workspace_id: string;
  tab_id: string;
  terminal_id: string | null;
  agent: string;
  display_agent: string | null;
  name: string | null;
  status: 'idle' | 'working' | 'blocked' | 'done' | 'unknown' | string;
  cwd: string;
  foreground_cwd: string;
  focused: boolean;
  interactive_ready: boolean | null;
  title: string;
  tokens: Record<string, string>;
}

export interface HerdrStatusResponse {
  enabled?: boolean;
  available: boolean;
  binary: string | null;
  version: string | null;
  error: string | null;
  agents: HerdrAgentInfo[];
}

export interface VerifyQueueEntry {
  token: string;
  project: string;
  job_id: string;
  worktree: string;
  pid: number;
  slot?: number;
  queued_at: string;
  started_at?: string;
}

export interface VerifyQueueState {
  machine?: string | null;
  max_concurrent: number;
  active: VerifyQueueEntry[];
  queued: VerifyQueueEntry[];
  remote_queues?: Record<string, VerifyQueueState>;
}

export interface RemoteMachineProjectRef {
  slug: string;
  name: string;
  verify_default: boolean;
  root_path?: string | null;
}

export interface RemoteMachineInfo {
  id: string;
  hc_machine: string;
  online: boolean;
  status: string;
  global_configured: boolean;
  verify_max_concurrent: number | null;
  pytest_workers: string | null;
  vitest_workers: string | null;
  fallback_to_local: boolean;
  projects: RemoteMachineProjectRef[];
  verify_queue: VerifyQueueState;
}

export interface RemoteMachinesResponse {
  hc_ready: boolean;
  hc_error: string | null;
  machines: RemoteMachineInfo[];
}

export interface JobAgentResponse {
  herdr_available: boolean;
  herdr_error: string | null;
  runtime: JobRuntime | null;
  binding_mode: 'bound' | 'inferred' | 'unbound';
  bound_pane_id: string | null;
  stale_binding: boolean;
  agent: HerdrAgentInfo | null;
  available_agents: HerdrAgentInfo[];
}

export interface JobUsageCompact {
  total_tokens: number;
  input_tokens: number;
  cache_write_tokens: number;
  cache_read_tokens: number;
  output_tokens: number;
  estimated_cost_usd: number;
  models: string[];
  runtimes: string[];
}

export interface UsageByModelEntry {
  model: string;
  runtime: string;
  provider?: string;
  input_tokens: number;
  cache_write_tokens: number;
  cache_read_tokens: number;
  output_tokens: number;
  reasoning_tokens: number;
  total_tokens: number;
  turn_count: number;
  estimated_cost_usd: number;
  pricing_source?: string;
}

export interface UsageByRoleEntry {
  role: string;
  round: number;
  runtime: string;
  model: string;
  input_tokens: number;
  cache_write_tokens: number;
  cache_read_tokens: number;
  output_tokens: number;
  reasoning_tokens: number;
  total_tokens: number;
  turn_count: number;
  estimated_cost_usd: number;
}

export interface UsageByRuntimeEntry {
  runtime: string;
  input_tokens: number;
  cache_write_tokens: number;
  cache_read_tokens: number;
  output_tokens: number;
  reasoning_tokens: number;
  total_tokens: number;
  turn_count: number;
  estimated_cost_usd: number;
}

export interface JobUsageDetail {
  input_tokens: number;
  cache_write_tokens: number;
  cache_read_tokens: number;
  output_tokens: number;
  reasoning_tokens: number;
  total_tokens: number;
  cache_hit_rate: number;
  turn_count: number;
  estimated_cost_usd: number;
  unpriced_models: string[];
  models: string[];
  runtimes: string[];
  by_model: UsageByModelEntry[];
  by_role: UsageByRoleEntry[];
  by_runtime: UsageByRuntimeEntry[];
}

export interface UsageStatsSummary {
  tracked_jobs: number;
  input_tokens: number;
  cache_write_tokens: number;
  cache_read_tokens: number;
  output_tokens: number;
  reasoning_tokens: number;
  total_tokens: number;
  cache_hit_rate: number;
  turn_count: number;
  estimated_cost_usd: number;
  avg_cost_per_tracked_job: number | null;
  avg_tokens_per_tracked_job: number | null;
  unpriced_models: string[];
  by_model: UsageByModelEntry[];
  by_runtime: UsageByRuntimeEntry[];
}

export interface JobSummary {
  project: string;
  project_name: string;
  stack: string;
  forge: string;
  id: string;
  title: string;
  branch: string;
  worktree: string;
  stage: string;
  round: number;
  ui: boolean;
  decision: string | null;
  draft_pr: boolean;
  pr: string | null;
  note: string;
  idea: { slug: string; n: number; m: number } | null;
  current_round_head_sha: string | null;
  verify: Record<string, unknown> | null;
  verify_status: string | null;
  verify_duration_s: number | null;
  active_seconds: number | null;
  wait_seconds: number | null;
  stage_durations: Record<string, number>;
  skipped_gates: string[];
  reviews: Record<string, string>;
  history: Array<{ round: number; reviews: Record<string, string>; head_sha?: string }>;
  runtime: JobRuntime | null;
  tracker?: JobTrackerInfo | null;
  usage?: JobUsageCompact | null;
  open_checks: number;
  total_checks: number;
  started_at: string | null;
  stage_entered_at: string | null;
  updated: string | null;
}

export interface JobCheckItem {
  project: string;
  project_name?: string;
  job_id: string;
  job_title?: string;
  stage?: string;
  pr?: string | null;
  ac: string;
  text: string;
  how: string;
  status: string;
  date: string | null;
  note: string | null;
}

export interface JobDetail extends JobSummary {
  checks: Array<{
    ac: string;
    text: string;
    how: string;
    status: string;
    date: string | null;
    note: string | null;
  }>;
  review_rows: Array<{
    round: number;
    reviewer: string;
    verdict: string;
    head_sha: string | null;
    report_path: string | null;
  }>;
  events: Array<{
    ts: string;
    event: string;
    agent_runtime: string;
    data: Record<string, unknown>;
  }>;
  artifacts: string[];
  usage_detail?: JobUsageDetail;
  tracker_config?: ProjectTrackerStatus;
}

export interface StatsResponse {
  total_jobs: number;
  merged_jobs: number;
  first_round_pass_rate: number;
  avg_active_seconds: number | null;
  avg_verify_seconds: number | null;
  escalated_jobs: number;
  open_checks: number;
  usage?: UsageStatsSummary;
  by_project: Array<{
    slug: string;
    name: string;
    stack: string;
    total: number;
    merged: number;
    first_round_rate: number;
    escalated: number;
    avg_active_seconds: number | null;
    avg_verify_seconds: number | null;
    tracked_usage_jobs?: number;
    total_tokens?: number;
    estimated_cost_usd?: number;
  }>;
  escalation_triggers: Array<{ trigger: string; count: number }>;
}

export interface SearchHit {
  project: string;
  project_name: string;
  job_id: string;
  job_title: string;
  stage: string;
  rel_path: string;
  size_bytes: number;
  truncated: boolean;
  snippet: string;
}

export interface SearchResponse {
  query: string;
  backend: 'fts5' | 'like' | 'none' | string;
  total: number;
  results: SearchHit[];
}

export interface BacklogEvidenceRef {
  label: string;
  job_id: string | null;
  artifact: string | null;
}

export interface BacklogTicketRef {
  provider: string;
  external_id: string;
  url: string | null;
}

export interface BacklogBlocker {
  type: 'slice' | 'job' | string;
  idea_slug?: string;
  slice_n?: number;
  job_id: string | null;
  stage: string;
  reason: string;
}

export interface BacklogItem {
  id: string;
  project: string;
  project_name: string;
  line: number;
  done: boolean;
  status: 'next' | 'ready' | 'blocked' | 'done';
  is_next: boolean;
  is_first_open: boolean;
  text: string;
  idea_slug: string | null;
  slice_n: number | null;
  slice_m: number | null;
  adr_path: string | null;
  adr_exists: boolean;
  job_id: string | null;
  job_stage: string | null;
  evidence: BacklogEvidenceRef[];
  ticket: BacklogTicketRef | null;
  depends_on_jobs: string[];
  blockers: BacklogBlocker[];
}

export interface BacklogIdeaSummary {
  project: string;
  project_name: string;
  slug: string;
  rel_path: string;
  title: string;
  adr_status: string | null;
  exists: boolean;
  open_count: number;
  done_count: number;
  merged_count: number;
  total_count: number;
}

export interface BacklogProjectSummary {
  slug: string;
  name: string;
  root_path: string;
  backlog_exists: boolean;
  open_count: number;
  done_count: number;
  ready_count: number;
  blocked_count: number;
}

export interface BacklogResponse {
  counts: {
    open: number;
    done: number;
    ready: number;
    blocked: number;
    total: number;
  };
  projects: BacklogProjectSummary[];
  ideas: BacklogIdeaSummary[];
  items: BacklogItem[];
}

export interface IdeaDocumentResponse {
  project: string;
  rel_path: string;
  title: string;
  status: string | null;
  size: number;
  content: string;
}
