# 轻微压缩：柔顺接触组件

需要 FastSim 0.1.0a39、UniRoboSim 0.10.6、Isaac Lab 适配器 0.10.19，以及已配置的 Isaac Lab 3 / Isaac Sim 6 环境（Python 3.12）。

本例提供原创 4 cm、0.1 kg USD 方块、组件声明和完整 Run，默认使用不启用渲染器的 `headless-physics` 模式。从仓库根目录执行：

```bash
fastsim config validate examples/compliant-contact/run.yaml --json
fastsim run examples/compliant-contact/run.yaml --duration 3
```

在已有对象实例中配置：

```yaml
params:
  contact_compliance:
    stiffness_n_m: 1000.0
    damping_n_s_m: 2.0
```

组件的 `config_schema.properties` 必须显式声明 `contact_compliance`，完整声明见 `components/target.yaml`。组件默认值可提供此参数，Run 可以覆盖刚度或阻尼。省略整个配置保持原接触行为；空对象、null、0 刚度或负阻尼会报错。继承已有柔顺默认值时，省略表示继承；当前没有实例级“禁用继承”开关，需要选用不带此默认值的组件版本。

`stiffness_n_m` 单位为 N/m，必须大于零；`damping_n_s_m` 单位为 N·s/m，必须非负。可选 `stiffness_combine_mode`、`damping_combine_mode` 均为 `average`、`min`、`multiply`、`max` 之一，默认 `max`。刚度组合通过 PhysX 的 restitution combine 字段实现，并不把刚度当作反弹系数。使用力弹簧，关闭 acceleration spring。

这模拟接触处的等效压缩，物体网格仍为刚体。它不会自动模拟接触面积增长、鼓包、永久变形或材料破坏。夹持是否更稳还取决于摩擦、夹持力、控制器和物体形状；刚度过低可能使位置控制的夹爪夹持力不足。示例数值仅用于验证，不代表某种真实材料。

建议先在原仿真频率下用已知夹持力测量压入量，再根据真机力与位移曲线调刚度和阻尼。PhysX 每个接触点使用弹簧，接触点数量、求解器和两侧接触都会影响物体整体的等效刚度；不要直接把一个物体的总力/总压缩量当成每个接触点的刚度。接着验证提起、保持和加速时的滑落情况。

首版仅支持 Isaac 的独立刚体物体。其他后端明确拒绝，不会静默忽略。USD 碰撞体必须有可解析的物理材质；实例代理碰撞体、材质子集、有效 collection 材质绑定、强于后代的祖先绑定暂不支持。机器人逐 link 材质和嵌入场景实体不在本版范围。只给物体配置柔顺材质，也能与普通刚性夹爪产生柔顺接触。

适配器只在创建世界时给该物体各环境的碰撞体绑定独立物理材质；保留原摩擦与视觉材质，不修改源 USD、质量、网格、contact/rest offset 或仿真频率。没有新增逐帧 Python 材质更新。原生接触求解仍有成本，不能据此宣称零开销。

原生验收：固定 60 Hz、两个环境、两次 reset、1 N/2 N 加载，USD 和程序方块的 500 N/m、2000 N/m 配置均有符合刚度及加载顺序的压入响应。双夹块只是夹爪替代实验，尚未验证真实机器人抓取成功率。Isaac 的 TGS 外力设置可能使瞬时速度读数有噪声，本例不改变全局求解器设置。

物理依据：[PhysX compliant contact](https://nvidia-omniverse.github.io/PhysX/physx/5.4.0/docs/RigidBodyDynamics.html)、[组合规则](https://nvidia-omniverse.github.io/PhysX/physx/latest/_api_build/structPxCombineMode.html)。
