import json
import sys
import os
import time
import glob
from playwright.sync_api import sync_playwright

SESSION_TOKEN_0 = os.environ.get("SESSION_TOKEN_0", "")
SESSION_TOKEN_1 = os.environ.get("SESSION_TOKEN_1", "")

OUTPUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scraped")
os.makedirs(OUTPUT_DIR, exist_ok=True)

def save(name, data):
    path = os.path.join(OUTPUT_DIR, f"{name}.json")
    with open(path, "w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    print(f"  Saved {name}.json")

def main():
    with sync_playwright() as p:
        # HEADED mode - much less detectable by Cloudflare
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

        context.add_cookies([
            {
                "name": "__Secure-next-auth.session-token.0",
                "value": SESSION_TOKEN_0,
                "domain": ".chatgpt.com",
                "path": "/",
                "secure": True,
                "httpOnly": True,
                "sameSite": "Lax",
            },
            {
                "name": "__Secure-next-auth.session-token.1",
                "value": SESSION_TOKEN_1,
                "domain": ".chatgpt.com",
                "path": "/",
                "secure": True,
                "httpOnly": True,
                "sameSite": "Lax",
            },
        ])

        page = context.new_page()

        access_token = {"value": None}

        def handle_response(response):
            url = response.url
            try:
                if "auth/session" in url:
                    ct = response.headers.get("content-type", "")
                    if "json" in ct:
                        data = response.json()
                        if isinstance(data, dict) and data.get("accessToken"):
                            access_token["value"] = data["accessToken"]
                            print(f"  [INTERCEPTED] Token from response!")
            except Exception:
                pass

        page.on("response", handle_response)

        print("Step 1: Loading chatgpt.com (headed browser)...")
        page.goto("https://chatgpt.com", timeout=60000)
        time.sleep(5)

        title = page.title()
        print(f"  Page title: {title}")

        if not access_token["value"]:
            print("  Trying XHR for session token...")
            result = page.evaluate("""
                () => {
                    return new Promise((resolve) => {
                        const xhr = new XMLHttpRequest();
                        xhr.open('GET', '/api/auth/session', true);
                        xhr.withCredentials = true;
                        xhr.onload = function() {
                            try {
                                const data = JSON.parse(xhr.responseText);
                                resolve({ status: xhr.status, hasToken: !!data.accessToken, keys: Object.keys(data) });
                            } catch(e) {
                                resolve({ status: xhr.status, error: 'parse', body: xhr.responseText.substring(0, 200) });
                            }
                        };
                        xhr.onerror = function() { resolve({ error: 'network' }); };
                        xhr.send();
                    });
                }
            """)
            print(f"  XHR result: {json.dumps(result)[:300]}")

            if result.get("hasToken"):
                access_token["value"] = page.evaluate("""
                    () => {
                        return new Promise((resolve) => {
                            fetch('/api/auth/session', { credentials: 'include' })
                                .then(r => r.json())
                                .then(d => resolve(d.accessToken))
                                .catch(() => resolve(null));
                        });
                    }
                """)

        if not access_token["value"]:
            print("  Navigating to session endpoint directly...")
            page.goto("https://chatgpt.com/api/auth/session", timeout=30000)
            time.sleep(3)
            body = page.evaluate("() => document.body.innerText")
            try:
                data = json.loads(body)
                if data.get("accessToken"):
                    access_token["value"] = data["accessToken"]
                    print("  Got token via direct nav!")
                    # Go back to main page for API calls
                    page.goto("https://chatgpt.com", timeout=60000)
                    time.sleep(3)
            except json.JSONDecodeError:
                print(f"  Not JSON: {body[:200]}")

        if not access_token["value"]:
            print("\n  ERROR: Could not get token. Please paste the Bearer token manually.")
            browser.close()
            sys.exit(1)

        token = access_token["value"]
        print(f"\n  Token: {token[:50]}...")

        def api_get(path):
            try:
                result = page.evaluate("""
                    async ([path, token]) => {
                        const resp = await fetch('/backend-api' + path, {
                            headers: { 'Authorization': 'Bearer ' + token },
                            credentials: 'include'
                        });
                        const text = await resp.text();
                        try {
                            return { status: resp.status, data: JSON.parse(text) };
                        } catch(e) {
                            return { status: resp.status, error: 'not_json', body: text.substring(0, 300) };
                        }
                    }
                """, [path, token])
                if result.get("status") == 200 and result.get("data"):
                    return result["data"]
                return {"error": result.get("status"), "body": result.get("body", "")[:200]}
            except Exception as e:
                return {"error": str(e)}

        # Fetch GPTs
        print("\nStep 2: Fetching custom GPTs...")
        for endpoint in ["/gizmos/mine?limit=100", "/gizmos/discovery?category=my_gpts&limit=100"]:
            data = api_get(endpoint)
            if isinstance(data, dict) and "error" not in data:
                save("gizmos", data)
                items = data.get("items", data.get("list", []))
                print(f"  Found {len(items)} GPTs")
                break
            print(f"  {endpoint}: {str(data)[:120]}")

        # Fetch projects
        print("\nStep 3: Fetching projects...")
        projects_data = api_get("/projects?limit=100")
        if isinstance(projects_data, dict) and "error" not in projects_data:
            save("projects_list", projects_data)
            items = projects_data.get("items", projects_data.get("projects", projects_data.get("results", [])))
            if isinstance(items, list):
                print(f"  Found {len(items)} projects")
                for proj in items:
                    name = proj.get("name", proj.get("title", "unknown"))
                    pid = proj.get("id", "?")
                    print(f"  - {name} ({pid})")
                    for sub in ["", "/files", "/conversations?limit=100"]:
                        sub_data = api_get(f"/projects/{pid}{sub}")
                        if sub_data and "error" not in sub_data:
                            label = sub.replace("/", "_").replace("?limit=100", "") or "_detail"
                            save(f"project_{pid}{label}", sub_data)
                        time.sleep(0.3)
        else:
            print(f"  {str(projects_data)[:200]}")

        # Fetch GPT details
        print("\nStep 4: Fetching GPT details...")
        gpt_ids = set()
        for f in sorted(glob.glob(os.path.join(os.path.dirname(os.path.abspath(__file__)), "conversations-*.json"))):
            for c in json.load(open(f)):
                if c.get("gizmo_id"):
                    gpt_ids.add(c["gizmo_id"])

        print(f"  {len(gpt_ids)} unique GPT IDs")
        for gid in sorted(gpt_ids):
            detail = api_get(f"/gizmos/{gid}")
            if detail and "error" not in detail:
                gizmo = detail.get("gizmo", detail)
                name = gizmo.get("display", {}).get("name", gizmo.get("name", "?"))
                print(f"  OK: {name} ({gid})")
                save(f"gizmo_{gid}", detail)
            else:
                print(f"  FAIL: {gid} -> {str(detail)[:80]}")
            time.sleep(0.5)

        browser.close()
        print(f"\nDone! All data saved to: {OUTPUT_DIR}")

if __name__ == "__main__":
    main()
