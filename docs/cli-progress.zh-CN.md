# 终端运行进度

使用 `fastsim run run.yaml --progress`，可在终端查看启动阶段、应用状态、仿真时间和 tick。此选项默认关闭，进度写入 stderr 并立即刷新；除状态变化外，约每秒输出一次。等待期间 tick 不变时仍会报告。这是状态快照进度，不是完整 Mission 事件流。启动和清理操作期间，两条阶段消息之间可能等待较久。

使用 `fastsim run run.yaml --progress --json > result.json`，可将最终 JSON 结果与终端进度分开。需要同时保存输出时，使用 `fastsim run run.yaml --progress 2>&1 | tee run.log`。
