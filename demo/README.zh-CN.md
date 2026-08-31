# FastSim 示例

[English](README.md) | 简体中文

这些示例从最小可用案例开始讲解 FastSim。建议从
[基础学习路径](fundamentals/README.zh-CN.md) 开始；需要添加可复用仿真资产或 Scenario
时，再进入[组件学习路径](components/README.zh-CN.md)；需要让另一进程或远程机器查看、
控制 Run 时，继续学习 [Server 路径](server/README.zh-CN.md)。每个编号案例都彼此独立，
并带有 Python 程序、Run 配置、英文 README 和中文 README。

## 开始之前

基础案例 01、11、16 以及组件案例默认的 `main.py` 路径都不启动原生仿真器；组件案例
07 另外提供显式的可见 Isaac 粒子流体运行。需要原生 Isaac 的案例使用以下当前技术栈：

- FastSim `0.1.0a18`；
- UniRoboSim Core `0.10.0`；
- UniRoboSim Isaac Lab Adapter `0.10.6`；
- Isaac Lab 3.0 / Isaac Sim 6.0 对应的 Python 3.12 环境；
- NVIDIA GPU 和可用的显示环境。

在仓库根目录确认当前安装：

```bash
fastsim --version
fastsim doctor --json
```

基础案例只共享 `_shared/` 中的小型资产和 Registry manifest，
`fundamentals/.fastsim/project.yaml` 会让它们可见。组件案例使用独立且显式的
`components/catalog/` 和 `components/.fastsim/project.yaml`，便于直接查看完整编写
链路。运行前请打开对应案例的 README；其中会明确验证等级和预期结果。

`通过` 表示对应门禁已经实际执行；`等待真机验证` 和
`REQUIRED_NATIVE_VALIDATION` 都是明确的未通过状态。依赖这些能力前请阅读案例 README。

## 基础案例

| 案例 | 学习内容 | 执行方式 | 验证状态 |
| --- | --- | --- | --- |
| [01 — 配置验证与编译](fundamentals/01_config_validation_and_compilation/README.zh-CN.md) | 编译人工编写的 Run | 不启动仿真器 | 纯配置通过 |
| [02 — 启动应用并读取状态](fundamentals/02_start_and_read_state/README.zh-CN.md) | 读取可移植实时状态 | 可见 Isaac | 可见真机通过 |
| [03 — 生命周期控制](fundamentals/03_lifecycle_controls/README.zh-CN.md) | 暂停、单步、恢复和重置 | 可见 Isaac | 可见真机通过 |
| [04 — 阻塞式关节轨迹](fundamentals/04_blocking_joint_path/README.zh-CN.md) | 执行四个有序关节目标 | 可见 Isaac | 可见真机通过 |
| [05 — 伺服抢占](fundamentals/05_servo_preemption/README.zh-CN.md) | 40 帧执行 20 帧后替换 chunk | 可见 Isaac | 可见真机通过 |
| [06 — RGB 场景相机截图](fundamentals/06_camera_rgb_screenshot/README.zh-CN.md) | 保存 1280×720 场景相机 PNG | 可见 Isaac 相机 | 可见真机相机已通过 |
| [07 — 查看场景实体与实时状态](fundamentals/07_scene_entities_and_state/README.zh-CN.md) | 查询刚体、铰接物体和机器人状态 | 可见 Isaac | 真实可见 Isaac 已通过 |
| [08 — 控制通用铰接物体](fundamentals/08_control_generic_articulation/README.zh-CN.md) | 控制非机器人门 | 可见 Isaac | 真实可见 Isaac 已通过 |
| [09 — 查询坐标系变换](fundamentals/09_frame_transforms/README.zh-CN.md) | 查询可移植 Frame 变换 | 可见 Isaac | 真实可见 Isaac 已通过 |
| [10 — 读取规划几何](fundamentals/10_planning_geometry/README.zh-CN.md) | 读取 Catalog、Transform 和 Mesh 字节 | 可见 Isaac | 真实可见 Isaac 已通过 |
| [11 · 锁定并复现一次 Run](fundamentals/11_lock_and_reproduce/README.zh-CN.md) | 创建并校验内容锁 | 不启动仿真器 | 自动化通过 |
| [12 · 同步生命周期 API](fundamentals/12_synchronous_lifecycle/README.zh-CN.md) | 使用阻塞式 `FastSimRun` 门面 | 可见 Isaac | 可见真机通过 |
| [13 · Scenario 与 Run 信息](fundamentals/13_scenario_and_run_info/README.zh-CN.md) | 读取 Scenario 投影和 Run 身份 | 可见 Isaac | 可见真机通过 |
| [14 · 取消正在执行的控制操作](fundamentals/14_cancel_control_operation/README.zh-CN.md) | 取消未执行完的 chunk | 可见 Isaac | 真实可见 Isaac 通过 |
| [15 · 多资源 ControlTrack](fundamentals/15_multi_resource_tracks/README.zh-CN.md) | 在同一 operation 提交机械臂和门的 Track | 可见 Isaac | 真实可见 Isaac 已通过 |
| [16 · 选择后端](fundamentals/16_backend_selection/README.zh-CN.md) | 为三个后端编译同一 Run | 不启动仿真器 | 纯编译通过 |
| [17 · 液体](fundamentals/17_liquid/README.zh-CN.md) | 粒子池、连续流、Link 绑定喷洒、储液与触发 | 可见 Isaac | 真实可见 Isaac 已通过 |

## 组件

[`components/`](components/README.zh-CN.md) 从 Run 中的 `use` URI 开始，完整讲解
Project、Registry index、组件 manifest、后端 variant、可信资源、实例覆盖和不可变
ExecutionPlan 的解析链路。配置优先的案例覆盖 environment、object、articulation、
robot、sensor、light、deformable、fluid 和 Scenario。案例 07 还会运行真实可见 Isaac
表面柔性体与粒子流体变体，并通过公开 Application API 读取布料节点。

## Server

[`server/`](server/README.zh-CN.md) 通过版本化 HTTP API 讲解远程仿真。10 个无第三方
客户端依赖的案例覆盖接口发现、异步生命周期、一致状态、控制目标、joint path、通用
多资源 Track、operation 取消、规划几何、1280×720 场景相机、粒子流体、最终清理和
安全的非 loopback 部署。每个 server 进程持有一个 Run 槽位，同一时刻最多运行一个
不可变 Run；编号示例只连接预先选择的 Run，不会自行启动或杀死服务进程。另有一个
不编号、按需启用的
[浏览器控制面板](server/web_client/README.zh-CN.md)：它是独立部署的纯静态 Web
Client，直接连接另行启动的 `fastsim-server`，可以要求 Server 从上传配置或授权路径
创建 Run，再提供生命周期、状态、通用控制、operation、插件、场景查看和 1280×720
场景相机图像；它不会创建或持有 Server 进程。

## 官方插件应用

[`official_plugins/`](official_plugins/README.zh-CN.md) 收录独立安装的官方包应用与验收
指南。液体 reservoir 和 emitter 已属于 Core Scenario 配置，在基础案例 17 中讲解，
不再作为插件提供。
