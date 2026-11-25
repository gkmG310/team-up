from pathlib import Path
from datetime import datetime, timezone
import json
import sys
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent
URL = (ROOT / 'index.html').as_uri()
EDGE = r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe'
WIDTHS = (1120, 560, 420, 320, 210)
CASES = {
    'normal': '',
    'old_reply_before_message': 'let m=d.messages.find(x=>x.id==="Q-014");m.sentAt="2026-11-18T14:32:12+08:00";m.acknowledgedAt="2026-11-18T14:32:13+08:00";',
    'unrelated_reply_binding': 'd.agents.find(x=>x.id==="kimi").receipts[0].messageBinding.messageId="UNRELATED";',
    'missing_dispatch_receipt': 'delete d.messages.find(x=>x.id==="Q-014").dispatchReceipt;',
    'old_message_unrelated_new_acceptance': 'let a=d.agents.find(x=>x.id==="kimi"),r=structuredClone(a.receipts[0]),v=structuredClone(a.acceptances[0]);r.id="R-K-10";r.time="2026-11-18T14:32:15+08:00";r.messageBinding.messageId="UNRELATED";a.receipts.push(r);v.id="CA-K-10";v.receiptId=r.id;v.acceptedAt="2026-11-18T14:32:17+08:00";a.acceptances.push(v);',
    'duplicate_agent': 'let a=structuredClone(d.agents.find(x=>x.id==="kimi"));a.assignment.currentAttemptId="OTHER";a.acceptances=[];d.agents.push(a);',
    'normalized_duplicate_agent': 'let a=structuredClone(d.agents.find(x=>x.id==="kimi"));a.id="ｋｉｍｉ";a.assignment.currentAttemptId="OTHER";a.acceptances=[];d.agents.push(a);',
    'stop_whitespace_ids': 'let s=d.exceptions.find(x=>x.id==="EX-D-05").stop;s.host.eventId=" ";s.subtasks[0].id=" ";s.expectedSubtaskIds=[" "];s.subtasks[0].eventId="  ";s.pendingWritesEvidence.eventId="   ";',
    'stop_normalized_duplicate_event': 'let s=d.exceptions.find(x=>x.id==="EX-D-05").stop;s.subtasks[0].eventId="  "+s.host.eventId+"  ";',
    'stop_missing_inventory': 'delete d.exceptions.find(x=>x.id==="EX-D-05").stop.expectedSubtaskIds;',
    'stop_empty_inventory': 'let s=d.exceptions.find(x=>x.id==="EX-D-05").stop;s.expectedSubtaskIds=[];s.subtasks=[];s.stoppedAt=s.host.stoppedAt;',
    'stop_wrong_scope': 'd.exceptions.find(x=>x.id==="EX-D-05").stop.host.attemptId="OTHER";',
    'stop_early_readback': 'd.exceptions.find(x=>x.id==="EX-D-05").stop.pendingWritesEvidence.checkedAt="2026-11-18T14:25:59+08:00";',
    'missing_action_branch': 'delete d.userActions[0].branch;',
    'missing_action_evidence': 'delete d.userActions[0].evidence;',
    'hash_array': 'let h=d.agents.find(x=>x.id==="kimi").receipts[0].receiptHash;h.actualSha256=[h.actualSha256];',
    'artifact_hash_array': 'let a=d.agents.find(x=>x.id==="kimi").receipts[0].artifacts[0];a.sha256=[a.sha256];',
    'acceptance_hash_array': 'let h=d.agents.find(x=>x.id==="kimi").acceptances[0].artifactHashes;h["focus-order"]=[h["focus-order"]];',
    'hash_missing': 'd.agents.find(x=>x.id==="kimi").receipts[0].receiptHash.actualSha256=null;',
    'hash_mismatch': 'd.agents.find(x=>x.id==="kimi").receipts[0].receiptHash.actualSha256="0".repeat(64);',
    'whitespace_acceptance_id': 'd.agents.find(x=>x.id==="kimi").acceptances[0].id=" ";',
    'duplicate_acceptance_unproven': 'let a=d.agents.find(x=>x.id==="kimi");a.acceptances.push(structuredClone(a.acceptances[0]));',
    'duplicate_acceptance_verified': 'let a=d.agents.find(x=>x.id==="kimi");a.acceptances[0].sourceRef="SIM-CODEX";a.acceptances[0].sourceVerified=true;a.acceptances.push(structuredClone(a.acceptances[0]));',
    'duplicate_acceptance_conflict': 'let a=d.agents.find(x=>x.id==="kimi");a.acceptances[0].sourceRef="SIM-CODEX";a.acceptances[0].sourceVerified=true;let v=structuredClone(a.acceptances[0]);v.artifactHashes["focus-order"]="0".repeat(64);a.acceptances.push(v);',
    'blocked_kimi': 'd.agents.find(x=>x.id==="kimi").activity.state="blocked";',
    'other_exception_type': 'd.exceptions.find(x=>x.id==="EX-D-02").type="not-timeout";',
    'new_return': 'let a=d.agents.find(x=>x.id==="kimi"),r=structuredClone(a.receipts[0]);r.id="R-K-NEW";r.time="2026-11-18T14:32:15+08:00";a.receipts.push(r);',
    'equal_time_sequence': 'let a=d.agents.find(x=>x.id==="kimi");a.receipts[0].sequence=1;let r=structuredClone(a.receipts[0]);r.id="SECOND";r.sequence=2;a.receipts.push(r);',
}

