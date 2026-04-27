import json
import os
import re
import sys
import time
import glob
from playwright.sync_api import sync_playwright

SESSION_KEY = os.environ.get("CLAUDE_SESSION_KEY", "")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
EXPORT_DIR = os.path.join(BASE_DIR, "export")
GPTS_DIR = os.path.join(EXPORT_DIR, "gpts")
CONVOS_DIR = os.path.join(EXPORT_DIR, "conversations")

SKIP_GPTS = {
    "canva", "code-copilot", "dalle", "image-generator",
    "leo-ai", "makecom", "perfectpost",
    "photo-realistic-image-gpt", "whimsical-diagrams",
}

MIN_CONVOS = 2

DRY_RUN = "--dry-run" in sys.argv
CLEANUP = "--cleanup" in sys.argv


def slug_to_folder(slug):
    return f"gpt-{slug}"


def read_gpt_config(md_path):
    with open(md_path, "r") as f:
        text = f.read()
    name_match = re.match(r"^#\s+(.+)", text)
    name = name_match.group(1).strip() if name_match else os.path.basename(md_path).replace(".md", "")
    instructions = ""
    instr_match = re.search(r"## Instructions\s*\n([\s\S]+?)(?=\n## |\Z)", text)
    if instr_match:
        instructions = instr_match.group(1).strip()
    return {"name": name, "instructions": instructions, "raw": text}


def get_conversation_files(folder_name):
    folder = os.path.join(CONVOS_DIR, folder_name)
    if not os.path.isdir(folder):
        return []
    return sorted(glob.glob(os.path.join(folder, "*.md")))


def api(page, method, path, body=None):
    if body:
        script = """
            async ([method, path, bodyStr]) => {
                const resp = await fetch(path, {
                    method, headers: { 'Content-Type': 'application/json' },
                    credentials: 'include', body: bodyStr
                });
                const text = await resp.text();
                try {
                    return { status: resp.status, data: JSON.parse(text) };
                } catch(e) {
                    return { status: resp.status, body: text.substring(0, 500) };
                }
            }
        """
        return page.evaluate(script, [method, path, json.dumps(body)])
    else:
        script = """
            async ([method, path]) => {
                const resp = await fetch(path, {
                    method, headers: { 'Content-Type': 'application/json' },
                    credentials: 'include'
                });
                const text = await resp.text();
                try {
                    return { status: resp.status, data: JSON.parse(text) };
                } catch(e) {
                    return { status: resp.status, body: text.substring(0, 500) };
                }
            }
        """
        return page.evaluate(script, [method, path])


def upload_doc(page, org_id, project_id, file_path):
    file_name = os.path.basename(file_path)
    with open(file_path, "r") as f:
        content = f.read()

    return api(page, "POST",
        f"/api/organizations/{org_id}/projects/{project_id}/docs",
        {"file_name": file_name, "content": content}
    )


