# 算窗 Compute Window

面向机器学习团队的 GPU 算力预约工作台。

训练任务需要连续两小时使用四张卡。算窗逐半小时核对已有预约、维护安排和团队配额。团队可以保留截止时间，授权排程 Agent 在资源归还时自动预约。运维人员也可以在维护前检查哪些卡已有任务、最早何时可以下线。

[English](README.md) · 中文 · [预约实测](verification/acceptance-result.json) · [候补实测](verification/waitlist-result.json) · [维护实测](verification/maintenance-result.json)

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
3. 确认后，视觉研究组占用 8 GPU·时。也可以在两个标签页先生成同一方案，再依次确认，观察后提交者收到冲突提示。选择「释放预约」，原时段和配额随即归还。 释放前后均可用 `GET /api/reservations/{id}` 查询同一预约回执，编号不存在时返回 404。

## 保留截止时间，等待容量归还

在初始日程上，把申请范围设为 10:00–12:00，确认四张 A100、连续两小时的预约。再建一个不同名称的任务，保留相同条件。此时已有任务占满了可用窗口，第二个任务可以选择「加入候补」。页面会列出原时段和预计使用的 8 GPU·时。点击「授权并加入候补」完成登记，候补期间不占额度。释放第一张预约后，第二个任务会出现在预约记录中，候补行可查看分配时段和触发接续的凭证。仍在等待的申请可以撤回。

![同时展示等待、获配和撤回任务的候补队列](docs/waitlist-handoff.png)

登记时系统检查，即使只保留固定任务和维护，原条件是否仍有解。释放时按登记顺序逐项尝试，跳过当前无法满足的申请，保留其顺位。每次分配后重新计算剩余容量和团队额度。原预约释放、候补转为预约和扣减配额在同一 SQLite 事务内提交。团队额度跨池共享，因此释放 L40S 预约也可能使 A100 申请获配。

## 为资源池安排维护

打开「资源池维护」，在 Atlas A 选择 10:00–12:00、下线 8 张卡，然后点击「预演维护」。语言模型续训占用了前一小时的全部 8 张卡。四个半小时时段的缺口依次为 8、8、0、0。点击「采用建议时段」，工作台会重新预演 11:00–13:00，确认后才占用维护容量。也可以只下线部分卡，池内其余容量可继续安排训练。

![维护前逐半小时核对 Atlas A 空卡、冲突预约和最早替代时段](docs/maintenance-preview.png)

确认时，服务在同一写事务内核对原申请和目标时段的占用记录。期间若新增相交的预约，即使它随后已经释放，也要重新预演。其他池的变动和同池不相交的变动不影响此次确认。维护占卡期间不消耗团队额度。操作员结束维护时，系统归还该窗口的容量，同时检查候补队列，在回执中列出本次触发的分配。

## 排程与一致性

Agent 通过规则调用配额核查、连续窗口搜索和候选排序。容量不满足时可以查找当天可接受的最早新截止时间。额度不足时会检查，其他任务归还额度后能否按原条件预约。核查记录可以从同一份日程和需求复现。

每个候选要求同一个池在全部半小时时段都有足够卡数。系统优先选最早完成的窗口。若同时完成，优先选择窗口内最紧张时段剩余卡数较少的池，再按池编号排序。确认时在 SQLite 写事务内同时检查时段和配额，写入预约及幂等键。释放后保留回执，原确认请求即使重放也不会重新占用资源。

确认预约或登记候补时遇到断线，浏览器会在当前标签页保留未决请求。刷新后重新填写相同申请，可以用原幂等键找回回执。直接预约还会保留原选定窗口。如果上次请求未送达，重试时只有原条件仍满足才会完成该操作。

本版按单个调度日的资源池卡数建模，适用于共享演示工作区。实际训练作业提交、节点拓扑、账户鉴权和物理 GPU 遥测属于后续接入层。

## 可复现的量化结果

[HTTP 验收程序](verification/acceptance.py) 为三个团队、三个资源池独立枚举半小时窗口，再与真实 HTTP 服务逐项比对。

| 场景 | 实测结果 |
| --- | --- |
| 600 组团队、型号、卡数、时长、起止条件组合 | 600 组的结论、候选顺序和剩余卡数均与独立枚举一致。312 组可直接排入，288 组被阻塞。 |
| 仅放宽截止时间 | 288 组阻塞需求中，141 组在当天找到同规格的替代时段。其余 147 组当天仍无解，其中 48 组超出团队额度。 |
| 只看起始半小时的对照算法 | 跨这批请求，共有 303 个「请求 × 资源池 × 起始时刻」组合起初有足够空卡，中途会缺卡。 |
| 12 个客户端争用同一窗口的最后四张卡 | 1 个预约成功、11 个返回 HTTP 409。随后 12 次相同重试只得到原回执，配额只扣一次，释放后 8 GPU·时全部归还。 |

