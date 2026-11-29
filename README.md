# git-merge-queue

用 FastAPI 给本地 Git 仓库实现的 CI 合并队列（merge queue）。开发者提交本地分支的
commit SHA 入队，服务为每个队列项计算**候选提交**（candidate），CI 轮询待测项、对候选
SHA 跑测试并回报结果，服务只在安全时推进主分支。

## 核心语义

- **候选累积**：第 N 个队列项的候选 = `merge(第 N-1 项的候选, 第 N 项的 SHA)`，队首的
  基线是当前主分支。候选通过 `git merge-tree --write-tree` + `git commit-tree` 计算，
  不碰工作区，并发布到 `refs/merge-queue/<id>` 方便 CI 拉取。
- **并行送测**：`GET /ci/jobs` 一次返回所有待测项；前项没测完，后项也可以先送测、先回报。
- **晋升规则**：队首候选测试通过**且**它的直接基线仍是当前主分支时，主分支通过
  `update-ref`（带 CAS）推进到该候选。晋升后下一项的基线恰好就是新主分支——基线未变，
  它之前的通过记录直接沿用，可以在一次回报里链式晋升多项。
- **失败/冲突**：队首（或任意项）测试失败、或重建时发现合并冲突 → 主分支保持不动，
  该项移出队列，其后的所有候选依次重建。
- **重建即作废**：重建后的候选是新提交，状态重置为 `queued`——旧候选上的通过记录不会
  带过来；针对旧候选 SHA 的迟到回报会被识别为 `stale candidate` 并忽略。

## 快速开始（docker compose）

```bash
docker compose up -d --build
./scripts/demo.sh          # 完整演示：入队 → CI 送测 → 乱序回报 → 链式晋升
```

默认会用 `seed` 一次性容器在命名卷里初始化一个演示仓库（含 `feature/multiply`、
`feature/greet` 两个分支）。要管理真实仓库，把 compose 里的卷改成绑定挂载：

```yaml
services:
  merge-queue:
    volumes:
      - /path/to/your/repo:/repo
```

（此时可删掉 `seed` 服务；裸仓库和非裸仓库都支持。）

## 本地开发

```bash
pip install -r requirements-dev.txt
python -m pytest                              # 30 个端到端测试
REPO_PATH=/path/to/repo MAIN_BRANCH=main \
  uvicorn app.main:app --reload --port 8000
```

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/queue` | 开发者提交 `{"sha": "<commit>"}` 入队；返回 `{id, candidate, base, ...}`。合并冲突 → `409`（附冲突文件列表），已合入/重复 → `409`，未知提交 → `404` |
| `GET` | `/ci/jobs` | CI 轮询：所有待测项及其候选 SHA（顺序无关，均可送测） |
| `POST` | `/ci/report` | CI 按两者回报：`{"item_id", "candidate", "success", "detail?"}`。`applied:false` 表示未知项或过期候选（迟到回报），可安全重试 |
| `POST` | `/ci/bundle` | CI 工作机离线拉取：提交 `{"baseline", "items": [{"id", "candidate"}]}`，返回增量 git bundle（详见下文） |
| `GET` | `/queue` | 当前主分支、队列项（含位置/状态/代数）与最近历史 |
| `DELETE` | `/queue/{id}` | 取消队列项，后续候选自动重建 |
| `POST` | `/admin/rebuild` | 主分支被外部推送移动后，把整个队列重建到当前主分支上 |
| `GET` | `/healthz` | 健康检查 |

### 典型流程

```bash
# 1. 开发者提交分支 HEAD 的 SHA
curl -X POST localhost:8000/queue -H 'content-type: application/json' \
     -d "{\"sha\": \"$(git rev-parse feature/x)\"}"
# => {"id": 1, "candidate": "cafe…", "base": "<main>", "status": "queued"}

# 2. CI 轮询待测项
curl localhost:8000/ci/jobs
# => {"jobs": [{"id": 1, "candidate": "cafe…", …}]}

# 3. CI 对候选 SHA 跑测试（git fetch origin cafe… 或直接读 refs/merge-queue/1），
#    然后按 (item_id, candidate) 回报
curl -X POST localhost:8000/ci/report -H 'content-type: application/json' \
     -d '{"item_id": 1, "candidate": "cafe…", "success": true}'
