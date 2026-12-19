# 运营中心共用任务账本

任务表只记录发生的事。原组、定时任务、领取、设备、上架与优惠流程不变。Muse 可以按任务类型和对象查进度，窗口号仅作可选筛选。没有领取或执行入口。不要用上报次数判断岗位仍在工作。

## 分组管理

- 配置 `OPS_SHARED_LEDGER=1` 后，分组管理在新建时要求选模板或“不登记”。旧客户端未提供选项的建组请求按不登记处理。已有分组仅管理员可以通过 `PUT /api/v1/groups/{groupId}/ledger-rule` 配置 ledgerRule 和可选 ledgerWindow。规则以分组 UUID 为准。改名不改变规则。
- 原有 `OPS_LEDGER_SOURCING_GROUPS` 和 13 号默认值兼容。明确设置的组规则优先。模板 sourcing 在进入时记账，sourcing.price 接着补价，sourcing.review 等人工，sourcing.reject 确认淘汰。移入普通组但没有判定时保留待核实。后续明确判定、已落库的淘汰证据在同一轮更新。重新进入产生新一轮，旧轮没结论不计成功。停用入口前先对账尚未完结的任务。
- 原有访客进度、已认领的补价任务、实际判定、移组事实各自保留。10 秒观察、5 分钟补账。影子写入使用独立保存点，失败有记录，不改变业务提交结果。观察时间与最后真实进展分开。无回执不能推定业务已完成。
- 补价或待人工以后移入自定义淘汰组，若写账失败，启动时及每 5 分钟对账时按当前组的 sourcing.reject 规则补齐未关闭的原任务。对账报错后约 10 秒重试。已有本轮有效淘汰记录时沿用其时间，只有当前组可核实时用对账确认时间。重复扫描不再结算。同一轮需保留入口与终局规则到对账完成。
- 采集、属性支持对应的外部登记模板。商品库用外部来源和原商品库分组 UUID，上架与优惠精确到店。内置步骤和目标集中在 `app/ledger_rules.py`。新增相同语义的部门通过策略文件添加模板，新的业务事实仍要有可靠来源。

## 授权和外部登记

策略文件 `OPS_LEDGER_POLICY_FILE` 只写授权主体的编号，禁止保存明文凭据。每个商品库分配独占 source。不同授权范围不能重叠。下面只示范结构，示例编号不可用于生产。

```json
{
  "templates": {
    "inspection": {"version":1,"label":"检查资料","objectType":"candidate","steps":["check","confirm"],"outcomes":["verified"]}
  },
  "grants": [
    {"principal":"example-reporter","source":"pdc","kind":"listing","groups":["00000000-0000-4000-8000-000000000001"],"shops":["101","102"]},
    {"principal":"example-reader","source":"operations","kind":"sourcing","groups":["00000000-0000-4000-8000-000000000002"]}
  ]
}
```

- 读取需要 ledger.read，写入需要 ledger.report，同时受原有分组范围和上述清单限制。找货源事实由本地观察，只开放查询。外部候选必须与分组和模板一致。商品库对象按来源、商品库分组和店铺授权，不要求存在运营中心候选。只授权已完成对账的来源。
- `POST /api/v1/task-ledger/register` 提交 eventId、attemptId（UUID）、observedAt（Unix 秒）、kind、source、groupId、objectId、goal。逐店模板还要 shopId。上架目标分 warehouse_saved、draft_saved、published。返回 taskId、sequence、state、step。每次执行尝试复用原事件号及原内容，收到冲突先回读，禁止为绕过冲突换编号。
- `POST /api/v1/task-ledger/events` 提交 eventId、taskId、attemptId、observedAt、sequence、state、step。序号从登记后的 2 开始逐次递增，步骤不倒退。相同事件重发原样确认，同号异载荷拒绝。步骤顺序、目标和规则版本在创建时固定。
- 处理中 running，异常 retry、review、failed 需要 reason。失败分类限 expired、verify、network、missing_data、rule、rejected、unconfirmed、conflict、system。失败或允许重试须带 verified 和 evidenceSha256。重试事实由原业务确认后上报，下一次 running 带新 attemptId 和 previousAttemptId。未确认或冲突只进 review，仅凭新证据确认终局，不重新发起平台操作。
- completed 必须完成最后一步且 outcome 与 goal 一致。终局还需 verified、evidenceSha256 和 resultType。executed、reused、business 分别表示真实执行、历史复用和业务判定。只接收已授权来源核实的摘要，原件留在业务系统。上报方收到确认后按 taskId 回读。不持有店铺密码和会话。
- `GET /api/v1/task-ledger` 支持 taskId、source、kind、window、groupId、objectId、shopId、state、openOnly、offset、limit（最多 100）。按 taskId 核实一轮，当前用 openOnly=true，不能按时间猜测同一秒内的先后。`GET /api/v1/task-ledger/summary` 汇总当前保留的明细。已有经营汇总找货源卡片继续读 `/api/v1/sourcing/worker/overview`。

## 日统计和保留

先验收经营汇总 reporting_0008，再开启现有上报和 `OPS_LEDGER_DAILY=1`。每轮最多 500 条，按北京时间完成日、类型、终态、结果来源、失败分类及结果分组。只发送数量和稳定事件号，无商品清单。接收端 `/api/v1/reporting/ledger-days` 用事件号与内容摘要去重。日统计不生成心跳、回执或实时进度。

首个启用步骤由管理员核对经营汇总中绑定 `operations-center` 的现有上报账号，在中控 Token 管理保留原权限，仅追加 `POST /api/v1/reporting/ledger-days`。保存前后对比账号编号、团队、启用状态、有效期和权限差集。不授予日报读取或管理权限，不更换凭据。接收端尚未提供该选项时保持发送关闭。收到首笔真实日报后按事件号回读确认，遇到拒绝保留原事件排查。

已结束并收到统计确认的任务保留 90 天，之后分批清除明细。首次登记的精简确认用于防止重复建账。未完成、待核实和未签收的数据留存。原有非共用试点关闭日报时延续旧规则。平台商品与 SKU 证据留在商品库，独立于任务保留期。

## 升级和回退

1. 备份并在隔离库恢复，逐行核对主键、登记号、对象、状态和步骤。原程序停写后应用 0039 和 0040。按发布脚本检查没有旧写入进程。0040 在 PostgreSQL 并发建索引并核对定义、有效状态。索引冲突或失效时停下检查，不绕过。
2. 核对每个来源、对象和店铺至多一条未关闭记录。0041 再移除旧唯一约束。先不开外部登记，核对 13 号在组、离组、补价和待核实，再开单店影子登记。检查跨店不串、同事件重试、回执乱序、签收与回读。
3. 异常时关外部登记、日统计及商品库发送，保留现有任务、确认、统计和业务流程。不能在已有多店数据时恢复旧唯一键或启用不识别新状态的旧写入器。带数据禁止降级删表。恢复旧库前先比对切换后的业务增量，禁止直接覆盖。
