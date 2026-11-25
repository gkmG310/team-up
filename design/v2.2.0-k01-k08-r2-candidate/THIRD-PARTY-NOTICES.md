# 第三方参考与许可

## agent-task-board（仅参考，未复用文件或资产）

- 仓库：`https://github.com/bwtymdb/agent-task-board`
- 提交：`b768ba2164ba81b5daddf10836866df6a81daaa3`
- 许可：MIT，版权所有 `Copyright (c) 2026 bwtymdb`
- 参考文件：
  - `README.md`：状态列表、重点提醒、进展详情的产品思路。
  - `src/renderer/src/components/TaskRow.tsx`：状态文字、异常优先与展开操作的参考。
  - `src/renderer/src/components/ProgressPanel.tsx`：按进展、结果和文件组织详情的参考。
  - `src/shared/status.ts`：异常排序与未知状态处理的参考。
  - `LICENSE`：许可确认。

本交付没有复制或改写上述文件，没有复用其 React 组件、CSS、布局、图片、声音、图标、数据或其他资产，因此未在其代码或资产上形成需要保留 MIT 声明的副本。这里保留来源、提交、版权与许可说明用于可追溯性。

## Lucide 图标（复用 SVG 路径）

- 仓库：`https://github.com/lucide-icons/lucide`
- 发布标记：`0.468.0`
- 不可变提交：`f12b0de177fbc2a6795e99be065887e72b237123`
- 上游许可文件：`LICENSE`（同一提交）
- 本交付文件：`index.html` 内联 `<symbol>` 图标路径
- 上游文件：除下述名称映射外，均为同一提交下的 `icons/<图标名>.svg`。
- 图标：`circle-dot`、`play`、`clock`、`shield-alert`、`send`、`badge-check`、`octagon-pause`、`scan-search`、`chevron-down`、`file-text`、`message-square-text`、`receipt-text`、`arrow-right`、`lock-keyhole`、`users-round`、`check`、`hash`
- 名称映射：上游 `icons/triangle-alert.svg` → 本地 `icon-alert-triangle`；上游 `icons/clock.svg` → 本地 `icon-clock`。
- 许可：ISC，原文如下；Feather 派生图形的 MIT 声明一并保留。

### Lucide ISC License（指定提交原文）

ISC License

Copyright (c) for portions of Lucide are held by Cole Bemis 2013-2022 as part of Feather (MIT). All other copyright (c) for Lucide are held by Lucide Contributors 2022.

Permission to use, copy, modify, and/or distribute this software for any
purpose with or without fee is hereby granted, provided that the above
copyright notice and this permission notice appear in all copies.

THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL WARRANTIES
WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES OF
MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE FOR
ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES
WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN AN
ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF
OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.

### Feather MIT License（派生图形）

The MIT License (MIT)

Copyright (c) 2013-2022 Cole Bemis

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