INSPECT = '''() => {
  const text = s => document.querySelector(s)?.innerText || '';
  const cards = [...document.querySelectorAll('#agent-progress .agent-card')].filter(e => (e.dataset.agent || '').normalize('NFKC').trim() === 'kimi');
  const keys = [...document.querySelectorAll('details')].map(e => e.dataset.detailKey);
  return {
    mainCount: document.querySelectorAll('#agent-progress .agent-card').length,
    extraCount: document.querySelectorAll('#extension-scenario .agent-card').length,
    action: text('#user-actions .action-card'),
    cards: cards.map(e => ({status:e.querySelector('.agent-header .status-badge')?.innerText || '',text:e.innerText,artifacts:[...e.querySelectorAll('.artifact-state')].map(x=>x.innerText)})),
    message: text('#handoffs .message-card'),
    messageSummary: text('#handoffs .message-card summary .status-badge'),
    stopUnknown: text('#exceptions .exception-card:nth-child(1)'),
    stopConfirmed: text('#exceptions .exception-card:nth-child(2)'),
    keysUnique: keys.every(Boolean) && new Set(keys).size === keys.length,
    laterSectionsPresent: !!document.querySelector('#agent-progress .agent-card') && !!document.querySelector('#exceptions .exception-card')
  };
}'''