# => {"applied": true, "promoted": [1], "main": "cafe…"}
```

### 离线 CI：候选 bundle 下载

无法直接访问服务端仓库的 CI 工作机，可以用 `POST /ci/bundle` 把待测候选打成
标准 **git bundle** 下载。工作机只需一个包含基线及其完整历史的仓库即可导入。

```bash
# 工作机已有的主分支基线 + 本次要测的 (队列项 id, 候选 SHA)
curl -X POST localhost:8000/ci/bundle -H 'content-type: application/json' \
     -d '{"baseline": "<main-sha>",
          "items": [{"id": 1, "candidate": "cafe…"},
                    {"id": 2, "candidate": "babe…"}]}' \
     -o candidates.bundle

git bundle verify candidates.bundle      # 校验：前提对象（基线）在本地
git fetch candidates.bundle 'refs/merge-queue/*:refs/merge-queue/*'
git log --oneline refs/merge-queue/1     # 开始测试
```

语义：

- **整批校验**：受理时每个队列项都必须处于待测（`queued`）状态、候选 SHA 与队列
  当前值一致、且基线是每个候选的祖先（但不能已包含候选）。任一项不符 → `409`
  拒绝整批，响应的 `detail.problems` 逐项列出原因。
- **增量传输**：bundle 以基线为前提对象（prerequisite），只携带相对基线缺少的
  Git 对象；包内引用按队列项编号命名为 `refs/merge-queue/<id>`，与服务端发布的
  候选引用同名。
- **受理时快照**：包里的候选以受理时刻为准——即使选中项随后被取消或重建，已发出
  的 bundle 内容不变。制包与下载不持有队列锁，入队、取消、CI 回报照常处理。
- **资源清理**：制包在临时目录中的暂存仓库（经 `objects/info/alternates` 复用主仓
  对象库，不改主仓）里进行；制包失败 → 清理并返回 `500`；下载完成或中断后临时
  目录都会被删除。


## 配置（环境变量）

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `REPO_PATH` | `.`（compose 中为 `/repo`） | 目标 git 仓库路径 |
| `MAIN_BRANCH` | `main` | 被推进的主分支 |
| `STATE_PATH` | 自动：`<git-dir>/merge-queue-state.json` | 队列持久化文件；设为 `off`（或空字符串）禁用 |
| `STARTUP_WAIT_SECONDS` | `30` | 启动时等待仓库/分支就绪的秒数（配合 seed 容器） |

## 设计说明

- **并发**：所有状态变更都在单个 `asyncio.Lock` 内串行执行；git 调用走
  `asyncio` 子进程，不阻塞事件循环。主分支推进用 `git update-ref <new> <old>`
  做 compare-and-swap，与外部推送竞争时安全失败。`/ci/bundle` 只在锁内做校验并
  快照候选，制包（只读对象库）与流式下载都在锁外进行，不阻塞队列操作。
- **确定性候选**：候选提交的作者/提交时间固定为入队时刻，message 只含队列项 id
  与源 SHA——队列未变时重启服务会重建出**相同**的候选 SHA，CI 在途测试不会白费。
- **持久化**：活跃队列（id、SHA、代数、入队时间）写入 `STATE_PATH`，重启后重建
  候选；所有项回到 `queued`，通过记录绝不跨越重建生效。
- **主分支被外部移动**：晋升条件（队首基线 == 当前 main）会自动阻止不合规的推进；
  调用 `POST /admin/rebuild` 重新对齐，冲突项按规则移出。

## 项目结构

```
app/
  main.py    # FastAPI 路由（含 /ci/bundle 流式下载与临时资源清理）
  queue.py   # 合并队列状态机（候选计算、晋升、失败重建、bundle 受理校验）
  gitops.py  # git 子进程封装（merge-tree / commit-tree / update-ref / bundle）
  models.py  # 请求模型
tests/       # 端到端测试（pytest + TestClient + 临时 git 仓库）
scripts/     # seed-repo.sh（compose 演示仓库初始化）、demo.sh（全流程演示）
```
