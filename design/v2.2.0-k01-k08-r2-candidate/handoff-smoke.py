from pathlib import Path
from datetime import datetime, timezone
import json
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent
EDGE = r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe'
fixtures = json.loads((ROOT / 'projection-fixtures.json').read_text(encoding='utf-8'))['fixtures']
checks = []
with sync_playwright() as p:
    browser = p.chromium.launch(executable_path=EDGE, headless=True, args=['--disable-background-networking', '--no-first-run'])
    for name in ['baseline', *fixtures]:
        context = browser.new_context(offline=True, viewport={'width': 420, 'height': 800})
        page = context.new_page()
        errors = []
        external = []
        page.on('pageerror', lambda error: errors.append(str(error)))
        page.on('request', lambda request: external.append(request.url) if request.url.startswith(('http:', 'https:')) else None)
        if name != 'baseline':
            payload = json.dumps(fixtures[name], ensure_ascii=True, separators=(',', ':'))
            page.add_init_script(script='Object.defineProperty(window,"SANYUAN_SAMPLE",{configurable:true,set(_){Object.defineProperty(window,"SANYUAN_SAMPLE",{value:' + payload + ',configurable:true})}})')
        page.goto((ROOT / 'index.html').as_uri(), wait_until='load')
        page.evaluate("document.querySelectorAll('details').forEach(e => e.open = true)")
        html = page.locator('html').evaluate('(e) => e.outerHTML')
        text = page.locator('body').inner_text()
        canaries = ['PRIVATE-MESSAGE-CANARY', 'PRIVATE-REPLY-CANARY', 'PRIVATE-RECEIPT-CANARY', 'SESSION-PRIVATE-CANARY', 'C:/PRIVATE-FIXTURE/DO-NOT-RENDER']
        item = {
            'fixture': name,
            'pageErrors': errors,
            'externalRequests': external,
            'cardCount': page.locator('#agent-progress .agent-card').count(),
            'fatalCount': page.locator('.fatal-message').count(),
            'sourceLabel': page.locator('.synthetic-badge').inner_text(),
            'emptyTaskVisible': '暂无任务' in text,
            'cancelPendingVisible': '取消请求与停写待核' in text,
            'undeliveredVisible': '消息未确认送达' in text,
            'privateCanaryInDom': any(value in html for value in canaries),
            'kimiStatus': page.locator('#agent-progress .agent-card[data-agent="kimi"] .agent-header .status-badge').all_inner_texts(),
            'extensionStatus': page.locator('#agent-progress .agent-card[data-agent="fixture-extension"] .agent-header .status-badge').all_inner_texts(),
        }
        checks.append(item)
        context.close()
    browser.close()
result = {
    'kind': 'handoff-time smoke only; not final acceptance',
    'generatedAt': datetime.now(timezone.utc).isoformat(),
    'environment': 'Windows Edge headless, Playwright offline=true, file://, 420 CSS px',
    'fixtures': checks,
    'limitations': ['不覆盖五档宽度或键盘', '不测试同源 HTTP /snapshot.js', '不连接 DSH 或原会话', '不证明后端投影可信', '不测试真实 Windows DPI 或 WebView2'],
}
(ROOT / 'handoff-smoke.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
print(json.dumps(result, ensure_ascii=True))
