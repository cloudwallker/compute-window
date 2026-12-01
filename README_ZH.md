# 算窗 Compute Window

面向机器学习团队的 GPU 算力预约工作台。

训练任务需要连续两小时使用四张卡。算窗逐半小时核对资源池的已有预约、维护安排和团队配额，列出可选窗口。当原截止时间来不及时，排程 Agent 会给出保持卡型、卡数和时长所需的最早完成时间，交给使用者决定。

[English](README.md) · 中文 · [量化结果](verification/acceptance-result.json)

![三个资源池的日程、四张 A100 的两小时申请和三个候选窗口](docs/capacity-board.png)

## 运行

准备 Python 3.9 或更高版本。工作台使用 Python 标准库和 SQLite。

```shell
python server.py
```

打开终端显示的地址。默认端口为 8080，预约数据保存在 `data/compute-window.sqlite3`。可用 `--host`、`--port`、`--db` 指定监听地址、端口和数据文件。需要重新演示时，把 `--db` 指向一个新文件即可。样例调度日为 2026 年 12 月 7 日，开放时段为 08:00–20:00。

## 三分钟演示

1. 使用默认的视觉研究组申请，选择四张 A100、连续两小时，点击「生成排程方案」。首选是 Atlas B 的 10:00–12:00。展开「Agent 核查记录」可看到两个 A100 池共有多少窗口符合要求。
2. 将最晚结束时间改为 11:00，重新生成。原期限内没有可用窗口。Agent 保留卡型、卡数和时长，检查当天剩余时段，建议改为 12:00。点击「采用建议截止时间」，页面按新条件重新排程。
3. 确认后，视觉研究组占用 8 GPU·时。也可以在两个标签页先生成同一方案，再依次确认，观察后提交者收到冲突提示。选择「释放预约」，原时段和配额随即归还。

## 排程与一致性

Agent 通过规则调用配额核查、连续窗口搜索和候选排序。容量不满足时最多再查一次，寻找当天可接受的最早新截止时间。额度不足时直接解释原因。核查记录可以从同一份日程和需求复现。

每个候选要求同一个池在全部半小时时段都有足够卡数。系统优先选最早完成的窗口。若同时完成，优先选择窗口内最紧张时段剩余卡数较少的池，再按池编号排序。确认时在 SQLite 写事务内同时检查时段和配额，写入预约及幂等键。释放后保留回执，原确认请求即使重放也不会重新占用资源。

本版按单个调度日的资源池卡数建模，适用于共享演示工作区。实际训练作业提交、节点拓扑、账户鉴权和物理 GPU 遥测属于后续接入层。

## 可复现的量化结果

[HTTP 验收程序](verification/acceptance.py) 为三个团队、三个资源池独立枚举半小时窗口，再与真实 HTTP 服务逐项比对。

| 场景 | 实测结果 |
| --- | --- |
| 600 组团队、型号、卡数、时长、起止条件组合 | 600 组的结论、候选顺序和剩余卡数均与独立枚举一致。312 组可直接排入，288 组被阻塞。 |
| 仅放宽截止时间 | 288 组阻塞需求中，141 组在当天找到同规格的替代时段。其余 147 组当天仍无解，其中 48 组超出团队额度。 |
| 只看起始半小时的对照算法 | 跨这批请求，共有 303 个「请求 × 资源池 × 起始时刻」组合起初有足够空卡，中途会缺卡。 |
| 12 个客户端争用同一窗口的最后四张卡 | 1 个预约成功、11 个返回 HTTP 409。随后 12 次相同重试只得到原回执，配额只扣一次，释放后 8 GPU·时全部归还。 |

这些数字来自合成排程日。验收会实际启动 HTTP 服务、写入 SQLite、重启并重放请求。指标衡量预约行为，GPU 训练吞吐需另做硬件实测。

```shell
python -m unittest discover -s tests -v
python verification/acceptance.py
```

桌面和 390 像素窄屏验收另用 Playwright 与 Chromium，可通过以下命令复现。

```shell
python -m pip install playwright
python -m playwright install chromium
python verification/browser.py
```

## HTTP 接口

| 方法与路径 | 用途 |
| --- | --- |
| `GET /api/board` | 读取资源池、维护、团队额度与活动预约。 |
| `POST /api/plans` | 提交 `team_id`、`label`、`model`、`gpus`、`duration_slots`、`earliest`、`deadline`。返回至多三个候选、核查记录以及可用的新截止时间建议。 |
| `POST /api/reservations` | 原始需求加上 `option_id` 和 `idempotency_key`。新建返回 201，同一请求重试返回 200，窗口已失效或同键异内容返回 409。 |
| `POST /api/reservations/{id}/release` | 提交空 JSON 对象 `{}` 释放用户创建的预约。重复调用会返回同一张已释放的回执。 |

## 对应岗位

百度深圳 AI Infra 异构算力基础设施研发实习生（J106488，2026-10-13）涉及资源库存、容量管理、分配与回收，对应本项目的库存看板和预约事务。Microsoft AI 的 Compute Orchestration & Scheduling 面向有经验的工程师，可用来理解排程与配额管理的进阶职责。[百度招聘原文](https://talent.baidu.com/jobs/detail/INTERN/08beeca9-5e79-4a66-853e-00647d2291c6) · [Microsoft AI 招聘原文](https://job-boards.greenhouse.io/microsoftcorporation/jobs/4393720009)
