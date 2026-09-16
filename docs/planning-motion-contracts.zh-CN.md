# 状态采集与运动契约

一致状态采集表示控制提交基于共同的场景状态，不表示轨迹来自树形规划器。

公开类型 `PlanningMotionContract` 为 `Literal["tree-planned", "physical-joints"]`。
`PlanningCaptureLease.revalidate` 及 `PluginClient.control.joints`、`joints_many`、
`physical_tracks` 接受关键字 `motion_contract`，默认值为 `"tree-planned"`。
既有调用因此继续执行严格闭环保护。

| 契约 | 含义 | 闭环处理 |
| --- | --- | --- |
| `tree-planned` | 轨迹依赖冻结闭环坐标的树形模型 | 每个被命令的闭环耦合位置必须与原采集值精确相等 |
| `physical-joints` | 调用方命令有权限执行的物理关节，不声明树形规划保证 | 闭环坐标可以运动，仍受正常目标、权限和控制检查约束 |

一个提交 chunk 的所有资源共用一个契约。不同运动契约的操作必须拆成独立的采集与控制事务。
Core 不从关节名称、旋转或直线类型、机器人型号、动作名、路径内容、方法名或是否采集几何推断契约。
`static` 和 `collision-aware` 只描述采集内容；两种运动契约自身都不是碰撞验证通过的证明。

## 调用方迁移

没有经过树形求解器的普通物理目标可使用：

```python
source = await client.capture(actor, group, geometry=False, timeout=timeout)
result = await client.control.joints(
    (source.view.single.positions, target_positions),
    source=source,
    dt=dt,
    motion_contract="physical-joints",
    timeout=timeout,
)
```

实际树形求解结果显式使用 `motion_contract="tree-planned"` 或保持默认值。
`joints_many` 和 `physical_tracks` 使用相同关键字；仅改方法名不能改变运动契约。
直接使用服务的调用方在 `await capture_lease.revalidate(motion_contract="physical-joints", ...)`
时选择契约，再提交其原始 `submission` 凭据及一致的重验证 provenance。

首次重验证尝试在签发凭据前冻结采集租约的契约，即使该次尝试随后失败或超时也不会解封。
后续重验证不能切换契约，必须重新采集。普通物理运动后，下一次树形规划必须重新采集，
并用当前闭环状态重建求解器的冻结坐标。

Core 将契约保存到一次性受信记录，不信任调用方复制或修改的公开凭据、重验证结果或 provenance。
运行、会话、代际、Plan 身份、原到期时间、撤销和一次性消费检查继续有效。
普通执行不会获得控制未公开轴或被动轴的权限。
对于 `physical-joints` 的显式 `joint.position@1` 与 `joint.trajectory_point@1`，Core 还统一检查
公开轴、单位、控制器和采集目录中的物理位置限位，直接服务提交也须通过。
仅当完整第一帧与采集位置精确相等时，才保留既有物理求解噪声容差：0.00001 rad 或 0.00001 m。
后续帧或部分用户改写的首帧仍严格受限。其他命令空间保留既有控制校验，本扩展不为语义命令或
非位置命令增加位置限位保证，也不补造被动轴驱动。Easy 仍复用采集重验证、准入、终态等待、
执行后状态检查、取消协调及资源清理事务。

契约出现在 `PlanningRevalidation.motion_contract`、`PlanningSubmissionHandle.motion_contract`
及重验证 provenance 中。对于已准入提交，Core 还从受信记录独立记录到 `CHUNK_ACCEPTED` 事件详情和
`result.raw.terminal.diagnostics["motion_contract"]`。准入前拒绝不一定包含受信契约结果，
原始拒绝原因仍保留。这些字段不表示碰撞检查通过。

## 兼容性与交付边界

这是进程内服务的增量扩展。省略参数或使用默认值时，Easy 保持旧 `revalidate` 关键字调用形式，
兼容旧的严格服务实现和测试替身。显式普通契约需要更新后的 Core 与 Easy；旧实现拒绝未知关键字，
客户端清理资源，不降级到更宽松或原始控制事务。不能仅凭 `planning.capture@1` 服务 ID 推断支持。

显式运动契约从 FastSim **0.1.0a42** 开始提供。使用 `motion_contract` 的消费方需要声明
`fastsim>=0.1.0a42`，并连接更新后的 Core。本次保持冻结 ExecutionPlan schema 及既有
UniRoboSim、后端依赖不变。Mission 由其开发者集成。
Core 合成验收不能证明真实物理、夹持质量或完整 1e 场景通过。
