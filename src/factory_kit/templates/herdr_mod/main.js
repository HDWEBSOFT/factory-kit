// Factory Kit Companion Mod for Herdr (gpui-kit / gpui-shell).
// Connects to the local `factory-kit` daemon (`http://127.0.0.1:8787` by default)
// for multi-project jobs, verify queue, manual checks, markdown artifacts, and
// 1-click Herdr agent focus/control.

import { View, div } from "gpui-kit";
import { v_flex, h_flex, InputState, Input, EditorState, Editor } from "gpui-base";
import {
  agents,
  spaces,
  panes,
  focused,
  run,
  theme,
  settings,
  props,
  closeOverlay,
  exec,
  appHome,
  readTextFile,
  window,
  checking,
  nextCommand,
  notify,
} from "herdr";

const DEFAULT_API_BASE = "http://127.0.0.1:8787";
const SPIN = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"];
const TERMINAL_STAGES = new Set(["merged", "failed"]);
const STAGE_RANK = {
  "needs-human": 0,
  build: 1,
  review: 2,
  spec: 3,
  "spec-review": 3,
  verified: 4,
  queued: 5,
  merged: 6,
  failed: 7,
};
const QUICK_KEYS = [
  { label: "Enter", keys: ["enter"] },
  { label: "y", keys: ["y", "enter"] },
  { label: "n", keys: ["n", "enter"] },
  { label: "Esc", keys: ["esc"] },
  { label: "Ctrl+C", keys: ["ctrl+c"] },
];

function stageColor(t, stage) {
  switch (stage) {
    case "needs-human":
    case "failed":
      return t.blocked ?? t.ansi1 ?? t.accent;
    case "build":
    case "review":
    case "spec":
    case "spec-review":
      return t.working ?? t.accent;
    case "verified":
    case "merged":
      return t.done ?? t.ansi2 ?? t.accent;
    default:
      return t.muted;
  }
}

function agentStatusColor(t, status) {
  if (!status) return t.dim;
  return t[status] ?? t.muted;
}

function normPath(p) {
  return String(p ?? "").replace(/\\/g, "/").replace(/\/+$/, "");
}

function isInside(child, parent) {
  if (!child || !parent) return false;
  return child === parent || child.startsWith(`${parent}/`);
}

function jobKeyOf(job) {
  return `${job.project}/${job.id}`;
}

export default class FactoryKitCompanion extends View {
  init(_props, cx) {
    this.apiBase = DEFAULT_API_BASE;
    this.csrfToken = "";
    this.daemonOk = false;
    this.daemonVersion = "";
    this.daemonError = null;
    this.loading = false;

    this.projects = [];
    this.jobs = [];
    this.verifyQueue = { max_concurrent: 1, active: [], queued: [] };
    this.selectedKey = null;
    this.detail = null;
    this.detailKey = null;

    this.projectFilter = "all";
    this.showClosed = false;
    this.rightTab = "agent"; // "agent" | "artifact" | "checks"
    this.selectedArtifact = null;
    this.artifactLoading = false;
    this.artifactError = null;
    this.artifactCode = null;

    this.actionStatus = null;
    this.actionError = null;
    this.needsForcePrompt = false;
    this.showBindPicker = false;
    this.size = { width: 900, height: 600 };

    this.handle = cx.focus_handle();
    this.promptInput = InputState.new({ placeholder: "Send prompt to bound agent…" });
    this.promptValue = "";
    this.promptInput.on("change", (_e, cx) => {
      this.promptValue = this.promptInput.value();
      cx.notify();
    });

    if (checking()) return;

    this.handle.focus();
    cx.spawn(async (cx) => {
      for (;;) {
        const cmd = await nextCommand();
        if (cmd === "focus") {
          this.handle.focus();
        } else if (cmd === "refresh") {
          this.refresh(cx);
        }
        cx.notify();
      }
    });

    cx.spawn(async (cx) => {
      await this.loadConfig();
      this.refresh(cx);
    });

    cx.timer.every(3500, (cx) => {
      if (window()?.visible === false) return;
      this.refresh(cx);
    });
  }

  async close(_cx) {
    this.artifactCode?.release();
    this.artifactCode = null;
    this.promptInput?.release();
  }

  async loadConfig() {
    try {
      const raw = await readTextFile(`${appHome()}/mods/factory-kit/config.json`);
      if (raw) {
        const parsed = JSON.parse(raw);
        if (typeof parsed?.apiBase === "string" && parsed.apiBase.trim()) {
          this.apiBase = parsed.apiBase.trim().replace(/\/+$/, "");
        }
      }
    } catch {
      this.apiBase = DEFAULT_API_BASE;
    }
  }

  async apiJson(path, options = {}) {
    const res = await fetch(`${this.apiBase}${path}`, options);
    const text = await res.text();
    let data = null;
    try {
      data = text ? JSON.parse(text) : {};
    } catch {
      data = { detail: text };
    }
    if (!res.ok) {
      const detail = data?.detail;
      const msg =
        typeof detail === "string"
          ? detail
          : typeof detail?.message === "string"
            ? detail.message
            : `HTTP ${res.status}`;
      const err = new Error(msg);
      err.status = res.status;
      err.code = typeof detail === "object" ? detail?.code : null;
      throw err;
    }
    return data;
  }

