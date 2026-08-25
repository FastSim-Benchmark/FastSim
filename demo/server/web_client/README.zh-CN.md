# 浏览器控制面板

[English](README.md) | 简体中文 | [Server 示例](../README.zh-CN.md)

这是一个不编号、可选启用的真实 FastSim Server 浏览器客户端，不包含假仿真器或
模拟遥测数据。可信本地操作员在命令行选择一份已有 Run 配置和可选 lock；页面随后
可以启动唯一对应的 `fastsim-server`，控制该不可变 Run，并查看真实公开 HTTP 数据。

## 验证等级

**浏览器门禁和真实可见 Isaac 纵切均已通过。** 自动测试覆盖启动 argv、本地路径
校验、单子进程回收、代理 allowlist、body 上限、同源写操作、静态资源、状态解析、
来自 control state 的轴值、Track 构造、FPS/RTF 计算和 PNG 尺寸。原生纵切还验证了
生命周期控制、4 个实时实体、1 个发现到的控制 target、暂停时 tick 稳定、通用
Track 最终最大误差 `0.0142 rad`、终态资源清理，以及真实 1280×720
`sensors.overview` PNG。其他后端仍以各自公开 capability 为准。

## 安装 Server 包

请使用 FastSim 与所选后端所在的同一环境。`fastsim-plugin-server` `0.2.0` 当前可靠
来源是配套 GitHub 仓库：

```bash
git clone https://github.com/FastSim-Benchmark/FastSim-Plugins.git
cd FastSim-Plugins
python -m pip install ./packages/fastsim-plugin-server
fastsim-server --help
```

仅有版本号不表示该包已经发布到 PyPI。只有软件源确实发布该包后，才使用软件源
安装命令。

## 选择配置并启动 Web launcher

在 FastSim 仓库根目录选择相机示例 Run：

```bash
python demo/server/web_client/main.py \
  --config demo/server/08_camera_rgb_and_png/run.yaml
```

打开 <http://127.0.0.1:8080>。子进程尚未启动时，页面就会显示已选择的配置文件名。
点击 **Launch FastSim Server** 后，才会执行这一份固定本地选择。浏览器不会发送
配置路径，不能上传、替换或另选文件。

使用 lock 或另一份本地 Run：

```bash
python demo/server/web_client/main.py \
  --config /absolute/path/to/run.yaml \
  --lock /absolute/path/to/run.lock.yaml \
  --server-port 8000 \
  --port 8080
```

两个路径都必须已经存在，并且是非符号链接的普通 YAML、JSON 或 TOML 文件。
launcher 会解析已安装的 `fastsim-server` 命令并构造固定 exec argv，不使用 shell，
也不接受任意命令片段。
launcher 默认会显式向 Server 传递 `--application-open-timeout 120`，因此后端如果始终
无法产生首个 application frame，会以有上限的 Server operation 失败，而不是无限
等待。可用 Web launcher 的同名选项设置其他正数，上限为 3600 秒。

## 页面可以控制什么

进程控制负责启动和回收本 Web 应用拥有的唯一子进程。Run 控制调用真实异步 API：

- prepare、start、pause、resume、step、reset、stop 和 terminal close；
- 轮询已接纳 operation，直到终态；
- 查看保留的 operation，并请求取消；
- 带幂等 key 提交通用 `ControlTrack`。

控制编辑器不会虚构 actuator，也不声称支持任意刚体 pose 控制。所有可选机器人、
铰接物体或普通物体都来自 `GET /api/v1/control/targets`；只有当前 Run 为物体公布了
物理控制 target，它才会出现在列表中。轴、单位、controller、command space、
frame、semantics 和插值方式都取自该 descriptor。

起始轴值优先从 `GET /api/v1/control/state` 的 target 有序物理状态获得，绝不会静默
改成零。如果无法匹配当前值，提交会保持禁用，直到操作员输入并确认已校验的数值。
Scene 中的 `joint_ids` 会用于诊断展示，但不会拿它匹配编写配置时的 command axis
名称，因为二者身份不同。

## 页面可以观察什么

Run 活跃且浏览器标签页可见时，数据面轮询以下真实接口：

- Run、一致状态、控制状态、能力与控制 target；
- 插件宿主，以及有上限实例集合中每个精确
  `GET /api/v1/plugins/{instance}/status`；
- operation 历史；
- 分页场景 catalog 与实时场景状态；
- 默认来自 `sensors.overview` 的场景相机 PNG。

