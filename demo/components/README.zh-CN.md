# FastSim 组件

[English](README.md) | 简体中文 | [全部案例](../README.zh-CN.md)

本学习路径面向需要给仿真添加自有场景、物体、铰接资产、机器人、传感器、灯光、
柔性体、流体或可复用 Scenario 的基础平台使用者，不要求修改 FastSim Core。教程从
一个 `use` URI 开始，逐层打开组件发现、校验、后端选择和资源加载所涉及的每个文件。

检出完整 `demo/` 后，每个编号案例都可以单独运行。案例共享本目录中显式声明的
`.fastsim/project.yaml` 和 `catalog/`；少数带资产的案例会有意复用相邻的
`demo/_shared/assets/` 测试资产，但不要求先执行前面的案例。

## 加载链路

```text
Run 中的 `use` URI
  -> 最近的 `.fastsim/project.yaml`
  -> 按顺序加载 Registry index
  -> stable 或精确版本
  -> 通过摘要校验的组件 manifest
  -> 优先精确后端 variant，否则选择 `*`
  -> 位于可信根目录且按内容寻址的资源
  -> 组件默认值与本次 Run 实例值合并
  -> ExecutionPlan 中不可变的 ResolvedComponent 和实体
  -> 对应 kind 已受支持时投影到 UniRoboSim runtime
```

`use` 是身份，不是文件路径。Project 决定能看到哪些目录；Registry index 决定哪个
版本是 stable；manifest 描述可移植含义与后端差异；Run 只描述这一次使用的实例。

## 组件类型

| URI scheme | Manifest `kind` | 用途 | 当前 FastSim 边界 |
| --- | --- | --- | --- |
| `scene://` | `environment` | 房间或复合环境 | 已实现 Runtime 投影 |
| `object://` | `object` | 刚体物体 | 已实现 Runtime 投影 |
| `articulation://` | `articulation` | 任意铰接机构，不限于机器人 | 已实现 Runtime 投影 |
| `robot://` | `robot` | 声明控制组和坐标系的机器人 | 已实现 Runtime 投影 |
| `sensor://` | `sensor` | 类型化传感器及输出通道 | 已为受支持的传感器类型实现 Runtime 投影 |
| `fluid://` | `fluid` | 粒子流体源和材质 | 已实现 Runtime 投影，仍要求后端具备相应能力 |
| `deformable://` | `deformable` | 衣物等表面柔性物体 | 程序化表面网格 Lowering 与按需节点状态 |
| `light://` | `light` | 场景照明 | 当前 FastSim 只支持编写和编译 |
| `scenario://` | `scenario` | 可复用场景及可选 behavior/evaluation | 可编译和展开，不是物理实体 |
| `plugin://` | `plugin` | 已安装的运行时代码 | 使用 `fastsim-component/2`，请在 `official_plugins/` 和 Plugin 指南中学习 |

FastSim 已实现投影不等于每个后端都具备相应能力。纯编译案例会明确标注，绝不会把
未执行的原生仿真描述成已通过。

组件 `capabilities` 和 `requires` 是 FastSim 已建立映射的契约，不是描述性标签，也
不是直接照抄 Provider capability 名称。程序化流体尤其不应写
`capabilities: [fluid]`：它由 `kind`、精确语义和参数驱动 Lowering，FastSim 会自动
向 UniRoboSim World 要求中加入 `state.fluid.particles@1`。

## 学习路径

| 案例 | 主要内容 | 验证等级 |
| --- | --- | --- |
| [01 — 跟踪组件加载链路](01_loading_pipeline/README.zh-CN.md) | 从 Project 一直跟踪一个 `use` 到不可变 Plan | 纯配置 |
| [02 — 编写物体组件](02_object_component/README.zh-CN.md) | 添加带资源的刚体物体 | 纯配置 |
| [03 — 编写铰接组件](03_articulation_component/README.zh-CN.md) | 为非机器人门声明关节、Link、单位和控制组 | 纯配置 |
| [04 — 编写机器人组件](04_robot_component/README.zh-CN.md) | 声明机器人关节、控制组、Link 和 Frame | 纯配置 |
| [05 — 编写环境组件](05_environment_component/README.zh-CN.md) | 将 `scene://` 映射到 `kind: environment` 和 USD 场景 | 纯配置 |
| [06 — 编写传感器与灯光组件](06_sensor_and_light_components/README.zh-CN.md) | 描述相机通道和场景照明 | 纯配置 |
| [07 — 编写柔性体与流体组件](07_deformable_and_fluid_components/README.zh-CN.md) | 分别运行原生表面 Cloth 与粒子流体变体 | 配置 + 可见 Isaac 状态检查 |
| [08 — 编写 Scenario 组件](08_scenario_component/README.zh-CN.md) | 复用固定场景布局和可选不透明数据 | 纯配置 |
| [09 — 默认值与类型化参数](09_defaults_and_parameters/README.zh-CN.md) | 合并实例覆盖并校验 `params` | 纯配置 |
| [10 — 版本与 stable 发布](10_versions_and_stable/README.zh-CN.md) | 比较无版本选择和精确 `@` 版本 | 纯配置 |
| [11 — 后端 variants](11_backend_variants/README.zh-CN.md) | 用同一身份为后端选择 URDF 或 USD | 纯配置 |
| [12 — 资源包与完整性](12_resource_bundle_and_integrity/README.zh-CN.md) | 声明依赖并用 Lock 校验资源摘要 | 纯配置 |

