# FastSim Web Client

[English](README.md) | 简体中文 | [Server 示例](../README.zh-CN.md)

这个 Web Client 是一个独立的纯静态应用。它可以部署到任意静态文件服务器或 CDN，
并通过公开 HTTP API 直接连接另行运行的 `fastsim-server`。前端不导入 FastSim、不启动
仿真器、不持有 Server 进程、不读取 Run 配置，也不存在中间代理。

## 本地运行

需要两个彼此独立的终端。第一个终端持有仿真，第二个终端只托管 HTML、CSS 和
JavaScript。

### 终端 1：启动 FastSim Server

在 FastSim 仓库根目录执行：

```bash
fastsim-server demo/server/08_camera_rgb_and_png/run.yaml \
  --host 127.0.0.1 \
  --port 8000 \
  --browser-origin http://127.0.0.1:8080
```

`--browser-origin` 声明允许浏览器访问该 Server 的唯一前端 Origin。协议、主机和端口
必须和实际打开的前端地址完全一致。控制 API 不应使用 `*`。

Run 配置由 Server 命令选择，并在本次 Server 生命周期内保持不变。浏览器不能发送
配置路径、上传 Run，也不能改变该 Run 已选择的 backend。

### 终端 2：独立托管静态前端

下面使用 Python 自带的静态服务器只是为了方便，不是前端运行依赖：

```bash
python -m http.server 8080 --bind 127.0.0.1 --directory demo/server/web_client/static
```

换成 Nginx、对象存储或 CDN 也一样。打开 <http://127.0.0.1:8080>，保留默认 Server
地址 `http://127.0.0.1:8000`，点击 **Connect**。

两个命令互不依赖。关闭静态文件服务器不会终止 FastSim Server；停止 FastSim Server
也不影响前端文件如何部署。

## 连接 Server

Connection 面板包含：

- **FastSim Server URL**：完整的 `http://` 或 `https://` Origin。为了方便再次使用，
  该地址可以保存在浏览器 local storage 中。
- **Bearer token**：连接受保护 Server 时可填写。它只保存在当前模块内存中；连接后
  输入框会清空，断开时内存值会清除，绝不会进入 URL、local storage、日志或部署
  配置。
- **Live** 与 **Ready**：分别显示 `GET /health/live` 和 `GET /health/ready` 的真实
  结果。

请求显式禁用浏览器凭据，不发送 referrer，也不跟随重定向。连接失败会直接显示，
不会用模拟遥测数据掩盖问题。每个 HTTP 请求还有有限的传输期限：健康和相机请求为
10 秒，普通读取为 40 秒，异步生命周期/控制接纳为 3605 秒，因此浏览器不会缩短
Server 正常的 application-open 或控制预算。返回 `202 Accepted` 后，operation 属于
Run；随后原始 HTTP 请求或浏览器连接结束，也不会取消该 operation。

## Disconnect 不等于停止仿真

点击 **Disconnect** 只会停止当前标签页的请求并清除内存 token。它不会调用 `stop`
或 `close`，也不会取消已经接纳的 operation；远端仿真保持当前状态继续存在。
Disconnect 还会中止浏览器中所有尚未完成的 HTTP 请求，因此即使 Server 或网络永久
不响应，也不会阻止下次连接启动新的轮询代次。

改变仿真生命周期必须明确点击对应按钮：

- **Stop Run** 调用 `POST /api/v1/run/stop`，终止后续工作并排空活跃控制；
- **Terminal close** 调用 `POST /api/v1/run/close`，完成插件后处理并释放应用资源；
- 关闭页面或网络中断不会调用这两个接口中的任何一个。

这个边界对于远程操作很重要：客户端网络断开绝不能悄悄销毁一次 Run。

## 控制与观测能力

连接后，页面直接使用 FastSim Server 路由：

- prepare、start、pause、resume、step、reset、stop、close 生命周期控制；
- Run 身份、一致状态、仿真 tick、实测 FPS 和实时倍率；
- 场景实体位姿，以及机器人和普通铰接物体的关节状态；
- Plugin Host 和每个插件实例的状态；
- 异步 operation 历史与取消；
- 可移植 control target 和通用 `ControlTrack` 提交；
- 来自 `sensors.overview` 或其他传感器实体的场景相机 PNG。

控制编辑器以 descriptor 为准。target、轴、单位、command space、controller 和当前轴值
来自 `/api/v1/control/targets` 与 `/api/v1/control/state`；页面不会假设所有铰接物体
都是机器人。相机帧显示前会验证它是 1280×720 PNG，并检查 FastSim 身份响应头。

