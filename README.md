# 陶艺课程补读规划 API

FastAPI + SQLite 的课程补读服务：

- 最多 16 节课；每节课有正文和历次版本，每版各自列出「读前须懂」与「读完可学到」的知识点，知识点带所属版号。
- 编辑可随时发新版；学员按**实际读过的版次**报读完，迟报旧稿只计入旧稿教过的知识点。
- 给定目标课，基于现行课稿算出**课数最少**的补读顺序（课号 + 版次，允许补读已读课的新版）；无解时列出补不到的知识点。
- 每次推荐只读取**同一个已提交状态**的课稿与已读记录（SQLite WAL 读快照），响应里用 `snapshot` 标出该状态的课稿/已读修订号。

## 启动

```bash
docker compose up --build
```

- 交互文档：<http://localhost:8000/docs>
- 健康检查：<http://localhost:8000/health>
- 首次启动自动写入演示数据（8 节课、共 10 个版本，其中第 5 课有 3 个版本；学员 `xiaoming` 已读 1/4/5v1）。
- 数据持久化在命名卷 `pottery-data`，容器内路径 `/data/pottery.db`（可用 `POTTERY_DB_PATH` 覆盖）。
- 环境变量：`POTTERY_PORT`（默认 8000）、`POTTERY_SEED=0` 可关闭演示数据。
- 旧记录整理（默认开启）：`POTTERY_COMPACT=0` 关闭后台整理；`POTTERY_COMPACT_BATCH`（默认 200，每批记录数）、`POTTERY_COMPACT_INTERVAL`（默认 0.5 秒，空转休眠间隔）可调。

### 旧记录整理

学员的已读记录会在后台分批折叠成 `student_knowledge`（每个知识点一行，保留最早的报读作为引用），并用
`student_compaction.watermark_progress_id` 记录整理水位：

- **报读快路径**：判定「本次实读版教的知识里哪些是新增」时，只按这些知识点编号做索引查询，再合并水位之后尚未整理的记录；
  整理完成后开销只与本次版次的知识点数量有关，不随已读记录数线性增长。
- **整理期间可报读**：水位之上的记录在读取时照常合并，因此旧库升级后、整理进行中、整理中断重启后都能立即接请求；
  未整理完的旧记录不会漏算。每批整理与水位推进在同一个写事务里提交，崩溃后从上次水位继续。
- **并发报读**：报读在 `BEGIN IMMEDIATE` 写事务内判定新增，两个课稿同时教同一项未掌握知识时，只有先提交的那次把它列为 `newly_learned`。
- **知识引用**：整理前后 `GET /students/{student}/knowledge` 结果一致，仍引用最早的报读（课号+版次+时间）。
- **重置演示数据**：`POST /demo/seed` 与整理状态同事务清空，只认重置后的记录。

