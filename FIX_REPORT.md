# 修复报告：调价原子性与“调价 ↔ 用图”版本错配

任务：一批调价中含不存在的链路时接口报错，但排在前面的改价已生效；调价与段栈登记/
复核交错时，旧代价算出的结果可能被记成新版本。要求：调价整批成功才一次生效并升一版，
失败保留原代价与版本；拓扑查询、规划、复核的单次结果都来自同一个完整版本；交错时可用
整批生效前或生效后的版本；新登记仅在段栈适用于当前拓扑时保存并记录当时版号；复核响应
与历史注明实际使用版本，原登记保留；沿用现有 API，Docker Compose 启动并在 `/docs` 演示。

## 一、问题定位（修复前已复现）

基线代码（提交 `972406f`）存在两处独立缺陷，用 `/tmp/repro/repro.py` 复现：

1. **批次非原子（`app/store.py` 旧 `apply_cost_updates`）**：在 `self._lock` 内逐条
   直接改 `topo["graph"]`，版本号在循环结束后才 `+1`。批次中间遇到不存在的链路时
   `GraphError` 抛出，前几条更新已写入活图。复现批次
   `[A→B=5, X→Y(不存在), B→C=7]` 返回 400 后：`version` 仍为 1，但 `A→B` 已从 1
   变成 5 —— 代价与版本背离。
2. **版本标签错配（`app/main.py` 旧登记/复核流程）**：端点先对活的 `topo["graph"]`
   做校验/计算，之后才在 store 里读 `topo["version"]` 落库/写历史，中间没有与调价
   互斥或固定快照。复现：v1 代价下校验通过 `A→D` 单节点段 → 交错提交 `C→D=3`（v2，
   该栈已失效）→ 旧流程仍把登记记为 `topology_version=2`；在 v2 图上重放校验直接
   报 “node segment #0 ... is not usable”。复核端点同理可能把计算所用图与返回/历史里
   的 `topology_version` 配成两版。

## 二、修复方案与改动清单

核心思路：**把拓扑建模为不可变的完整版本快照，调价“复制—整批校验—单点换发”，
所有读结果先固定 `(version, graph)` 一对快照；登记的校验、版号、写入在同一临界区。**

| 文件 | 改动 |
| --- | --- |
| `app/sr.py` | 新增 `Graph.copy()`：复制邻接表，供调价在私有副本上构建候选版本；已发布图此后不再被原地修改。规划/复核核心算法未改。 |
| `app/store.py` | 重写版本与并发模型：① 每个拓扑记录 `graph_versions: {version: Graph}` 保留各完整版本快照；② `apply_cost_updates` 在锁内 `current.copy()` 后对**整批**逐条 `set_cost`（校验正代价与链路存在），全部成功才一次性替换 `graph` 并 `version += 1`、登记新快照；任何一条失败则候选副本丢弃，现图/版本不变并原样抛出 `GraphError`；③ 新增 `snapshot(topo)` 在锁内原子取出 `(version, graph)`，新增 `version_graph(...)`；`get_registration/list_registrations` 也在锁内取快照，避免并发插入时遍历到变化中的映射；④ `create_registration` 改为在同一把锁内对当前版本 `validate_stack` → 以当前 `version` 落登记 → 插入，校验失败抛 `GraphError` 且不写登记；⑤ `append_history` 维持加锁。 |
| `app/models.py` | `PlanResponse` 新增可选字段 `topology_version: int | None`（规划结果注明所用完整版本；嵌套替代栈也带同一版本）。其余 API 字段不变。 |
| `app/main.py` | ① `GET /topologies/{id}` 用 `store.snapshot` 的版本与图序列化，保证版本号与边列表同源；② `POST /plans` 先固定快照再 `plan`，响应带回 `topology_version`；③ `POST /registrations` 解析段栈后交给 `Store.create_registration` 原子完成“校验+定版+保存”，`GraphError→400`；④ `POST .../revalidate` 固定一个快照，偏差扫描与替代规划都用同一图，历史条目与响应（含 `alternative.topology_version`）一律写 `used_version`；⑤ 登记响应序列化时复制 `history` 列表，避免并发追加与序列化竞争。所有路由、路径、请求体、状态码保持不变。 |
| `tests/test_versioning.py` | **新增** 10 个回归测试（见下）。 |
| `scripts/interleave_check.py` | **新增** 对运行中服务的真实 HTTP 交错校验脚本（标准库 + 仅依赖 stdlib 的 `app.sr`）：单线程按确定调度发 10 次调价，6 个工作线程并发 30 规划 / 15 复核 / 15 登记；本地重建每个版本的图，把每个响应与所标注版本的 `plan/revalidate/validate_stack` 重算结果逐一比对；末尾再做失败批次原子性检查。 |
| `README.md` | 新增“版本与原子性语义（调价 × 用图）”小节；API 表注明规划响应版本字段；校正演示第 5 步替代栈的实际平局输出；测试章节补充新测试与交错脚本用法。 |

