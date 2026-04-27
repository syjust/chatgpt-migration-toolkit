import json
import os
import glob
import re
from datetime import datetime
from collections import defaultdict

BASE = os.path.dirname(os.path.abspath(__file__))
SCRAPED = os.path.join(BASE, "scraped")
OUTPUT = os.path.join(BASE, "export")
os.makedirs(OUTPUT, exist_ok=True)

def load_conversations():
    convos = []
    for f in sorted(glob.glob(os.path.join(BASE, "conversations-*.json"))):
        convos.extend(json.load(open(f)))
    return convos

def load_gizmo_names():
    names = {}
    for f in glob.glob(os.path.join(SCRAPED, "gizmo_*.json")):
        data = json.load(open(f))
        gizmo = data.get("gizmo", data)
        gid = gizmo.get("id", "")
        name = gizmo.get("display", {}).get("name", gizmo.get("name", "unknown"))
        names[gid] = name
    return names

def slugify(text):
    text = re.sub(r'[^\w\s-]', '', text or 'untitled')
    text = re.sub(r'[-\s]+', '-', text).strip('-')
    return text[:60].lower()

def extract_messages(convo):
    mapping = convo.get("mapping", {})
    messages = []
    for node in mapping.values():
        msg = node.get("message")
        if not msg:
            continue
        role = msg.get("author", {}).get("role", "")
        if role not in ("user", "assistant", "system"):
            continue
        content = msg.get("content", {})
        parts = content.get("parts", [])
        text_parts = []
        for p in parts:
            if isinstance(p, str):
                text_parts.append(p)
            elif isinstance(p, dict) and p.get("text"):
                text_parts.append(p["text"])
        text = "\n".join(text_parts).strip()
        if not text:
            continue
        ts = msg.get("create_time")
        messages.append({
            "role": role,
            "text": text,
            "timestamp": ts,
        })
    messages.sort(key=lambda m: m.get("timestamp") or 0)
    return messages

def convo_to_markdown(convo, gizmo_names):
    title = convo.get("title", "Untitled")
    create_time = convo.get("create_time")
    date_str = datetime.fromtimestamp(create_time).strftime("%Y-%m-%d %H:%M") if create_time else "unknown"
    model = convo.get("default_model_slug", "unknown")
    gizmo_id = convo.get("gizmo_id")
    gizmo_name = gizmo_names.get(gizmo_id, gizmo_id) if gizmo_id else None

    lines = [f"# {title}\n"]
    lines.append(f"**Date:** {date_str}  ")
    lines.append(f"**Model:** {model}  ")
    if gizmo_name:
        lines.append(f"**GPT:** {gizmo_name}  ")
    lines.append("")

    messages = extract_messages(convo)
    for msg in messages:
        role_label = {"user": "User", "assistant": "Assistant", "system": "System"}.get(msg["role"], msg["role"])
        ts = ""
        if msg.get("timestamp"):
            ts = f" _{datetime.fromtimestamp(msg['timestamp']).strftime('%H:%M')}_"
        lines.append(f"## {role_label}{ts}\n")
        lines.append(msg["text"])
        lines.append("")

    return "\n".join(lines)

def export_gpt_configs():
    gpt_dir = os.path.join(OUTPUT, "gpts")
    os.makedirs(gpt_dir, exist_ok=True)

    for f in sorted(glob.glob(os.path.join(SCRAPED, "gizmo_*.json"))):
        data = json.load(open(f))
        gizmo = data.get("gizmo", data)
        name = gizmo.get("display", {}).get("name", gizmo.get("name", "unknown"))
        gid = gizmo.get("id", "unknown")
        description = gizmo.get("display", {}).get("description", "")
        instructions = gizmo.get("instructions", "")
        tools = gizmo.get("tools", [])
        context = gizmo.get("context", {})
        welcome = gizmo.get("display", {}).get("welcome_message", "")
        prompt_starters = gizmo.get("display", {}).get("prompt_starters", [])

        slug = slugify(name)
        lines = [f"# {name}\n"]
        lines.append(f"**ID:** `{gid}`  ")
        if description:
            lines.append(f"**Description:** {description}  ")
        if welcome:
            lines.append(f"**Welcome message:** {welcome}  ")
        if prompt_starters:
            lines.append(f"**Prompt starters:** {', '.join(prompt_starters)}  ")
        if tools:
            tool_names = [t.get("type", str(t)) for t in tools] if isinstance(tools, list) else [str(tools)]
            lines.append(f"**Tools:** {', '.join(tool_names)}  ")
        lines.append("")

        if instructions:
            lines.append("## Instructions\n")
            lines.append(instructions)
            lines.append("")

        if context:
            lines.append("## Context\n")
            lines.append(json.dumps(context, indent=2, ensure_ascii=False))
            lines.append("")

        with open(os.path.join(gpt_dir, f"{slug}.md"), "w") as out:
            out.write("\n".join(lines))
        print(f"  GPT: {name} -> {slug}.md" + (" (with instructions)" if instructions else ""))

