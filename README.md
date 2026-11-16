# ChatGPT Archive Migration Toolkit

Tools to migrate a full ChatGPT export into Claude.ai (as Projects) and Notion (as a browsable database).

The pipeline has four stages:

1. **Scrape** custom GPT configurations from ChatGPT (instructions, tools, prompt starters)
2. **Export** the raw archive to organized Markdown
3. **Import to Claude.ai** as Projects with knowledge files
4. **Import to Notion** as a database with full content + media

All scripts use Playwright in headed mode + session cookies to bypass Cloudflare on chatgpt.com / claude.ai. Notion uses the official API.

---

## Prerequisites

```bash
pip install playwright notion-client httpx python-dotenv
python -m playwright install chromium
```

The scripts read the unzipped ChatGPT export from the scripts' own directory by default. To keep the toolkit separate from the data, set `CHATGPT_EXPORT_DIR` to the export directory (supported by `import_to_notion.py`):

```bash
CHATGPT_EXPORT_DIR=/path/to/chatgpt-export python import_to_notion.py --dry-run
```

The export directory contains:
- `conversations-*.json` (raw conversation exports)
- `export/conversations/` (Markdown produced by `export_archive.py`)
- `dalle-generations/`, `user-*/`, `6*-*/audio/` (media)
- `chat.html`, `user.json`, etc.

`.env`, `.notion_db_id` and `import_to_notion.log` always live next to the script.

---

## Stage 1 — Scrape ChatGPT (`scrape_chatgpt.py`)

Fetches GPT configurations (names, instructions, tools, prompt starters) directly from your ChatGPT account using internal API endpoints. The standard ChatGPT export does **not** include GPT system prompts — this script recovers them.

### How it works
- Headed Playwright + session cookies bypass Cloudflare
- Intercepts the access token from `/api/auth/session`
- Calls `/backend-api/gizmos/{id}` for each GPT used in your conversation history

### Setup
Get session cookies from your browser (DevTools → Application → Cookies → `chatgpt.com`):

```bash
export SESSION_TOKEN_0='...'   # __Secure-next-auth.session-token.0
export SESSION_TOKEN_1='...'   # __Secure-next-auth.session-token.1
python scrape_chatgpt.py
```

Output: `scraped/gizmo_g-*.json` — one file per custom GPT.

---

## Stage 2 — Export to Markdown (`export_archive.py`)

Converts the raw ChatGPT JSON archive into organized Markdown files.

```bash
python export_archive.py
```

### Output: `export/`

```
export/
├── INDEX.md                          # Browsable index
├── gpts/                             # One .md per GPT (name, instructions, tools)
│   ├── smallable-daily-tech.md
│   └── ...
└── conversations/
    ├── gpt-smallable-daily-tech/     # Conversations grouped by GPT (26 folders)
    │   └── 20240418-daily-tech.md
    └── general-2024-01/              # Standalone conversations by month
        └── 20240115-my-conversation.md
```

Each conversation file contains the full message history with timestamps, model used, and source GPT (if any).

---

## Stage 3 — Import to Claude.ai (`import_to_claude.py`)

Creates one Claude Project per ChatGPT custom GPT and uploads conversation history as project knowledge.

### How it works
- Headed Playwright + Claude session cookie
- Calls claude.ai's internal API (`/api/organizations/{org}/projects`)
- Creates project, sets instructions (from scraped GPT config), uploads each conversation as a knowledge doc
- Idempotent: skips projects that already exist, skips docs already uploaded

### Setup
Get the `sessionKey` cookie from `claude.ai` (DevTools → Application → Cookies, value starts with `sk-ant-sid01-...`):

```bash
export CLAUDE_SESSION_KEY='sk-ant-sid01-...'
python import_to_claude.py [--dry-run] [--cleanup]
```

### Filters
- Skips trivial GPTs (DALL-E, Canva, Code Copilot, etc. — see `SKIP_GPTS` in script)
- Skips GPTs with fewer than `MIN_CONVOS` (default: 2) conversations

### Known API endpoints
| Action | Endpoint |
|---|---|
| List projects | `GET /api/organizations/{org}/projects?include_harmony_projects=true` |
| Create project | `POST /api/organizations/{org}/projects` `{name, description, is_private}` |
| Set instructions | `PUT /api/organizations/{org}/projects/{id}` `{prompt_template}` |
| Upload doc | `POST /api/organizations/{org}/projects/{id}/docs` `{file_name, content}` |

### Limitations
- Conversations are uploaded as **knowledge documents**, not as actual Claude conversation threads (no API exists for that)
- GPT knowledge files (CSVs, PDFs originally uploaded to ChatGPT GPTs) are **not in the ChatGPT export** — must be re-uploaded manually if needed

### Companion script: `upload_extra_doc.py`
Manually upload a single file to a Claude project. Useful for retroactively adding files that weren't part of the initial import.

It needs the organization ID in addition to the session key. Find it in DevTools → Network on claude.ai: it is the UUID in any `/api/organizations/{org}/...` request.

