# 09 — 粒子流体

[English](README.md) | 简体中文 | [Server 示例](../README.zh-CN.md)

本案例会在 60 个显式物理步前后读取固定数量的流体粒子，并且不依赖 NumPy 解码
二进制 payload。

## 验证等级

**可见原生 Isaac Particle Fluid。** 验收要求读取真实粒子状态、粒子数保持一致、
仿真 tick 前进，并且窗口中能看到流体受物理作用运动。客户端只使用标准库 `struct`。

## 运行

终端 A，需要可用 GPU 和显示环境：

```bash
cd demo/server/09_particle_fluid
fastsim config validate run.yaml --json
fastsim-server run.yaml
```

终端 B：

```bash
cd demo/server/09_particle_fluid
python main.py --timeout 60
```

媒体类型是 `application/vnd.fastsim.particle-fluid-f64`。响应头包含 Run ID、精确
实体 ID、粒子数、generation、tick/time、shape、小端 float64 dtype 和布局。body
先存全部位置 XYZ，再存全部速度 XYZ。`main.py` 会确认两份数据均属于当前 Run 和
`fluids.water`，校验精确字节数，并计算步进前后的位置质心。

此 API 版本中的粒子数固定。不支持流体查询的后端会返回类型明确的 unavailable
错误，不会伪造数据。

下一步：[10 — 最终关闭与远程安全](../10_terminal_close_and_remote_security/README.zh-CN.md)。
