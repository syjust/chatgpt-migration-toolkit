import copy
import json
import logging
import os
import re
import sys
import time
import bisect
import tempfile
import glob
import mimetypes
from datetime import datetime
from fnmatch import fnmatch
import httpx
from dotenv import load_dotenv
from notion_client import Client, APIResponseError
from notion_client.errors import HTTPResponseError

NOTION_API_VERSION = "2022-06-28"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

logger = logging.getLogger("import")
logger.setLevel(logging.INFO)
_fmt = logging.Formatter("%(asctime)s — %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
_fh = logging.FileHandler(os.path.join(BASE_DIR, "import_to_notion.log"), encoding="utf-8")
_fh.setFormatter(_fmt)
logger.addHandler(_fh)
_sh = logging.StreamHandler(sys.stdout)
_sh.setFormatter(_fmt)
logger.addHandler(_sh)
load_dotenv(os.path.join(BASE_DIR, ".env"))

DATA_DIR = os.path.abspath(os.environ.get("CHATGPT_EXPORT_DIR", BASE_DIR))
EXPORT_DIR = os.path.join(DATA_DIR, "export")
CONVOS_DIR = os.path.join(EXPORT_DIR, "conversations")
DALLE_DIR = os.path.join(DATA_DIR, "dalle-generations")

NOTION_TOKEN = os.environ.get("NOTION_TOKEN", "")
PARENT_PAGE_ID = "32f1b418-8894-8096-a82f-de4b1835cbae"

MAX_RT_LEN = 2000
MAX_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_BLOCKS_PER_APPEND = 100
RATE_LIMIT_DELAY = 0.35

DRY_RUN = "--dry-run" in sys.argv
SKIP_MEDIA = "--skip-media" in sys.argv
LIMIT = None
CATEGORY = None

for i, arg in enumerate(sys.argv):
    if arg == "--limit" and i + 1 < len(sys.argv):
        LIMIT = int(sys.argv[i + 1])
    if arg == "--category" and i + 1 < len(sys.argv):
        CATEGORY = sys.argv[i + 1]


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------

def rate_limited(fn, *args, max_retries=5, **kwargs):
    for attempt in range(max_retries):
        time.sleep(RATE_LIMIT_DELAY)
        try:
            return fn(*args, **kwargs)
        except HTTPResponseError as e:
            if e.status == 403:
                raise
            elif e.status == 429:
                wait = min(2 ** attempt * 2, 60)
                logger.info(f"  Rate limited, waiting {wait}s...")
                time.sleep(wait)
            elif e.status >= 500:
                wait = 2 ** attempt
                logger.info(f"  API error {e.status}, retrying in {wait}s...")
                time.sleep(wait)
            else:
                raise
        except (httpx.TimeoutException, TimeoutError):
            wait = min(2 ** attempt * 5, 60)
            logger.info(f"  Timeout, retrying in {wait}s...")
            time.sleep(wait)
    raise Exception(f"Failed after {max_retries} retries")


# ---------------------------------------------------------------------------
# Media index: conv_id -> [{content_type, asset_pointer, text, role}]
# Also: conv_id -> {title, date_str, model, gizmo_name} for matching
# ---------------------------------------------------------------------------

def _walk_tree_ordered(mapping):
    children = {}
    root = None
    for nid, node in mapping.items():
        pid = node.get("parent")
        if pid:
            children.setdefault(pid, []).append(nid)
        else:
            root = nid

    ordered = []
    def walk(nid):
        ordered.append(nid)
        for child_id in children.get(nid, []):
            walk(child_id)

    if root:
        walk(root)
    return ordered


def _markdown_turns(mapping):
    """Mirror export_archive.extract_messages: each visible message is one '## Role' turn in the markdown."""
    visible = []
    for nid, node in mapping.items():
        msg = node.get("message")
        if not msg or msg.get("author", {}).get("role", "") not in ("user", "assistant", "system"):
            continue
        parts = msg.get("content", {}).get("parts", [])
        texts = [p if isinstance(p, str) else p.get("text") for p in parts
                 if isinstance(p, str) or (isinstance(p, dict) and p.get("text"))]
        if "\n".join(texts).strip():
            visible.append((msg.get("create_time") or 0, nid))
    visible.sort(key=lambda v: v[0])
    turn_of_message = {nid: i for i, (_, nid) in enumerate(visible)}
    return turn_of_message, [ts for ts, _ in visible]


def _python_chart_assets(msg):
    """Charts displayed by the code interpreter are referenced in metadata, not in content parts."""
    outputs = msg.get("metadata", {}).get("aggregate_result", {}).get("messages") or []
    return [
        {"content_type": "image_asset_pointer", "asset_pointer": out["image_url"]}
        for out in outputs
        if out.get("message_type") == "image" and out.get("image_url")
    ]


def _nearest_visible_ancestor_turn(mapping, nid, turn_of_message):
    while nid:
        if nid in turn_of_message:
            return turn_of_message[nid]
        nid = mapping.get(nid, {}).get("parent")
    return None


def _preceding_turn(turn_timestamps, ts):
    if ts is None:
        return None
    turn = bisect.bisect_right(turn_timestamps, ts) - 1
    return turn if turn >= 0 else None


def build_media_and_conv_index():
    media_index = {}
    conv_meta = {}
    gizmo_names = {}

    for scraped in glob.glob(os.path.join(DATA_DIR, "scraped", "gizmo_*.json")):
        data = json.load(open(scraped))
        g = data.get("gizmo", data)
        gid = g.get("id", "")
        name = g.get("display", {}).get("name", g.get("name", ""))
        if gid and name:
            gizmo_names[gid] = name

    for fname in sorted(glob.glob(os.path.join(DATA_DIR, "conversations-*.json"))):
        for c in json.load(open(fname)):
            cid = c["id"]
            title = c.get("title", "Untitled")
            ct = c.get("create_time")
            date_str = datetime.fromtimestamp(ct).strftime("%Y-%m-%d %H:%M") if ct else None
            model = c.get("default_model_slug")
            gizmo_id = c.get("gizmo_id")
            gname = gizmo_names.get(gizmo_id) if gizmo_id else None

            conv_meta[cid] = {
                "title": title,
                "date_str": date_str,
                "model": model,
                "gizmo_name": gname,
            }

            mapping = c.get("mapping", {})
            turn_of_message, turn_timestamps = _markdown_turns(mapping)
            for nid in _walk_tree_ordered(mapping):
                msg = mapping[nid].get("message")
                if not msg:
                    continue
                role = msg.get("author", {}).get("role", "")
                parts = msg.get("content", {}).get("parts", [])
                text = ""
                assets = []
                for p in parts:
                    if isinstance(p, dict):
                        if p.get("asset_pointer"):
                            assets.append(p)
                        t = p.get("text", "")
                        if t:
                            text = t
                    elif isinstance(p, str) and p.strip():
                        text = p
                assets.extend(_python_chart_assets(msg))
                if not assets:
                    continue
                turn = _nearest_visible_ancestor_turn(mapping, nid, turn_of_message)
                if turn is None:
                    turn = _preceding_turn(turn_timestamps, msg.get("create_time"))
                for asset in assets:
                    media_index.setdefault(cid, []).append({
                        "content_type": asset.get("content_type"),
                        "asset_pointer": asset["asset_pointer"],
                        "text": text,
                        "role": role,
                        "turn": turn,
                    })

    return media_index, conv_meta


def build_file_lookup():
    lookup = {}

    for f in glob.glob(os.path.join(DALLE_DIR, "*")):
        name = os.path.basename(f)
        m = re.match(r"(.+)-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", name)
        if m:
            file_id = m.group(1)
            lookup[f"file-service://{file_id}"] = f

    for f in glob.glob(os.path.join(DATA_DIR, "file_*")):
        if os.path.isfile(f):
            name = os.path.basename(f)
            m = re.match(r"(file_[0-9a-f]+)", name)
            if m:
                lookup[f"sediment://{m.group(1)}"] = f

    for f in glob.glob(os.path.join(DATA_DIR, "user-*", "file_*")):
        if os.path.isfile(f):
            m = re.match(r"(file_[0-9a-f]+)", os.path.basename(f))
            if m:
                lookup[f"sediment://{m.group(1)}"] = f

    for f in glob.glob(os.path.join(DATA_DIR, "file-*")):
        if os.path.isfile(f):
            name = os.path.basename(f)
            m = re.match(r"(file-[A-Za-z0-9]+)", name)
            if m:
                lookup[f"file-service://{m.group(1)}"] = f

    for f in glob.glob(os.path.join(DATA_DIR, "*#*")):
        if os.path.isfile(f):
            name = os.path.basename(f)
            hash_prefix = name.split("#")[0]
            lookup[f"sediment://{hash_prefix}"] = f
            full_pointer = re.sub(r"-[^-#]+$", "", name)
            lookup[f"sediment://{full_pointer}"] = f

    for d in glob.glob(os.path.join(DATA_DIR, "*/audio")):
        for f in glob.glob(os.path.join(d, "*.wav")):
            name = os.path.basename(f)
            m = re.match(r"(file_[0-9a-f]+)", name)
            if m:
                lookup[f"sediment://{m.group(1)}"] = f

    return lookup


def match_conv_to_md(conv_meta, md_files_by_key):
    conv_to_md = {}
    md_by_title_date = {}
    for key, path in md_files_by_key.items():
        text = open(path).read(500)
        title_m = re.match(r"^# (.+)", text)
        date_m = re.search(r"\*\*Date:\*\*\s+(\d{4}-\d{2}-\d{2} \d{2}:\d{2})", text)
        if title_m and date_m:
            t = title_m.group(1).strip()
            d = date_m.group(1).strip()
            md_by_title_date[(t, d)] = key

    for cid, meta in conv_meta.items():
        t = meta["title"]
        d = meta["date_str"]
        if (t, d) in md_by_title_date:
            conv_to_md[cid] = md_by_title_date[(t, d)]

    return conv_to_md


# ---------------------------------------------------------------------------
# Markdown parsing
# ---------------------------------------------------------------------------

def parse_metadata(text, category):
    title_m = re.match(r"^# (.+)", text)
    title = title_m.group(1).strip() if title_m else "Untitled"

    date_m = re.search(r"\*\*Date:\*\*\s+(\d{4}-\d{2}-\d{2} \d{2}:\d{2})", text)
    date_str = date_m.group(1) if date_m else None

    model_m = re.search(r"\*\*Model:\*\*\s+(.+?)(?:\s*$|\s{2})", text, re.MULTILINE)
    model = model_m.group(1).strip() if model_m else None

    gpt_m = re.search(r"\*\*GPT:\*\*\s+(.+?)(?:\s*$|\s{2})", text, re.MULTILINE)
    gpt = gpt_m.group(1).strip() if gpt_m else None

    msg_count = len(re.findall(r"^## (?:User|Assistant|System)\b", text, re.MULTILINE))

    return {
        "title": title,
        "date": date_str,
        "model": model,
        "gpt": gpt,
        "category": category,
        "messages": msg_count,
    }


def utf16_len(text):
    return len(text.encode("utf-16-le")) // 2


def _py_index_for_utf16_limit(text, limit):
    u16 = 0
    for i, ch in enumerate(text):
        u16 += 2 if ord(ch) > 0xFFFF else 1
        if u16 >= limit:
            return i
    return len(text)


def chunk_text(text, limit=MAX_RT_LEN):
    if utf16_len(text) <= limit:
        return [text]
    chunks = []
    while text:
        if utf16_len(text) <= limit:
            chunks.append(text)
            break
        max_idx = _py_index_for_utf16_limit(text, limit)
        cut = text.rfind("\n", 0, max_idx)
        if cut <= 0:
            cut = text.rfind(" ", 0, max_idx)
        if cut <= 0:
            cut = max_idx
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    return chunks


def rich_text(text):
    if not text:
        return []
    parts = []
    for chunk in chunk_text(text):
        parts.append({"type": "text", "text": {"content": chunk}})
    return parts


def parse_inline(text):
    if not text:
        return []
    segments = []
    pattern = re.compile(
        r"(\*\*\*(.+?)\*\*\*)"       # bold+italic
        r"|(\*\*(.+?)\*\*)"           # bold
        r"|(\*(.+?)\*)"               # italic
        r"|(```.+?```)"               # inline triple backtick (rare)
        r"|(`(.+?)`)"                 # inline code
        r"|(\[([^\]]+)\]\(([^)]+)\))" # link
        , re.DOTALL
    )
    pos = 0
    for m in pattern.finditer(text):
        if m.start() > pos:
            for chunk in chunk_text(text[pos:m.start()]):
                segments.append({"type": "text", "text": {"content": chunk}})

        if m.group(2):  # bold+italic
            for chunk in chunk_text(m.group(2)):
                segments.append({"type": "text", "text": {"content": chunk}, "annotations": {"bold": True, "italic": True}})
        elif m.group(4):  # bold
            for chunk in chunk_text(m.group(4)):
                segments.append({"type": "text", "text": {"content": chunk}, "annotations": {"bold": True}})
        elif m.group(6):  # italic
            for chunk in chunk_text(m.group(6)):
                segments.append({"type": "text", "text": {"content": chunk}, "annotations": {"italic": True}})
        elif m.group(9):  # inline code
            for chunk in chunk_text(m.group(9)):
                segments.append({"type": "text", "text": {"content": chunk}, "annotations": {"code": True}})
        elif m.group(11):  # link
            link_text = m.group(11)
            link_url = m.group(12)
            if link_url.startswith("sandbox:"):
                segments.append({"type": "text", "text": {"content": m.group(10)}})
            elif link_url.startswith(("http://", "https://")):
                for chunk in chunk_text(link_text):
                    segments.append({"type": "text", "text": {"content": chunk, "link": {"url": link_url}}})
            else:
                for chunk in chunk_text(link_text):
                    segments.append({"type": "text", "text": {"content": chunk}})
        else:  # fallback
            for chunk in chunk_text(m.group(0)):
                segments.append({"type": "text", "text": {"content": chunk}})

        pos = m.end()

    if pos < len(text):
        for chunk in chunk_text(text[pos:]):
            segments.append({"type": "text", "text": {"content": chunk}})

    segments = _mark_unexported_sandbox_files(segments)
    return segments if segments else [{"type": "text", "text": {"content": " "}}]


SANDBOX_REFERENCE = re.compile(r"\[([^\]]+)\]\((sandbox:[^)\s]+)\)|(sandbox:/mnt/data/[^\s)\]]+)")


def _mark_unexported_sandbox_files(segments):
    """Code-interpreter sandbox files are never part of the ChatGPT export: say so instead of showing a dead link."""
    marked = []
    for seg in segments:
        content = seg["text"]["content"]
        annotations = seg.get("annotations", {})
        pos = 0
        for m in SANDBOX_REFERENCE.finditer(content):
            if m.start() > pos:
                marked.append({**seg, "text": {**seg["text"], "content": content[pos:m.start()]}})
            path = m.group(2) or m.group(3)
            note = f"(fichier non inclus dans l'export ChatGPT : {os.path.basename(path)})"
            if m.group(1):
                marked.append({"type": "text", "text": {"content": m.group(1)},
                               "annotations": {**annotations, "strikethrough": True}})
                marked.append({"type": "text", "text": {"content": " "}, "annotations": dict(annotations)})
            marked.append({"type": "text", "text": {"content": note},
                           "annotations": {**annotations, "italic": True, "color": "red"}})
            pos = m.end()
        if pos == 0:
            marked.append(seg)
        elif pos < len(content):
            marked.append({**seg, "text": {**seg["text"], "content": content[pos:]}})
    return marked


def clamp_rich_text(segments):
    result = []
    for seg in segments:
        content = seg["text"]["content"]
        if utf16_len(content) <= MAX_RT_LEN:
            result.append(seg)
        else:
            for chunk in chunk_text(content):
                new_seg = copy.deepcopy(seg)
                new_seg["text"]["content"] = chunk
                result.append(new_seg)
    return result


def md_to_notion_blocks(text, media_files=None):
    image_queue = []
    audio_queue = []
    if media_files:
        for fpath, ct, entry_text, turn in media_files:
            if "image" in ct:
                image_queue.append((fpath, ct, turn))
            elif "audio" in ct:
                audio_queue.append((fpath, ct, entry_text))

    lines = text.split("\n")
    blocks = []
    i = 0
    img_idx = 0

    # Skip header (title + metadata)
    while i < len(lines):
        line = lines[i]
        if line.startswith("## "):
            break
        i += 1

    while i < len(lines):
        line = lines[i]

        # Code block
        if line.startswith("```"):
            lang = line[3:].strip()
            code_lines = []
            i += 1
            while i < len(lines) and not lines[i].startswith("```") and not _is_turn_heading(lines[i]):
                code_lines.append(lines[i])
                i += 1
            if i < len(lines) and lines[i].startswith("```"):
                i += 1
            code = "\n".join(code_lines)
            for chunk in chunk_text(code):
                blocks.append({
                    "type": "code",
                    "code": {
                        "rich_text": [{"type": "text", "text": {"content": chunk}}],
                        "language": normalize_lang(lang),
                    }
                })
            continue

        # Heading 1
        if line.startswith("# ") and not line.startswith("## "):
            blocks.append({
                "type": "heading_1",
                "heading_1": {"rich_text": parse_inline(line[2:].strip())},
            })
            i += 1
            continue

        # Heading 2
        if line.startswith("## "):
            h2_text = line[3:].strip()
            if MARKDOWN_TURN_HEADING.match(h2_text):
                blocks.append({"__turn_start__": True})
            role_m = re.match(r"^(User|Assistant) _\d{2}:\d{2}_$", h2_text)
            if role_m:
                blocks.append({
                    "__role_marker__": True,
                    "role": role_m.group(1).lower(),
                    "title": h2_text,
                })
            else:
                blocks.append({
                    "type": "heading_2",
                    "heading_2": {"rich_text": parse_inline(h2_text)},
                })
            i += 1
            continue

        # Heading 3
        if line.startswith("### "):
            blocks.append({
                "type": "heading_3",
                "heading_3": {"rich_text": parse_inline(line[4:].strip())},
            })
            i += 1
            continue

        # Heading 4+ -> heading_3 (Notion only has 3 levels)
        if re.match(r"^#{4,}\s", line):
            text_content = re.sub(r"^#+\s*", "", line)
            blocks.append({
                "type": "heading_3",
                "heading_3": {"rich_text": parse_inline(text_content.strip())},
            })
            i += 1
            continue

        # Divider
        if line.strip() in ("---", "***", "___"):
            blocks.append({"type": "divider", "divider": {}})
            i += 1
            continue

        # Image reference (sandbox or URL)
        img_m = re.match(r"!\[([^\]]*)\]\((.+)\)", line)
        if img_m:
            alt = img_m.group(1) or "image"
            url = img_m.group(2)
            if url.startswith("http"):
                blocks.append({
                    "type": "image",
                    "image": {"type": "external", "external": {"url": url}},
                })
            elif img_idx < len(image_queue):
                fpath, ct, _ = image_queue[img_idx]
                img_idx += 1
                blocks.append({"__media_placeholder__": True, "file_path": fpath, "content_type": ct})
            else:
                blocks.append({
                    "type": "paragraph",
                    "paragraph": {"rich_text": parse_inline(f"[{alt}]")},
                })
            i += 1
            continue

        # Table
        if "|" in line and i + 1 < len(lines) and re.match(r"\s*\|[\s\-:|]+\|", lines[i + 1]):
            table_rows = []
            while i < len(lines) and "|" in lines[i]:
                row = lines[i]
                if re.match(r"\s*\|[\s\-:|]+\|$", row):
                    i += 1
                    continue
                cells = [c.strip() for c in row.strip().strip("|").split("|")]
                table_rows.append(cells)
                i += 1
            if table_rows:
                width = max(len(r) for r in table_rows)
                notion_rows = []
                for row in table_rows:
                    while len(row) < width:
                        row.append("")
                    notion_rows.append({
                        "type": "table_row",
                        "table_row": {
                            "cells": [clamp_rich_text(parse_inline(cell)) for cell in row[:width]]
                        }
                    })
                blocks.append({
                    "type": "table",
                    "table": {
                        "table_width": width,
                        "has_column_header": True,
                        "has_row_header": False,
                        "children": notion_rows,
                    }
                })
            continue

        # Unordered list
        list_m = re.match(r"^(\s*)[*\-]\s+(.+)", line)
        if list_m:
            blocks.append({
                "type": "bulleted_list_item",
                "bulleted_list_item": {"rich_text": clamp_rich_text(parse_inline(list_m.group(2)))},
            })
            i += 1
            continue

        # Ordered list
        ol_m = re.match(r"^(\s*)\d+\.\s+(.+)", line)
        if ol_m:
            blocks.append({
                "type": "numbered_list_item",
                "numbered_list_item": {"rich_text": clamp_rich_text(parse_inline(ol_m.group(2)))},
            })
            i += 1
            continue

        # Blockquote
        if line.startswith("> "):
            blocks.append({
                "type": "quote",
                "quote": {"rich_text": clamp_rich_text(parse_inline(line[2:]))},
            })
            i += 1
            continue

        # Empty line
        if not line.strip():
            i += 1
            continue

        # Paragraph (collect consecutive non-empty, non-special lines)
        para_lines = []
        while i < len(lines):
            l = lines[i]
            if not l.strip():
                break
            if l.startswith("#") or l.startswith("```") or l.startswith("---") or l.startswith("> "):
                break
            if re.match(r"^[*\-]\s+", l) or re.match(r"^\d+\.\s+", l):
                break
            if re.match(r"!\[", l):
                break
            if "|" in l and i + 1 < len(lines) and re.match(r"\s*\|[\s\-:|]+\|", lines[i + 1]):
                break
            para_lines.append(l)
            i += 1
        if para_lines:
            blocks.append({
                "type": "paragraph",
                "paragraph": {"rich_text": clamp_rich_text(parse_inline("\n".join(para_lines)))},
            })
            continue

        i += 1

    if audio_queue:
        scan_from = 0
        for fpath, ct, entry_text in audio_queue:
            snippet = entry_text[:80].strip() if entry_text else ""
            if not snippet:
                blocks.append({"__media_placeholder__": True, "file_path": fpath, "content_type": ct})
                continue
            best_pos = None
            for bi in range(scan_from, len(blocks)):
                b = blocks[bi]
                rt = b.get(b.get("type", ""), {}).get("rich_text", []) if isinstance(b.get(b.get("type", ""), None), dict) else []
                block_text = "".join(seg.get("text", {}).get("content", "") for seg in rt)
                if block_text.strip().startswith(snippet[:40]):
                    best_pos = bi
                    scan_from = bi + 1
                    break
            if best_pos is not None:
                blocks.insert(best_pos + 1, {"__media_placeholder__": True, "file_path": fpath, "content_type": ct})
                scan_from += 1
            else:
                blocks.append({"__media_placeholder__": True, "file_path": fpath, "content_type": ct})

    if img_idx < len(image_queue):
        blocks = _place_images_after_their_turn(blocks, image_queue[img_idx:])
    blocks = [b for b in blocks if not b.get("__turn_start__")]

    blocks = wrap_in_callouts(blocks)
    return blocks


MARKDOWN_TURN_HEADING = re.compile(r"^(User|Assistant|System)( _\d{2}:\d{2}_)?$")


def _is_turn_heading(line):
    return line.startswith("## ") and bool(MARKDOWN_TURN_HEADING.match(line[3:].strip()))


def _place_images_after_their_turn(blocks, images):
    turn_starts = [i for i, b in enumerate(blocks) if b.get("__turn_start__")]
    insertions = {}
    for fpath, ct, turn in images:
        if turn is not None and 0 <= turn < len(turn_starts):
            position = turn_starts[turn + 1] if turn + 1 < len(turn_starts) else len(blocks)
        else:
            position = None
        insertions.setdefault(position, []).append(
            {"__media_placeholder__": True, "file_path": fpath, "content_type": ct}
        )

    placed = []
    for i, block in enumerate(blocks):
        placed.extend(insertions.get(i, []))
        placed.append(block)
    placed.extend(insertions.get(len(blocks), []))
    placed.extend(insertions.get(None, []))
    return placed


def wrap_in_callouts(blocks):
    result = []
    current_children = []
    current_meta = None

    def flush():
        nonlocal current_children
        if current_meta and current_children:
            title, icon, color = current_meta
            MAX_CALLOUT_CHILDREN = 100
            for ci in range(0, len(current_children), MAX_CALLOUT_CHILDREN):
                chunk = current_children[ci:ci + MAX_CALLOUT_CHILDREN]
                suffix = " (cont.)" if ci > 0 else ""
                result.append({
                    "type": "callout",
                    "callout": {
                        "rich_text": [{"type": "text", "text": {"content": title + suffix}, "annotations": {"bold": True}}],
                        "icon": icon,
                        "color": color,
                        "children": chunk,
                    }
                })
            current_children = []

    for block in blocks:
        if block.get("__role_marker__"):
            flush()
            role = block["role"]
            title = block["title"]
            icon = {"type": "icon", "icon": {"name": "user", "color": "blue"}} if role == "user" else {"type": "icon", "icon": {"name": "robot", "color": "gray"}}
            color = "blue_background" if role == "user" else "gray_background"
            current_meta = (title, icon, color)
        elif block.get("__media_placeholder__"):
            flush()
            result.append(block)
        else:
            if current_meta:
                current_children.append(block)
            else:
                result.append(block)

    flush()
    return result


MAX_BLOCKS_PER_PAGE = 1000


def count_blocks(blocks):
    total = 0
    for b in blocks:
        total += 1
        if b.get("type") == "callout":
            total += len(b.get("callout", {}).get("children", []))
        elif b.get("type") == "table":
            total += len(b.get("table", {}).get("children", []))
    return total


def truncate_blocks(blocks):
    total = count_blocks(blocks)
    if total <= MAX_BLOCKS_PER_PAGE:
        return blocks
    truncated = []
    running = 0
    limit = MAX_BLOCKS_PER_PAGE - 1
    for b in blocks:
        if b.get("__media_placeholder__"):
            truncated.append(b)
            continue
        b_count = 1
        if b.get("type") == "callout":
            children = b["callout"].get("children", [])
            b_count += len(children)
            if running + b_count > limit and running + 1 < limit:
                allowed = limit - running - 1
                b = copy.deepcopy(b)
                b["callout"]["children"] = children[:allowed]
                b_count = 1 + allowed
        elif b.get("type") == "table":
            b_count += len(b.get("table", {}).get("children", []))
        if running + b_count > limit:
            break
        truncated.append(b)
        running += b_count
    truncated.append({
        "type": "paragraph",
        "paragraph": {"rich_text": [{"type": "text", "text": {"content": f"[Truncated: conversation exceeded {MAX_BLOCKS_PER_PAGE} blocks ({total} total)]"}, "annotations": {"italic": True}}]},
    })
    return truncated


# ---------------------------------------------------------------------------
# Notion operations
# ---------------------------------------------------------------------------

def find_database(client, page_id):
    db_id_file = os.path.join(BASE_DIR, ".notion_db_id")
    if os.path.exists(db_id_file):
        db_id = open(db_id_file).read().strip()
        try:
            rate_limited(client.databases.retrieve, database_id=db_id)
            return db_id
        except Exception:
            pass

    cursor = None
    while True:
        resp = rate_limited(
            client.blocks.children.list, block_id=page_id,
            start_cursor=cursor, page_size=100,
        )
        for block in resp["results"]:
            if block["type"] == "child_database":
                title = block.get("child_database", {}).get("title", "")
                if title == "ChatGPT Conversations":
                    db_id = block["id"]
                    open(db_id_file, "w").write(db_id)
                    return db_id
        if not resp.get("has_more"):
            break
        cursor = resp["next_cursor"]
    return None


def create_database(client, page_id):
    headers = {
        "Authorization": f"Bearer {NOTION_TOKEN}",
        "Notion-Version": NOTION_API_VERSION,
        "Content-Type": "application/json",
    }
    body = {
        "parent": {"type": "page_id", "page_id": page_id},
        "title": [{"type": "text", "text": {"content": "ChatGPT Conversations"}}],
        "properties": {
            "Title": {"title": {}},
            "Date": {"date": {}},
            "Model": {"select": {}},
            "GPT": {"select": {}},
            "Category": {"select": {}},
            "Messages": {"number": {"format": "number"}},
            "Medias": {"multi_select": {"options": [
                {"name": "audio", "color": "blue"},
                {"name": "image", "color": "green"},
                {"name": "video", "color": "red"},
            ]}},
            "File": {"rich_text": {}},
        },
    }
    time.sleep(RATE_LIMIT_DELAY)
    resp = httpx.post(
        "https://api.notion.com/v1/databases",
        headers=headers, json=body, timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()
    db_id = data["id"]
    open(os.path.join(BASE_DIR, ".notion_db_id"), "w").write(db_id)
    return db_id


def query_database(client, db_id, start_cursor=None, page_size=100):
    headers = {
        "Authorization": f"Bearer {NOTION_TOKEN}",
        "Notion-Version": NOTION_API_VERSION,
        "Content-Type": "application/json",
    }
    body = {"page_size": page_size}
    if start_cursor:
        body["start_cursor"] = start_cursor
    resp = httpx.post(
        f"https://api.notion.com/v1/databases/{db_id}/query",
        headers=headers, json=body, timeout=30,
    )
    resp.raise_for_status()
    return resp.json()


def get_existing_pages(client, db_id):
    existing = set()
    cursor = None
    while True:
        time.sleep(RATE_LIMIT_DELAY)
        resp = query_database(client, db_id, start_cursor=cursor)
        for page in resp["results"]:
            rt = page.get("properties", {}).get("File", {}).get("rich_text", [])
            if rt:
                existing.add(rt[0]["plain_text"])
        if not resp.get("has_more"):
            break
        cursor = resp["next_cursor"]
    return existing


def create_page(client, db_id, meta, file_key, media_types):
    props = {
        "Title": {"title": [{"type": "text", "text": {"content": meta["title"][:2000]}}]},
        "Category": {"select": {"name": meta["category"]}},
        "Messages": {"number": meta["messages"]},
        "File": {"rich_text": [{"type": "text", "text": {"content": file_key}}]},
    }

    if media_types:
        props["Medias"] = {"multi_select": [{"name": t} for t in sorted(media_types)]}

    if meta["date"]:
        try:
            dt = datetime.strptime(meta["date"], "%Y-%m-%d %H:%M")
            props["Date"] = {"date": {"start": dt.strftime("%Y-%m-%dT%H:%M:00")}}
        except ValueError:
            pass

    if meta["model"]:
        props["Model"] = {"select": {"name": meta["model"]}}

    if meta["gpt"]:
        props["GPT"] = {"select": {"name": meta["gpt"]}}

    resp = rate_limited(client.pages.create, **{
        "parent": {"database_id": db_id},
        "properties": props,
    })
    return resp["id"]


def _block_weight(block):
    w = 1
    btype = block.get("type", "")
    if btype == "callout":
        w += len(block.get("callout", {}).get("children", []))
    elif btype == "table":
        w += len(block.get("table", {}).get("children", []))
    return w


def _append_flat(client, parent_id, blocks, page_id):
    chunk = []
    chunk_weight = 0
    for b in blocks:
        w = _block_weight(b)
        if chunk and chunk_weight + w > MAX_BLOCKS_PER_APPEND:
            _send_with_403_fallback(client, parent_id, chunk, page_id)
            chunk = []
            chunk_weight = 0
        chunk.append(b)
        chunk_weight += w
    if chunk:
        _send_with_403_fallback(client, parent_id, chunk, page_id)


def _extract_block_text(block):
    btype = block.get("type", "unknown")
    data = block.get(btype, {})
    rts = data.get("rich_text", [])
    return "".join(rt.get("text", {}).get("content", "") for rt in rts)


def _send_with_403_fallback(client, parent_id, blocks, page_id):
    try:
        rate_limited(client.blocks.children.append, block_id=parent_id, children=blocks)
    except HTTPResponseError as e:
        if e.status != 403:
            raise
        if len(blocks) == 1:
            b = blocks[0]
            btype = b.get("type", "unknown")
            content = _extract_block_text(b)
            page_url = f"https://notion.so/{page_id.replace('-', '')}"
            logger.info(f"    WAF blocked block, replacing with placeholder")
            logger.info(f"    WAF_FILTERED | page={page_url} | type={btype} | content={content}")
            placeholder = {"type": "paragraph", "paragraph": {
                "rich_text": [{"type": "text", "text": {"content": "[Content filtered by Cloudflare WAF]"},
                               "annotations": {"italic": True, "color": "gray"}}]}}
            rate_limited(client.blocks.children.append, block_id=parent_id, children=[placeholder])
            return
        for b in blocks:
            _send_with_403_fallback(client, parent_id, [b], page_id)


def append_blocks(client, page_id, blocks):
    pending = []
    pending_weight = 0

    def flush_pending():
        nonlocal pending, pending_weight
        if pending:
            _append_flat(client, page_id, pending, page_id)
            pending = []
            pending_weight = 0

    for b in blocks:
        if b.get("type") == "callout" and b["callout"].get("children"):
            flush_pending()
            children = b["callout"]["children"]
            shell = copy.deepcopy(b)
            shell["callout"]["children"] = []
            resp = rate_limited(client.blocks.children.append, block_id=page_id, children=[shell])
            callout_id = resp["results"][0]["id"]
            _append_flat(client, callout_id, children, page_id)
        else:
            w = _block_weight(b)
            if pending and pending_weight + w > MAX_BLOCKS_PER_APPEND:
                flush_pending()
            pending.append(b)
            pending_weight += w

    flush_pending()


NOTION_LANGS = {
    "abap", "abc", "agda", "arduino", "ascii art", "assembly", "bash", "basic",
    "bnf", "c", "c#", "c++", "clojure", "coffeescript", "coq", "css", "dart",
    "dhall", "diff", "docker", "ebnf", "elixir", "elm", "erlang", "f#", "flow",
    "fortran", "gherkin", "glsl", "go", "graphql", "groovy", "haskell", "hcl",
    "html", "idris", "java", "javascript", "json", "julia", "kotlin", "latex",
    "less", "lisp", "livescript", "llvm ir", "lua", "makefile", "markdown",
    "markup", "matlab", "mathematica", "mermaid", "nix", "notion formula",
    "objective-c", "ocaml", "pascal", "perl", "php", "plain text", "powershell",
    "prolog", "protobuf", "purescript", "python", "r", "racket", "reason",
    "ruby", "rust", "sass", "scala", "scheme", "scss", "shell", "smalltalk",
    "solidity", "sql", "swift", "toml", "typescript", "vb.net", "verilog",
    "vhdl", "visual basic", "webassembly", "xml", "yaml", "java/c/c++/c#",
}

LANG_ALIASES = {
    "plaintext": "plain text", "text": "plain text", "sh": "bash",
    "zsh": "bash", "ksh": "bash", "py": "python", "js": "javascript",
    "ts": "typescript", "rb": "ruby", "rs": "rust", "cs": "c#",
    "cpp": "c++", "cxx": "c++", "cc": "c++", "objc": "objective-c",
    "ps1": "powershell", "ps": "powershell", "tf": "hcl", "dockerfile": "docker",
    "yml": "yaml", "md": "markdown", "tex": "latex",
}


def normalize_lang(lang):
    if not lang:
        return "plain text"
    normalized = lang.lower().strip()
    if normalized in NOTION_LANGS:
        return normalized
    if normalized in LANG_ALIASES:
        return LANG_ALIASES[normalized]
    return "plain text"


MAGIC_BYTES = {
    b"\xff\xd8\xff": ("image/jpeg", ".jpg"),
    b"\x89PNG": ("image/png", ".png"),
    b"RIFF": ("audio/wav", ".wav"),
    b"GIF8": ("image/gif", ".gif"),
    b"%PDF": ("application/pdf", ".pdf"),
}


MIME_FIXES = {
    "audio/x-wav": "audio/wav",
    "image/x-png": "image/png",
}


def detect_mime(file_path):
    mime = mimetypes.guess_type(file_path)[0]
    if mime and mime != "application/octet-stream":
        mime = MIME_FIXES.get(mime, mime)
        return mime, os.path.basename(file_path)
    with open(file_path, "rb") as f:
        header = f.read(16)
    for magic, (m, ext) in MAGIC_BYTES.items():
        if header.startswith(magic):
            fname = os.path.basename(file_path)
            if not os.path.splitext(fname)[1]:
                fname += ext
            return m, fname
    if header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        fname = os.path.basename(file_path)
        if not os.path.splitext(fname)[1]:
            fname += ".webp"
        return "image/webp", fname
    return "application/octet-stream", os.path.basename(file_path)


def fit_image_to_upload_limit(file_path, work_dir, limit=MAX_UPLOAD_BYTES):
    if os.path.getsize(file_path) <= limit:
        return file_path

    from PIL import Image

    image = Image.open(file_path)
    if image.mode in ("RGBA", "LA", "P"):
        image = image.convert("RGBA")
        flattened = Image.new("RGB", image.size, "white")
        flattened.paste(image, mask=image.getchannel("A"))
        image = flattened
    else:
        image = image.convert("RGB")

    stem = os.path.splitext(os.path.basename(file_path))[0]
    fitted = os.path.join(work_dir, f"{stem}.jpg")
    for quality in (90, 80, 70):
        image.save(fitted, "JPEG", quality=quality)
        if os.path.getsize(fitted) <= limit:
            return fitted
    while os.path.getsize(fitted) > limit:
        image = image.resize((image.width * 3 // 4, image.height * 3 // 4))
        image.save(fitted, "JPEG", quality=70)
    return fitted


def upload_and_attach(client, page_id, file_path, content_type_hint):
    if content_type_hint == "image_asset_pointer" and os.path.getsize(file_path) > MAX_UPLOAD_BYTES:
        with tempfile.TemporaryDirectory() as work_dir:
            fitted = fit_image_to_upload_limit(file_path, work_dir)
            logger.info(f"    Re-encoded {os.path.basename(file_path)} to JPEG ({os.path.getsize(fitted) // 1024} KiB) for Notion upload limit")
            return upload_and_attach(client, page_id, fitted, content_type_hint)

    mime, fname = detect_mime(file_path)

    upload = rate_limited(client.file_uploads.create, **{
        "mode": "single_part",
        "filename": fname,
        "content_type": mime,
    })
    upload_id = upload["id"]

    with open(file_path, "rb") as f:
        rate_limited(client.file_uploads.send, file_upload_id=upload_id, file=(fname, f, mime), part_number=1)

    file_ref = {"type": "file_upload", "file_upload": {"id": upload_id}}

    if content_type_hint == "image_asset_pointer" or mime.startswith("image/"):
        block = {"type": "image", "image": file_ref}
    elif content_type_hint == "audio_asset_pointer" or mime.startswith("audio/"):
        block = {"type": "audio", "audio": file_ref}
    elif mime == "application/pdf":
        block = {"type": "pdf", "pdf": file_ref}
    else:
        block = {"type": "file", "file": file_ref}

    rate_limited(client.blocks.children.append, block_id=page_id, children=[block])
    return True


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def discover_md_files():
    files = {}
    for folder in sorted(os.listdir(CONVOS_DIR)):
        folder_path = os.path.join(CONVOS_DIR, folder)
        if not os.path.isdir(folder_path):
            continue
        if CATEGORY and not fnmatch(folder, CATEGORY):
            continue
        for md in sorted(glob.glob(os.path.join(folder_path, "*.md"))):
            key = f"{folder}/{os.path.basename(md)}"
            files[key] = md
    return files


def main():
    logger.info("=== ChatGPT -> Notion Import ===")

    if DRY_RUN:
        logger.info("[DRY RUN MODE]")

    logger.info("Step 1: Discovering markdown files...")
    md_files = discover_md_files()
    logger.info(f"  Found {len(md_files)} conversations")

    logger.info("Step 2: Building media index from JSON...")
    media_index, conv_meta = build_media_and_conv_index()
    file_lookup = build_file_lookup()
    logger.info(f"  {len(media_index)} conversations with media")
    logger.info(f"  {len(file_lookup)} local files mapped")

    logger.info("Step 3: Matching conversations to markdown files...")
    conv_to_md = match_conv_to_md(conv_meta, md_files)
    md_to_conv = {v: k for k, v in conv_to_md.items()}
    logger.info(f"  {len(conv_to_md)} conversations matched")

    items = list(md_files.items())
    if LIMIT:
        items = items[:LIMIT]
        logger.info(f"  Limited to {LIMIT} conversations")

    media_stats = {"total_files": 0, "matched": 0}
    for key, path in items:
        conv_id = md_to_conv.get(key)
        if conv_id and conv_id in media_index:
            for ref in media_index[conv_id]:
                media_stats["total_files"] += 1
                if file_lookup.get(ref["asset_pointer"]):
                    media_stats["matched"] += 1

    logger.info(f"  Media references: {media_stats['total_files']} total, {media_stats['matched']} files found locally")

    if DRY_RUN:
        logger.info(f"[DRY RUN] Would import {len(items)} conversations")
        for key, path in items[:20]:
            text = open(path).read(500)
            meta = parse_metadata(text, key.split("/")[0])
            conv_id = md_to_conv.get(key)
            n_media = 0
            if conv_id and conv_id in media_index:
                n_media = sum(1 for r in media_index[conv_id] if file_lookup.get(r["asset_pointer"]))
            media_tag = f" +{n_media} media" if n_media else ""
            logger.info(f"  {key}: {meta['title'][:50]} [{meta['model']}]{media_tag}")
        if len(items) > 20:
            logger.info(f"  ... and {len(items) - 20} more")
        return

    if not NOTION_TOKEN:
        logger.info("ERROR: Set NOTION_TOKEN env var")
        sys.exit(1)

    client = Client(auth=NOTION_TOKEN, notion_version=NOTION_API_VERSION)

    logger.info("Step 4: Finding or creating Notion database...")
    db_id = find_database(client, PARENT_PAGE_ID)
    if db_id:
        logger.info(f"  Found existing database: {db_id}")
    else:
        db_id = create_database(client, PARENT_PAGE_ID)
        logger.info(f"  Created database: {db_id}")

    logger.info("Step 5: Checking existing pages...")
    existing = get_existing_pages(client, db_id)
    logger.info(f"  {len(existing)} pages already exist")

    results = {"created": 0, "skipped": 0, "failed": 0, "media_uploaded": 0, "media_failed": 0}

    logger.info(f"Step 6: Importing {len(items)} conversations...")

    for idx, (key, path) in enumerate(items):
        if key in existing:
            results["skipped"] += 1
            continue

        try:
            text = open(path).read()
            meta = parse_metadata(text, key.split("/")[0])

            conv_id = md_to_conv.get(key)
            media_files_for_blocks = []
            media_types = set()
            if not SKIP_MEDIA and conv_id and conv_id in media_index:
                for ref in media_index[conv_id]:
                    local = file_lookup.get(ref["asset_pointer"])
                    if local:
                        media_files_for_blocks.append((local, ref["content_type"], ref.get("text", ""), ref.get("turn")))
                        ct = ref["content_type"]
                        if "audio" in ct:
                            media_types.add("audio")
                        elif "video" in ct:
                            media_types.add("video")
                        elif "image" in ct:
                            media_types.add("image")

            blocks = md_to_notion_blocks(text, media_files_for_blocks if media_files_for_blocks else None)
            blocks = truncate_blocks(blocks)

            page_id = create_page(client, db_id, meta, key, media_types)

            try:
                segments = []
                current = []
                for b in blocks:
                    if b.get("__media_placeholder__"):
                        segments.append(("blocks", current))
                        segments.append(("media", b))
                        current = []
                    else:
                        current.append(b)
                if current:
                    segments.append(("blocks", current))

                for seg_type, seg_data in segments:
                    if seg_type == "blocks" and seg_data:
                        append_blocks(client, page_id, seg_data)
                    elif seg_type == "media":
                        try:
                            upload_and_attach(client, page_id, seg_data["file_path"], seg_data["content_type"])
                            results["media_uploaded"] += 1
                        except Exception as e:
                            logger.info(f"    Media fail {os.path.basename(seg_data['file_path'])}: {e}")
                            results["media_failed"] += 1
            except Exception as e:
                rate_limited(client.pages.update, page_id=page_id, archived=True)
                raise Exception(f"blocks failed (page rolled back): {e}")

            n_media = sum(1 for b in blocks if b.get("__media_placeholder__"))
            results["created"] += 1
            n = results["created"]
            if n % 25 == 0 or n <= 5:
                media_tag = f" +{n_media}m" if n_media else ""
                logger.info(f"  [{n}/{len(items)}] {meta['title'][:50]}{media_tag}")

        except Exception as e:
            logger.info(f"  FAILED {key}: {e}")
            results["failed"] += 1

    logger.info("=== SUMMARY ===")
    logger.info(f"  Created:        {results['created']}")
    logger.info(f"  Skipped:        {results['skipped']}")
    logger.info(f"  Failed:         {results['failed']}")
    logger.info(f"  Media uploaded: {results['media_uploaded']}")
    logger.info(f"  Media failed:   {results['media_failed']}")
    logger.info("Done!")


if __name__ == "__main__":
    main()
