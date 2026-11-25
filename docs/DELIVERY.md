# 交付说明（返修轮）

## 交付物

| 项 | 路径 |
| --- | --- |
| 实现源码 | `implementation/src/trisession/` |
| 桥接协议与仿真器 | `implementation/bridges/` |
| 独立只读窗口 | `implementation/window/`（冻结设计 `window/vendor/` + `window/FROZEN.json`） |
| 回归用例 | `implementation/tests/`、`implementation/scripts/run_scenarios.py` |
| 文档 | `README.md`、`docs/{DESIGN,ADAPTER_STATUS,ACCEPTANCE,SECURITY,SNAPSHOT-CONTRACT,SEND-STANDARD}.md` |

## 合成自检（本轮）

```bat
cd implementation
set PYTHONPATH=src
python -m unittest discover -s tests -p "test_*.py"
python scripts/run_scenarios.py
python -m trisession.cli --source synthetic window-check
python -m trisession.cli --source synthetic window --demo --no-launch
```

结果：181 项单测、15 个场景通过；`window-check` 校验冻结设计哈希一致；
Demo 启动命令可打印。具体时间戳与日志见 `runs/<时间戳>/summary.json`。

## 冻结设计

- 设计目录：`design/`（Kimi），冻结契约 `2.1.0` / `frozen-for-codex-review`。
- 冻结副本：`window/vendor/`，逐文件 SHA256 见 `window/FROZEN.json`；`window-check` 校验。

## 依赖与许可证

- 运行时：Python 3.12+ 标准库；Windows 端窗口依赖系统 Microsoft Edge/WebView2。
- 本实现：MIT（`LICENSE`）。
- 设计资产：Kimi 原创设计，冻结副本 `window/vendor/`，哈希见 `window/FROZEN.json`；
  许可与参考边界见 `window/vendor/THIRD-PARTY-NOTICES.md`。
- 设计参考（未复制代码）：Agent Talk MCP `69f3a8d…`、Agent AutoLoop `d1ec2d8…`，均 MIT，见 `THIRD_PARTY_NOTICES.md`。

## 三端适配状态（摘要）

见 `docs/ADAPTER_STATUS.md`：Codex 自执行可用；DSH/Kimi 桥接传输与回执/停写逻辑已实现并经仿真验证，
真实宿主桥未接入，保持 blocked（错误写明缺口）。

## 待 Codex 验收

1. 复跑合成自检（单测、场景、窗口哈希与 Demo 启动命令）。
2. 复核本轮必改项：真实桥接门控、取消四段式、消息/评审绑定、证据与分源、只读看板与窗口。
3. 统一测试阶段：接真实宿主桥、提供三端证据与真实会话 ID，执行 `docs/ACCEPTANCE.md` B1-B9 + 四项必验 + 窗口实际窗口验收。
4. 验收通过后再决定是否切换 Codex 产品官生产链路。

## 已知缺口

- DSH/Kimi 真实宿主桥接进程尚未实现/核验（协议与仿真器已就绪）。
- 窗口实时刷新为整页重载，未实现展开状态/焦点恢复；WebView2 DPI 未在真实窗口验收。
- `--actor` 仍为自报身份；状态库/证据文件对同用户进程可改，信任边界见 `docs/SECURITY.md`。
- 真实与合成状态分库存储；合成数据不会进入真实库，但真实库的防篡改仍依赖环境 ACL。




## 第二轮返修（F01–F10，2026-11-20）

- 对照与证据：`docs/RETEST-F01-F10.md`
- 复跑入口：`python scripts/retest_evidence.py`（181 单测、15 场景、window-check、
  demo 启动命令、Headless Edge 冒烟），输出 `runs/retest-<stamp>/evidence.json`。
- 设计契约：Kimi `2.1.0 / frozen-for-codex-review`；`FROZEN.json` 记录逐文件哈希、
  `contractVersion=2.1.0`。Kimi `delivery-manifest.json` 仍为 2.0.0 旧件，已标注待重新生成。
- 未关闭项：真实宿主桥、真实三会话与四项原会话能力 = BLOCKED；commit 为声明字段，
  actor 为自报身份；真实窗口 DPI 未人工验收。
