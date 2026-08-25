# 01 — 跟踪组件加载链路

[English](README.md) | 简体中文 | [全部组件案例](../README.zh-CN.md)

## 面向读者

如果你会修改 YAML，但还不知道 FastSim 如何处理 `use:`，请从这里开始。
本案例不要求仿真器知识。

## 验证等级

**仅配置验证。** 本案例会解析真实的本地 Registry，校验 manifest 与资产摘要，
并构建不可变的 `ExecutionPlan`。它不会启动 PyBullet，也不声称通过了原生仿真验证。

## 你将学到什么

一条简短的 `use:` 会经过以下完整链路：

```text
run.yaml 中的 use
  -> 最近的 .fastsim/project.yaml
  -> 具名 Registry index
  -> stable 指向的 1.0.0 发布版
  -> 经过摘要校验的组件 manifest
  -> pybullet variant
  -> 经过摘要解析的 URDF resource
  -> 不可变 ExecutionPlan
```

## 文件说明

- `run.yaml` 请求一个可复用的方块组件。
- `main.py` 编译 Run，并断言加载链路中的关键结果。
- [组件 manifest](../catalog/object_cube.yaml) 声明组件及其各后端 variant。
- [Registry index](../catalog/index.yaml) 把 identity 映射到 stable 版本和带摘要的 manifest。
- `../.fastsim/project.yaml` 注册 index，并声明可信资产根目录。

## 逐行阅读组件 manifest

链接中的 manifest 包含：

```yaml
schema: fastsim-component/1              # 组件文档协议。
id: object://fastsim/component-demo-cube # 稳定、面向使用者的 identity。
version: 1.0.0                           # 不可变发布版本。
kind: object                             # 允许放到 scene.objects。
semantics:
  category: primitive                    # 可移植的描述性元数据。
variants:
  pybullet:                              # run.yaml 选择 PyBullet，因此选中它。
    resources:
      model:                             # 组件内部的资源名称。
        uri: assets/cube.urdf             # 相对于当前 manifest。
        format: model/vnd.urdf+xml       # 明确的机器可读格式。
        role: simulation                 # 用于构建仿真实体。
        sha256: 29d00308...              # 预期资源字节，编译成功前必须匹配。
```

真实 manifest 还包含 MuJoCo 和 Isaac Lab variant。因此切换后端时组件 identity
保持不变，由 variant 选择后端能接受的资产表达。

Registry index 提供两项不应写入 Run 的信息：

```yaml
stable: 1.0.0                            # use 省略 @version 时选择的版本。
releases:
  1.0.0:
    manifest: object_cube.yaml           # 相对于 index 的位置。
    sha256: df81158b...                  # 精确的文件内容完整性门禁。
```

Index 的 SHA-256 校验 manifest 原始文件字节；Plan 中的 `manifest_sha256` 校验通过
验证后的规范化 manifest 含义。两者负责不同层次，因此不要求数值相同。

## 逐行阅读 `run.yaml`

```yaml
schema: fastsim/2                        # FastSim vNext Run 协议。
name: component-loading-pipeline         # 人类可读的运行名称。
backend: pybullet                        # 选择 manifest 的 pybullet variant。

runtime:
  physics_hz: 60                         # 期望的物理频率。
  control_hz: 30                         # 期望的控制接收频率。
  seed: 101                              # 确定性运行随机种子。

scenario:
  scene:
    objects:
      cube:                              # 本次 Run 内别名：objects.cube。
        use: object://fastsim/component-demo-cube
        pose:
          xyz_m: [0.0, 0.0, 0.5]        # 世界坐标位置，单位米。
          quat_xyzw: [0.0, 0.0, 0.0, 1.0] # 单位旋转，XYZW 顺序。
```

`cube` 只是本次 Run 的别名；`object://fastsim/component-demo-cube` 才是可移植的
目录 identity。编译器会在 plan 中把无版本请求固定为
`object://fastsim/component-demo-cube@1.0.0`。

## 阅读 `main.py`

1. `Path(__file__).with_name("run.yaml")` 从脚本位置寻找相邻 Run，不依赖当前工作目录。
2. `load_project(RUN_FILE)` 向上发现 `../.fastsim/project.yaml`。
3. `project.compiler().compile_file(RUN_FILE)` 加载 index、校验 manifest 摘要、
   选择 `pybullet`、解析 URDF，并冻结 plan。
4. 断言验证 identity、版本、manifest 摘要、variant、资源格式、资源摘要和 plan 摘要。

代码只使用公开的 `fastsim.config` API。

## 运行

```bash
cd demo/components/01_loading_pipeline
fastsim config validate run.yaml --json
fastsim config expand run.yaml
fastsim config explain run.yaml scenario.scene.objects.cube.use
fastsim config lock run.yaml --output run.lock.yaml
fastsim config verify-lock run.lock.yaml --json
python main.py
```

`lock` 会创建本地生成文件；完成练习后可安全删除。

## 预期输出

`validate` 会报告 `"ok": true`。`main.py` 输出类似：

```text
use       -> object://fastsim/component-demo-cube
release   -> object://fastsim/component-demo-cube@1.0.0
variant   -> pybullet
resource  -> model (model/vnd.urdf+xml)
plan      -> sha256:...
```

修改 manifest 或有效 Run 后，摘要前缀可能改变；完整摘要始终为 64 位十六进制字符。

## 常见错误

- `PROJECT_CONFIG_NOT_FOUND`：保持 Run 位于本 demo 树内，或显式传入 project；
  仅复制 `run.yaml` 会丢失 Registry 上下文。
- `COMPONENT_NOT_FOUND`：对照 `catalog/index.yaml` 检查 `use` identity。
- `MANIFEST_DIGEST_MISMATCH`：manifest 已修改但发布摘要未更新。这是完整性错误，
  不应该绕过。
- `RESOURCE_OUTSIDE_TRUSTED_ROOT`：在 project 中登记所需资产根目录，不要宽泛信任
  无关目录。

## 下一步

继续阅读 [02 — Object 组件](../02_object_component/README.zh-CN.md)。
