# FastSim 基础学习路径

[English](README.md) | 简体中文 | [全部示例](../README.zh-CN.md)

这条学习路径每次只介绍一个 FastSim 概念，建议按顺序运行。所有 Python 程序都只使用
FastSim 公共 API，并会自行定位同目录的 `run.yaml`，不依赖 Python 的当前工作目录。

## 环境

案例 01、11、16 不启动仿真器。原生案例需要 FastSim `0.1.0a4`、UniRoboSim Core
`0.10.0`、UniRoboSim Isaac Lab Adapter `0.10.1`、Isaac Lab 3.0 / Isaac Sim 6.0、
Python 3.12、NVIDIA GPU 和可用的显示环境。

开始前检查环境：

```bash
fastsim --version
fastsim doctor --json
```

## 学习顺序

| 案例 | 核心概念 | 验证等级 |
| --- | --- | --- |
| [01 — 配置验证与编译](01_config_validation_and_compilation/README.zh-CN.md) | 把人工编写的 Run 编译为不可变 ExecutionPlan | 仅配置 |
| [02 — 启动与读取状态](02_start_and_read_state/README.zh-CN.md) | 启动实时应用并读取后端无关状态 | 可见原生 Isaac |
| [03 — 生命周期控制](03_lifecycle_controls/README.zh-CN.md) | 暂停、单步、恢复和重置 | 可见原生 Isaac |
| [04 — 阻塞式关节轨迹](04_blocking_joint_path/README.zh-CN.md) | 执行一条完整有序关节轨迹 | 可见原生 Isaac |
| [05 — 伺服抢占](05_servo_preemption/README.zh-CN.md) | 替换尚未执行完的控制 chunk | 可见原生 Isaac |
| [06 — RGB 场景相机截图](06_camera_rgb_screenshot/README.zh-CN.md) | 保存真实 1280×720 场景相机帧 | 可见原生 Isaac 相机 |
| [07 — 查看场景实体与实时状态](07_scene_entities_and_state/README.zh-CN.md) | 查询刚体、铰接物体和机器人状态 | 真实可见 Isaac 已通过 |
| [08 — 控制通用铰接物体](08_control_generic_articulation/README.zh-CN.md) | 通过关节 API 控制非机器人门 | 真实可见 Isaac 已通过 |
| [09 — 查询坐标系变换](09_frame_transforms/README.zh-CN.md) | 查询明确的源/目标 Frame 变换 | 真实可见 Isaac 已通过 |
| [10 — 读取规划几何](10_planning_geometry/README.zh-CN.md) | 读取几何 Catalog、Transform 和 Mesh 字节 | 真实可见 Isaac 已通过 |
| [11 · 锁定并复现一次 Run](11_lock_and_reproduce/README.zh-CN.md) | 写入、校验并编译内容锁 | 自动化；不启动仿真器 |
| [12 · 同步生命周期 API](12_synchronous_lifecycle/README.zh-CN.md) | 使用阻塞式 `FastSimRun` 门面 | 可见原生 Isaac 通过 |
| [13 · Scenario 与 Run 信息](13_scenario_and_run_info/README.zh-CN.md) | 读取不可变 Scenario 和 Run 身份 | 可见原生 Isaac 通过 |
| [14 · 取消正在执行的控制操作](14_cancel_control_operation/README.zh-CN.md) | 在 240 帧中的第 24 帧取消 chunk | 真实可见 Isaac 通过 |
| [15 · 多资源 ControlTrack](15_multi_resource_tracks/README.zh-CN.md) | 把机械臂和门作为一个 operation 提交 | 真实可见 Isaac 已通过 |
| [16 · 选择后端](16_backend_selection/README.zh-CN.md) | 为 PyBullet、MuJoCo 和 Isaac 编译同一 Run | 纯编译通过 |
| [17 · 粒子流体状态](17_particle_fluid_state/README.zh-CN.md) | 比较显式推进 60 步前后的流体快照 | 真实可见 Isaac 已通过 |

## 如何运行案例

进入案例目录，先验证 Run，再执行 `main.py`。例如：

```bash
cd demo/fundamentals/02_start_and_read_state
fastsim config validate run.yaml --json
python main.py
```

凡案例请求原生 Isaac，都必须保留可见窗口。含“等待”或
`REQUIRED_NATIVE_VALIDATION` 的等级表示原生能力尚未通过；准确门禁写在案例 README 中。
生成图片应放在案例内已忽略的 `output/` 目录。

下一步：[01 — 配置验证与编译](01_config_validation_and_compilation/README.zh-CN.md)。
