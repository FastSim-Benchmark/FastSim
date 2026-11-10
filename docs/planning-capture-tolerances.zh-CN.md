# 规划快照有效性容差

[English](planning-capture-tolerances.md)

`params.planning_capture_tolerances` 决定不可变规划快照何时被判为
`CAPTURE_STALE`。它不修改物理、接触间隙或控制增益。参数必须先在组件的
`config_schema.properties` 中显式声明，才可由组件默认值或 Run 实例覆盖。

## 物体朝向

物体仅支持 `angular_rad`。例如只为方盘启用约 0.5° 的朝向门槛：

```yaml
scenario:
  scene:
    objects:
      task_plate:
        use: object://example/plate
        params:
          planning_capture_tolerances:
            angular_rad: 0.008726646259971648
```

该门槛只用于此物体的根位姿、所属 link、frame 和碰撞几何的朝向比较。
物体配置拒绝 `linear_m`、`joints` 和未知字段；所有世界位姿平移仍使用原有
1mm 门槛。未配置的物体和机器人的根朝向保持原规则。省略整个配置时行为及
序列化不变；显式空配置补为 `angular_rad: 0.001`；零表示精确比较。
非有限值、负值和不合法字段在编译及锁文件验证时拒绝。

`PlanningCaptureView.object_angular_tolerances` 将显式物体策略投影为不可变、
规范排序的 `(entity_id, angular_rad)` tuple。条目只能指向当前 captured catalog
中的启用物体，不包含机器人策略；未声明时为空 tuple。这些值属于同一个 Run、
plan digest 和 capture authority，revalidation 前后保持不变，消费者必须拒绝策略漂移。

Mission 的逻辑持物交接共用这一显式物体角度，不再设置第二份 Mission 参数。
未声明物体仍采用 0.001rad；交接平移仍使用 1mm 欧氏距离门槛。零要求精确相对朝向，
允许等价四元数符号。其余 capture、选择、epoch、碰撞、控制与所有权检查均保留。
此集成需要配套的 FastSim/Mission 构建；缺少公开字段的旧 capture API 会明确拒绝，
不会静默忽略物体策略。

## 机器人关节

机器人配置支持 `angular_rad`、`linear_m` 及按物理关节名称索引的 `joints`。
机器人组件还须在 `semantics.joints` 声明物理关节，在
`semantics.joint_units` 用 `rad` 或 `m` 声明 SI 位置单位。将下列内容合入
原有组件声明：

```yaml
config_schema:
  type: object
  properties:
    planning_capture_tolerances:
      type: object
      additionalProperties: false
      properties:
        angular_rad: {type: number, minimum: 0}
        linear_m: {type: number, minimum: 0}
        joints:
          type: object
          additionalProperties:
            type: object
            additionalProperties: false
            properties:
              angular_rad: {type: number, minimum: 0}
              linear_m: {type: number, minimum: 0}
defaults:
  params:
    planning_capture_tolerances:
      angular_rad: 0.005236
      linear_m: 0.001
```

Run 可通过 `scenario.scene.robots.<实例>.params` 覆盖默认值或单个关节：

```yaml
planning_capture_tolerances:
  angular_rad: 0.005236
  linear_m: 0.001
  joints:
    op3_e_joint12:
      angular_rad: 0.004
```

关节名称来自各自组件。G2 资产由独立本地资产库管理，不随 FastSim wheel
分发。每个关节覆盖只允许一个与其位置单位对应的字段；未知名称、错误单位、
未声明参数、负值和非有限数值均拒绝，零表示精确比较。优先级为关节覆盖、
机器人默认值；已启用配置内省略的角度和线性字段默认为 0.001 rad/m。
省略整个配置时保持既有行为和计划序列化。

所属后代 link、frame 和碰撞几何的朝向门槛取祖先旋转关节门槛的最大值，
不会累加；关节坐标仍独立检查。机器人根朝向及所有位姿平移保持原有
0.001 rad/m 门槛。机器人 `linear_m` 只影响平移关节坐标。无关或未知归属的
对象保留原规则。0.146° 和 0.181° 的合成扰动回归会通过 0.005236 rad 角度
门槛，并被旧 0.001 rad 门槛拒绝；不表示新增了物理 G2 抖动测量，也不保证
所有静止快照都能通过，长杠杆臂仍可能产生超过 1mm 的平移。

## 生效与边界

编译将规范化配置写入不可变计划与锁文件。修改后必须重新编译并重启，旧锁
保留原有规则。成功复核不会推进最初的捕获参考。TTL、目录与代际标识、
物理 attach 身份、碰撞、关节限位、控制到位检查均不改变。目录归属按不可变
目录身份缓存，不逐物理帧重算。该门槛只是规划新鲜度的可配置死区，不能作为
碰撞安全或夹持成功的证明。
