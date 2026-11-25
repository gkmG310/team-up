import sys, json, re, tempfile, threading, subprocess, importlib.util
from pathlib import Path
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

IMPL = Path(r'C:\Users\Administrator\Documents\Codex\三原会话协作试点\implementation')
R2 = Path(r'C:\Users\Administrator\Documents\Codex\三原会话协作试点\design\v2.2.0-k01-k08-r2-candidate')
sys.path.insert(0, str(IMPL / 'src')); sys.path.insert(0, str(IMPL / 'tests'))
from trisession.adapters import build_registry
from trisession.core import Service
from trisession.snapshot import build_snapshot

def make():
    tmp = Path(tempfile.mkdtemp()); root = tmp/'state'
    s = Service(root, build_registry(root, mode='synthetic'), source='synthetic')
    s.bind(role='codex', host='codex-desktop', session_id='c1', account='a', workspace='w', host_version='v', transport='self', harness='codex', actor='codex')
    for role,host,sid in (('dsh','dsh-desktop','d1'),('kimi','kimi-desktop','k1')):
        from datetime import datetime, timezone
        ev={'method':'fixture','checked_at':datetime.now(timezone.utc).isoformat(),'host_version':'v','host':host,'session_id':sid,'verified':True}
        s.bind(role=role,host=host,session_id=sid,account='a',workspace='w',host_version='v',transport='synthetic',harness=role,evidence=ev,verified=True,actor='codex')
    task=s.create_task(title='Kimi 窗口联调')['task']['task_id']; s.dispatch(task_id=task)
    return s,task

def sh(value, n=8):
    import hashlib
    return hashlib.sha256(str(value).encode()).hexdigest()[:n].upper()

def convert(snap):
    agents=[]
    for agent in snap.get('agents') or []:
        assignment=agent.get('assignment') or {}
        attempt=assignment.get('currentAttemptId') or ''
        host_ref='HOST-'+sh(agent.get('sessionRef','x'))
        branch={'agentId':agent.get('id'),'hostRef':host_ref,'sessionRef':agent.get('sessionRef'),'attemptId':attempt,'assignmentId':assignment.get('id')}
        receipts=[]
        for r in agent.get('receipts') or []:
            kind = 'returned' if r.get('kind') == 'returned' else 'progress'
            rr=dict(r); rr['kind']=kind; rr['attemptId']=r.get('attemptId') or attempt; rr['branchBinding']=branch
            receipts.append(rr)
        acceptances=[]
        for a in agent.get('acceptances') or []:
            aa=dict(a); aa['branchBinding']=branch; acceptances.append(aa)
        agents.append({**agent,'hostRef':host_ref,'receipts':receipts,'acceptances':acceptances,'subagents':[],
                       'assignment':{**assignment,'stage':assignment.get('stage') or {}}})
    source=snap.get('source') or {}
    task=snap.get('task') or {}
    return {
      'contractVersion':'2.2.0','contractStatus':'candidate-awaiting-dsh-confirmation','synthetic':True,
      'scenarioId':'KIMI-WINDOW-1','snapshotAt':snap.get('snapshotAt'),
      'source':{'kind':'synthetic','origin':'offline-fixture','snapshotId':'SNAPSHOT-'+sh(source.get('snapshotId')), 'connectedToNativeSessions':False,'testFixture':True},
      'pilot':{'productionOwner':(snap.get('pilot') or {}).get('productionOwner','Codex 产品官'),'scopeAuthority':'codex','nativeContextGoal':True,'sessions':(snap.get('pilot') or {}).get('sessions',{})},
      'backendMissingForProduction':snap.get('backendMissingForProduction') or [],
      'task':{'id':task.get('id'),'round':task.get('round',1),'title':task.get('title'),'goal':task.get('goal') or task.get('title'),'originator':'codex','stage':{'current':1,'total':1,'label':'联调'},'updatedAt':task.get('updatedAt')},
      'agents':agents,'userActions':[], 'messages':[], 'contractCases':[], 'exceptions':[], 'extensionScenario':None,
    }

s,task=make(); snap=build_snapshot(s,task); data=convert(snap); print("DBG",[(a.get("id"),a.get("hostRef"),a.get("sessionRef"),a.get("activity"),len(a.get("receipts") or [])) for a in data["agents"]])
# temp app dir copy R2 assets
app=Path(tempfile.mkdtemp())
for name in ('index.html','styles.css','app.js','public-projection.js'):
    data_bytes=(R2/name).read_bytes()
    if name == 'app.js':
        data_bytes=data_bytes.replace(b'const card = element("article", card agent-card', b'const card = element("article", card agent-card')
        data_bytes=data_bytes.replace(b'card.dataset.scenario = scope;', b'card.dataset.scenario = scope; card.dataset.debug = JSON.stringify(evaluatedBranch);')
    (app/name).write_bytes(data_bytes)
class H(BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def do_GET(self):
        if self.path in ('/','/index.html'):
            body=(app/'index.html').read_bytes(); typ='text/html'
        elif self.path=='/snapshot.js':
            body=('window.SANYUAN_SAMPLE = '+json.dumps(data,ensure_ascii=False)+';\n').encode(); typ='text/javascript'
        else:
            name=self.path.lstrip('/').split('?')[0]; fp=app/name
            if not fp.exists(): self.send_response(404); self.end_headers(); return
            body=fp.read_bytes(); typ='text/javascript' if name.endswith('.js') else 'text/css'
        self.send_response(200); self.send_header('Content-Type',typ+'; charset=utf-8'); self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body)
srv=ThreadingHTTPServer(('127.0.0.1',0),H); srv.daemon_threads=True; threading.Thread(target=srv.serve_forever,daemon=True).start()
edge=next((p for p in (r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',r'C:\Program Files\Microsoft\Edge\Application\msedge.exe') if Path(p).exists()),None)
p=subprocess.run([edge,'--headless=new','--disable-gpu','--no-first-run','--virtual-time-budget=4000','--dump-dom',f'http://127.0.0.1:{srv.server_address[1]}/'],capture_output=True,text=True,encoding='utf-8',timeout=60)
srv.shutdown(); srv.server_close()
dom=p.stdout
print('len',len(dom),'agent-card',dom.count('agent-card'),'fatal',dom.count('fatal-message'),'status-agents',re.findall(r'status-[a-z-]+',dom)[:10])
print('fatal text', '只读快照缺失' in dom)
print('agent names', [x for x in ('Codex','DSH','Kimi') if x in dom])
Path(r'C:\Users\Administrator\Documents\Codex\三原会话协作试点\implementation\runs\kimi-window-spike.html').write_text(dom,encoding='utf-8')
