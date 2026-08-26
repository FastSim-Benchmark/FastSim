# 17 · 粒子流体状态

[English](README.md) | 简体中文 | [全部示例](../../README.zh-CN.md)

这个示例通过 FastSim 后端无关的 simulation query API 读取固定粒子数流体。程序先取得一份
脱离后端的 snapshot，再显式推进 visible Isaac 物理 60 步，读取第二份 snapshot，并比较
世界坐标系中的质心。

## 环境要求

- Python 3.12
- FastSim `0.1.0a6`
- UniRoboSim Core `0.10.0`
- UniRoboSim Isaac Lab adapter `0.10.1`
- Isaac Lab 3.0 / Isaac Sim 6.0、NVIDIA GPU 和可用显示环境

## 配置

共享 `fluid://fastsim/demo-water` component 描述一个程序化 box grid：

- 局部最小点 `[0.0, 0.0, 0.0] m`；
- 局部最大点 `[0.08, 0.08, 0.08] m`；
- 粒子间距 `0.02 m`；
- 接近水的密度、黏度和表面张力。

`run.yaml` 把粒子网格放在世界高度 `1.0 m`。这里不会加载流体 mesh 资产；Isaac provider
接收到的是有类型的 particle-fluid specification。

## 关键代码逐行说明

```python
await simulation.start()                            # 构建 visible Isaac 物理世界。
await simulation.pause()                            # 冻结在确定的读取边界。
before = await simulation.particle_fluid(
    "fluids.water",                                 # 编译后的规范实体 ID。
    timeout=30.0,
)
```

`before` 是脱离后端的 `ParticleFluidSnapshot`。位置和速度数组是不可变的 CPU `float64`
数据；读取 snapshot 不会推进物理。

```python
for _ in range(60):
    await simulation.single_step()                  # 精确推进一个物理 tick。
after = await simulation.particle_fluid("fluids.water", timeout=30.0)
```

第二次查询发生在明确请求 60 个物理步之后，不用 wall-clock 时间猜测仿真进度。

```python
centroid = tuple(float(snapshot.positions_m[:, axis].mean()) for axis in range(3))
```

质心来自世界坐标系中的粒子位置。程序会验证粒子数不变、simulation tick 增加，并且质心移动
超过数值噪声。

## 运行

从本案例目录运行：

```bash
cd demo/fundamentals/17_particle_fluid_state
fastsim config validate run.yaml --json
python main.py
```

预期输出包括粒子数量、前后 tick、两次质心，以及以米为单位的质心位移。

## 验证等级

**真实可见 Isaac 已通过。** 本案例使用 FastSim `0.1.0a3`、Core `0.10.0`、Isaac adapter
`0.10.1`、Isaac Lab 3.0 和 Isaac Sim 6.0 真机运行。125 个粒子全部保留，tick 从 1 增加到
61，质心移动 `1.020471 m`；程序正常退出，未遗留 Isaac worker。

## 常见错误

- 查询 `water` 而不是 `fluids.water`：query API 使用规范实体 ID。
- 尝试修改 `positions_m`：snapshot 按设计不可变且已脱离后端。
- 不 step 就连续读取两次：两份 snapshot 会正确描述同一 tick。
- 切到 PyBullet 或 MuJoCo：本例需要 particle-fluid capability，当前只验收 Isaac adapter。

这是当前 fundamentals 集合的最后一个示例。
