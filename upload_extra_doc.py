import json
import os
import sys
import time
from playwright.sync_api import sync_playwright

SESSION_KEY = os.environ.get("CLAUDE_SESSION_KEY", "")
ORG_ID = os.environ.get("CLAUDE_ORG_ID", "")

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

def main():
    if len(sys.argv) < 3:
        print("Usage: python upload_extra_doc.py <project_name> <file_path> [file_path2 ...]")
        sys.exit(1)

    if not SESSION_KEY or not ORG_ID:
        print("ERROR: Set CLAUDE_SESSION_KEY and CLAUDE_ORG_ID env vars")
        sys.exit(1)

    project_name = sys.argv[1]
    file_paths = sys.argv[2:]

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
        page.goto("https://claude.ai", timeout=60000)
        time.sleep(5)

        projects = api(page, "GET",
            f"/api/organizations/{ORG_ID}/projects?include_harmony_projects=true&limit=200&creator_filter=is_creator")
        project_id = None
        for proj in projects["data"]:
            if proj["name"] == project_name:
                project_id = proj["uuid"]
                break

        if not project_id:
            print(f"Project '{project_name}' not found")
            browser.close()
            sys.exit(1)

        print(f"Project: {project_name} ({project_id})")

        for file_path in file_paths:
            file_name = os.path.basename(file_path)
            with open(file_path, "r") as f:
                content = f.read()
            print(f"  Uploading {file_name} ({len(content)} chars)...")
            resp = api(page, "POST",
                f"/api/organizations/{ORG_ID}/projects/{project_id}/docs",
                {"file_name": file_name, "content": content})
            if resp.get("status") in (200, 201):
                print(f"  OK")
            else:
                print(f"  FAIL: {resp}")

        browser.close()

if __name__ == "__main__":
    main()