### 最终保证的语义

- 失败批次：HTTP 400，**所有**更新（含排在前面的）均不生效，代价与版本停留在批前；
  非法代价由 Pydantic 在请求层 422 拦截，同样无任何写入。
- 成功批次：整批代价同时可见，版本恰好 +1；并发批次由同一把锁串行化，版本唯一且
  连续，不会丢更新。
- 每个拓扑查询/规划/复核结果只对应一个完整版本；并发交错时拿到批前或批后版本都合法，
  不存在半批混合，响应/历史标注的版本与实际计算图严格一致。
- 登记要么在当前完整版本上校验通过并记下该版号后保存，要么 400 且不留记录；原登记
  （段栈、版号、历史）永不被修改。

## 三、自测结果

环境：Python 3.11 临时 venv，按 `requirements-dev.txt` 安装与镜像一致的固定版本
（fastapi 0.165.2 / pydantic 2.14.4 / uvicorn 0.55.0 / pytest 9.2.0 / httpx 0.29.0）。

1. **修复前复现**：上述脚本在基线代码上确认两个缺陷（失败批次 `A→B=5` 残留；
   v1 校验的栈被记为 v2）。
2. **既有测试无回归**：`python3 -m pytest -q` → 修复前 36 passed；修复后
   **46 passed**（原 36 + 新增 10），连续 3 次全量运行均 46 passed。
3. **新增回归测试**（`tests/test_versioning.py`，10/10 通过；并发压测单独重复
   5 次均通过）：
   - 批次中间/开头含不存在链路 → 400 且全部代价、版本不变；
   - 非法代价 422；成功多更新批次全部生效且只升一版、快照恰为 `[1,2]`；
   - 连续 3 个失败批次版本停在 1、`C→D` 代价不变；
   - 登记版号与该版图校验一致；v2 下旧 v1 栈登记被 400 拒绝且不入库，回到 v3 后
     同栈可登记并盖 v3；16 线程并发登记稳定 201 且每条都通过所标版本校验；
   - 复核响应与历史的 `topology_version` 等于实际重算版本，替代栈携带同版本；
   - 多协程 + ASGI 真实线程池交错风暴（12 次成功调价版本 2..13、3 次失败批次、
     40 规划、20 复核、20 登记）：**113 个响应全部**与所标版本快照的重算结果一致，
     历史 20 条与响应一一对应，登记计数与状态不变量成立。
   - 反向验证：把新测试拷到 `git worktree` 的基线 HEAD 代码上运行，10 个中 8 个失败
     （原子性测试精确断言到 `('A','B'): 5 != 1`），证明测试能抓住原缺陷。
