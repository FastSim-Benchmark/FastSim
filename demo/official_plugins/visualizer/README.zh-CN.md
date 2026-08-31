# Visualizer：Mission 开发诊断

[English](README.md) | 简体中文

该案例仅通过 FastSim 公共 API，可视化 Mission 插件开发长程任务时需要的信息：抓取
候选、选中的抓取与放置位姿、规划几何、规划/已执行路径、接触点与法向量、控制跟踪、
任务事件和运行指标。

## 安装与运行

在当前仿真后端环境中安装 Core 源码和 Visualizer 工作台：

```bash
python -m pip install -e ../../..
python -m pip install -e '../../../../fastsim-plugins/packages/fastsim-plugin-visualizer[workstation]'
```

在本目录运行：

```bash
python main.py
```

访问 `http://127.0.0.1:8030`。仿真器原生窗口显示可移植调试图元；浏览器显示场景、
Link、Joint 检查，两路场景相机，图层控制，关节命令/状态曲线，自定义指标，任务事件
以及主机和运行时性能历史。

`run.yaml` 同时启用原生图元与 Web 工作台。将
`plugins.visualizer.config.enabled` 设为 `false` 可完全移除 Visualizer 工作；只在需要
图元但不需要碰撞几何时，将 `native.planning_geometry` 设为 `false`。

## 验收程序

以下程序是可复现验收工具，不使用伪造 UI 数据：

| 程序 | 覆盖范围 |
| --- | --- |
| `acceptance.py` | 原生图元、Mission 叠加层、图层隐藏/恢复、控制、接触、生命周期、清除和 Reset |
| `orbit_acceptance.py` | 挂载相机/坐标系行为和多视角规划几何 |
| `interactive_debug_acceptance.py` | Watch、条件断点、暂停、单步、继续、截图和历史 |
| `budget_acceptance.py` | 有界几何与明确的省略项统计 |
| `performance_acceptance.py` | 基线、关闭和完整启用三档顺序性能测试 |

示例：

```bash
python acceptance.py --output-dir ./output/visualizer-acceptance
python acceptance.py --launch-profile headless --output-dir ./output/visualizer-headless
python orbit_acceptance.py --output-dir ./output/visualizer-orbit
python interactive_debug_acceptance.py --output-dir ./output/interactive-debug
```

正式的 39 项报告、人工检查记录、图片和视频由 JDY 集成工作项统一保存，不提交进源码包。

`headless` 不创建桌面窗口，但保留 RTX 场景相机渲染，因此保存的 PNG 与 MP4 中会包含
原生调试图元。`headless-physics` 明确没有渲染器，不是截图档位。
