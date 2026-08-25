# 06 — Operation 与取消

[English](README.md) | 简体中文 | [Server 示例](../README.zh-CN.md)

远程任务不会因为某个 HTTP 客户端断开而消失。本案例提交一条刻意较长的 joint path，
读取 operation、请求取消、等待终态，并筛选有上限的 operation 历史。

## 验证等级

**可见原生 Isaac 取消路径。** 在非常快的机器上，取消可能与完成竞争；程序会如实
报告 `cancelled` 或已经到达的终态，不会把关闭自己 socket 当作取消。

## 运行

终端 A：

```bash
cd demo/server/06_operations_and_cancellation
fastsim config validate run.yaml --json
fastsim-server run.yaml
```

终端 B：

```bash
cd demo/server/06_operations_and_cancellation
python main.py --timeout 30
```

`GET /api/v1/operations/{id}` 返回当前进度和最终结果。`DELETE` 只对可取消控制工作
请求取消；生命周期 operation 会拒绝不安全取消。最后的列表通过 `kind`、`offset`
和 `limit` 查询，而不是请求无上限历史。

如果 operation 已经结束，`DELETE` 可能返回 `409`；示例只捕获这一预期竞争，然后
继续读取真实终态。

下一步：[07 — 场景、坐标系与几何](../07_scene_frames_and_geometry/README.zh-CN.md)。