def main():
    report = {'contractVersion': '2.1.0', 'generatedAt': datetime.now(timezone.utc).isoformat(), 'mode': 'file://, Playwright offline=true, Edge headless', 'checks': [], 'layouts': [], 'keyboard': [], 'requests': [], 'pageErrors': [], 'consoleErrors': [], 'screenshots': ['evidence-1120.png', 'evidence-420.png', 'evidence-four-cards.png']}

    def check(name, passed, expected, actual):
        report['checks'].append({'case': name, 'expected': expected, 'actual': actual, 'pass': bool(passed)})

    def listen(page):
        page.on('request', lambda req: report['requests'].append(req.url))
        page.on('pageerror', lambda error: report['pageErrors'].append(str(error)))
        page.on('console', lambda msg: report['consoleErrors'].append(msg.text) if msg.type == 'error' else None)

    fixture = json.loads((ROOT / 'sample-scenario.json').read_text(encoding='utf-8'))
    wrapper = (ROOT / 'sample-data.js').read_text(encoding='utf-8')
    embedded = json.loads(wrapper.removeprefix('window.SANYUAN_SAMPLE = ').removesuffix(';\n'))
    check('sample parity', fixture == embedded, 'JSON 与 JS 包装对象一致', {'equal': fixture == embedded})
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=EDGE, headless=True, args=['--disable-background-networking', '--no-first-run'])
        report['browserVersion'] = browser.version
        for name, mutation in CASES.items():
            context = browser.new_context(viewport={'width': 1120, 'height': 800}, offline=True, device_scale_factor=1)
            page = context.new_page()
            listen(page)
            local_errors = []
            page.on('pageerror', lambda error: local_errors.append(str(error)))
            if mutation:
                page.add_init_script(script='Object.defineProperty(window,"SANYUAN_SAMPLE",{configurable:true,set(d){' + mutation + ';Object.defineProperty(window,"SANYUAN_SAMPLE",{value:d,writable:true,configurable:true})}})')
            page.goto(URL, wait_until='load')
            page.evaluate("document.querySelectorAll('details').forEach(x => x.open = true)")
            state = page.evaluate(INSPECT)
            cards = state['cards']
            status = cards[0]['status'] if cards else ''
            branch = cards[0]['text'] if cards else ''
            action = state['action']
            message = state['message']
            extra = state['stopConfirmed']
            check(name + ':渲染', not local_errors and state['laterSectionsPresent'], '无页面异常，后续区域保留', {'errors': local_errors, 'laterSectionsPresent': state['laterSectionsPresent']})
            if name == 'normal':
                ok = state['mainCount'] == 3 and state['extraCount'] == 4 and all(x in branch for x in ('已交回', '已验收', 'CA-K-09')) and state['messageSummary'] == '已验收' and '待审批' in action and '宿主及子任务已确认停写' in extra
                check(name + ':正对照', ok, '三卡四卡；同一交回已验收；消息已验收；待审批；确认停写', state)
            elif name == 'old_reply_before_message':
                ok = state['messageSummary'] == '待核' and '已送达' in message and '回复回执待核' in message and 'Codex 待核' in message and 'CA-K-09' not in message
                check(name + ':时序', ok, '传输已送达，交回和验收待核，不引用旧验收', {'summary': state['messageSummary'], 'message': message})
            elif name in ('unrelated_reply_binding', 'missing_dispatch_receipt'):
                check(name + ':绑定', state['messageSummary'] == '待核' and 'CA-K-09' not in message, '无逐消息绑定不得继承验收', {'summary': state['messageSummary'], 'message': message})
            elif name == 'old_message_unrelated_new_acceptance':
                check(name + ':旧消息', state['messageSummary'] != '已验收' and 'CA-K-10' not in message, '旧消息不能继承新回执验收', {'summary': state['messageSummary'], 'message': message})
            elif name in ('duplicate_agent', 'normalized_duplicate_agent'):
                ok = len(cards) == 2 and all(c['status'] == '身份待核' and all(v == '身份待核' for v in c['artifacts']) for c in cards) and '身份待核' in action and '批准合并' not in action and state['messageSummary'] == '身份待核' and state['keysUnique']
                check(name + ':身份', ok, '两个卡片、工件、待办、消息身份待核；详情键唯一', {'cards': cards, 'action': action, 'messageSummary': state['messageSummary'], 'keysUnique': state['keysUnique']})
            elif name.startswith('stop_'):
                valid = name == 'stop_empty_inventory'
                ok = ('宿主及子任务已确认停写' in extra) if valid else ('停写证据待核' in extra and '宿主及子任务已确认停写' not in extra)
                check(name + ':停写', ok, '明确空清单可验证；空白、冲突或缺清单均待核', extra)
            elif name in ('missing_action_branch', 'missing_action_evidence'):
                check(name + ':缺字段', '待核' in action and '批准合并' not in action, '待办待核并锁定，其他区域正常', action)
            elif name in ('hash_array', 'artifact_hash_array', 'acceptance_hash_array', 'hash_missing'):
                ok = status == '待核' and '待核' in action and '批准合并' not in action and '哈希不匹配' not in branch
                check(name + ':哈希类型', ok, '受影响分支待核，不错误声称哈希不匹配', {'card': branch, 'action': action})
            elif name == 'hash_mismatch':
                check(name + ':真实比较', status == '待核' and '哈希不匹配' in branch, '两个合法字符串不同才显示哈希不匹配', branch)
            elif name in ('whitespace_acceptance_id', 'duplicate_acceptance_unproven', 'duplicate_acceptance_conflict'):
                check(name + ':验收ID', status == '待核' and '批准合并' not in action, '空白或无法证明的重复/冲突待核', {'card': branch, 'action': action})
            elif name == 'duplicate_acceptance_verified':
                check(name + ':幂等', status == '已验收' and '待审批' in action, '合成的同来源已验证、同 ID 同内容可去重', {'card': branch, 'action': action})
            elif name == 'blocked_kimi':
                check(name + ':锁定', '阻塞' in action and '仅合并当前尝试' not in action and '批准合并' not in action, '阻塞时原始合并提示不作为操作指引', action)
            elif name == 'other_exception_type':
                check(name + ':未知异常', '异常类型待核' in state['stopUnknown'] and '超时，停写待确认' not in state['stopUnknown'], '未知类型保守待核，不称超时', state['stopUnknown'])
            elif name in ('new_return', 'equal_time_sequence'):
                check(name + ':新交回', '待重新验收' in branch and '批准合并' not in action, '新交回或更高合法序号使旧验收失效', {'card': branch, 'action': action})
            context.close()
        for width in WIDTHS:
            context = browser.new_context(viewport={'width': width, 'height': 800}, offline=True, device_scale_factor=1)
            page = context.new_page()
            listen(page)
            page.goto(URL, wait_until='load')
            if width in (1120, 420):
                page.screenshot(path=str(ROOT / f'evidence-{width}.png'))
            if width == 1120:
                page.set_viewport_size({'width': 1120, 'height': 1650})
                page.evaluate("document.documentElement.style.scrollBehavior='auto';document.getElementById('extension-scenario').scrollIntoView({block:'start'})")
                page.screenshot(path=str(ROOT / 'evidence-four-cards.png'))
                page.set_viewport_size({'width': 1120, 'height': 800})
                page.evaluate('window.scrollTo(0,0)')
            page.locator('#toggle-details').click()
            layout = page.evaluate('''() => { const d=document.documentElement; return {width:innerWidth,clientWidth:d.clientWidth,scrollWidth:d.scrollWidth,main:document.querySelectorAll('#agent-progress .agent-card').length,extra:document.querySelectorAll('#extension-scenario .agent-card').length,details:document.querySelectorAll('details').length,open:document.querySelectorAll('details[open]').length}; }''')
            page.evaluate('window.scrollTo(0,Math.floor(document.documentElement.scrollHeight/2))')
            badge = page.locator('.synthetic-badge').evaluate('''e=>{const r=e.getBoundingClientRect(),hit=document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);return {text:e.innerText,visible:r.top>=0&&r.bottom<=innerHeight&&r.left>=0&&r.right<=innerWidth,hit:hit===e||e.contains(hit)};}''')
            layout['badge'] = badge
            report['layouts'].append(layout)
            check(f'layout-{width}', layout['scrollWidth'] <= layout['clientWidth'] and layout['main'] == 3 and layout['extra'] == 4 and layout['open'] == layout['details'] and badge['visible'] and badge['hit'] and badge['text'] == '合成演示 · 未连接原会话', '三卡四卡全展开，无横向溢出，滚动后合成标识可见可命中', layout)
            summary = page.locator('#extension-scenario .agent-card[data-agent="extension"] summary').first
            summary.scroll_into_view_if_needed()
            summary.focus()
            for key in ('Enter', 'Space'):
                before = summary.evaluate('''e=>({open:e.parentElement.open,focused:document.activeElement===e})''')
                page.keyboard.press(key)
                page.wait_for_timeout(80)
                after = summary.evaluate('''e=>{const r=e.getBoundingClientRect(),h=document.querySelector('.app-header').getBoundingClientRect();return {open:e.parentElement.open,focused:document.activeElement===e,visible:r.top>=h.bottom&&r.bottom<=innerHeight};}''')
                result = {'width': width, 'key': key, 'before': before, 'after': after}
                report['keyboard'].append(result)
                check(f'keyboard-{width}-{key}', after['open'] != before['open'] and after['focused'] and after['visible'], '切换状态，焦点保留且不被粘性头部遮挡', result)
            context.close()
        browser.close()
    external = sorted(set(x for x in report['requests'] if x.lower().startswith(('http:', 'https:'))))
    check('offline requests', not external, '无 HTTP(S) 请求', external)
    check('console and page errors', not report['consoleErrors'] and not report['pageErrors'], '无控制台错误及页面异常', {'console': report['consoleErrors'], 'page': report['pageErrors']})
    report['status'] = 'pass' if all(x['pass'] for x in report['checks']) else 'fail'
    report['passed'] = sum(x['pass'] for x in report['checks'])
    report['total'] = len(report['checks'])
    (ROOT / 'self-check-evidence.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({'status': report['status'], 'passed': report['passed'], 'total': report['total'], 'failed': [x for x in report['checks'] if not x['pass']], 'layouts': report['layouts'], 'pageErrors': report['pageErrors'], 'consoleErrors': report['consoleErrors'], 'external': external}, ensure_ascii=True))
    return 0 if report['status'] == 'pass' else 1


if __name__ == '__main__':
    sys.exit(main())