页面从公开场景快照自动显示物体根 pose，以及机器人/铰接物体关节状态。连续两份
一致状态 envelope 会得到两个实测性能值：

- tick FPS = 仿真 tick 增量 / 浏览器墙钟时间增量；
- real-time factor = 仿真时间增量 / 浏览器墙钟时间增量。

它们是当前轮询频率下的端到端观测值，不是后端原生 profiler 计数器。

相机面板只接收 sensor 实体 ID。显示前会验证 PNG IHDR 严格为 1280×720，并检查
Run/实体身份响应头。像素来自仿真场景内的 `sensors.overview` 相机，绝不是桌面、
原生 UI、viewport 或窗口截图。

不支持的 API、不可用帧、断线和类型化 HTTP 错误都会明确显示，不会被 mock 值替代。
状态与相机频率有上下限；进程停止后不再轮询仿真；Run 进入终态后停止相机和活跃
状态轮询；浏览器标签页隐藏时暂停所有周期轮询。process、simulation、camera 各自
使用自调度的单飞轮询 lane：慢响应不会叠加出并发请求；轮询代次失效后才返回的旧
响应，也不能覆盖较新的页面状态。

代理等待预算只由可信 launcher 选择和固定路由类别推导。生命周期提交使用
`max(application-open timeout, body-read timeout) + 5 秒`；控制提交使用
`max(application-open timeout, control timeout, body-read timeout) + 5 秒`；普通读取和
operation 取消使用 `max(query timeout, body-read timeout) + 5 秒`。因此合法的首次
application open 可以完整使用配置的 120 秒，不会让浏览器提前报告 502。浏览器通过
query 或 JSON body 都不能放大这些代理期限；端点自己的 `timeout_s` 仍由 Server 限制。

## stop 与 close 不同

`POST /api/v1/run/stop` 会取消并排空活跃控制，并终止后续 Run 工作；它不会让应用
变得可复用。HTTP 进程和 operation 历史仍然保留，此后唯一接受的生命周期写操作
是 terminal `POST /api/v1/run/close`。close 会完成插件后处理和应用清理并释放资源。

需要后处理时，先点 **Terminal close** 并等待 operation 完成，再用 **Stop process**
终止并回收本地子进程。关闭 Web launcher 也会终止和回收子进程，但结束进程不能
替代应用层 close。发送 `SIGTERM` 后，launcher 会自动等待
`max(application-open timeout, query timeout, body-read timeout) + 60 秒`。在默认请求
超时下，最终预算是 180 秒：Uvicorn 可先等待最长的已接纳请求（包括首次 application
open）结束，launcher 随后仍有 60 秒执行有界的 Core 取消、Server operation 排空、
插件 stop 和应用 close，并额外保留 15 秒调度余量；`SIGKILL` 只作为最后兜底。显式传入的
`--process-stop-timeout` 不得小于自动推导值，且不得超过 7200 秒，不应为了让慢插件
更快消失而随意缩短。

## 安全边界

这是可信本地 demo，不是公网编排服务：

- Web listener 只接受字面量 loopback IP；
- 每个请求的 `Host` 必须与 launcher 启动时确定的字面量 loopback IP 和端口严格
  一致；DNS rebinding 使用的主机名会在路由前被拒绝；
- 子进程固定在 `127.0.0.1`，浏览器不会持有其 token；
- 浏览器通过同源代理访问按 method 固定的 FastSim 路由，单请求上限 1 MiB、响应
  上限 16 MiB；
- 未知路径、几何资源字节、跨域写操作、任意命令、上传配置和后端原生句柄均被拒绝；
- bearer token、TLS key、配置内容和完整本地路径均不会进入浏览器状态；
- 子进程使用独立 process session，并在退出或 launcher 关闭时回收。

需要非 loopback 部署时，请在专用鉴权编排服务后直接使用安全 FastSim Server，
不要暴露此本地 launcher。

## 性能边界

Web 客户端是 pay-for-play。未运行本应用时，FastSim core 不承担 Web 轮询或序列化
开销。页面打开时可降低状态或相机频率；关闭相机可完全避免 PNG 编码。本 launcher
会启用 `--planning-reads`，因为页面需要显示场景实体。

子进程日志写入 `demo/server/web_client/output/fastsim-server.log`，Git 和打包流程
都会忽略它。

## 运行无原生仿真器测试

```bash
python -m pytest -q demo/server/web_client/tests/test_web_client.py
node --test demo/server/web_client/tests/test_state_parsing.mjs
python demo/server/web_client/main.py --help
```

返回 [Server 示例目录](../README.zh-CN.md)。