本地不用 Docker：

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/uvicorn app.main:app --reload
```

## 在 /docs 里试「旧稿迟报」「整理期间报读」和「补读」

演示数据里第 5 课已发到 v3，`xiaoming` 在 v1 时读完了第 5 课但拖到现在才报：

1. `POST /students/xiaoming/progress`
   ```json
   {"lesson_no": 5, "version_no": 1}
   ```
   返回 `is_late: true`，`learned_from_version` 只有 v1 教过的 `wheel.pull`；v2 才加入的 `wheel.wall`、`wheel.rim` 不计入。
   改用 `version_no: 2` 再报，则额外获得 `wheel.wall`（仍不含 v3 的 `wheel.rim`）。
2. `GET /students/xiaoming/knowledge` 查看「实际已掌握」的知识点及其来源课号+版次。
3. `POST /recommendations`
   ```json
   {"student": "xiaoming", "target_lesson_no": 7}
   ```
   返回 `status: "ok"`，`plan` 里是 `5/3`（补读第 5 课**现行第 3 版**，`is_reread: true`，`previously_read_version_nos: [1]`）→ `6/1`，共 2 步。
4. `POST /recommendations` 目标 `8` 会得到 `status: "unsolvable"`，`missing_prerequisites` 列出 `glaze.safety`（现行课无人教该知识点）。
5. 编辑发新版：`POST /lessons/5/versions`（`body`、`prerequisites`、`learned`，可选 `expected_current_version` 做乐观锁）；发版后再调 3 的推荐，步骤会指向新版本。
6. 恢复演示数据：`POST /demo/seed`。重置后整理水位一并清零，只认重置后的报读。

后台整理默认开启：报读与查询在整理未完成时也照常工作（水位后的记录会实时合并），无需等待。多报几次后可用
`GET /students/xiaoming/progress` 对照整理前后的 `known` 与 `progress`。

## 语义要点

| 概念 | 规则 |
| --- | --- |
| 知识点 | 稳定 `code` + 中文 `label`；每个版本完整声明自己的 `prerequisites` / `learned`，不自动继承上一版。API 返回的知识点都带 `version_no`。 |
| 迟报 | 报完时记录 `is_late = version_no != 当前版`，只按该版 `learned` 计入已掌握。`is_late` 在首次上报时定格，后续发新版不会追溯改判。 |
| 重复上报 | 同一学员 + 课 + 版次幂等，返回 200 与原时间戳，`newly_learned` 为空。 |
| 补读候选 | 每节课只用**现行版**；已读课若现行版有新知识点，可以再读一次（`is_reread`）。 |
| 最短顺序 | 状态 = 已掌握知识点集合，BFS 求最少步数（每读一版算一步）；同长度时优先没读过的课、再按课号/版次稳定排序。 |
| 无解 | 只列「无论怎么补读都拿不到」的目标读前知识点：现行课完全不教的（`never_taught_by_current_lessons`），或只能经读前永远满足不了的课获得（`blocked_by_unmet_prerequisites`，`blocked_by` 给出根因知识点）。 |
| 一致性 | 推荐在单个 SQLite 读事务内完成；`snapshot.catalog_revision` / `progress_revision` 可用于比较两次推荐是否基于同一状态。 |
| 旧记录整理 | 已读记录在后台按学员分批折叠为每个知识点一行；报读只查本次版次的教学点 + 水位后未整理记录。整理水位/汇总与记录同事务重置。 |

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/lessons` | 建课，课号 1–16，省略课号自动取最小空号，满 16 节返回 409 |
| GET | `/lessons` | 目录（现行版知识点编号） |
| GET | `/lessons/{lesson_no}` | 课程与全部版本摘要 |
| POST | `/lessons/{lesson_no}/versions` | 发新版 |
| GET | `/lessons/{lesson_no}/versions` | 版本列表 |
| GET | `/lessons/{lesson_no}/versions/{version_no}` | 指定版次全文（含旧稿） |
| GET | `/lessons/{lesson_no}/content` | 现行正文 |
| POST | `/students/{student}/progress` | 按实读版次报读完 |
| GET | `/students/{student}/progress` | 已读记录 |
| GET | `/students/{student}/knowledge` | 已掌握知识点 |
| POST | `/recommendations` | 最短补读顺序 / 无解清单 |
| GET | `/health`、POST | `/demo/seed` | 运维 |

错误统一为 `{"error": {"code", "message"}}`。

## 测试

```bash
.venv/bin/python -m pytest -q
```

覆盖：16 节上限、版本与知识点版号、乐观锁、迟报只计旧稿、幂等上报、已读课新版补读、无解根因、BFS 与暴力枚举的最短性对拍、并发发版时读快照不变；旧记录整理（升级旧库、整理中断续跑、整理前后知识一致、报读开销不随历史增长、并发报读只首报计新增、按最早报读引用、重置只认新记录）。

## 已知限制 / 待办

- 单进程 SQLite（WAL）足够本场景；多副本部署需改共享数据库并给发版加分布式锁。
- 知识点之间没有显式的「先修关系」表，只有版本级读前清单；跨课循环依赖靠无解报告暴露，不做自动消环。
- title 未做唯一性约束（两节课可以同名），课号才是主键。
- 演示数据每次 `POST /demo/seed` 会清空所有学员记录，仅用于演示。
- 未做鉴权：学员名与编辑接口都是开放的，生产部署前需加认证。
