from pathlib import Path
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import urllib.request
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent
EDGE = os.environ.get("SANYUAN_EDGE", r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
NODE = os.environ.get("SANYUAN_NODE") or shutil.which("node") or shutil.which("node.cmd")
if not NODE:
    raise SystemExit("未找到 Node.js；请将 node 加入 PATH，或设置 SANYUAN_NODE。")
CANARIES = [
    "PRIVATE-MESSAGE-CANARY",
    "PRIVATE-REPLY-CANARY",
    "PRIVATE-RECEIPT-CANARY",
    "SESSION-PRIVATE-CANARY",
    "C:/PRIVATE-FIXTURE/DO-NOT-RENDER",
]
LEGACY_LABELS = """
document.addEventListener('DOMContentLoaded', function () {
  var header = document.querySelector('.synthetic-badge');
  if (header) header.textContent = '真实只读 · 桥接未连接';
});
"""


def projected_payload(fixture_name="projected_verified"):
    node_script = "const fs=require('fs');const api=require(process.argv[1]);const doc=JSON.parse(fs.readFileSync(process.argv[2],'utf8'));const name=process.argv[3];process.stdout.write(JSON.stringify(api.projectPublicSnapshot(doc.fixtures[name])));"
    result = subprocess.run([NODE, "-e", node_script, str(ROOT / "public-projection.js"), str(ROOT / "projection-fixtures.json"), fixture_name], check=True, capture_output=True, text=True, encoding="utf-8")
    return result.stdout


def main():
    report = {
        "contractVersion": "2.2.0",
        "contractStatus": "candidate-awaiting-dsh-confirmation",
        "dshConfirmation": "pending",
        "integrationApproved": False,
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "mode": "loopback HTTP, in-memory synthetic public projection, Headless Edge",
        "runtime": {"python": sys.executable, "node": NODE, "edge": EDGE, "nodeDiscovery": "SANYUAN_NODE or PATH"},
        "checks": [],
        "requests": [],
        "pageErrors": [],
        "consoleErrors": [],
    }

    def check(name, passed, expected, actual):
        report["checks"].append({"case": name, "expected": expected, "actual": actual, "pass": bool(passed)})

    snapshot = projected_payload()
    malformed_snapshot = projected_payload("k02_malformed_public_scalars")
    issue_snapshot = projected_payload("k02_projection_issue_injection")
    contextual_snapshot = projected_payload("k02_contextual_enum_misuse")
    nested_snapshot = projected_payload("k02_nested_invalid_structures")
    snapshot_js = "window.SANYUAN_SAMPLE=" + snapshot + ";window.SANYUAN_SNAPSHOT_SOURCE='real';window.SANYUAN_CONNECTED=false;"
    html = (ROOT / "index.html").read_text(encoding="utf-8").replace(
        '<script defer src="app.js"></script>',
        '<script defer src="app.js"></script><script defer src="labels.js"></script>',
    )
    assets = {
        "/": (html.encode("utf-8"), "text/html; charset=utf-8"),
        "/index.html": (html.encode("utf-8"), "text/html; charset=utf-8"),
        "/snapshot.js": (snapshot_js.encode("utf-8"), "application/javascript; charset=utf-8"),
        "/malformed-snapshot.js": (("window.SANYUAN_SAMPLE=" + malformed_snapshot + ";").encode("utf-8"), "application/javascript; charset=utf-8"),
        "/issue-snapshot.js": (("window.SANYUAN_SAMPLE=" + issue_snapshot + ";").encode("utf-8"), "application/javascript; charset=utf-8"),
        "/contextual-snapshot.js": (("window.SANYUAN_SAMPLE=" + contextual_snapshot + ";").encode("utf-8"), "application/javascript; charset=utf-8"),
        "/nested-snapshot.js": (("window.SANYUAN_SAMPLE=" + nested_snapshot + ";").encode("utf-8"), "application/javascript; charset=utf-8"),
        "/public-projection.js": ((ROOT / "public-projection.js").read_bytes(), "application/javascript; charset=utf-8"),
        "/app.js": ((ROOT / "app.js").read_bytes(), "application/javascript; charset=utf-8"),
        "/styles.css": ((ROOT / "styles.css").read_bytes(), "text/css; charset=utf-8"),
        "/labels.js": (LEGACY_LABELS.encode("utf-8"), "application/javascript; charset=utf-8"),
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            if path not in assets:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body, content_type = assets[path]
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    try:
        with urllib.request.urlopen(url + "snapshot.js", timeout=5) as response:
            body = response.read().decode("utf-8")
            content_type = response.headers.get("Content-Type", "")
        leaked = [item for item in CANARIES if item in body]
        full_hash = bool(re.search(r"[0-9a-fA-F]{64}", body))
        windows_path = bool(re.search(r"[A-Za-z]:[\\/]", body))
        private_keys = [key for key in ("receiptHash", "artifactHashes", "sessionKey", "writeScope", '"path"') if key in body]
        check("public response sanitization", not leaked and not full_hash and not windows_path and not private_keys, "/snapshot.js 响应本身无正文 canary、完整哈希、路径或原始会话字段", {"canaries": leaked, "fullHash": full_hash, "windowsPath": windows_path, "privateKeys": private_keys})
        check("snapshot content type", "javascript" in content_type, "同源快照以 JavaScript 返回", content_type)
        public_object = json.loads(snapshot)
        check("projection issue free positive fixture", public_object.get("projectionIssues") == [], "正对照公开投影无结构问题", public_object.get("projectionIssues"))
        with urllib.request.urlopen(url + "malformed-snapshot.js", timeout=5) as response:
            malformed_body = response.read().decode("utf-8")
        malformed_object = json.loads(malformed_snapshot)
        malformed_leaks = [item for item in ("TEST-NON-STATE", "a" * 64, "Z:/TEST-FIXTURE/NOT-A-TIMESTAMP.txt") if item in malformed_body]
        check("K02 malformed response sanitization", not malformed_leaks, "非法标量中的完整摘要、路径和枚举原文不进入同源响应", malformed_leaks)
        malformed_issues = malformed_object.get("projectionIssues", [])
        check("K02 malformed response issues", "round" not in malformed_object["task"] and "state" not in malformed_object["messages"][0] and "acknowledgedAt" not in malformed_object["messages"][0] and all(item in malformed_issues for item in ("task.round", "messages[0].state", "messages[0].acknowledgedAt")), "非法值丢弃且响应保留固定脱敏问题路径", malformed_issues)
        with urllib.request.urlopen(url + "issue-snapshot.js", timeout=5) as response:
            issue_body = response.read().decode("utf-8")
        issue_object = json.loads(issue_snapshot)
        issue_leaks = [item for item in ("a" * 64, "f" * 64, "1" * 64, "PRIVATE-MESSAGE-CANARY", "SESSION-PRIVATE-CANARY", "PRIVATEORIGINALREF") if item in issue_body]
        check("K02 projection issue response sanitization", not issue_leaks and issue_object["projectionIssues"] == ["projectionIssues", "messages[0].state"], "问题字符串通道不回显摘要、canary 或原始引用", {"leaks": issue_leaks, "issues": issue_object["projectionIssues"]})
        with urllib.request.urlopen(url + "contextual-snapshot.js", timeout=5) as response:
            response.read()
        contextual_object = json.loads(contextual_snapshot)
        contextual_paths = ("agents[0].activity.state", "messages[0].state", "exceptions[0].type", "exceptions[1].stop.state")
        check("K02 contextual enum response", all(path in contextual_object["projectionIssues"] for path in contextual_paths) and "state" not in contextual_object["messages"][0] and "type" not in contextual_object["exceptions"][0], "同源响应按结构路径拒绝非法枚举", contextual_object["projectionIssues"])
        with urllib.request.urlopen(url + "nested-snapshot.js", timeout=5) as response:
            nested_body = response.read().decode("utf-8")
        nested_object = json.loads(nested_snapshot)
        check("K02 nested structure response", "PRIVATE-MESSAGE-CANARY" not in nested_body and all(path in nested_object["projectionIssues"] for path in ("userActions[0].cancelEvidence", "agents[0].activity")), "非法嵌套结构脱敏且保留可二次投影的问题", nested_object["projectionIssues"])
        portable_source = (ROOT / "same-origin-check.py").read_text(encoding="utf-8")
        check("K08 portable Node discovery", not re.search(r"NODE\s*=\s*r?[\"'][A-Za-z]:", portable_source) and 'shutil.which("node")' in portable_source, "同源复跑不依赖固定 Node 路径", NODE)

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=EDGE, headless=True, args=["--disable-background-networking", "--no-first-run"])
            context = browser.new_context(viewport={"width": 420, "height": 800}, device_scale_factor=1)
            page = context.new_page()
            page.on("request", lambda request: report["requests"].append(request.url))
            page.on("pageerror", lambda error: report["pageErrors"].append(str(error)))
            page.on("console", lambda message: report["consoleErrors"].append(message.text) if message.type == "error" else None)
            page.goto(url, wait_until="load")
            page.wait_for_timeout(150)
            page.evaluate("document.querySelectorAll('details').forEach(x => x.open = true)")
            page.evaluate("window.scrollTo(0,Math.floor(document.documentElement.scrollHeight/2))")
            state = page.evaluate("""() => {
              const d = document.documentElement;
              const badge = document.querySelector('.synthetic-badge');
              const r = badge.getBoundingClientRect();
              const hit = document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);
              const csp = document.querySelector('meta[http-equiv="Content-Security-Policy"]').content;
              return {
                cards: document.querySelectorAll('#agent-progress .agent-card').length,
                kimi: document.querySelector('#agent-progress .agent-card[data-agent="kimi"] .agent-header .status-badge')?.innerText || '',
                label: badge.innerText,
                labelVisible: r.top >= 0 && r.bottom <= innerHeight,
                labelHit: hit === badge || badge.contains(hit),
                overflow: d.scrollWidth > d.clientWidth,
                csp,
                scripts: [...document.scripts].map(x => x.src),
                body: document.body.innerText,
                html: d.outerHTML
              };
            }""")
            check("same-origin render", state["cards"] == 3 and state["kimi"] == "已验收" and not state["overflow"], "同源三卡渲染且 420px 无横向溢出", {"cards": state["cards"], "kimi": state["kimi"], "overflow": state["overflow"]})
            check("legacy labels cannot overwrite fixture", state["label"] == "测试夹具 · 模拟真实来源 · 未连接" and state["labelVisible"] and state["labelHit"], "旧 labels.js 不得覆盖测试来源标识，滚动后仍可见", {"label": state["label"], "visible": state["labelVisible"], "hit": state["labelHit"]})
            check("CSP scripts", "script-src 'self'" in state["csp"] and "connect-src 'none'" in state["csp"] and all(item.startswith(url) for item in state["scripts"]), "仅同源脚本且 connect-src none", {"csp": state["csp"], "scripts": state["scripts"]})
            check("public DOM sanitization", not any(item in state["html"] for item in CANARIES) and not re.search(r"[0-9a-fA-F]{64}", state["html"]), "展开 DOM 不含敏感 canary 或完整哈希", None)
            page.screenshot(path=str(ROOT / "same-origin-420.png"))
            csp_page = context.new_page()
            csp_page.on("request", lambda request: report["requests"].append(request.url))
            csp_page.goto(url, wait_until="load")
            inline_executed = csp_page.evaluate("() => {window.__cspInlineExecuted=false;const s=document.createElement('script');s.textContent='window.__cspInlineExecuted=true';document.body.appendChild(s);return window.__cspInlineExecuted;}")
            fetch_blocked = csp_page.evaluate("async () => {try {await fetch(location.origin + '/snapshot.js');return false;} catch (error) {return true;}}")
            report["cspRuntime"] = {"inlineExecuted": inline_executed, "fetchBlocked": fetch_blocked}
            check("CSP runtime enforcement", not inline_executed and fetch_blocked, "实际阻止内联脚本和 fetch，不只检查 CSP 元标签", report["cspRuntime"])
            context.close()
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    local_prefix = url.rstrip("/")
    external = sorted(set(item for item in report["requests"] if not item.startswith(local_prefix)))
    check("loopback requests only", not external, "仅访问本次回环合成服务", external)
    check("console and page errors", not report["consoleErrors"] and not report["pageErrors"], "无控制台错误和页面异常", {"console": report["consoleErrors"], "page": report["pageErrors"]})
    report["status"] = "pass" if all(item["pass"] for item in report["checks"]) else "fail"
    report["passed"] = sum(item["pass"] for item in report["checks"])
    report["total"] = len(report["checks"])
    report["limitations"] = [
        "本次 HTTP 服务仅存在于测试进程内，已关闭；不是 DSH 真实服务或真实三端联动",
        "公开响应由候选共享白名单模块从合成夹具生成，不证明 DSH 后端已实现相同投影",
        "未验证真实 Windows DPI、WebView2 或原会话能力",
    ]
    (ROOT / "same-origin-evidence.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"status": report["status"], "passed": report["passed"], "total": report["total"], "failed": [item for item in report["checks"] if not item["pass"]], "external": external, "pageErrors": report["pageErrors"], "consoleErrors": report["consoleErrors"]}, ensure_ascii=True))
    return 0 if report["status"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