```bash
export CLAUDE_SESSION_KEY='sk-ant-sid01-...'
export CLAUDE_ORG_ID='<organization-uuid>'
python upload_extra_doc.py "<project name>" path/to/file.md
```

---

## Stage 4 — Import to Notion (`import_to_notion.py`)

Creates a Notion database with one page per conversation, including DALL-E images, audio recordings, and user-uploaded files inserted inline.

### What it does

`import_to_notion.py` reads the Markdown files exported from ChatGPT (in `export/conversations/`) and creates one Notion page per conversation inside a "ChatGPT Conversations" database.

Each page contains:
- **Properties**: Title, Date, Model, GPT name, Category (folder), Message count, Medias (multi-select: audio/image/video), source File path
- **Content**: Full conversation rendered as Notion blocks with callout-based formatting:
  - User messages in blue callouts with a user icon
  - Assistant messages in grey callouts with a robot icon
- **Media**: DALL-E and image-generator outputs, audio recordings, and user-uploaded files inserted inline at their original position in the conversation

### Markdown to Notion conversion

The script converts Markdown syntax to native Notion blocks: headings, code blocks (with language detection), bullet/numbered lists, tables, blockquotes, inline formatting (bold, italic, code, links), images, and dividers.

### Prerequisites

A Notion integration token with read + insert + update permissions, connected to the target parent page. Store it in a `.env` file at the project root:

```
NOTION_TOKEN=ntn_...
```

### Usage

```bash
python import_to_notion.py [options]
```

| Flag | Description |
|---|---|
| `--dry-run` | Parse and report what would be imported, no API calls |
| `--limit N` | Import only the first N conversations |
| `--category PATTERN` | Filter by folder name (glob, e.g. `general-2024-*` or `gpt-smallable*`) |
| `--skip-media` | Import text only, skip file uploads |

### Idempotency

Safe to run multiple times. Uses the `File` property (relative path like `general-2024-01/20240115-my-conversation.md`) as a unique key. Existing pages are skipped on re-run.

If a page is created but block append fails, the page is automatically archived (rolled back) to prevent orphan empty pages. The next run re-creates it.

The database ID is cached in `.notion_db_id` after the first run. Delete this file to point to a different database.

### Logging

All output is written to both stdout and `import_to_notion.log` (file in the project root). Each line is prefixed with a `YYYY-MM-DD HH:MM:SS` timestamp. WAF-filtered blocks (see below) emit a dedicated `WAF_FILTERED | page=<url> | type=<block_type> | content=<text>` line so the original content can be pasted manually into the page afterwards.

### Clean DB and full re-import

1. Archive the existing database in Notion (open the DB page, `...` → Delete)
2. `rm .notion_db_id`
3. `python import_to_notion.py`

Estimated runtime for ~1,032 conversations: 30-35 minutes (~4,000-5,000 API calls at 0.35s rate limit).

### Configuration

| Constant | Value | Description |
|---|---|---|
| `PARENT_PAGE_ID` | `32f1b418-...` | Notion page where the database is created |
| `NOTION_API_VERSION` | `2022-06-28` | Pinned API version (SDK v3 compatibility) |
| `MAX_BLOCKS_PER_APPEND` | 100 | Notion API limit per append call |
| `RATE_LIMIT_DELAY` | 0.35s | Delay between API calls |

### Media linking

| Source | Pattern | Resolves to |
|---|---|---|
| DALL-E | `file-service://file-{ID}` | `dalle-generations/file-{ID}-*.webp` |
| User uploads | `sediment://file_{HASH}` | `file_{HASH}-*` in root |
| Audio | `audio_asset_pointer: sediment://file_{HASH}` | `{conv_id}/audio/file_{HASH}-*.wav` |
| Image generator (post-DALL-E) | `sediment://file_{HASH}` | `user-*/file_{HASH}-*.png` |
| PDF page previews | `sediment://HASH#file_{ID}#p_N.jpg` | `HASH#file_{ID}#p_N.jpg-p_N.jpg` in root |

Charts displayed by the code interpreter are referenced in `metadata.aggregate_result.messages[].image_url` (`file-service://file-{ID}`, stored in `dalle-generations/`) instead of the message content; they are indexed too.

Files written by the code interpreter to its sandbox and offered as `sandbox:/mnt/data/...` download links are **not** part of the ChatGPT export and cannot be imported: the link text is struck through and followed by a red note `(fichier non inclus dans l'export ChatGPT : <file>)`.

Some pointers have no matching file in the ChatGPT export (e.g. PDF page previews never exported); they are counted in the dry-run report but cannot be imported.

### Oversized images

Notion rejects files above 5 MiB on this workspace's plan. Images above `MAX_UPLOAD_BYTES` are re-encoded to JPEG (transparency flattened on white, quality 90 → 70, then downscaled if still too large) in a temporary file before upload; the source file is left untouched.

### Image placement

