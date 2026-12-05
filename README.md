# 离线段路由编排（Offline Segment Routing Orchestrator）

跨机房备份流量必须沿网管指定的逐跳线路转发，而入口设备能压入的标签数量有限。
本服务用 FastAPI 实现离线的段路由（SR-MPLS 风格）编排：录入有向拓扑与正整数链路
代价后，为指定线路计算**标签数最少**的段栈；网管可登记采用的段栈，调价后按新代价
复核，若原栈可能走偏则指出最早可能偏离的一跳并给出替代栈。

## 概念与规则

- **指定线路**：一个有序节点列表 `path = [v0, v1, …, vn]`，每一跳 `(vi, vi+1)`
  必须是拓扑中存在的有向链路。
- **邻接段（adjacency segment）**：精确钉住一跳指定链路，占 1 个标签，永不走偏。
- **节点段（node segment）**：把流量沿最短路送往某中间/目标节点，占 1 个标签。
  仅当从当前位置到该节点的**每条最短路都与指定路段一致**（即指定路段是唯一最短
  路，无 ECMP 分支）时才可用。
- **编排目标**：段栈能走完整条线路且标签数不超过上限；服务返回标签数最少的段栈
  （平局时优先节点段、优先更长的跳跃）。最少标签数仍超限则报告无解，并给出所需
  的最少标签数。
- **复核**：调价（只允许修改已有链路的代价，拓扑版本号 +1）后对已登记栈重放校验。
  邻接段永远安全；节点段重新做唯一最短路检查。若失效，报告**最早可能偏离的一跳**
  （位置、期望下一跳、可能分流到的替代下一跳），并按新代价重新规划替代栈；替代栈
  也不可行时明确报告无解。原登记永不修改，复核结果追加进审计历史。

## 版本与原子性语义（调价 × 用图）

- **调价整批原子生效**：`POST /cost-updates` 先在当前版本图的私有副本上校验并应用
  整批更新（所有链路必须存在、代价为正整数）。整批成功才一次性发布为新图、版本号
  **只 +1 一次**；任一条更新非法则返回 400，副本丢弃，**原代价与原版本号保持不变**
  （不会出现“前几条已改、后一条报错”的半批状态）。
- **每个结果来自同一个完整版本**：拓扑查询、规划、复核都会先固定一个
  `(version, graph)` 快照；已发布的图不可变（调价总是复制出新图再换发），因此一次
  规划/复核中的最短路计数、偏离扫描与替代栈规划绝不会混用两版代价。
- **与调价交错时**：并发请求可以落在整批生效前的版本或生效后的版本，两者都是完整
  一致的版本；系统保证不会出现半批代价，也不会把旧代价算出的结果标成新版本。
- **登记即定版**：新建登记在存储临界区内对“当前完整版本”校验段栈，通过后才保存，
  登记的 `topology_version` 就是校验所用版本；不适用则 400 且不写入。
- **复核注明实际版本**：`RevalidateResponse.topology_version` 与每条审计历史的
  `topology_version` 均为本次复核实际使用的版本（替代栈携带同一版本）。
  `PlanResponse.topology_version` 同理标明规划所用版本。原登记及其版本永不被改写。

## 运行

```bash
docker compose up --build
# 打开 http://localhost:8000/docs 进行交互式演示
```

本地开发（Python 3.11+）：

```bash
pip install -r requirements-dev.txt
uvicorn app.main:app --reload
```

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/topologies` | 录入有向拓扑（名称 + 链路列表） |
| GET | `/topologies/{tid}` | 查看拓扑与当前版本 |
| POST | `/topologies/{tid}/plans` | 为指定线路规划最少标签段栈（响应含 `topology_version`） |
| POST | `/topologies/{tid}/registrations` | 登记采用的段栈（先按当前代价校验） |
| GET | `/topologies/{tid}/registrations` | 列出全部登记 |
| GET | `/topologies/{tid}/registrations/{rid}` | 查看原登记与复核历史 |
| POST | `/topologies/{tid}/cost-updates` | 调价（已有链路的新代价），版本 +1 |
| POST | `/topologies/{tid}/registrations/{rid}/revalidate` | 按新代价复核登记栈 |
| GET | `/health` | 健康检查 |

## 演示流程（也可在 /docs 中逐步执行）

```bash
# 1. 录入拓扑：指定线路 A-B-C-D（各代价 1），备选绕行 A-E-D（各代价 2）
curl -s -X POST localhost:8000/topologies -H 'Content-Type: application/json' -d '{
  "name": "demo",
  "edges": [
    {"source":"A","target":"B","cost":1},
    {"source":"B","target":"C","cost":1},
    {"source":"C","target":"D","cost":1},
    {"source":"A","target":"E","cost":2},
    {"source":"E","target":"D","cost":2}
  ]}'