4. **本地起服务做端到端演示**（命令与 Dockerfile 的 CMD 等价：
   `python -m uvicorn app.main:app --host 127.0.0.1 --port 8000`）：
   - `GET /health` → `{"status":"ok"}`；`GET /docs` → 200 且返回 Swagger UI 页面；
     `/openapi.json` 200，`PlanResponse` 含 `topology_version`；
   - `python3 scripts/demo.py http://127.0.0.1:8000` 全流程通过：v1 单节点段规划
     （响应带 `topology_version:1`）→ 登记 v1 → `C→D=3` 调价到 v2 → 复核
     `at_risk`、最早偏离第 0 跳 A 处可能分流 E、2 标签替代栈（`topology_version:2`）
     → 原登记仍为 v1 且历史追加一条 `topology_version:2/at_risk`。
   - `python3 scripts/interleave_check.py http://127.0.0.1:8000` 连续运行两次：
     **61/61 检查全部通过，退出码 0**（两次风暴中登记分别 9/6、8/7 接受/拒绝，
     说明确实跨越了两个代价版本区间；所有并发计划/复核均与本地重建版本的重算一致；
     末尾混合失败批次 400、版本停在 11、无部分代价）。
   - 另跑 `/tmp/repro/concurrent_updates.py`：5×4=20 个并发单更新批次全部 200，
     版本恰为 2..21 唯一连续，最终各边代价均为某次调度值（完整版本）；再叠加 4 组
     “失败批次 + 成功批次”并发，坏批次全部 400 且 `C→D` 未被部分改成 777，
     好批次版本连续到 25。
   - 读路径加锁加固后，用**最终工作区代码**重新起了一次等价 uvicorn：`/docs` 200、
     8 条路由齐全；`scripts/interleave_check.py` 再次 **61/61 通过（退出码 0，
     8 接受/7 拒绝）**，`scripts/demo.py` 退出码 0 且版本标注正确；pytest 全量
     连跑 3 次均 46 passed（交错用例另含 25 次并发 `GET /registrations` 读取）。
     验证完毕已停止该临时服务，8000 端口释放。
   - `python3 -m compileall app tests scripts` 通过；`docker-compose.yml` YAML
     解析通过（服务 `sr-orchestrator`，端口 `8000:8000`，healthcheck 不变）。
5. **curl 对题面场景的直测**：三节点拓扑上发
   `[A→B=5, X→Y(不存在), B→C=7]` → `400 {"detail":"no link 'X' -> 'Y' in topology"}`；
   随后 `GET` 显示 `version=1`、边仍为 `A→B=1, B→C=1, C→D=1`；再发两条合法更新
   → `version=2, applied=2`，`A→B=5、C→D=2` 同时生效。

## 四、Docker Compose 与 `/docs` 演示方式

在装有 Docker 的环境（仓库根目录）：

```bash
docker compose up --build        # 构建并启动，映射 http://localhost:8000
# 浏览器打开 http://localhost:8000/docs 按 README 演示流程操作
python3 scripts/demo.py                       # 一键生命周期演示（宿主执行）
python3 scripts/interleave_check.py           # 交错/原子性校验，期望 61/61
```

本修复**未改动** `Dockerfile` 与 `docker-compose.yml`（仅 `app/` 代码变化，镜像
`COPY app ./app` 会带上修复）。

## 五、待完成 / 说明

- **本沙箱没有容器运行时**：`docker`/`docker-compose`/`podman` 等均不存在，
  无 `/var/run/docker.sock`，当前用户非 root 且无法获取 apt 锁，因此未能在此环境
  实际执行 `docker compose up --build`。已用与 `requirements.txt` 完全相同的固定
  依赖版本建 venv，并以与镜像 CMD 等价的 uvicorn 入口完成全部启动、`/docs`、demo
  与交错验证；Compose 文件已通过 YAML 校验。在评测/目标环境执行上面的 compose 命令
  即可获得等价运行结果（如镜像构建因网络拉取 PyPI 失败，属环境网络问题，与本次改动
  无关）。
- 状态仍是**进程内存存储**（既有设计限制，README 已说明）：重启清空、单进程；
  版本快照 `graph_versions` 随调价批次保留在内存中，拓扑规模与批次量都很小，若未来
  要持久化/多副本，可替换 `app/store.py` 并把版本快照落库。
- 未执行 git commit（按约定仅在用户要求时提交）；全部改动位于工作区
  （`app/`、`tests/test_versioning.py`、`scripts/interleave_check.py`、`README.md`、
  本报告）。当前 git 索引保留了归档时的“暂存删除 + 未跟踪文件”状态，不影响
  Docker/ pytest 从工作区运行。
- README 演示第 5 步原写的替代栈 `[A→C, C→D]` 与现有平局算法实际输出
  `[A→B, B→D]`（同为 2 标签、均为节点段）措辞不一致，已顺手校正为实际输出并注明
  等价分解；规划算法本身未改动，原有 36 个测试全部保持通过。