## 最先理解的四类文件

1. `.fastsim/project.yaml` 枚举可见的 Registry index 和可信资源根目录。
   `installed_packages: false` 会隔离学习者机器上已经安装的其他 Catalog。
2. `catalog/index.yaml` 将组件身份和版本映射到 manifest，并使用 SHA-256 防止
   manifest 被无意替换。
3. `catalog/*.yaml` 描述一个具体版本。普通组件 manifest 是叶子，不能继续通过
   `use` 递归引用其他组件。
4. 编号案例中的 `run.yaml` 选择组件，只配置本实例特有的 pose、scale、初始关节
   状态、mount 或参数。

Scenario 组件是叶子规则的明确例外：它的 `defaults.scene` 可以选择实体叶子组件，
因为 Scenario 本身就是组合边界。Plugin 是需要单独安装的代码组件，遵循 Plugin
Runtime 契约，不属于本路径讲解的资产编写逻辑。

## `enabled: false` 与删除实体的区别

所有场景实体类型都默认使用 `enabled: true`。关闭后的实体仍会被解析、校验，并记录在
Scenario、ExecutionPlan 和 Lock 中，但不会进入 Runtime 物理投影，因此不会生成原生
实体，也没有实时控制、观测、传感器或规划几何状态。它适合在可复用 Scenario 中保留
可选实体，但不是动态显隐开关，也不会省掉编译阶段的 Manifest 和资源解析。如果连
组件都不应解析，应从配置中彻底删除实体声明。完整边界见
[案例 01](01_loading_pipeline/README.zh-CN.md#enabled-是什么意思)。

## Manifest 结构

| 字段 | 职责 |
| --- | --- |
| `schema` | 非 Plugin 组件使用 `fastsim-component/1` |
| `id` | 稳定且不带版本的 URI，scheme 必须与 `kind` 对应 |
| `version` | Registry index 中记录的精确发布版本 |
| `capabilities` / `requires` | 只填写 FastSim 已映射的提供/依赖能力，不能当作自由标签 |
| `defaults` | pose、scale、初始状态或 `params` 等实例默认值 |
| `semantics` | 关节、控制组、Frame、传感器通道等稳定名称和含义 |
| `config_schema` | 对实例 `params` 做类型和取值范围校验的可选 Schema |
| `variants` | 精确后端条目，以及可选的后端无关 `*` 回退项 |

Variant 可以增加能力、依赖、默认值、语义和具名资源。每个资源声明 `uri`、`format`、
`role`、可选 `sha256`，以及对同组件其他资源的可选依赖。FastSim 会在启动 Runtime
前解析完整依赖图。

## Registry 的来源

- `registries[].path` 加载纳入版本控制的本地 index，本教程采用这种方式。
- `registries[].uri` 加 `sha256` 通过 Project 的缓存和离线策略加载摘要固定的远程 index。
- `installed_packages: true` 还会从已安装 Python distribution 的
  `fastsim.components` entry-point group 发现 index。

Index 按声明顺序加载，冲突会显式失败。本教程关闭已安装包发现，确保不同机器都由
同一份 Catalog 得到相同解析结果。

## 启动仿真器前先校验

进入任意编号案例目录后执行：

```bash
fastsim config validate run.yaml --json
fastsim config expand run.yaml
python main.py
```

这些命令不支付仿真器启动成本，就能验证 Project 发现、Registry 解析、manifest
完整性、后端 variant、可信资源、默认值、参数以及最终不可变 Plan。

这是默认的纯配置路径。案例 07 另外说明如何执行
`fastsim run run.yaml --duration 5`，运行真实可见 Isaac 粒子流体。

## 用一段话理解 Run Lock

`fastsim config lock run.yaml --output run.lock.yaml` 会记录精确的编译 Plan、组件版本、
后端 Variant、已解析资源位置和内容摘要；`fastsim config verify-lock run.lock.yaml` 能发现
Lock 内容变化、资源缺失或文件字节变化；`fastsim run run.yaml --lock run.lock.yaml` 还会
要求当前 Run 编译成完全相同的 Plan 后才允许启动。Lock 是生成的验收证据，不替代人工
编写的 Run，也不替代原生仿真器、Provider、驱动和外部服务的环境版本记录。
[案例 01](01_loading_pipeline/README.zh-CN.md#runlockyaml-是什么)讲解完整生命周期，
[案例 12](12_resource_bundle_and_integrity/README.zh-CN.md)演示多资源完整性校验。

下一步：[01 — 跟踪组件加载链路](01_loading_pipeline/README.zh-CN.md)。
