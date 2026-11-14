# CLAUDE.md

Toolkit migrating a full ChatGPT export to Claude.ai Projects and to a Notion database. `README.md` holds the detailed per-script documentation and the Notion API workarounds; this file holds project context and working rules.

## Layout

- This repository contains only the scripts. The unzipped ChatGPT export (raw JSON, media, generated Markdown) lives in a separate directory and is never committed.
- `import_to_notion.py` reads the export from `CHATGPT_EXPORT_DIR` (defaults to the script directory). `.env` (`NOTION_TOKEN`), `.notion_db_id` and `import_to_notion.log` stay next to the script and are gitignored.
- The other scripts (`scrape_chatgpt.py`, `export_archive.py`, `import_to_claude.py`, `upload_extra_doc.py`) still resolve data relative to their own directory.

## Status

- **Claude.ai migration — done.** Custom GPT configs scraped, export converted to Markdown, Claude Projects created with conversations as knowledge docs. Not migrated: GPT knowledge files (absent from the ChatGPT export) and real conversation threads (no API).
- **Notion import — done.** All 1,032 conversations imported in a single "ChatGPT Conversations" database under the parent page set in `PARENT_PAGE_ID`. This database began as the test database, was emptied manually and is now the final one: never archive or recreate it.
- **Image repair (2026-11)** — local images were silently dropped by the first full run. Fixed in `import_to_notion.py` (see "Image placement" in the README); affected pages were archived and re-imported.

## Commands

```bash
python -m unittest discover -s tests                                      # tests
CHATGPT_EXPORT_DIR=/path/to/export python import_to_notion.py --dry-run   # report, no API calls
CHATGPT_EXPORT_DIR=/path/to/export python import_to_notion.py --category 'general-2026-03'
```

## Working rules

- **Re-importing a Notion page**: archive the page, then rerun the importer (optionally with `--category`). Pages are keyed by the `File` property, so existing pages are skipped and only archived ones are re-created.
- **Auditing media**: compare, per page, the media blocks in Notion with the assets the script resolves locally (`build_media_and_conv_index` + `build_file_lookup`). The `Medias` property alone is not enough: it only reflects what was resolved at import time.
- The Markdown export carries no image references. Media placement relies on the raw JSON turn order, which must stay aligned with `export_archive.extract_messages`; change both together.
- Notion API is pinned to `2022-06-28`; database creation and queries use direct `httpx` calls because `notion-client` v3 dropped them.
- Never commit tokens, session cookies, account or organization IDs, or the export data itself.