def main():
    gpt_configs = {}
    for md_file in sorted(glob.glob(os.path.join(GPTS_DIR, "*.md"))):
        slug = os.path.basename(md_file).replace(".md", "")
        if slug in SKIP_GPTS:
            continue
        config = read_gpt_config(md_file)
        folder = slug_to_folder(slug)
        convos = get_conversation_files(folder)
        if len(convos) < MIN_CONVOS:
            print(f"  Skip {config['name']} ({len(convos)} convos < {MIN_CONVOS})")
            continue
        gpt_configs[slug] = {**config, "folder": folder, "convos": convos}

    print(f"\n=== Projects to import: {len(gpt_configs)} ===")
    for slug, cfg in gpt_configs.items():
        has_instr = "YES" if cfg["instructions"] else "no"
        print(f"  {cfg['name']} — {len(cfg['convos'])} convos, instructions: {has_instr}")

    if DRY_RUN:
        print("\n[DRY RUN] Would create the above projects. Run without --dry-run to proceed.")
        return

    if not SESSION_KEY:
        print("ERROR: Set CLAUDE_SESSION_KEY env var with your sessionKey cookie value")
        print("  export CLAUDE_SESSION_KEY='sk-ant-sid01-...'")
        sys.exit(1)

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=False,
            args=["--disable-blink-features=AutomationControlled"],
        )
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            viewport={"width": 1280, "height": 900},
        )
        context.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
            delete navigator.__proto__.webdriver;
        """)
        context.add_cookies([{
            "name": "sessionKey",
            "value": SESSION_KEY,
            "domain": ".claude.ai",
            "path": "/",
            "secure": True,
            "httpOnly": True,
            "sameSite": "Lax",
        }])

        page = context.new_page()

        print("\nStep 1: Loading claude.ai...")
        page.goto("https://claude.ai", timeout=60000)
        time.sleep(5)
        print(f"  Page title: {page.title()}")

        print("\nStep 2: Getting organization ID...")
        org_result = api(page, "GET", "/api/organizations")
        if org_result.get("status") != 200:
            print(f"  ERROR: Could not fetch orgs: {org_result}")
            browser.close()
            sys.exit(1)

        orgs = org_result["data"]
        org_id = orgs[0]["uuid"]
        print(f"  Org: {orgs[0].get('name', '?')} ({org_id})")

        print("\nStep 3: Listing existing projects...")
        existing = api(page, "GET",
            f"/api/organizations/{org_id}/projects?include_harmony_projects=true&limit=200&creator_filter=is_creator")
        existing_map = {}
        if existing.get("status") == 200 and existing.get("data"):
            for proj in existing["data"]:
                existing_map[proj["name"]] = proj
            print(f"  Found {len(existing_map)} existing projects")

        if CLEANUP:
            print("\n  Cleaning up test projects...")
            for name, proj in existing_map.items():
                if name.startswith("TEST-"):
                    api(page, "DELETE", f"/api/organizations/{org_id}/projects/{proj['uuid']}")
                    print(f"    Deleted {name}")
            print("  Cleanup done.")
            browser.close()
            return

        time.sleep(1)

        print(f"\nStep 4: Importing {len(gpt_configs)} projects...")
        results = {"created": 0, "instructions_set": 0, "docs_uploaded": 0, "docs_failed": 0}

        for slug, cfg in gpt_configs.items():
            name = cfg["name"]
            print(f"\n--- {name} ---")

            if name in existing_map:
                project_id = existing_map[name]["uuid"]
                print(f"  Exists: {project_id}")
            else:
                resp = api(page, "POST", f"/api/organizations/{org_id}/projects", {
                    "name": name,
                    "description": "",
                    "is_private": True,
                })
                if resp.get("status") not in (200, 201):
                    print(f"  FAILED to create: {resp}")
                    continue
                project_id = resp["data"]["uuid"]
                print(f"  Created: {project_id}")
                results["created"] += 1
                time.sleep(1)

            if cfg["instructions"]:
                print(f"  Setting instructions ({len(cfg['instructions'])} chars)...")
                instr_resp = api(page, "PUT",
                    f"/api/organizations/{org_id}/projects/{project_id}",
                    {"prompt_template": cfg["instructions"]}
                )
                if instr_resp.get("status") in (200, 202):
                    results["instructions_set"] += 1
                    print(f"  Instructions set OK")
                else:
                    print(f"  WARNING: instructions failed: {instr_resp.get('status')} {instr_resp.get('body', '')[:200]}")
                time.sleep(0.5)

            # Check existing docs to avoid duplicates
            existing_docs = api(page, "GET",
                f"/api/organizations/{org_id}/projects/{project_id}/docs")
            existing_doc_names = set()
            if existing_docs.get("status") == 200 and existing_docs.get("data"):
                for doc in existing_docs["data"]:
                    existing_doc_names.add(doc.get("file_name", ""))
                if existing_doc_names:
                    print(f"  {len(existing_doc_names)} docs already uploaded, skipping those")

            convos_to_upload = [
                f for f in cfg["convos"]
                if os.path.basename(f) not in existing_doc_names
            ]
            print(f"  Uploading {len(convos_to_upload)} conversation files...")
            uploaded = 0
            for convo_file in convos_to_upload:
                fname = os.path.basename(convo_file)
                try:
                    resp = upload_doc(page, org_id, project_id, convo_file)
                    if resp.get("status") in (200, 201):
                        uploaded += 1
                    else:
                        print(f"    FAIL {fname}: {resp.get('status')} {resp.get('body', '')[:100]}")
                        results["docs_failed"] += 1
                except Exception as e:
                    print(f"    ERROR {fname}: {e}")
                    results["docs_failed"] += 1
                time.sleep(0.3)
            results["docs_uploaded"] += uploaded
            print(f"  Uploaded {uploaded}/{len(convos_to_upload)} files")

        print("\n\n=== SUMMARY ===")
        print(f"  Projects created:    {results['created']}")
        print(f"  Instructions set:    {results['instructions_set']}")
        print(f"  Docs uploaded:       {results['docs_uploaded']}")
        print(f"  Docs failed:         {results['docs_failed']}")

        browser.close()
        print("\nDone!")


if __name__ == "__main__":
    main()
