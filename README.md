# factory-kit

Shared control plane, stack-aware initializer, Claude Code guardrail hook/agents, and multi-project SQLite (PostgreSQL-ready) dashboard for the local software factory.

## Quick start

```bash
# Clone, build dashboard, and install globally in editable mode
git clone https://github.com/quynhlv/factory-kit.git
cd factory-kit
cd web && npm ci && npm run build && cd ..
uv tool install -e . --python 3.12

# Link shared Claude Code agents, skill, and PreToolUse hook into ~/.claude/
factory-kit install

# Or install as a global Antigravity plugin (~/.gemini/config/plugins/factory-kit/)
factory-kit install --target antigravity

# Or install both Claude Code and Antigravity runtimes
factory-kit install --target all

# Register an existing factory repo without modifying it
factory-kit register /path/to/repo --slug my-repo --name "My Repo"

# Or initialize factory/ files in a new repo (auto-detects stack, forge, base branch)
cd /path/to/new-repo
factory-kit init

# Launch the shared multi-project dashboard
factory-kit serve

# Or install as an always-on macOS launchd background daemon (http://127.0.0.1:8787)
factory-kit daemon install
factory-kit open

# Optional: print Herdr sidebar config snippet ($factory_job / $factory_stage)
factory-kit herdr snippet
```

## Architecture

- [Always-On Daemon, Herdr Bridge, and Global Verify Queue](docs/architecture-daemon-herdr-bridge.md)