加入两笔可释放预约后，另用 600 组条件验证候补资格。280 组可以直接预约，62 组可以候补，其余 258 组在原条件下仍然无法排入。对这 62 组分别恢复容量和额度，56 组仅需归还卡位，5 组仅需归还团队额度，1 组两者都需要。[候补验收结果](verification/waitlist-result.json)

在四项候补的例子里，队首等待 A100 时，一笔 L40S 预约结束，后面的 L40S 任务按原条件接到 8 GPU·时。12 个并发释放请求只引发一次接续，同期 8 个直接争抢该窗口的请求全部收到 409。三次有效释放累计分配三项候补，已经撤回的任务获配数为零。[候补验收程序](verification/waitlist_acceptance.py)

升级验收从上一公开版本建立含活动和已释放预约的 SQLite 库。升级前后的 3 个池、3 个团队和 9 条占用记录逐行一致，两张旧回执仍能重放，释放原有预约也能触发新候补。以上数据均来自合成调度日，衡量排程行为。[旧库升级报告](verification/waitlist-upgrade-result.json)

```shell
python -m unittest discover -s tests -v
python verification/acceptance.py
python verification/waitlist_acceptance.py
python verification/maintenance_acceptance.py
```

在有两笔临时训练预约的三个池里，验收程序逐项核对了 1,020 个维护方案，覆盖 2,310 个半小时时段、冲突占用与替代窗口。508 个方案可按原计划安排，512 个存在缺口，其中 376 个可以在当天稍后完成同规格维护。另一组验收中，12 个并发结束请求只触发一笔候补分配，同期 8 个直接争抢该窗口的请求均收到 409。[维护验收程序](verification/maintenance_acceptance.py) · [实测结果](verification/maintenance-result.json)

在保有 Git 历史的仓库中，可另跑升级验收。维护版本从上一版保留了 10 条占用与 4 项候补。一次部分维护延后了原八卡任务的分配，该任务保留原顺位，维护结束时获得了全部八卡。[维护升级报告](verification/maintenance-upgrade-result.json)

```shell
python verification/waitlist_upgrade.py
python verification/maintenance_upgrade.py
```

桌面和 390 像素窄屏验收另用 Playwright 与 Chromium，可通过以下命令复现。

```shell
python -m pip install playwright
python -m playwright install chromium
python verification/browser.py
python verification/browser_waitlist.py
python verification/browser_maintenance.py
```

## HTTP 接口

| 方法与路径 | 用途 |
| --- | --- |
| `GET /api/board` | 读取资源池、维护、团队额度、活动预约与按登记顺序排列的候补记录。 |
| `POST /api/plans` | 提交 `team_id`、`label`、`model`、`gpus`、`duration_slots`、`earliest`、`deadline`。返回至多三个候选、核查记录、候补资格和可用的新截止时间建议。 |
| `POST /api/reservations` | 原始需求加上 `option_id` 和 `idempotency_key`。新建返回 201，同一请求重试返回 200，窗口已失效或同键异内容返回 409。 |
| `POST /api/waitlist` | 原始需求加 `idempotency_key` 表示授权自动分配。首次登记返回 201，同键同需求返回 200。已可直接预约、条件始终无法满足或同键异内容返回 409。 |
| `POST /api/waitlist/{id}/cancel` | 提交 `{}` 撤回等待中的授权，可重复调用。已获配时返回 409，请从关联预约释放资源。 |
| `POST /api/reservations/{id}/release` | 提交 `{}` 释放用户创建或候补获配的预约。`promotions` 列出本次释放触发的分配。重试会返回原接续记录。 |
| `POST /api/maintenance/preview` | 提交 `pool_id`、`label`、`start`、`end`、`gpus`。返回每半小时的空卡和缺口、缺卡时段内的占用、可用的最早替代窗口及 `preview_id`。 |
| `POST /api/maintenance` | 原维护申请加上 `preview_id` 和 `idempotency_key`。新建返回 201，同一提交重试返回 200，目标时段已变化或仍有冲突时返回 409。 |
| `POST /api/maintenance/{id}/finish` | 提交 `{}` 结束工作台安排的维护，返回维护状态和 `promotions`。重试或重启后仍可取回当次接续记录。 |

## 对应岗位

百度深圳 AI Infra 异构算力基础设施研发实习生（J106488，2026-10-13）涉及资源库存、容量管理、分配与回收，对应本项目的库存看板和预约事务。Microsoft AI 的 Compute Orchestration & Scheduling 面向有经验的工程师，可用来理解排程与配额管理的进阶职责。[百度招聘原文](https://talent.baidu.com/jobs/detail/INTERN/08beeca9-5e79-4a66-853e-00647d2291c6) · [Microsoft AI 招聘原文](https://job-boards.greenhouse.io/microsoftcorporation/jobs/4393720009)
