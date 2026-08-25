# 07 — 柔性体与流体组件

[English](README.md) | 简体中文 | [组件示例总览](../README.zh-CN.md)

## 面向读者

本案例面向需要声明布料或液体、但还不熟悉各仿真器初始化细节的初学者。它展示两种
组件类型、程序化源参数、Run 中的实体放置，以及“配置有效”和“Runtime 原生支持”之间
的边界。

## 验证等级

**仅配置编译通过。** `main.py` 会验证两个 Manifest、解析两个稳定版本，并检查不可变
实体记录；它不会启动 Isaac Lab，也不宣称通过原生仿真。在当前 FastSim 版本中，柔性
体已经有编译契约，但 Runtime Lowering 尚未完整实现；流体已有 Runtime 能力，不过本
配置案例特意不进行原生流体行为验证。

## 文件说明

- `run.yaml` 创建一个布料实例和一个水实例。
- `main.py` 仅使用公开配置 API 编译，并检查类型、能力和程序化源类型。
- `../catalog/deformable_cloth.yaml` 定义可复用的柔性体组件。
- `../catalog/fluid_water.yaml` 定义可复用的流体组件。
- `../catalog/index.yaml` 把这两个版本发布为稳定版本。

## 理解 Manifest

布料 Manifest 使用 `deformable://` 标识和 `kind: deformable`。其中
`defaults.params.source` 描述表面网格；材料密度是所有实例默认共享的数据，除非 Run
明确覆盖。

水组件使用 `fluid://` 和 `kind: fluid`。它的盒状网格源固定粒子区域和间距，
`material` 保存密度、黏度和表面张力。`capabilities` 声明组件向下游层提供的能力，
本身不等于所选后端已经通过原生运行验证；`requires` 才用于声明依赖的能力。

## 理解 Run

```yaml
scenario:
  scene:
    deformables:
      cloth:
        use: deformable://fastsim/component-demo-cloth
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
`pose` 则仍是每个实例自己的物理布局。

## 运行

在本目录执行：

```bash
fastsim config validate run.yaml --json
fastsim config expand run.yaml
python main.py
```

预期输出包括 `isaaclab` 后端、`surface_grid` 与 `box_grid` 两种源，以及一个 64 位
计划摘要。不会打开仿真窗口。

## 常见错误

- 把 `capabilities: [soft_body]` 当成原生验收证明：还需要 FastSim Runtime Lowering
  和兼容 Provider 都实现对应能力。
- 把水写进 `objects`：Scenario 分组必须与 Manifest 类型一致。
- 因为行为文本写了空间关系就省略物理位姿：语义不能替代场景布局。
- 期待本案例验证动力学：它只验证配置编译。

[上一节：06 — 传感器与灯光](../06_sensor_and_light_components/README.zh-CN.md) ·
[下一节：08 — Scenario 组件](../08_scenario_component/README.zh-CN.md)
