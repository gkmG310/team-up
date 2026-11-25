# 合成候选启停

使用 Windows、登记的 Python 3.12.10、Edge，以及 DSH 0.2.2-rc.5 的安装包组件运行合成验收。验收机 Python 需要 `playwright` 和 `websocket-client`。普通只读窗本身使用 Python 标准库。

## 候选验收

按候选根 README 的一键入口运行。Work 使用独立空目录。脚本完成后在同一目录封存命令、日志、快照、临时 SQLite 与工件。由公开的 `--verify-evidence` 再校验。

## 启动合成演示

```bat
window\run_demo.cmd
```

## 启动实时只读看板

按 [窗口说明](../window/README.md) 在合成台账上初始化并启动本机回环 API，再从环境变量向窗口进程提供令牌。关闭各自受控终端中的窗口和 API 即可停止。看板不代替原生审批。

真实宿主连接、唤醒、取消和写权均未获验收。本包一键入口不继承 `TRISESSION_ALLOW_REAL_DELIVERY` 等真实宿主变量。真实单端需另行授权。
