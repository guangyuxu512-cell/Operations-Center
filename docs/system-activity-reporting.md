# 系统任务状态回传

运营中心启用既有 reporting 后，调度器约每 45 秒基于同一数据库快照聚合每个候选分组当前的选品、选品入池、采集、属性补齐与找货源任务。采样只读业务表，经已有 outbox 发送 `work.status`，不触发任务、不读取账号凭据，也不改变 AI 汇报。多个调度器通过 PostgreSQL 事务锁串行生成快照；同组使用 `system-activity:<groupId>` 排序键与递增序号，保留并按序发送，未知回执重发原事件。

事件 `action=system.activity`，`subject.type=system-activity`，`subject.id=<groupId>`，`taskId=operations-activity:<groupId>`；无分组使用 `unassigned`。`detail` 包含 `stateSequence`、`aggregateIdle`、`counts` 和有状态时的 `leaseUntil`；`counts` 包含 `selection`、`writeback`、`collection`、`attributes`、`sourcing` 五项，每项有非负整数 `working`、`waiting`、`unknown`。只在来源可证明仍在执行时声明 working；排队声明 waiting，租约或观察不足为 unknown。到期时间不超过采样后 120 秒，也不得超过实际执行证据的有效时间。无当前工作时发送一次 `aggregateIdle=true` 的终止快照，仅撤销分组聚合状态，不宣称单个任务成功。旧 `selection.run` 事件、原业务统计、结果回执与旧客户端保持原状。

这类快照是临时显示状态：每组有未确认回执时不继续堆积，恢复传输后重新采样当前状态；确认后本地仅保留最新快照作序号水位。中控按同来源、同任务保留最新快照和最近 24 小时的快照，收到新快照时才淘汰该任务更早且非当前的快照；其他业务结果和 AI 汇报不会被此策略删除。迟到的旧快照不能覆盖较新的序号。

采集及属性补齐需要活跃采集窗口及 90 秒内任务观察，图片处理需要实际租约；旧采集链路还必须有新鲜的上游实际观察，不能靠重复读取旧结果续期。找货源同时校验当前采集版本、执行者和租约；RPA 选品与独立基础资料请求需要有效的领取凭据与租约，独立请求无关联选品组时只显示区域状态。选品入池事务没有可独立验证的执行租约，等待时显示 waiting，其余无法确认时显示 unknown。客户端只能在真实事件有效期内显示流光；未收到快照、回传堵塞或状态过期不视为继续运行。新中控先于运营中心部署，回退任一端不改变业务结果，旧汇总不展示新增聚合；上架店铺继续使用既有 listing.progress 通道。