The exported Markdown contains only message text, never image references. Images are therefore placed using the raw JSON:

1. `_markdown_turns` lists the visible messages exactly like `export_archive.extract_messages` does (same filter, same timestamp sort), so turn *N* is the *N*-th `## User` / `## Assistant` / `## System` heading of the Markdown file.
2. Each asset is anchored to a turn: its own message if visible (user upload), otherwise the nearest visible ancestor in the message tree (image generator tool output → the assistant request), falling back to the last visible message by timestamp.
3. `md_to_notion_blocks` inserts the image right after the content of that turn; an asset without a turn is appended at the end of the page, never dropped.

Audio keeps its text-snippet placement (the transcription text matches the message content).

### Tests

```bash
python -m unittest discover -s tests
```

### Notion API limits & workarounds

A naive markdown→Notion converter hits five undocumented or easy-to-miss limits when importing real-world conversations. The script handles each one:

#### 1. Callout children: max 100 blocks per callout

User and assistant messages are wrapped in callout blocks (blue/grey). Long messages can produce hundreds of nested blocks. Notion rejects callouts with more than 100 children.

**Workaround** (`wrap_in_callouts` in `import_to_notion.py`): when a message exceeds 100 child blocks, it is split into multiple consecutive callouts with the same icon/color and a `(cont.)` suffix on the title.

#### 2. Rich text content: max 2000 UTF-16 code units (not characters)

Notion's `rich_text[].text.content.length ≤ 2000` is measured in **UTF-16 code units** (JavaScript `String.length` semantics), not Python characters. Emojis and characters above U+FFFF count as 2 each. A segment of 1998 Python characters containing 3 emojis is 2001 UTF-16 units → rejected.

**Workaround** (`utf16_len`, `chunk_text`, `clamp_rich_text`): all chunking uses UTF-16 length. A safety pass `clamp_rich_text` is applied after `parse_inline()` on every paragraph, list item, quote, and table cell.

#### 3. Total blocks per request: max 1000 (counting nested children)

`PATCH /blocks/{id}/children` rejects requests with more than 1000 blocks total — and **nested children count toward the total**. Sending 100 callouts each with 100 children = 10,100 blocks in one request, even though only 100 top-level blocks are passed.

**Workaround** (`append_blocks`, `_append_flat`, `_block_weight`): chunking is weight-based — each callout/table counts as `1 + len(children)`. Callouts with children are sent as a "shell" first (empty children), then their children are appended directly to the new callout block ID via a second request. This keeps every request well under 1000 blocks.

#### 4. Total blocks per page: max 1000 (Notion-wide)

A page cannot exceed 1000 blocks in total. Long technical conversations exceed this.

**Workaround** (`truncate_blocks`, `count_blocks`): blocks are counted before sending. Pages over 1000 are truncated, with a final italic paragraph noting how many blocks were dropped.

#### 5. Cloudflare WAF (403 Forbidden) on shell-command content

Notion sits behind Cloudflare. Conversations containing SSH/Docker/iptables commands (e.g. `usermod -s /bin/false`, `authorized_keys`, `sshd_config`) trigger Cloudflare's WAF, which returns a **403 with HTML body** — not a Notion API error. The Notion SDK throws `UnknownHTTPResponseError` (not `APIResponseError`) in this case, so generic 4xx handlers miss it.

**Workaround** (`_send_with_403_fallback`): caught via the parent class `HTTPResponseError`. On 403, the batch is bisected to isolate the offending block, which is then replaced by a `[Content filtered by Cloudflare WAF]` placeholder. The original content is logged with the page URL to `import_to_notion.log` for manual paste.

### Other known limitations

- Notion API version pinned to `2022-06-28` because `notion-client` v3 SDK changed DB creation/query behavior. DB creation and queries use direct `httpx` calls.
- Code blocks with unsupported languages (vcf, plaintext, vcs) are normalized to "plain text".
- Non-HTTP URLs (sandbox:, relative paths) in Markdown links are rendered as plain text.
- Files without extensions use magic byte detection for MIME type.
- macOS returns `audio/x-wav` for WAV files, auto-corrected to `audio/wav`.
- 403 from Cloudflare is **not** retried (deterministic for the same payload). 429 and 5xx are retried with exponential backoff. `httpx.TimeoutException` is also retried.

---

## Reference: Cloudflare-bypass scraping pattern

The `scrape_chatgpt.py` and `import_to_claude.py` scripts use the same proven pattern:

1. **Headed Playwright** (`headless=False`) — headless mode is detected by Cloudflare even with stealth flags
2. **Session cookies** set via `context.add_cookies()` before navigation
3. **Anti-detection**: `--disable-blink-features=AutomationControlled` + override `navigator.webdriver`
4. **Network interception** (`page.on("response", ...)`) to capture access tokens
5. **API calls via `page.evaluate("fetch(...)")`** to stay within the Cloudflare-cleared session

Reusable for any Cloudflare-protected site where the user has valid session cookies.
