# FastSim Server 示例

[English](README.md) | 简体中文 | [全部示例](../README.zh-CN.md)

这组教程把 FastSim Server 当成真正的远程仿真服务：一个进程持有一个 Run 槽位，
同一时刻最多持有一个不可变 Run；一个或多个客户端通过版本化的 `fastsim-http/1` API
与它交互。教程依次覆盖接口发现、生命周期、状态、控制、规划数据、场景相机、粒子
流体和最终清理。可选 Web Client 还会演示如何向空槽位启动一次 Run。

所有 `main.py` 都只使用 Python 标准库。程序只连接你亲自启动的服务，不会自行启动、
杀死或暗中重配 server 进程。

## 验证等级

**可执行 HTTP 客户端，带配置与打包门禁。** 每个程序都经过语法检查、支持 `--help`，
每份 `run.yaml` 都会实际编译。需要原生仿真器的案例仍然要求下文指定的仿真器、GPU
和显示环境；配置编译通过不能替代另一台机器上的相机、流体或控制真机验收。

## 安装

请使用已经装好 FastSim 和所选后端的同一个 Python 环境。`0.4.0` 的可靠安装来源
目前是配套 GitHub 仓库：

```bash
git clone https://github.com/FastSim-Benchmark/FastSim-Plugins.git
cd FastSim-Plugins
python -m pip install ./packages/fastsim-plugin-server
fastsim-server --help
```

已有 checkout 时，只需在仓库根目录执行其中的安装命令。版本号为 `0.4.0` 并不表示
它已经发布到 PyPI 或其他软件源。只有你的组织确实将它发布到软件源之后，才使用：

```bash
python -m pip install "fastsim-plugin-server==0.4.0"
```

原生 Isaac 案例使用 FastSim `0.1.0a18`、UniRoboSim Core `0.10.0`、UniRoboSim
Isaac Lab Adapter `0.10.6`，以及处于兼容 Python 3.12 环境中的 Isaac Lab 3.0 /
Isaac Sim 6.0。

## 两个终端的工作方式

先打开某个编号案例的 README。在终端 A 启动这一案例自己的 Run：

```bash
cd demo/server/01_discovery_and_capabilities
fastsim-server run.yaml
```

在终端 B 运行客户端：

```bash
cd demo/server/01_discovery_and_capabilities
python main.py
```

默认地址是 `http://127.0.0.1:8000`。执行 `python main.py --help` 可以查看
`--base-url`、`--timeout` 和可选的 `--token-file`。每个案例彼此独立；在同一端口
启动下一个案例前，先结束终端 A 中的旧服务。

## Server 启动参数

`fastsim-server` 固定使用一个 worker。当前公开启动参数如下：

| 参数 | 用途 |
| --- | --- |
| `--launch-root 别名=/绝对路径` | 授权一个可远程选择配置的命名根目录，可重复填写 |
| `--lock run.lock.yaml` | 使用不可变的已编译 Run lock |
| `--host HOST` / `--port PORT` | 选择监听地址，默认 `127.0.0.1:8000` |
| `--token-file PATH` | 从私有文件读取 bearer token |
| `--tls-cert-file PATH` / `--tls-key-file PATH` | 启用 TLS，二者必须同时提供 |
| `--timeout SECONDS` | 设置 FastSim 应用期限和继承的 HTTP 期限 |
| `--authority MODE` | 选择 `exclusive`、`operator`、`background` 或 `read_only` |
| `--planning-reads` | 发布场景、坐标系和规划几何服务 |
| `--application-open-timeout SECONDS` | 限制首次打开 FastSim application 的时间 |
| `--control-timeout SECONDS` | 单独覆盖 HTTP 控制 operation 期限 |
| `--query-timeout SECONDS` | 单独覆盖公开读取期限 |
| `--body-read-timeout SECONDS` | 限制接收单个请求 body 的时间 |
| `--max-in-flight-requests N` | 限制并发 HTTP 请求数 |
| `--max-buffered-body-bytes N` | 限制所有客户端合计缓存的请求字节数 |
| `--max-binary-requests N` | 限制相机、流体和几何二进制响应并发数 |

以 `fastsim-server --help` 为可执行事实来源。没有公开的 `--workers`、`--reload`
或明文 `--token` 参数。

## 学习路径

| 案例 | 远程能力 | 服务启动方式 |
| --- | --- | --- |
| [01 — 接口发现与能力](01_discovery_and_capabilities/README.zh-CN.md) | 健康、限制、OpenAPI、真实能力发现 | 普通启动 |
| [02 — 生命周期](02_lifecycle/README.zh-CN.md) | prepare、start、pause、step、resume、reset、stop | 普通启动 |
| [03 — Run、Scenario 与插件](03_run_scenario_and_plugins/README.zh-CN.md) | 不可变运行上下文、插件状态与事件 | 普通启动 |
| [04 — 状态与控制目标](04_state_and_control_targets/README.zh-CN.md) | 一致状态、目标描述、控制状态 | 普通启动 |
| [05 — Joint path 与 Track](05_joint_paths_and_tracks/README.zh-CN.md) | 简单与通用物理控制 | 普通启动 |
| [06 — Operation 与取消](06_operations_and_cancellation/README.zh-CN.md) | 列表、查看、筛选和取消任务 | 普通启动 |
| [07 — 场景、坐标系与几何](07_scene_frames_and_geometry/README.zh-CN.md) | 可筛选规划数据和资源字节 | 加 `--planning-reads` |
| [08 — 相机 RGB 与 PNG](08_camera_rgb_and_png/README.zh-CN.md) | 原始及浏览器可用的 1280×720 场景相机图像 | 普通、可见启动 |
| [09 — 粒子流体](09_particle_fluid/README.zh-CN.md) | 二进制位置与速度 | 普通、可见启动 |
| [10 — 最终关闭与远程安全](10_terminal_close_and_remote_security/README.zh-CN.md) | 排空控制、关闭 Run、远程鉴权 | 普通或安全远程启动 |

