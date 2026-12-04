"""Exercise Kimi Official's browser login state machine without real credentials."""
from pathlib import Path
import shutil
import subprocess
import unittest


class KimiLoginWorkbenchUiTests(unittest.TestCase):
    def test_kimi_keeps_confirmation_and_renewal_rollback_paths_visible(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("Node is unavailable")
        workbench = Path(__file__).resolve().parents[1] / "window" / "kimi_vendor" / "workbench.js"
        js = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(process.argv[1], "utf8");
const stateMachine = source.slice(source.indexOf("  const reauthRoles = "),
    source.indexOf("  function renderQuotaPoolView("));
const pool = {id:"managed", provider:"kimi_official", reauthRole:"kimicode", reauthRegion:"mainland-cn",
              status:"ok", subPools:[{pct:90}]};
const req = [];
const toasts = [];
const renders = [];
const replies = [];
const receipt = "login-" + "a".repeat(24);
const autoReceipt = "login-" + "c".repeat(24);
const confirm = "confirm-" + "b".repeat(32);
let now = 100000;
const context = vm.createContext({
  URL, Date:{now:()=>now}, window: {setTimeout: (fn,ms) => {now += ms; fn();}},
  modeRoles:["kimicode","codex","zcode"], activeView:"quota",
  liveQuotaPoolsData:{pools:[pool]}, normalizeQuotaPoolsArray: value => value || [],
  validPoolSubPools: value => value?.subPools || [],
  showToast: (message,tone) => toasts.push([message,tone]),
  renderQuotaDashboard: () => renders.push(vm.runInContext("poolLoginActivity.get('managed')",context)),
  refreshQuotasApi: async (force, after) => {assert.equal(force,false);assert.equal(after,true);return {pools:[pool]};},
  apiJson: async (url,options) => {
    req.push([url, options?.body ? JSON.parse(JSON.stringify(options.body)) : null]);
    assert.ok(replies.length,"Unexpected authorization or polling request");
    const reply = replies.shift();
    return typeof reply === "function" ? reply() : reply;
  },
});
vm.runInContext(stateMachine,context);
const run = (mode,region,confirmation) => context.requestPoolLogin(pool,region,mode,confirmation);
const active = {ok:true,data:{ok:true,state:"active",loginReceipt:receipt}};
const automatic = {pools:[pool],kimiRenewal:{mode:"renew",state:"active",loginReceipt:autoReceipt,poolId:"managed"}};
const final = result => ({ok:true,data:{ok:true,state:"completed",...result}});
const status = () => vm.runInContext("poolLoginActivity.get('managed')",context);
async function main() {
  replies.push(active,final({renewed:true,quotaRefreshed:true}));
  await run("renew","mainland-cn");
  assert.equal(status().label,"凭据已续期，额度已刷新");
  assert.deepEqual(req[0][1],{role:"kimicode",poolId:"managed",mode:"renew",region:"mainland-cn"});
  assert.deepEqual(toasts.at(-1),["凭据已续期，额度已刷新","ok"]);

  replies.push(active,final({renewed:false,quotaRefreshed:false}));
  await run("renew","mainland-cn");
  assert.equal(status().error,true);
  assert.equal(toasts.at(-1)[1],"warn");

  replies.push({ok:false,status:409,data:{code:"credential_dialog_busy",errorMessage:"raw-must-not-render"}});
  await run("renew","mainland-cn");
  assert.equal(status().errorCode,"credential_dialog_busy");
  assert.equal(status().label.includes("raw-must-not-render"),false);

  const before = req.length;
  await run("switch","global");
  assert.equal(req.length,before);
  assert.equal(status().errorCode,"kimi_region_mismatch");
  replies.push({ok:true,data:{ok:true,state:"confirmation_required",confirmation:confirm}});
  await run("switch","mainland-cn");
  assert.equal(req.length,before+1);
  assert.equal(status().confirmation,confirm);
  assert.equal(Object.hasOwn(req.at(-1)[1],"confirmation"),false);
  assert.equal(context.observeKimiRenewal(automatic,true),true);
  assert.equal(status().confirmation,confirm);
  assert.equal(req.length,before+1);

  replies.push({ok:true,data:{...active.data,pollExpiresAt:now+335000}},
    {ok:true,data:{ok:true,state:"active",verificationUrl:"https://kimi.com.attacker.invalid/code/authorize_device",userCode:"ABCD-1234"}},
    () => {
      assert.equal(context.observeKimiRenewal(automatic,true),true);
      assert.equal(status().receipt,receipt);
      now += 125000;
      return {ok:true,data:{ok:true,state:"active",verificationUrl:"https://www.kimi.com/code/authorize_device",userCode:"ABCD-1234"}};
    },
    final({quotaRefreshed:true}));
  await run("switch","mainland-cn",confirm);
  assert.equal(req[before+1][1].confirmation,confirm);
  assert.equal(renders.filter(row => row?.userCode).length,1);
  assert.equal(renders.find(row => row?.userCode).url,"https://www.kimi.com/code/authorize_device?user_code=ABCD-1234");
  assert.equal(status().label,"Kimi 授权已完成，额度已刷新");
  assert.equal(toasts.some(([message]) => message.includes("ABCD-1234")),false);

  const beforeSidecar = req.length;
  replies.push(final({renewed:true,quotaRefreshed:true}));
  assert.equal(context.observeKimiRenewal(automatic,true),true);
  assert.equal(context.observeKimiRenewal(automatic,true),true);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(context.observeKimiRenewal(automatic,true),true);
  assert.deepEqual(req.slice(beforeSidecar),[["/api/ops/credential-dialog?receipt="+autoReceipt,null]]);
  assert.equal(status().label,"凭据已续期，额度已刷新");
  replies.push({ok:true,data:{...active.data,pollExpiresAt:now}});
  await run("renew","mainland-cn");
  assert.equal(status().label,"等待授权结果超时，请检查宿主或稍后刷新。");
  assert.equal(replies.length,0);
}
main().catch(error => {console.error(error);process.exitCode=1;});
"""
        result = subprocess.run(
            [node, "-e", js, str(workbench)], capture_output=True, encoding="utf-8", timeout=20,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)