def main():
    print("Loading conversations...")
    convos = load_conversations()
    gizmo_names = load_gizmo_names()
    print(f"  {len(convos)} conversations, {len(gizmo_names)} GPT names\n")

    # Group conversations
    by_gpt = defaultdict(list)
    standalone = []
    for c in convos:
        gid = c.get("gizmo_id")
        if gid:
            by_gpt[gid].append(c)
        else:
            standalone.append(c)

    # Sort each group by date
    for gid in by_gpt:
        by_gpt[gid].sort(key=lambda c: c.get("create_time", 0))
    standalone.sort(key=lambda c: c.get("create_time", 0))

    # Export GPT configs
    print("Exporting GPT configurations...")
    export_gpt_configs()

    # Export conversations grouped by GPT
    print(f"\nExporting conversations by GPT ({len(by_gpt)} groups)...")
    for gid, group in sorted(by_gpt.items(), key=lambda x: -len(x[1])):
        name = gizmo_names.get(gid, gid)
        slug = slugify(name)
        gpt_convo_dir = os.path.join(OUTPUT, "conversations", f"gpt-{slug}")
        os.makedirs(gpt_convo_dir, exist_ok=True)

        for c in group:
            title = c.get("title", "Untitled")
            ts = c.get("create_time")
            date_prefix = datetime.fromtimestamp(ts).strftime("%Y%m%d") if ts else "000000"
            fname = f"{date_prefix}-{slugify(title)}.md"
            md = convo_to_markdown(c, gizmo_names)
            with open(os.path.join(gpt_convo_dir, fname), "w") as out:
                out.write(md)

        print(f"  {name}: {len(group)} conversations")

    # Export standalone conversations by month
    print(f"\nExporting standalone conversations ({len(standalone)})...")
    by_month = defaultdict(list)
    for c in standalone:
        ts = c.get("create_time")
        if ts:
            month = datetime.fromtimestamp(ts).strftime("%Y-%m")
        else:
            month = "unknown"
        by_month[month].append(c)

    for month, group in sorted(by_month.items()):
        month_dir = os.path.join(OUTPUT, "conversations", f"general-{month}")
        os.makedirs(month_dir, exist_ok=True)

        for c in group:
            title = c.get("title", "Untitled")
            ts = c.get("create_time")
            date_prefix = datetime.fromtimestamp(ts).strftime("%Y%m%d") if ts else "000000"
            fname = f"{date_prefix}-{slugify(title)}.md"
            md = convo_to_markdown(c, gizmo_names)
            with open(os.path.join(month_dir, fname), "w") as out:
                out.write(md)

        print(f"  {month}: {len(group)} conversations")

    # Summary index
    print("\nGenerating index...")
    index_lines = ["# ChatGPT Archive Index\n"]
    index_lines.append(f"**Total conversations:** {len(convos)}  ")
    index_lines.append(f"**Date range:** {datetime.fromtimestamp(min(c.get('create_time', 0) for c in convos if c.get('create_time'))).strftime('%Y-%m-%d')} to {datetime.fromtimestamp(max(c.get('create_time', 0) for c in convos if c.get('create_time'))).strftime('%Y-%m-%d')}  ")
    index_lines.append(f"**Custom GPTs:** {len(by_gpt)}  ")
    index_lines.append("")

    index_lines.append("## GPTs (by usage)\n")
    for gid, group in sorted(by_gpt.items(), key=lambda x: -len(x[1])):
        name = gizmo_names.get(gid, gid)
        slug = slugify(name)
        index_lines.append(f"- **{name}** ({len(group)} convos) -> `conversations/gpt-{slug}/`")

    index_lines.append("\n## General conversations by month\n")
    for month, group in sorted(by_month.items()):
        index_lines.append(f"- **{month}** ({len(group)} convos) -> `conversations/general-{month}/`")

    with open(os.path.join(OUTPUT, "INDEX.md"), "w") as f:
        f.write("\n".join(index_lines))

    print(f"\nDone! Export saved to: {OUTPUT}")
    total_files = sum(len(files) for _, _, files in os.walk(OUTPUT))
    print(f"  Total files: {total_files}")

if __name__ == "__main__":
    main()
