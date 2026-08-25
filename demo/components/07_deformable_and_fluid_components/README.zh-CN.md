# 07 — 柔性体与流体组件

[English](README.md) | 简体中文 | [组件示例总览](../README.zh-CN.md)

## 面向读者

本案例面向需要声明布料或液体、但还不熟悉各仿真器初始化细节的初学者。它展示两种
组件类型、程序化源参数、Run 中的实体放置，以及“配置有效”和“Runtime 原生支持”之间
的边界。

## 验证等级

本案例明确分为两层：

- **配置验证通过：** `main.py` 验证两个 Manifest，并检查关闭的 Cloth 和启用的 Water
  记录，不启动仿真器。
- **可见 Isaac 流体运行：** `fastsim run run.yaml --duration 5` 只启动已启用的粒子
  流体；关闭的 Cloth 不会进入原生 World。

FastSim 当前可以编译 Deformable 组件，但还不能把它 Lower 到 Runtime。UniRoboSim Core
和 Isaac Adapter 具有 Deformable API，并不代表缺失的 FastSim 层已经实现；而且当前
Isaac Adapter 也不允许在同一个原生 World 中混合 Particle Fluid 与 Deformable。

## 文件说明

- `run.yaml` 声明一个关闭的布料和一个启用的水实例，并显式要求显示窗口。
- `main.py` 仅使用公开配置 API 编译，并检查类型、启用状态、能力和程序化源类型。
- `../catalog/deformable_cloth.yaml` 定义可复用的柔性体组件。
- `../catalog/fluid_water.yaml` 定义可复用的流体组件。
- `../catalog/index.yaml` 把这两个版本发布为稳定版本。

## 理解 Manifest

布料 Manifest 使用 `deformable://` 标识和 `kind: deformable`。其中
`defaults.params.source` 描述表面网格；材料密度是所有实例默认共享的数据，除非 Run
明确覆盖。

水组件使用 `fluid://` 和 `kind: fluid`。它的盒状网格源固定粒子区域和间距，
`material` 保存密度、黏度和表面张力。

它有意不写 `capabilities: [fluid]`。组件 capability 是 FastSim 已建立映射的契约，
不是随意填写的标签，也不是直接照抄 UniRoboSim Provider capability。对于这个程序化
实体，`kind: fluid`、`semantics.model: particle_fluid` 和类型化参数会选择流体
Lowering；FastSim 随后会自动给 World 添加版本化要求 `state.fluid.particles@1`。

## 理解 Run

```yaml
scenario:
  scene:
    deformables:
      cloth:
        use: deformable://fastsim/component-demo-cloth
        enabled: false
        pose:
          xyz_m: [0.0, 0.0, 1.2]
          quat_xyzw: [0.0, 0.0, 0.0, 1.0]
    fluids:
      water:
        use: fluid://fastsim/component-demo-water
        pose:
          xyz_m: [0.0, 0.0, 0.8]
          quat_xyzw: [0.0, 0.0, 0.0, 1.0]
```

`cloth` 和 `water` 是 Scenario 内部别名。`use` 让 Project Registry 选择稳定版本，
`pose` 则仍是每个实例自己的物理布局。Cloth 仍保留在 Scenario、ExecutionPlan 和 Lock
中供编写阶段检查，但 `enabled: false` 会阻止它进入 Runtime 投影；Water 默认启用。

## 运行

在本目录执行：

```bash
fastsim config validate run.yaml --json
fastsim config expand run.yaml
python main.py
fastsim run run.yaml --duration 5 --json
```

前三条命令的预期输出包括 `isaaclab` 后端、`surface_grid` 与 `box_grid`、各自关闭/
启用状态，以及一个 64 位 Plan 摘要。最后一条命令会打开可见 Isaac，让已启用的粒子
流体运行五秒，然后正常关闭。只有确实希望一直运行到按 Ctrl+C 时才省略 `--duration`。

这个 CLI 生命周期运行证明原生构建、推进和正常关闭。若要进一步读取 125 个粒子、
精确推进 60 个物理 Tick 并验证质心发生移动，请继续运行
[`fundamentals/17_particle_fluid_state`](../../fundamentals/17_particle_fluid_state/README.zh-CN.md)。

## 常见错误

- 把 `capabilities: [fluid]` 当作描述性标签会触发 `FastSim capabilities are not
  mapped by the procedural projection`。应删除它；本流体由 `kind` 和 `semantics` 驱动
  Runtime 投影。
- 启用 Cloth 会触发 Deformable Lowering 错误。在 FastSim 实现该 Runtime 边界前应
  保持关闭；只有配置编译支持还不够。
- 把水写进 `objects`：Scenario 分组必须与 Manifest 类型一致。
- 因为行为文本写了空间关系就省略物理位姿：语义不能替代场景布局。

[上一节：06 — 传感器与灯光](../06_sensor_and_light_components/README.zh-CN.md) ·
[下一节：08 — Scenario 组件](../08_scenario_component/README.zh-CN.md)
