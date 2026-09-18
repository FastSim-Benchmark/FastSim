# 冻结 Run 时钟元数据

Core 0.1.0a44 为不可变 `RunInfoSnapshot` 增加 `physics_hz: float | None` 与 `rate_policy: Literal["exact", "accumulate"] | None`。插件 `context.services.require("run.info").get()`（或只读 `snapshot` 属性）与应用 `await app.run_info()` 均直接复制冻结 `ExecutionPlan.runtime` 的值，不公开可变 runtime、完整 Plan 或私有插件配置。插件上下文变量以实际入口提供的变量为准。原有授权和撤权检查继续生效。

物理频率单位为每仿真秒的物理 tick 数，不是控制频率、目标 `max_command_rate_hz`、墙钟吞吐率或传感器频率。接口仍为 `fastsim.run.info@1`，manifest仍申请 `run.info`；不改变Plan schema或调度校验。

`exact` 要求提交时间落在物理tick网格上。生产者按速度限值延长轨迹后，应向上量化，保持authored duration与速度约束下限、严格递增tick和超时预算。例如60Hz下1.6004020387862334秒应提交97ticks，即97/60秒。重验证改变起点或时长后需要重新量化。`accumulate` 已由Core对提交时间向上取整；调用方须读取并遵守该策略。这些元数据不代表Easy client会自动重新定时。

兼容性：旧四参数构造仍有效，新增字段默认None，表示不可用。手工构造的不完整Plan缺失字段也返回None，不补猜测默认值。有效编译Plan总是包含两字段。旧Core没有新增属性；消费者应要求Core>=0.1.0a44，或使用getattr(..., None)进行能力检测并明确报错，不能猜频率或策略。快照序列化读者应容忍增量字段。bool、非正/非有限频率和未知策略会被拒绝。

Mission由其开发者维护，应统一两条物理提交路径的时间量化、超时检查与诊断事件。本次Core接口交付本身不修复Mission时长，也不代表完整任务已验收。
