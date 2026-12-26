# 仓库反腐烂审查准入清单

提交或合入前运行：

```bash
python scripts/repo_hygiene_check.py
python -m unittest tests.test_v071_repo_hygiene tests.test_v070_env_sync_and_reloader -v
```

门禁返回非零即停止合入，按输出的 `file:line` 修复后重跑。

- [ ] **文档死链**：检查 `README.md`、`README.zh-CN.md`（及其他 `README.*.md`）、`docs/*.md` 的 Markdown 与 HTML 本地相对链接；目标必须真实存在。外链、`mailto:`、纯锚点和围栏代码示例不参与检查。
- [ ] **双语 README 同步**：两份 README 的版本徽章与基线版本都严格等于 `src/teamupd/__init__.py` 的 `VERSION`；改版本时同提交更新两处，不保留上一基线。
- [ ] **无主过程文档拦截**：仓库根目录和 `docs/` 不得出现 `tmp_*`、`scratch_*`、`*_DRAFT.md`、`HANDOFF-*.md`；临时材料留在任务系统或工作区外，长期文档必须有明确维护归属。
- [ ] **AI 施工噪音拦截**：`src/` 与 `scripts/` 的 Python 注释不得含 `# Wave 1:`、`# Step 2.1:`、`# Batch 3:` 等施工波次编号；保留解释当前机制的有效注释，以及正常版本号、P0–P2 优先级和历史 R9 引用。
- [ ] **Windows 无闪窗**：所有 `subprocess.Popen` / `subprocess.run` 必须传 `creationflags`，或解包 `windows_no_window_kwargs()` / 明确的 `options`；仅限显式 POSIX 分支或门禁中的极小 POSIX 函数白名单可省略。禁止为绕过扫描新增宽泛白名单。
- [ ] **换版快照闭包**：从 `teamupd.__main__` 与 `teamupd.reloader` 追踪 `teamupd` / `trisession` 本地传递依赖，并核对 Workbench HTML 资产（含 `window-status.js` → `workbench.js` 替换）；所有实体运行时文件必须列入 `REQUIRED_SNAPSHOT_FILES` 且真实存在。新增核心模块同时加入 `_STAGING_IMPORT_MODULES`，用真实换版测试验证回滚快照完整。

人工复核：新增或改名源码、文档、静态资产时，同步更新 [architecture.md](architecture.md) 的入口符号、不变量与主回归路径。