  async ensureCsrfToken() {
    if (this.csrfToken) return this.csrfToken;
    const data = await this.apiJson("/api/csrf-token");
    this.csrfToken = String(data?.token ?? "");
    return this.csrfToken;
  }

  async mutateJson(path, body = {}) {
    let token = await this.ensureCsrfToken();
    const doPost = (tok) =>
      this.apiJson(path, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Factory-Token": tok,
        },
        body: JSON.stringify(body),
      });
    try {
      return await doPost(token);
    } catch (err) {
      if (err.status === 403) {
        this.csrfToken = "";
        token = await this.ensureCsrfToken();
        return await doPost(token);
      }
      throw err;
    }
  }

  refresh(cx) {
    if (this.loading) return;
    this.loading = true;
    cx.spawn(async (cx) => {
      try {
        const [health, projRes, jobsRes, queueRes] = await Promise.all([
          this.apiJson("/api/health"),
          this.apiJson("/api/projects"),
          this.apiJson("/api/jobs"),
          this.apiJson("/api/verify-queue"),
        ]);
        this.daemonOk = Boolean(health?.ok);
        this.daemonVersion = String(health?.version ?? "");
        this.daemonError = null;
        this.projects = Array.isArray(projRes?.projects) ? projRes.projects : [];
        this.jobs = Array.isArray(jobsRes?.jobs) ? jobsRes.jobs : [];
        this.verifyQueue = queueRes ?? { max_concurrent: 1, active: [], queued: [] };

        const visible = this.filteredJobs();
        if (!this.selectedKey || !visible.some((j) => jobKeyOf(j) === this.selectedKey)) {
          this.selectedKey = visible.length ? jobKeyOf(visible[0]) : null;
          this.detail = null;
          this.detailKey = null;
          this.clearArtifact();
        }
        if (this.selectedKey && this.detailKey !== this.selectedKey) {
          await this.loadSelectedDetail();
        }
      } catch (err) {
        this.daemonOk = false;
        this.daemonError = `Daemon unreachable at ${this.apiBase} (${err.message})`;
      } finally {
        this.loading = false;
        cx.notify();
      }
    });
  }

  async loadSelectedDetail() {
    if (!this.selectedKey) {
      this.detail = null;
      this.detailKey = null;
      return;
    }
    const [proj, jobId] = this.selectedKey.split("/", 2);
    try {
      const d = await this.apiJson(`/api/jobs/${encodeURIComponent(proj)}/${encodeURIComponent(jobId)}`);
      if (this.selectedKey !== `${proj}/${jobId}`) return;
      this.detail = d;
      this.detailKey = this.selectedKey;
      const artifacts = Array.isArray(d?.artifacts) ? d.artifacts : [];
      if (this.rightTab === "artifact" && (!this.selectedArtifact || !artifacts.includes(this.selectedArtifact))) {
        const preferred =
          artifacts.find((a) => a === "spec.md") ??
          artifacts.find((a) => a === "build.md") ??
          artifacts.find((a) => a.endsWith(".md")) ??
          artifacts[0] ??
          null;
        if (preferred) {
          await this.loadArtifactContent(proj, jobId, preferred);
        } else {
          this.clearArtifact();
        }
      }
    } catch {
      // Keep list usable even if detail fails momentarily
    }
  }

  clearArtifact() {
    this.artifactCode?.release();
    this.artifactCode = null;
    this.selectedArtifact = null;
    this.artifactError = null;
    this.artifactLoading = false;
  }

  async loadArtifactContent(proj, jobId, relPath) {
    this.artifactCode?.release();
    this.artifactCode = null;
    this.selectedArtifact = relPath;
    this.artifactError = null;
    this.artifactLoading = true;
    try {
      const res = await this.apiJson(
        `/api/jobs/${encodeURIComponent(proj)}/${encodeURIComponent(jobId)}/artifacts/${relPath.split("/").map(encodeURIComponent).join("/")}`,
      );
      if (this.selectedKey !== `${proj}/${jobId}` || this.selectedArtifact !== relPath) return;
      const content = String(res?.content ?? "");
      const t = theme();
      const ext = relPath.includes(".") ? relPath.split(".").pop().toLowerCase() : "txt";
      const language = ext === "md" ? "markdown" : ext === "json" ? "json" : "txt";
      this.artifactCode = EditorState.new({
        language,
        readonly: true,
        value: content.length > 250000 ? `${content.slice(0, 250000)}\n… (truncated)` : content,
        syntax: {
          heading: t.accent,
          strong: t.foreground,
          emphasis: t.muted,
          code: t.ansi2,
          quote: t.dim,
          list: t.ansi4,
          link: t.ansi6,
          keyword: t.ansi5,
          string: t.ansi2,
          comment: t.dim,
          number: t.ansi1,
        },
      });
    } catch (err) {
      this.artifactError = err.message;
    } finally {
      this.artifactLoading = false;
    }
  }

  selectJob(job, cx) {
    const key = jobKeyOf(job);
    if (this.selectedKey === key) return;
    this.selectedKey = key;
    this.detail = null;
    this.detailKey = null;
    this.actionError = null;
    this.actionStatus = null;
    this.needsForcePrompt = false;
    this.showBindPicker = false;
    this.clearArtifact();
    cx.notify();
    cx.spawn(async (cx) => {
      await this.loadSelectedDetail();
      cx.notify();
    });
  }

  currentSpaceProject() {
    const activeSpace = spaces().find((s) => s.active);
    const f = focused();
    const activePane = f?.pane ? panes().find((p) => p.pane === f.pane) : null;
    const cwd = normPath(activePane?.cwd || f?.cwd || activeSpace?.folder);
    if (!cwd) return null;
    let best = null;
    for (const p of this.projects) {
      const root = normPath(p.root_path);
      if (root && isInside(cwd, root)) {
        if (!best || root.length > normPath(best.root_path).length) best = p;
      }
    }
    return best?.slug ?? null;
  }

  filteredJobs() {
    return this.jobs
      .filter((j) => {
        if (this.projectFilter !== "all" && j.project !== this.projectFilter) return false;
        if (!this.showClosed && TERMINAL_STAGES.has(j.stage)) return false;
        return true;
      })
      .sort((a, b) => {
        const ra = STAGE_RANK[a.stage] ?? 9;
        const rb = STAGE_RANK[b.stage] ?? 9;
        if (ra !== rb) return ra - rb;
        return String(b.updated ?? "").localeCompare(String(a.updated ?? ""));
      });
  }

  resolveLiveAgent(job, liveAgents, livePanes) {
    if (!job) return { agent: null, mode: "unbound" };
    const boundId = job.runtime?.pane_id ? String(job.runtime.pane_id).trim() : "";
    if (boundId) {
      const exact = liveAgents.find((a) => a.address === boundId);
      if (exact) return { agent: exact, mode: "bound" };
      return { agent: null, mode: "stale", boundId };
    }
    // Infer by worktree or project root against Herdr's live panes
    const proj = this.projects.find((p) => p.slug === job.project);
    const root = normPath(proj?.root_path);
    const wt = job.worktree ? normPath(job.worktree.startsWith("/") ? job.worktree : `${root}/${job.worktree}`) : "";
    const paneByTerm = new Map(livePanes.filter((p) => p.terminal).map((p) => [p.terminal, p]));
    if (wt) {
      const matchWt = liveAgents.find((a) => isInside(normPath(paneByTerm.get(a.address)?.cwd), wt));
      if (matchWt) return { agent: matchWt, mode: "inferred" };
    }
    if (root) {
      const matchRoot = liveAgents.find((a) => isInside(normPath(paneByTerm.get(a.address)?.cwd), root));
      if (matchRoot) return { agent: matchRoot, mode: "inferred" };
    }
    return { agent: null, mode: "unbound" };
  }

  queueBadgeFor(job) {
    const proj = this.projects.find((p) => p.slug === job.project);
    const rootBase = normPath(proj?.root_path).split("/").pop() || "";
    const matches = (e) =>
      e.job_id === job.id &&
      (e.project === job.project || e.project === job.project_name || (rootBase && e.project === rootBase));
    if ((this.verifyQueue?.active ?? []).some(matches)) return "verifying";
    if ((this.verifyQueue?.queued ?? []).some(matches)) return "queued";
    return null;
  }

  focusTerminal(terminalAddress) {
    if (!terminalAddress) return;
    run("agent.focus", { terminal: terminalAddress });
    const overlayId = props()?.overlay;
    if (overlayId) closeOverlay(overlayId);
  }

  openExternalUrl(url, cx) {
    if (!url) return;
    cx.spawn(async () => {
      const cmd = window()?.platform === "macos" ? "open" : "xdg-open";
      await exec(cmd, [url]).catch(() => null);
    });
  }

  bindAgent(job, paneId, cx) {
    this.actionError = null;
    this.actionStatus = null;
    this.showBindPicker = false;
    cx.spawn(async (cx) => {
      try {
        await this.mutateJson(
          `/api/jobs/${encodeURIComponent(job.project)}/${encodeURIComponent(job.id)}/agent/bind`,
          { pane_id: paneId },
        );
        this.actionStatus = paneId ? `Bound to ${paneId}` : "Unbound agent";
        this.refresh(cx);
      } catch (err) {
        this.actionError = err.message;
      } finally {
        cx.notify();
      }
    });
  }

  sendQuickKeys(job, keys, cx) {
    this.actionError = null;
    this.actionStatus = null;
    cx.spawn(async (cx) => {
      try {
        await this.mutateJson(
          `/api/jobs/${encodeURIComponent(job.project)}/${encodeURIComponent(job.id)}/agent/keys`,
          { keys },
        );
        this.actionStatus = `Sent keys: ${keys.join(", ")}`;
      } catch (err) {
        this.actionError = err.message;
      } finally {
        cx.notify();
      }
    });
  }

  sendPrompt(job, force, cx) {
    const text = this.promptValue.trim();
    if (!text) return;
    this.actionError = null;
    this.actionStatus = null;
    this.needsForcePrompt = false;
    cx.spawn(async (cx) => {
      try {
        await this.mutateJson(
          `/api/jobs/${encodeURIComponent(job.project)}/${encodeURIComponent(job.id)}/agent/prompt`,
          { text, force: Boolean(force) },
        );
        this.promptInput.set_value("");
        this.promptValue = "";
        this.actionStatus = "Prompt sent";
        notify({ title: `Sent prompt to ${job.id}`, level: "info", timeout: 2500 });
      } catch (err) {
        this.actionError = err.message;
        if (err.code === "agent_working") this.needsForcePrompt = true;
      } finally {
        cx.notify();
      }
    });
  }

  verifyCheck(job, ac, cx) {
    this.actionError = null;
    cx.spawn(async (cx) => {
      try {
        await this.apiJson(
          `/api/checks/${encodeURIComponent(job.project)}/${encodeURIComponent(job.id)}/${encodeURIComponent(ac)}/verify`,
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ note: "Verified from Herdr companion" }),
          },
        );
        this.actionStatus = `Verified ${ac}`;
        await this.loadSelectedDetail();
        this.refresh(cx);
      } catch (err) {
        this.actionError = err.message;
      } finally {
        cx.notify();
      }
    });
  }

  syncTracker(job, cx) {
    if (!job) return;
    this.actionError = null;
    this.actionStatus = "Syncing tracker…";
    cx.notify();
    cx.spawn(async (cx) => {
      try {
        const res = await this.mutateJson(
          `/api/jobs/${encodeURIComponent(job.project)}/${encodeURIComponent(job.id)}/tracker/sync`,
          {},
        );
        if ((res?.error_count ?? 0) > 0 && res?.errors?.[0]?.error) {
          this.actionError = res.errors[0].error;
          this.actionStatus = null;
        } else if ((res?.synced_count ?? 0) > 0) {
          this.actionStatus = `Synced to ${res.provider} (${res.synced_count})`;
        } else {
          this.actionStatus = `${res?.provider || "Tracker"} up to date`;
        }
        await this.loadSelectedDetail();
        this.refresh(cx);
      } catch (err) {
        this.actionError = err.message;
        this.actionStatus = null;
      } finally {
        cx.notify();
      }
    });
  }

  pill(t, id, text, active, onClick) {
    return div()
      .id(id)
      .px(8)
      .py(3)
      .rounded(6)
      .text_size(11.5)
      .cursor_pointer()
      .border_1()
      .border_color(active ? t.accent : t.border)
      .bg(active ? t.selected : t.surface)
      .text_color(active ? t.foreground : t.muted)
      .hover((s) => s.bg(t.hover).text_color(t.foreground))
      .on_click(onClick)
      .child(text);
  }

  actionButton(t, id, text, onClick, primary = false) {
    return div()
      .id(id)
      .px(9)
      .py(4)
      .rounded(6)
      .text_size(11.5)
      .font_medium()
      .cursor_pointer()
      .border_1()
      .border_color(primary ? t.accent : t.border)
      .bg(primary ? t.accent : t.raised)
      .text_color(primary ? (t.accent_foreground ?? t.background) : t.foreground)
      .hover((s) => s.bg(primary ? t.accent : t.hover))
      .on_click(onClick)
      .child(text);
  }

  renderHeader(t, cx) {
    const overlayId = props()?.overlay;
    const qActive = this.verifyQueue?.active ?? [];
    const qQueued = this.verifyQueue?.queued ?? [];
    const qMax = this.verifyQueue?.max_concurrent ?? 1;
    const queueLabel = qActive.length
      ? `Verify ${qActive.length}/${qMax}: ${qActive[0].project}/${qActive[0].job_id}${qQueued.length ? ` (+${qQueued.length})` : ""}`
      : `Verify Queue: idle (0/${qMax})`;

    return h_flex()
      .h(42)
      .flex_none()
      .px(14)
      .gap(8)
      .items_center()
      .border_b(1)
      .border_color(t.border)
      .bg(t.chrome)
      .child(div().text_size(14).font_semibold().text_color(t.foreground).child("Factory Kit"))
      .child(
        div()
          .px(7)
          .py(2)
          .rounded(5)
          .text_size(11)
          .bg(t.surface)
          .text_color(this.daemonOk ? (t.done ?? t.ansi2) : (t.blocked ?? t.ansi1))
          .child(this.daemonOk ? `● online ${this.daemonVersion}` : "● offline"),
      )
      .child(
        div()
          .px(7)
          .py(2)
          .rounded(5)
          .text_size(11)
          .bg(t.surface)
          .text_color(qActive.length ? (t.working ?? t.accent) : t.dim)
          .truncate()
          .child(queueLabel),
      )
      .child(div().flex_1())
      .child(this.actionButton(t, "fk-refresh", this.loading ? "…" : "↻ Refresh", (_e, cx) => this.refresh(cx)))
      .child(
        this.actionButton(t, "fk-open-web", "↗ Web UI", (_e, cx) => this.openExternalUrl(this.apiBase, cx)),
      )
      .when(Boolean(overlayId), (el) =>
        el.child(
          div()
            .id("fk-close")
            .px(7)
            .py(3)
            .rounded(5)
            .text_size(11.5)
            .text_color(t.dim)
            .cursor_pointer()
            .hover((s) => s.bg(t.hover).text_color(t.foreground))
            .on_click(() => closeOverlay(overlayId))
            .child("Esc"),
        ),
      );
  }

  renderFilterBar(t, cx) {
    const spaceProj = this.currentSpaceProject();
    return h_flex()
      .flex_none()
      .px(14)
      .py(7)
      .gap(6)
      .items_center()
      .border_b(1)
      .border_color(t.border)
      .bg(t.surface)
      .child(
        this.pill(t, "fk-proj-all", "All", this.projectFilter === "all", (_e, cx) => {
          this.projectFilter = "all";
          cx.notify();
        }),
      )
      .children(
        this.projects.map((p) =>
          this.pill(
            t,
            `fk-proj-${p.slug}`,
            p.slug === spaceProj ? `${p.slug} •` : p.slug,
            this.projectFilter === p.slug,
            (_e, cx) => {
              this.projectFilter = p.slug;
              cx.notify();
            },
          ),
        ),
      )
      .child(div().flex_1())
      .child(
        this.pill(
          t,
          "fk-toggle-closed",
          this.showClosed ? "Showing closed" : "Active only",
          this.showClosed,
          (_e, cx) => {
            this.showClosed = !this.showClosed;
            cx.notify();
          },
        ),
      );
  }

  renderJobRow(t, job, selected, resolved, qBadge, cx) {
    const ag = resolved.agent;
    const isWorking = ag?.status === "working";
    const glyph = isWorking ? SPIN[0] : ag?.status === "idle" ? "○" : ag ? "●" : "";

    return v_flex()
      .id(`fk-job-${job.project}-${job.id}`)
      .p(9)
      .gap(4)
      .rounded(8)
      .border_1()
      .border_color(selected ? t.accent : t.border)
      .bg(selected ? t.selected : t.surface)
      .cursor_pointer()
      .hover((s) => s.bg(selected ? t.selected : t.hover))
      .on_click((_e, cx) => this.selectJob(job, cx))
      .child(
        h_flex()
          .gap(6)
          .items_center()
          .child(
            div()
              .px(5)
              .py(1)
              .rounded(4)
              .text_size(10.5)
              .bg(t.raised)
              .text_color(t.muted)
              .flex_none()
              .child(job.project),
          )
          .child(
            div()
              .flex_1()
              .min_w(0)
              .truncate()
              .font_semibold()
              .text_size(12.5)
              .text_color(t.foreground)
              .child(job.id),
          )
          .child(
            div()
              .px(6)
              .py(1)
              .rounded(4)
              .text_size(10.5)
              .bg(t.background)
              .text_color(stageColor(t, job.stage))
              .flex_none()
              .child(`${job.stage}${job.round ? ` r${job.round}` : ""}`),
          ),
      )
      .child(
        div()
          .truncate()
          .text_size(12)
          .text_color(t.muted)
          .child(job.title || job.id),
      )
      .child(
        h_flex()
          .gap(6)
          .items_center()
          .when(Boolean(ag), (el) =>
            el
              .child(
                div()
                  .text_size(11)
                  .text_color(agentStatusColor(t, ag.status))
                  .when(isWorking, (s) => s.frames(SPIN, 90))
                  .child(glyph),
              )
              .child(
                div()
                  .text_size(11)
                  .text_color(agentStatusColor(t, ag.status))
                  .truncate()
                  .child(`${ag.address} · ${ag.status}${resolved.mode === "inferred" ? " (inferred)" : ""}`),
              ),
          )
          .when(!ag && resolved.mode === "stale", (el) =>
            el.child(div().text_size(11).text_color(t.dim).child(`stale pane ${resolved.boundId}`)),
          )
          .when(Boolean(qBadge), (el) =>
            el.child(
              div()
                .px(5)
                .py(1)
                .rounded(4)
                .text_size(10.5)
                .bg(t.raised)
                .text_color(t.working ?? t.accent)
                .child(qBadge === "verifying" ? "⚡ verifying" : "⏳ queued"),
            ),
          )
          .when((job.open_checks ?? 0) > 0, (el) =>
            el.child(
              div()
                .px(5)
                .py(1)
                .rounded(4)
                .text_size(10.5)
                .bg(t.raised)
                .text_color(t.blocked ?? t.accent)
                .child(`${job.open_checks} check${job.open_checks > 1 ? "s" : ""}`),
            ),
          )
          .child(div().flex_1())
          .when(Boolean(ag), (el) =>
            el.child(
              div()
                .id(`fk-focus-row-${job.project}-${job.id}`)
                .px(6)
                .py(1)
                .rounded(4)
                .text_size(11)
                .bg(t.raised)
                .text_color(t.accent)
                .cursor_pointer()
                .hover((s) => s.bg(t.hover))
                .on_click((_e, _cx) => this.focusTerminal(ag.address))
                .child("↗ Focus"),
            ),
          ),
      );
  }

  renderAgentPane(t, job, resolved, liveAgents, cx) {
    const ag = resolved.agent;
    const isBound = resolved.mode === "bound";

    return v_flex()
      .flex_1()
      .min_h(0)
      .overflow_y_scrollbar()
      .p(12)
      .gap(10)
      .child(
        v_flex()
          .p(10)
          .gap(8)
          .rounded(8)
          .border_1()
          .border_color(t.border)
          .bg(t.surface)
          .child(
            h_flex()
              .items_center()
              .gap(8)
              .child(div().font_semibold().text_size(12.5).text_color(t.foreground).child("Herdr Agent"))
              .child(
                div()
                  .text_size(11.5)
                  .text_color(ag ? agentStatusColor(t, ag.status) : t.dim)
                  .child(
                    ag
                      ? `${ag.address} (${ag.program?.name || ag.app || "agent"}) · ${ag.status} · ${resolved.mode}`
                      : resolved.mode === "stale"
                        ? `Stale binding (${resolved.boundId})`
                        : "Not bound to a live terminal",
                  ),
              )
              .child(div().flex_1())
              .when(Boolean(ag), (el) =>
                el.child(this.actionButton(t, "fk-focus-main", "↗ Focus in Herdr", () => this.focusTerminal(ag.address), true)),
              ),
          )
          .child(
            h_flex()
              .gap(6)
              .items_center()
              .when(Boolean(ag) && !isBound, (el) =>
                el.child(
                  this.actionButton(t, "fk-bind-inferred", `Bind ${ag.address}`, (_e, cx) =>
                    this.bindAgent(job, ag.address, cx),
                  ),
                ),
              )
              .child(
                this.actionButton(t, "fk-pick-agent", this.showBindPicker ? "Hide agents" : "Choose agent…", (_e, cx) => {
                  this.showBindPicker = !this.showBindPicker;
                  cx.notify();
                }),
              )
              .when(isBound || resolved.mode === "stale", (el) =>
                el.child(this.actionButton(t, "fk-unbind", "Unbind", (_e, cx) => this.bindAgent(job, null, cx))),
              )
              .when(Boolean(ag), (el) =>
                el.child(
                  this.actionButton(t, "fk-peek-agent", "Peek", () => run("terminal.peek", { terminal: ag.address })),
                ),
              ),
          )
          .when(this.showBindPicker, (el) =>
            el.child(
              v_flex()
                .gap(4)
                .pt(6)
                .border_t(1)
                .border_color(t.border)
                .when(!liveAgents.length, (empty) =>
                  empty.child(div().text_size(11.5).text_color(t.dim).child("No live Herdr agents detected.")),
                )
                .children(
                  liveAgents.map((cand) =>
                    h_flex()
                      .id(`fk-bind-cand-${cand.address}`)
                      .px(8)
                      .py(5)
                      .gap(8)
                      .rounded(6)
                      .items_center()
                      .cursor_pointer()
                      .hover((s) => s.bg(t.hover))
                      .on_click((_e, cx) => this.bindAgent(job, cand.address, cx))
                      .child(div().text_size(11.5).font_semibold().text_color(t.foreground).child(cand.address))
                      .child(div().text_size(11.5).text_color(t.muted).truncate().child(`${cand.space_name} / ${cand.tab_name}`))
                      .child(div().flex_1())
                      .child(div().text_size(11).text_color(agentStatusColor(t, cand.status)).child(cand.status)),
                  ),
                ),
            ),
          ),
      )
      .when(isBound, (el) =>
        el
          .child(
            v_flex()
              .p(10)
              .gap(8)
              .rounded(8)
              .border_1()
              .border_color(t.border)
              .bg(t.surface)
              .child(div().font_semibold().text_size(12).text_color(t.foreground).child("Quick Keys"))
              .child(
                h_flex()
                  .gap(6)
                  .children(
                    QUICK_KEYS.map((item) =>
                      this.actionButton(t, `fk-key-${item.label}`, item.label, (_e, cx) =>
                        this.sendQuickKeys(job, item.keys, cx),
                      ),
                    ),
                  ),
              ),
          )
          .child(
            v_flex()
              .p(10)
              .gap(8)
              .rounded(8)
              .border_1()
              .border_color(t.border)
              .bg(t.surface)
              .child(div().font_semibold().text_size(12).text_color(t.foreground).child("Send Prompt"))
              .child(
                h_flex()
                  .gap(6)
                  .items_center()
                  .child(
                    Input.new(this.promptInput)
                      .flex_1()
                      .h(32)
                      .px(9)
                      .rounded(6)
                      .border_1()
                      .border_color(t.input ?? t.border)
                      .bg(t.background)
                      .text_size(12)
                      .text_color(t.foreground),
                  )
                  .child(this.actionButton(t, "fk-send-prompt", "Send", (_e, cx) => this.sendPrompt(job, false, cx), true))
                  .when(this.needsForcePrompt, (f) =>
                    f.child(this.actionButton(t, "fk-force-prompt", "Force Send", (_e, cx) => this.sendPrompt(job, true, cx))),
                  ),
              ),
          ),
      )
      .when(!isBound, (el) =>
        el.child(
          div()
            .p(10)
            .rounded(8)
            .border_1()
            .border_color(t.border)
            .bg(t.surface)
            .text_size(11.5)
            .text_color(t.dim)
            .child("Bind this job to a live Herdr terminal above to enable audited quick keys and prompts."),
        ),
      )
      .when(Boolean(this.actionStatus), (el) =>
        el.child(div().px(8).py(5).rounded(6).bg(t.surface).text_size(11.5).text_color(t.done ?? t.ansi2).child(this.actionStatus)),
      )
      .when(Boolean(this.actionError), (el) =>
        el.child(div().px(8).py(5).rounded(6).bg(t.surface).text_size(11.5).text_color(t.blocked ?? t.ansi1).child(this.actionError)),
      );
  }

  renderArtifactPane(t, job, cx) {
    const artifacts = Array.isArray(this.detail?.artifacts) ? this.detail.artifacts : [];
    const font = settings();

    return v_flex()
      .flex_1()
      .min_h(0)
      .p(10)
      .gap(8)
      .child(
        h_flex()
          .flex_none()
          .gap(5)
          .overflow_x_scroll()
          .when(!artifacts.length, (empty) =>
            empty.child(div().text_size(11.5).text_color(t.dim).child("No artifacts for this job yet.")),
          )
          .children(
            artifacts.slice(0, 10).map((art) =>
              this.pill(t, `fk-art-${art}`, art, this.selectedArtifact === art, (_e, cx) => {
                cx.spawn(async (cx) => {
                  await this.loadArtifactContent(job.project, job.id, art);
                  cx.notify();
                });
              }),
            ),
          ),
      )
      .child(
        v_flex()
          .flex_1()
          .min_h(0)
          .rounded(8)
          .border_1()
          .border_color(t.border)
          .bg(t.background)
          .overflow_hidden()
          .when(Boolean(this.artifactCode), (el) =>
            el.child(
              Editor.new(this.artifactCode)
                .font_family(font?.font_family || "JetBrains Mono")
                .text_size(font?.font_size || 12.5)
                .flex_1()
                .min_h(0),
            ),
          )
          .when(!this.artifactCode, (el) =>
            el.child(
              div()
                .p(12)
                .text_size(12)
                .text_color(t.dim)
                .child(this.artifactError || (this.artifactLoading ? "Loading artifact…" : "Select an artifact above to preview.")),
            ),
          ),
      );
  }

  renderChecksPane(t, job, cx) {
    const checks = Array.isArray(this.detail?.checks) ? this.detail.checks : [];
    return v_flex()
      .flex_1()
      .min_h(0)
      .overflow_y_scrollbar()
      .p(12)
      .gap(8)
      .when(!checks.length, (empty) =>
        empty.child(div().text_size(12).text_color(t.dim).child("No manual checks registered on this job.")),
      )
      .children(
        checks.map((c) =>
          v_flex()
            .p(10)
            .gap(4)
            .rounded(8)
            .border_1()
            .border_color(t.border)
            .bg(t.surface)
            .child(
              h_flex()
                .items_center()
                .gap(8)
                .child(div().font_semibold().text_size(12).text_color(t.foreground).child(c.ac))
                .child(
                  div()
                    .text_size(11)
                    .text_color(c.status === "verified" ? (t.done ?? t.ansi2) : (t.blocked ?? t.accent))
                    .child(c.status),
                )
                .child(div().flex_1())
                .when(c.status !== "verified", (btn) =>
                  btn.child(
                    this.actionButton(t, `fk-verify-${c.ac}`, "✓ Verify", (_e, cx) =>
                      this.verifyCheck(job, c.ac, cx),
                    ),
                  ),
                ),
            )
            .child(div().text_size(12).text_color(t.muted).child(c.text || ""))
            .when(Boolean(c.how), (el) => el.child(div().text_size(11).text_color(t.dim).child(`How: ${c.how}`))),
        ),
      );
  }

  renderDetail(t, job, resolved, liveAgents, cx) {
    if (!job) {
      return v_flex()
        .flex_1()
        .items_center()
        .justify_center()
        .p(20)
        .child(div().text_size(12.5).text_color(t.dim).child("Select a job to inspect or control its agent."));
    }

    const openChecks = job.open_checks ?? 0;

    return v_flex()
      .flex_1()
      .size_full()
      .min_h(0)
      .min_w(0)
      .bg(t.background)
      .child(
        v_flex()
          .flex_none()
          .p(12)
          .gap(6)
          .border_b(1)
          .border_color(t.border)
          .bg(t.surface)
          .child(
            h_flex()
              .items_center()
              .gap(8)
              .child(div().font_semibold().text_size(13.5).text_color(t.foreground).truncate().child(`${job.project} / ${job.id}`))
              .child(
                div()
                  .px(6)
                  .py(2)
                  .rounded(5)
                  .text_size(11)
                  .bg(t.background)
                  .text_color(stageColor(t, job.stage))
                  .child(job.stage),
              )
              .child(div().flex_1())
              .when(Boolean(job.tracker?.url), (el) =>
                el.child(
                  this.actionButton(
                    t,
                    "fk-open-tracker",
                    job.tracker?.provider === "clickup"
                      ? "↗ ClickUp"
                      : job.tracker?.provider === "monday"
                        ? "↗ Monday"
                        : `↗ ${job.tracker?.provider || "Ticket"}`,
                    (_e, cx) => this.openExternalUrl(job.tracker.url, cx),
                  ),
                ),
              )
              .when(
                Boolean(this.projects.find((p) => p.slug === job.project)?.tracker_enabled),
                (el) =>
                  el.child(
                    this.actionButton(t, "fk-sync-tracker", "↻ Tracker", (_e, cx) => this.syncTracker(job, cx)),
                  ),
              )
              .when(Boolean(job.pr), (el) =>
                el.child(this.actionButton(t, "fk-open-pr", "↗ PR", (_e, cx) => this.openExternalUrl(job.pr, cx))),
              ),
          )
          .child(div().text_size(12).text_color(t.muted).truncate().child(job.title || ""))
          .child(
            h_flex()
              .gap(10)
              .text_size(11)
              .text_color(t.dim)
              .child(div().child(`branch: ${job.branch || "-"}`))
              .child(div().child(`verify: ${job.verify_status || "-"}`))
              .child(div().child(`decision: ${job.decision || "-"}`)),
          )
          .child(
            h_flex()
              .pt(4)
              .gap(6)
              .child(
                this.pill(t, "fk-tab-agent", "Agent Control", this.rightTab === "agent", (_e, cx) => {
                  this.rightTab = "agent";
                  cx.notify();
                }),
              )
              .child(
                this.pill(t, "fk-tab-artifact", "Artifacts", this.rightTab === "artifact", (_e, cx) => {
                  this.rightTab = "artifact";
                  cx.notify();
                  cx.spawn(async (cx) => {
                    await this.loadSelectedDetail();
                    cx.notify();
                  });
                }),
              )
              .child(
                this.pill(
                  t,
                  "fk-tab-checks",
                  openChecks ? `Checks (${openChecks})` : "Checks",
                  this.rightTab === "checks",
                  (_e, cx) => {
                    this.rightTab = "checks";
                    cx.notify();
                  },
                ),
              ),
          ),
      )
      .when(this.rightTab === "agent", (el) => el.child(this.renderAgentPane(t, job, resolved, liveAgents, cx)))
      .when(this.rightTab === "artifact", (el) => el.child(this.renderArtifactPane(t, job, cx)))
      .when(this.rightTab === "checks", (el) => el.child(this.renderChecksPane(t, job, cx)));
  }

  render(cx) {
    const t = theme();
    const liveAgents = agents();
    const livePanes = panes();
    const visibleJobs = this.filteredJobs();
    const selectedJob = visibleJobs.find((j) => jobKeyOf(j) === this.selectedKey) ?? visibleJobs[0] ?? null;
    const selectedResolved = this.resolveLiveAgent(selectedJob, liveAgents, livePanes);
    const stacked = (this.size?.width ?? 900) < 620;

    return v_flex()
      .id("factory-kit-root")
      .track_focus(this.handle)
      .on_size_change((size, cx) => {
        if (Math.abs((this.size?.width ?? 0) - size.width) > 12) {
          this.size = size;
          cx.notify();
        }
      })
      .on_key_down((e, cx) => {
        if (e.key === "escape") {
          const overlayId = props()?.overlay;
          if (overlayId) closeOverlay(overlayId);
          return;
        }
        if (e.key === "down" || e.key === "j") {
          const idx = visibleJobs.findIndex((j) => jobKeyOf(j) === this.selectedKey);
          const next = visibleJobs[Math.min(visibleJobs.length - 1, Math.max(0, idx + 1))];
          if (next) this.selectJob(next, cx);
          return;
        }
        if (e.key === "up" || e.key === "k") {
          const idx = visibleJobs.findIndex((j) => jobKeyOf(j) === this.selectedKey);
          const prev = visibleJobs[Math.max(0, idx - 1)];
          if (prev) this.selectJob(prev, cx);
          return;
        }
        if (e.key === "r") {
          this.refresh(cx);
        }
      })
      .size_full()
      .min_h(0)
      .min_w(0)
      .overflow_hidden()
      .bg(t.background)
      .text_color(t.foreground)
      .text_size(12.5)
      .child(this.renderHeader(t, cx))
      .child(this.renderFilterBar(t, cx))
      .when(Boolean(this.daemonError), (el) =>
        el.child(
          h_flex()
            .flex_none()
            .px(14)
            .py(8)
            .gap(8)
            .items_center()
            .bg(t.surface)
            .border_b(1)
            .border_color(t.border)
            .child(div().flex_1().text_size(11.5).text_color(t.blocked ?? t.ansi1).child(this.daemonError))
            .child(
              this.actionButton(t, "fk-start-hint", "Retry", (_e, cx) => this.refresh(cx)),
            ),
        ),
      )
      .child(
        (stacked ? v_flex() : h_flex().items_stretch())
          .flex_1()
          .size_full()
          .min_h(0)
          .min_w(0)
          .child(
            v_flex()
              .id("fk-jobs-list")
              .when(!stacked, (el) => el.w(320).h_full().flex_none().border_r(1).border_color(t.border))
              .when(stacked, (el) => el.h(220).w_full().flex_none().border_b(1).border_color(t.border))
              .min_h(0)
              .overflow_y_scrollbar()
              .p(10)
              .gap(7)
              .bg(t.chrome)
              .when(!visibleJobs.length, (empty) =>
                empty.child(
                  div()
                    .p(12)
                    .text_size(12)
                    .text_color(t.dim)
                    .child(
                      this.loading
                        ? "Loading jobs…"
                        : this.showClosed
                          ? "No jobs found."
                          : "No active jobs. Click 'Active only' to view closed jobs.",
                    ),
                ),
              )
              .children(
                visibleJobs.map((job) =>
                  this.renderJobRow(
                    t,
                    job,
                    selectedJob && jobKeyOf(job) === jobKeyOf(selectedJob),
                    this.resolveLiveAgent(job, liveAgents, livePanes),
                    this.queueBadgeFor(job),
                    cx,
                  ),
                ),
              ),
          )
          .child(this.renderDetail(t, selectedJob, selectedResolved, liveAgents, cx)),
      );
  }
}
