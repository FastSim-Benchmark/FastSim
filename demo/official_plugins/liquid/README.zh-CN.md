# 纯配置的绑定式液体

[English](README.md)

这个案例使用 `fastsim-plugin-liquid`，不需要编写 Python 应用代码。配置中的储液池属于
`objects.kettle`，出水口会跟随物体的世界位姿。物体初始就是倾斜状态，因此重力倾倒触发器
会自动打开，并在储液池耗尽时停止。

```bash
fastsim run run.yaml
```

液体粒子池与规划几何完全分离：粒子不会被烹制成碰撞几何，也不会由 `scene.geometry` 返回。
