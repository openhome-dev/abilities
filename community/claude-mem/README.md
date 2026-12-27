# Claude-Mem

![Community](https://img.shields.io/badge/OpenHome-Community-orange?style=flat-square)
![Author](https://img.shields.io/badge/Author-@ajsai47-lightgrey?style=flat-square)

## What It Does
Connects your OpenHome personality to [Claude-Mem](https://github.com/thedotmack/claude-mem) (`Apache-2.0`, 124k+ GitHub stars) via its `:37777` worker API so you can recall project-isolated memories across sessions and optionally inject concise ambient context (`claude_mem_context.md`) during conversations.

Disabled by default (`claude_mem_enabled` must be explicitly enabled) and read-only by default (`claude_mem_allow_save` defaults to disabled).

## Suggested Trigger Words
- "claude mem status" / "memory status"
- "what do you remember about ..." / "recall ..."
- "remember that ..." *(only when `claude_mem_allow_save` is enabled)*

## Setup
1. Run Claude-Mem locally (`npx claude-mem install`, worker at `http://127.0.0.1:37777`) or expose an HTTPS worker endpoint for cloud-hosted OpenHome execution.
2. In OpenHome **Settings -> API Keys**, configure:

| Key | Required | Default | Purpose |
|---|---|---|---|
| `claude_mem_enabled` | Yes | `false` | Set `"true"` to opt in; zero requests when unset |
| `claude_mem_project` | Yes | none | Required project ID; fails closed when empty |
| `claude_mem_worker_url` | No | `http://127.0.0.1:37777` | Loopback-only unless `claude_mem_allow_remote` is `"true"` over `https://` |
| `claude_mem_token` | No | none | Optional bearer / `X-Claude-Mem-Token` (never sent to `/api/health`) |
| `claude_mem_allow_save` | No | `false` | Set `"true"` to allow `POST /api/memory/save` |
| `claude_mem_allow_remote` | No | `false` | Set `"true"` to allow non-loopback `https://` worker URLs |

### Pinned MCP Transports (Optional)
- **Local stdio MCP:** `npx -y claude-mem@17.18.1 mcp` (Node `^20.19.0 || >=22.12.0` + Bun `>=1.2.16`; zero API key for local SQLite/FTS5 reads; one-time `npx claude-mem install`).
- **Hosted Streamable-HTTP MCP:** `https://cmem.ai/api/mcp` (OAuth 2.1 PKCE + RFC 7591 DCR at `https://cmem.ai/oauth/register`).

## How It Works
- **`main.py` (`ClaudeMemCapability`):** Handles voice queries for status, progressive-disclosure recall (`/api/context/semantic` for `>=20`-char queries with `/api/search?format=json` fallback, `/api/observations/batch` with `countAccess: false`), and opt-in saving.
- **`background.py` (`ClaudeMemBackground`):** Clears stale `claude_mem_context.md` on startup, refreshes concise recalled facts (`<=180` words) via delete-then-write, and scrubs `<private>` tags and secrets before any opted-in write.

## Example Conversation
> **User:** "Claude mem status"
> **AI:** "Claude-Mem is connected and ready."
>
> **User:** "What do you remember about the deployment checklist?"
> **AI:** "Deployment checklist requires running migrations before restarting workers."

## Security & Isolation Notes
- Uses pure Python stdlib `urllib.request` with `ProxyHandler({})`, disabled HTTP redirects, `1 MiB` response read caps, and `User-Agent: claude-mem-openhome-abilities/0.1.0`.
- Scrubs nested/quoted `<private>` tags in linear time and redacts Bearer/API-key/PEM secrets before any write; refuses truncated scans locally before network I/O.