健康状态、轻量 Run 状态、operation 状态、仿真数据和相机分别使用独立的
single-flight 轮询通道。连接到 `cold`、`open` 或其他尚未 prepare 的 Run 时，页面只
轮询健康接口、低频 `/api/v1/run` 和 `/api/v1/operations`，不会请求插件状态、capabilities、
control targets、仿真状态、control state、scene state、scene catalog 或相机画面。只有
生命周期进入 `prepared`、`running` 或 `paused` 后，数据面读取才会启动。

任意活跃的 `lifecycle.*` operation 都会关闭运行时读取门禁。页面会停止并取消尚未
完成的 Run 状态、仿真、插件、控制、场景和相机轮询，只继续轮询健康和 operation
状态。无论 lifecycle 命令来自当前页面，还是由其他客户端发起后被 operation 列表发现，
规则都相同。operation 进入终态后，页面会单次读取 `/api/v1/run`，再重新开放数据面并
恢复低频 Run 状态轮询。
提交异常通过 `finally` 恢复门禁；断开和切换 backend 会让旧门禁代次失效，因此旧操作
完成后无法重启新连接的轮询。标签页隐藏时也会暂停轮询，相机轮询可以单独关闭。

## Bearer 认证

创建私有 token 文件，并在启动 Server 时保留同一条 browser-origin 规则：

```bash
fastsim-server demo/server/08_camera_rgb_and_png/run.yaml \
  --host 127.0.0.1 \
  --port 8000 \
  --browser-origin http://127.0.0.1:8080 \
  --token-file ./fastsim-server.token
```

连接前把文件中的 token 粘贴到密码输入框。不要把 token 放进 query string，也不要把
token 文件提交到仓库。Web Client 与 FastSim Server 使用完全相同的 RFC6750
`b64token` 规则：总长度为 32～4096 个 ASCII 字符；主体只能包含 `A-Z`、`a-z`、
`0-9`、`-`、`.`、`_`、`~`、`+`、`/`，可选的 `=` padding 只能连续出现在末尾。
Unicode、NUL/控制字符、任意空白、内部 `=` 和其他标点都会被拒绝。输入框为空表示不
启用认证。

## 远程部署

Server 监听非 loopback 地址时，必须同时启用 TLS 和 Bearer 认证：

```bash
fastsim-server /srv/fastsim/run.yaml \
  --host simulation.example.com \
  --port 8443 \
  --browser-origin https://control.example.com \
  --token-file /run/secrets/fastsim-server.token \
  --tls-cert-file /run/secrets/server.crt \
  --tls-key-file /run/secrets/server.key
```

把 `static/` 中的文件部署到 `https://control.example.com`，然后在页面里填写公开的
Server Origin `https://simulation.example.com:8443`。传给 `--host` 的主机名必须解析到
该机器实际持有的地址，浏览器访问的 Server authority 也必须使用相同主机名和
`--port`，TLS 证书必须覆盖它。本版不承诺 NAT、反向代理或外部 TLS termination 可以
透明工作。HTTPS 前端会拒绝 HTTP 后端，因为浏览器会拦截这种 mixed active content。

正式部署时，应由静态站点响应头设置 Content Security Policy，并把 `connect-src`
收窄到唯一预期的 Server Origin。为了允许运行时选择 Server，随示例提供的通用 HTML
使用了范围较宽的 `http: https:`；生产部署必须收紧。静态主机还必须同时发送
`Content-Security-Policy: frame-ancestors 'none'` 和 `X-Frame-Options: DENY`，防止
clickjacking。HTML `<meta>` 形式的 CSP 无法实现 `frame-ancestors`。作为纵深防御，
应用检测到 `window.top !== window.self` 时也会拒绝 bootstrap：嵌入页面不会向 Server
发送任何请求，并明确显示已阻断状态。FastSim Server 需要返回精确的 CORS Origin，
并暴露 FastSim 身份与 Range 响应头，绝不能配置带凭据的通配 Origin。

## 打包与性能

源码包和 FastSim Wheel 会把该静态应用放到
`share/fastsim/demo/server/web_client/static`。这些仍然只是普通静态文件：前端服务器
不需要导入 FastSim，也不需要安装任何仿真器。

Web Client 是按需付出性能成本的。没有浏览器连接时，FastSim Core 不承担 Web 轮询
开销；连接页面后，可以降低状态和相机频率，或者关闭相机，以减少 HTTP 序列化和
PNG 渲染工作。

## 测试前端

测试只需要 Node.js，不需要 Python 包和仿真器：

```bash
node --test demo/server/web_client/tests/test_state_parsing.mjs
```

测试覆盖 URL 校验、直连端点构造、只驻留内存的 Bearer、强制 fetch 安全选项、HTTP
错误传播、状态解析、通用 Track 构造、PNG 验证、轮询 single-flight/代次行为、cold
Run 重型读取抑制，以及 lifecycle 数据面门禁和在途取消。

返回 [Server 示例目录](../README.zh-CN.md)。