## 可选浏览器控制面板

[`web_client/`](web_client/README.zh-CN.md) 是不编号、按需启用的工程示例，适合希望
在同一个浏览器页面操作真实 FastSim Server 的用户。它是与仿真进程独立部署的纯静态
应用，直接连接另行启动的 Server Origin。Run 可以由 Server 启动命令预先选择；Server
也可以空载启动，再由浏览器上传一份独立配置，或选择运维者授权根目录下的服务端配置。

页面使用与编号客户端相同的公开 API，提供 Run 生命周期、operation 取消、插件和
场景状态、实测 FPS/实时倍率、只根据 `/api/v1/control/targets` 发现结果生成的通用
Track，以及真实的 1280×720 `sensors.overview` 场景相机 PNG。它不会录制桌面或
仿真器窗口。轮询频率有上限，标签页隐藏时暂停，Run 进入终态后停止。Web UI 仅在
连接时产生 HTTP、JSON 和图像开销，不进入 FastSim 默认的数据生产热路径。浏览器的
**Disconnect** 只断开客户端请求并清除内存 token，绝不会停止或关闭 Run。

## 请求是怎样执行的

生命周期和控制写入返回 `202 Accepted`，并不等于仿真已经执行完成。返回体包含
operation ID；共享客户端会轮询 `GET /api/v1/operations/{operation_id}`，直到状态
变成 `succeeded`、`failed` 或 `cancelled`。控制写入必须提供 `Idempotency-Key`，
因此同一请求重试不会意外执行两次。

当 Server 持有可替换 Run 槽位时，每个生命周期或控制写请求还必须携带最新
`GET /api/v1/launch` 返回的 `X-FastSim-Slot-Generation`。旧客户端如果仍引用上一代
Run，会得到 `409 stale_slot_generation`，而不会误控制其他客户端后来启动的新 Run。
固定、不可替换的 SDK Server 继续兼容原先可省略该请求头的调用方式。

已接纳任务属于 Run，而不是某条网络连接。客户端断开不会取消任务；取消必须显式
调用 `DELETE /api/v1/operations/{operation_id}`。

## 本教程覆盖的 API

| 分组 | 路由 |
| --- | --- |
| 发现 | `/health/live`、`/health/ready`、`/api/v1`、`/api/v1/launch`、能力和 OpenAPI |
| Run | `/api/v1/run`、`/api/v1/run/launch`、snapshot、全部生命周期写入，包括 `/run/close` |
| Scenario/插件 | Scenario 摘要与四个分区；插件宿主、单实例状态和分页事件 |
| 状态/控制 | 状态、目标、控制状态、joint path、通用 Track |
| Operations | 列表、单项查询、筛选和删除 |
| 规划读取 | 分页场景/坐标系/几何目录、状态、变换和标准 Range 资源读取 |
| 二进制状态 | 带 Run/实体身份响应头的相机 RGB24、PNG 和粒子流体 float64 数据 |

插件查询分三层：`GET /api/v1/plugins/status` 返回宿主及全部实例；
`GET /api/v1/plugins/{instance}/status` 返回一个精确实例和有上限的宿主上下文；
`GET /api/v1/plugins/events` 返回基于游标的事件页。插件没有独立远程启停 API，
其生命周期跟随所属 Run。

场景、坐标系和几何 catalog 通过有上限的 `offset`、`limit` 分页。几何资源支持一个
标准 `Range: bytes=...` 响应头，并返回 `Accept-Ranges` 和 `Content-Range`。相机与
流体通过 `X-FastSim-Run-Id`、`X-FastSim-Entity-Id` 标识不可变 Run 和请求实体，
同时返回 generation、tick 和仿真时间。

## 一个进程同一时刻只持有一个 Run

Server 可以在进程启动时选择 `run.yaml`，也可以空载启动。空载模式只接受一份受限的
YAML/JSON/TOML 文本上传，或授权根目录内的服务端相对路径。当前 Run terminal close
完成并释放资源后，才能启动下一份配置；并行 Run 仍应使用多个独立 Server 进程。
远程调用方不能执行任意 Python，也不能取得后端原生句柄。

## 远程监听安全

默认只监听 loopback。监听其他网卡时，必须同时使用 TLS 和私有 bearer-token
文件。不要把 token 写进 `run.yaml`，也不要作为明文命令行参数：

```bash
chmod 600 ./fastsim-server.token
chmod 600 ./server.key
fastsim-server run.yaml --host 192.0.2.10 \
  --token-file ./fastsim-server.token \
  --tls-cert-file ./server.crt \
  --tls-key-file ./server.key
```

客户端使用 HTTPS，并从受保护文件读取 token：

```bash
python main.py --base-url https://192.0.2.10:8000 \
  --token-file ./fastsim-server.token
```

健康检查和接口文档与仿真数据一样需要鉴权。标准库 HTTPS 客户端默认校验证书。

## 最终关闭

`POST /api/v1/run/stop` 会取消并排空活跃控制，并终止后续 Run 工作；停止后的应用
不能复用。HTTP 进程和 operation 历史仍可读取，此后唯一接受的生命周期写操作是
`POST /api/v1/run/close`。close 会完成插件后处理和应用清理并释放资源。已经关闭的
Run 不能重新打开。若 Server 以固定位置参数启动，请结束进程后再选择另一份 Run；
若 Server 以动态启动模式空载运行，close 后槽位会回到 `idle`，可由浏览器继续启动
下一份 Run。

从 [01 — 接口发现与能力](01_discovery_and_capabilities/README.zh-CN.md) 开始。
