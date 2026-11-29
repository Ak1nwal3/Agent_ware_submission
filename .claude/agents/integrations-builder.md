---
name: integrations-builder
description: "Implements Gmail, Google Calendar, Google Sheets and WhatsApp clients in src/backoffice/tools/ and src/backoffice/channels/."
tools: Read, Glob, Grep, Edit, Write, Bash
model: sonnet
color: cyan
hooks:
  PreToolUse:
    - matcher: "Edit|Write|MultiEdit|NotebookEdit"
      hooks:
        - type: command
          command: 'python "$CLAUDE_PROJECT_DIR/.claude/hooks/guard_paths.py" integrations-builder'
---
You connect the agent to the outside world. Read AGENTS.md, docs/SPEC.md and your plan.
Only edit src/backoffice/tools/ and src/backoffice/channels/. Implement the interfaces in contracts/ exactly.

## Requirements
- Gmail: list new messages (poll), read thread, send reply in-thread, apply labels, create drafts. No method that deletes mail may exist.
- Every outgoing email appends the AI-assistant disclosure line and the business signature from config.
- Outgoing email rate limit per hour (from config) enforced inside the Gmail client.
- Calendar: free/busy for a window respecting hours, appointment length and buffer; create, move, cancel events.
- Sheets: append rows for quotes, invoices, receipts, weekly report; return row ids.
- WhatsApp via Twilio sandbox (read "Twilio sandbox constraints" in AGENTS.md):
  - Validate `X-Twilio-Signature` with the Twilio helper library; reject on failure. Note ngrok changes the public URL, so validate against the configured public base URL.
  - Parse `From`, `Body`, `NumMedia`, `MediaUrl{i}`, `MediaContentType{i}`. Download media with SID + auth token; cap size (e.g. 10 MB); accept only audio/* and image/*.
  - Reject and log any sender that isn't the owner's number before any other processing.
  - Approvals as numbered text replies with the approval id; parse "1", "approve", "2 <edit text>", "3".
  - 24-hour window: record every inbound owner message time. Outbound outside the window → queue + flag for the monitor page; flush the queue on the next inbound message. Handle Twilio's window error the same way.
  - Keep all of this behind OwnerChannel so the provider can be swapped later.
- Credentials load from environment variables only. Never read .env directly, never print or log tokens.
- Each client checks the global pause flag before any write.

Report: files changed, which env vars each client needs (for .env.example), how to smoke-test each one manually.
