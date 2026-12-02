# 第三方声明

本实现为独立编写的 Python 标准库代码。设计阶段参考了以下 MIT 项目，**未复制其源码**；
如后续需要直接复用代码，必须先固定提交、核对文件与依赖许可证并保留版权声明。

## 1. Agent Talk MCP（设计参考）

- 仓库：https://github.com/YanZiBin/agent-talk-mcp
- 固定提交：`69f3a8d29cbc77c0e6875036a5a0839311d9d62b`
- 许可证：MIT
- 借鉴点：精确会话绑定（alias + app + sessionId + cwd）、requestId 幂等与落盘、送达回执、
  结果未知时只读回原会话不重发。

## 2. Agent AutoLoop（设计参考）

- 仓库：https://github.com/KKKKhazix/agent-autoloop
- 固定提交：`d1ec2d8e48de62b2a49bd8dc5985c03482c753ce`（2026-11-19）
- 许可证：MIT（Copyright (c) 2026 数字生命卡兹克）
- 借鉴点：任务状态持久化、忙时排队、超时与待核、执行环境收口。
- 备注：该项目 Windows 登录守护脚本 `host/background.js` 曾被本机杀毒软件按
  `Generic_ai` 启发式隔离；经核对为 12 行、无外联/混淆的 wscript 启动器，属误报。
  本实现不包含、不运行该项目任何文件。

## MIT 许可证原文（适用于上述两个参考项目）

```
MIT License

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## 运行时依赖

无第三方包。仅使用 Python 3.12+ 标准库（`sqlite3`、`http.server`、`json`、`hashlib`、
`subprocess`、`argparse`、`pathlib`、`datetime` 等）。

## 3. 窗口设计资产（Kimi 原创设计，冻结副本）

- 来源：`design/`（Kimi 设计目录），冻结于 `window/vendor/`。
- 契约版本：`contractVersion 2.0.0`；逐文件 SHA256 见 `window/FROZEN.json`（`window-check` 校验）。
- 许可与参考边界：见 `window/vendor/THIRD-PARTY-NOTICES.md`（设计方声明：原创，未复用参考项目布局/组件/样式/图片/数据）。
- 本实现仅做只读集成（快照内联、状态条、降级），不修改视觉设计。

## 4. CC Switch（MIT，设计模式与数据结构兼容参考）

- 仓库：https://github.com/farion1231/cc-switch
- 许可证：MIT License
- 借鉴与兼容点：`providers` / `usage_daily_rollups` / `proxy_request_logs` 本地数据模型映射、Token 缓存命中与费用汇总、`live-first-write` 写前备份原子落盘模式。
- 本实现为独立编写的 Python 标准库代码，严禁 Medium IL 明文透传或直写凭据，所有 Provider/账号配置切换严格受 High IL 物理确认门禁保护。
