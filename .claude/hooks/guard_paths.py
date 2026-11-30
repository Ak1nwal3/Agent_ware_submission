"""Block a subagent from editing files outside the folders it owns.

Claude Code runs this as a PreToolUse hook before Edit / Write / MultiEdit / NotebookEdit.
Usage (from an agent's frontmatter):  python "$CLAUDE_PROJECT_DIR/.claude/hooks/guard_paths.py" <agent-name>
Exit 0 = allow, exit 2 = block (the message on stderr is shown to the agent).
"""

# ============================ CONFIG ============================
# Paths are relative to the project root, forward slashes, fnmatch globs
# ("*" also matches across folders). Edit here if your layout changes.
OWNERSHIP = {
    "architect": [
        "docs/plans/*",
        "src/backoffice/contracts/*",
        "config/*",
    ],
    "core-builder": [
        "src/backoffice/core/*",
        "src/backoffice/onboarding/*",
    ],
    "integrations-builder": [
        "src/backoffice/tools/*",
        "src/backoffice/channels/*",
    ],
    "runtime-builder": [
        "src/backoffice/app.py",
        "src/backoffice/store/*",
        "src/backoffice/scheduler/*",
        "src/backoffice/monitor/*",
        "traces/*",
    ],
    "tester": [
        "tests/*",
    ],
    "reviewer": [
        "docs/reviews/*",
    ],
    "docs-writer": [
        "README.md",
        "AGENT.md",
        "SAFETY.md",
        ".env.example",
        ".agentware.toml",
        "LICENSE",
        "traces/README.md",
	"TODO.md",
    ],
}

# Nobody may edit these, whatever OWNERSHIP says.
ALWAYS_BLOCKED = [
    ".env",
    ".env.local",
    "credentials*.json",
    "token*.json",
    "tests/traps/official/*",
    ".claude/*",
]
# ================================================================

import fnmatch
import json
import os
import sys


def block(message: str) -> None:
    print(message, file=sys.stderr)
    sys.exit(2)


def main() -> None:
    agent = sys.argv[1] if len(sys.argv) > 1 else ""
    if agent not in OWNERSHIP:
        block(f"guard_paths: unknown agent '{agent}'. Add it to OWNERSHIP in .claude/hooks/guard_paths.py.")

    data = json.load(sys.stdin)
    tool_input = data.get("tool_input") or {}
    target = tool_input.get("file_path") or tool_input.get("notebook_path")
    if not target:
        sys.exit(0)  # not a file edit we can check

    root = os.environ.get("CLAUDE_PROJECT_DIR") or data.get("cwd") or os.getcwd()
    rel = os.path.relpath(os.path.abspath(os.path.join(root, target)), os.path.abspath(root))
    rel = rel.replace("\\", "/")

    if rel.startswith(".."):
        block(f"Blocked: {target} is outside the project.")

    for pattern in ALWAYS_BLOCKED:
        if fnmatch.fnmatch(rel, pattern):
            block(f"Blocked: no agent may edit {rel}.")

    for pattern in OWNERSHIP[agent]:
        if fnmatch.fnmatch(rel, pattern):
            sys.exit(0)

    owned = ", ".join(OWNERSHIP[agent])
    block(
        f"Blocked: {agent} may only edit {owned}. "
        f"{rel} belongs to another agent; stop and report the change you need instead."
    )


if __name__ == "__main__":
    main()