# 2. 规划：线路 ["A","B","C","D"]，标签上限 3 → 1 个节点段 A->D
curl -s -X POST localhost:8000/topologies/<tid>/plans -H 'Content-Type: application/json' \
  -d '{"path":["A","B","C","D"],"label_limit":3}'
# 3. 登记返回的段栈
curl -s -X POST localhost:8000/topologies/<tid>/registrations -H 'Content-Type: application/json' \
  -d '{"path":["A","B","C","D"],"label_limit":3,"segments":[{"type":"node","source":"A","target":"D","hops":["A","B","C","D"]}]}'
# 4. 调价：C->D 从 1 调到 3（绕行 A-E-D 变得更便宜）
curl -s -X POST localhost:8000/topologies/<tid>/cost-updates -H 'Content-Type: application/json' \
  -d '{"updates":[{"source":"C","target":"D","cost":3}]}'
# 5. 复核：status=at_risk，最早可能偏离第 0 跳（A 处可能分流到 E），
#    并按“优先节点段、优先更长跳跃”的平局规则给出替代栈
#    [节点段 A->B (A-B), 节点段 B->D (B-C-D)]（2 个标签；
#    [节点段 A->C, 节点段 C->D] 同为 2 标签的合法分解），
#    响应与历史均注明实际使用的 topology_version=2
curl -s -X POST localhost:8000/topologies/<tid>/registrations/<rid>/revalidate
```

一键演示（服务已启动时）：`python3 scripts/demo.py`

## 测试

```bash
pip install -r requirements-dev.txt
python3 -m pytest -q
```

- `tests/test_sr.py`：最短路计数、节点段唯一性判定、DP 规划、标签上限无解、
  最早偏离跳定位（段首/段中/不可达）、邻接段永不走偏、登记校验。
- `tests/test_api.py`：建拓扑 → 规划 → 登记 → 调价 → 复核全生命周期，
  原登记保留与审计历史、无解分支、各类 400/404。
- `tests/test_versioning.py`：调价批次原子性（中间含不存在链路时整批回滚、
  版本不升、代价不变）、成功批次整批生效只升一版、登记版本戳与校验版本一致、
  旧栈不能盖新版登记、复核响应/历史版本与实际计算版本一致，以及多线程 + ASGI
  交错压测（每个计划/复核结果都与所标注版本的图重算结果逐字一致）。

对正在运行的服务（含 Docker Compose 启动的实例）做真实 HTTP 交错校验：

```bash
docker compose up --build        # 另一个终端
python3 scripts/interleave_check.py http://localhost:8000
# 61 项检查：并发计划/复核/登记与调价交错下的版本一致性，以及失败批次原子性
```

该脚本只用标准库与 `app.sr`（纯标准库核心），会在本地重建每个版本的图，
把每个响应与对应版本的重算结果比对；退出码 0 表示全部通过。

## 设计说明与已知限制

- 并行边按最小代价合并（最短路意义下不可区分）；不允许自环与零/负代价。
- 节点段可用性 = 指定路段是**唯一**最短路（Dijkstra + 最短路计数，计数截断到 2）。
- 最早偏离跳：沿指定路段顺序扫描，找到第一个满足“指定前缀仍是最短路、且存在一条
  非指定出边落在某条最短路上”的位置。
- 状态保存在进程内存中（离线工具），重启即清空；如需持久化可替换 `app/store.py`。
- 调价只支持修改已有链路代价，不支持增删链路/节点（可作为后续扩展）。
