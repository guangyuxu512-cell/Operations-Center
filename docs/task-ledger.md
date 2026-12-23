# 运营中心共用任务账本

任务表只记录发生的事。原组、定时任务、领取、设备、上架与优惠流程不变。Muse 可以按任务类型和对象查进度，窗口号仅作可选筛选。没有领取或执行入口。不要用上报次数判断岗位仍在工作。

## 分组管理

- 配置 `OPS_SHARED_LEDGER=1` 后，建组只需填名称。分组规则可选，留空时仅建组或移入不会开任务。实际发起抖音采集、1688 图搜或补价时自动记账，无需配置新组。现有自动规则和已授权的外部模板继续有效。已有分组仅管理员可以通过 `PUT /api/v1/groups/{groupId}/ledger-rule` 配置 ledgerRule 和可选 ledgerWindow。改名不改变分组 UUID 和规则。
- 原有 `OPS_LEDGER_SOURCING_GROUPS` 和 13 号默认值兼容。明确设置的组规则优先。模板 sourcing 在进入时记账，sourcing.price 接着补价，sourcing.review 等人工，sourcing.reject 确认淘汰。移入普通组但没有判定时保留待核实。后续明确判定、已落库的淘汰证据在同一轮更新。重新进入产生新一轮，旧轮没结论不计成功。停用入口前先对账尚未完结的任务。
- 原有访客进度、已认领的补价任务、实际判定、移组事实各自保留。10 秒观察、5 分钟补账。影子写入使用独立保存点，失败有记录，不改变业务提交结果。观察时间与最后真实进展分开。无回执不能推定业务已完成。
- 补价或待人工以后移入自定义淘汰组，若写账失败，启动时及每 5 分钟对账时按当前组的 sourcing.reject 规则补齐未关闭的原任务。对账报错后约 10 秒重试。已有本轮有效淘汰记录时沿用其时间，只有当前组可核实时用对账确认时间。重复扫描不再结算。同一轮需保留入口与终局规则到对账完成。
- 商品库用外部来源和原商品库分组 UUID，上架与优惠精确到店。内置步骤和目标集中在 `app/ledger_rules.py`。自定义模板沿用已有策略文件，私有模板与内置候选类型重名时保留原有授权边界。

## 按商品和执行编号跟踪

- 查一件商品用 `GET /api/v1/task-ledger?source=operations&kind=collection&objectId=<candidateId>`，找货源改用 `kind=sourcing`。账本返回的 `taskId` 标识这一轮，`sourceJobIds` 列出关联的执行编号。跨组按商品查，保留原账的分组授权。同商品采集和找货源各一笔。
- 抖音原生采集按提交、领取、处理图片、回执和实际保存结果推进。标题或主图缺失时保留待核实。重采或补齐资料沿用原账，旧回执只确认原请求。启用前已结束的采集不回填。
- 1688 任务创建时关联本轮，移到普通组仍跟踪。账号过期等原因只记等待，图搜或补价成功仍待业务判定。游客快照只有商品编号，可记录首次进度或延续未结任务，不能凭旧快照重开已结束的任务。原配置的淘汰、待人工及重新入组规则保留。
- Muse 按原流程做业务即可。已登记的同轮任务由系统沿用，收到 `automatic=true`、回读发现 `origin` 已非 `external` 或提示系统接管时，按原编号查询即可。丢回执时重发原事件，不能换号重复登记。新权限仍按原有范围核验。
- 账本暂时写失败时，采集和货源执行在现有发件箱保存本地补记指针 `ledger_retry`。观察进程按执行编号读取业务记录重试，间隔从 10 秒递增至 5 分钟。只补账，不派单、不触发采集。回退到上一版时保留指针和业务表，原发送进程仅处理 `pending`。无数据库迁移。

## Muse 按分组自主登记

1. 运营中心管理员一次性给需要自主记账的账号授权。查看分组、查看候选商品、查看授权任务账本、登记及上报授权任务、在授权分组内自选候选任务类型分别对应 `group.read`、`candidate.read`、`ledger.read`、`ledger.report`、`ledger.candidate`。子账号仍受上级权限限制。原有分组状态上报权限不含任务写入权限。
2. 每次开始前调用 `GET /api/v1/task-ledger/options`。按返回的 `groups` 选择最新分组编号，按 `taskTypes` 选择来源、类型、允许的组、步骤和目标。全部分组范围包含新组，指定范围只含获准的组。重命名后沿用编号，删除的组从新选项消失，历史账本仍保留原编号。建组、改名、列选项均不发任务、不补写历史。
3. 运营中心用 `source=operations` 和候选记录的 `candidateId` 作为 `objectId`。普通组可分别做采集、找货源、完善属性、定价、转入商品库。开工先按 source、kind、objectId 和 `openOnly=true` 查本轮，已有任务沿用原 taskId。只有真正开始新一轮才登记，分组改名、换人、重连、丢回执均不另开一轮。
4. 分组的 `automaticRule` 标明已有找货源流程。自动组沿用系统的判断、补价、淘汰记录。登记返回 `automatic=true` 或回读发现 `origin` 已变为非 `external` 时，只跟踪返回的任务编号，停止主动写状态。普通组已登记的找货源任务移入自动入口时，由后台沿用同一编号继续跟踪。补价、待人工、淘汰等后续组缺少原任务时先核实，不能另建一轮替代原结果。
5. 主动上报仅调用以下登记和事件接口。先保存请求原文，超时原样重发，冲突按编号回读，终态必须有证据。商品库的上架与优惠需独立来源、分组及店铺授权，禁止按同名运营中心分组再记一遍。现有商品库自动上报继续使用原接口。

例如，AI 为普通组的一件候选商品登记定价工作，原始 `observedAt` 取实际发生时间。依次使用 `POST /api/v1/task-ledger/register` 和 `POST /api/v1/task-ledger/events`，下列占位符由调用方替换。

```json
{"source":"operations","groupId":"<分组 UUID>","objectId":"<候选 UUID>","kind":"pricing","goal":"verified","eventId":"<登记事件号>","attemptId":"<本轮 UUID>","observedAt":1797900000}
```

```json
{"taskId":"<登记返回的 UUID>","attemptId":"<本轮 UUID>","eventId":"<进度事件号>","sequence":2,"state":"running","step":"calculate","observedAt":1797900001}
```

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

- 显式授权的旧客户端仍需 ledger.read 读取、ledger.report 写入，受原有分组范围和上述清单限制。旧找货源清单只读，指定模板的候选按原分组规则登记。商品库对象按来源、商品库分组和店铺授权，不要求存在运营中心候选。只授权已完成对账的来源。
- `POST /api/v1/task-ledger/register` 提交 eventId、attemptId（UUID）、observedAt（Unix 秒）、kind、source、groupId、objectId、goal。逐店模板还要 shopId。上架目标分 warehouse_saved、draft_saved、published。返回 taskId、sequence、state、step。每次执行尝试复用原事件号及原内容，收到冲突先回读，禁止为绕过冲突换编号。
- `POST /api/v1/task-ledger/events` 提交 eventId、taskId、attemptId、observedAt、sequence、state、step。序号从登记后的 2 开始逐次递增，步骤不倒退。相同事件重发原样确认，同号异载荷拒绝。步骤顺序、目标和规则版本在创建时固定。
- 处理中 running，异常 retry、review、failed 需要 reason。失败分类限 expired、verify、network、missing_data、rule、rejected、unconfirmed、conflict、system。失败或允许重试须带 verified 和 evidenceSha256。重试事实由原业务确认后上报，下一次 running 带新 attemptId 和 previousAttemptId。未确认或冲突只进 review，仅凭新证据确认终局，不重新发起平台操作。
- completed 必须完成最后一步且 outcome 与 goal 一致。终局还需 verified、evidenceSha256 和 resultType。executed、reused、business 分别表示真实执行、历史复用和业务判定。只接收已授权来源核实的摘要，原件留在业务系统。上报方收到确认后按 taskId 回读。不持有店铺密码和会话。
- `GET /api/v1/task-ledger` 支持 taskId、source、kind、window、groupId、objectId、shopId、state、openOnly、offset、limit（最多 100）。按 taskId 核实一轮，当前用 openOnly=true，不能按时间猜测同一秒内的先后。`GET /api/v1/task-ledger/summary` 汇总当前保留的明细。已有经营汇总找货源卡片继续读 `/api/v1/sourcing/worker/overview`。

## 优惠自动记账和执行日志

迁移前备份并在隔离库验证恢复。先升级经营汇总到 reporting_0010，再升级运营中心到 0043、0044。0043 在优惠记录上添加观察进度，在选品明细上保留原排行派单编号。0044 在 PostgreSQL 并发建立时间、逐店和上报队列分组活动索引。分组活动只索引 system-activity 前缀，避免轮询时扫描整张队列。检查两个库的实际版本、索引定义、有效性及典型查询计划，再启用新店。

在现有共用账本策略文件顶层增加可选的 `marketing`。默认为空。每店一条，`shopId` 是抖店编号字符串，`groupId` 是用于归账的授权分组 UUID，`since` 是接入起点的 Unix 秒，`window` 可选。先用一店，保持原 grants 和各组规则。读者沿用授权范围，类型 `promotion`，来源 `douyin-marketing`，对象为平台商品编号。受管店铺的这个来源只接受后台观察，AI 不二次登记。

- 直接读取已提交的优惠记录，按执行编号、店铺和商品区分。批量任务各商品分别记账。列表查询不入账。生效、原先已有、事后确认分开。状态不明时保留待核查，不会再发平台请求。
- 后台每轮每店最多 20 笔。登记、结果回读与检查点同事务，失败保留待核对标志。选品取商品实际来自的排行页，未保留原派单的旧数据不补猜。只有事务提交后才向日志队列写执行编号和账本编号。
- 验收核对实际任务编号、逐店总数、执行日志及重发前后数量。回退时移除自动观察配置并停止新登记，保留账本、检查点、日志及索引，核对未决任务后再恢复其他入口。已有数据禁止直接降级清列。

## 日统计和保留

先验收经营汇总 reporting_0008，再开启现有上报和 `OPS_LEDGER_DAILY=1`。每轮最多 500 条，按北京时间完成日、类型、终态、结果来源、失败分类及结果分组。只发送数量和稳定事件号，无商品清单。接收端 `/api/v1/reporting/ledger-days` 用事件号与内容摘要去重。日统计不生成心跳、回执或实时进度。

首个启用步骤由管理员核对经营汇总中绑定 `operations-center` 的现有上报账号，在中控 Token 管理保留原权限，仅追加 `POST /api/v1/reporting/ledger-days`。保存前后对比账号编号、团队、启用状态、有效期和权限差集。不授予日报读取或管理权限，不更换凭据。接收端尚未提供该选项时保持发送关闭。收到首笔真实日报后按事件号回读确认，遇到拒绝保留原事件排查。

已结束并收到统计确认的任务保留 90 天，之后分批清除明细。首次登记的精简确认用于防止重复建账。未完成、待核实和未签收的数据连同完整状态历史留存。独立技术日志不影响结案，按日志类别分别保留 30 天（运行和接口）、180 天（操作）、365 天（安全）。原有非共用试点关闭日报时延续旧规则。平台商品与 SKU 证据留在商品库，独立于任务保留期。

## 升级和回退

自主登记复用现有表、未关闭任务唯一索引和事件回执，无需迁库。停用时先停止 AI 新登记，核对并处理已有未关闭的自主任务，撤销对应账号的 `ledger.candidate`，不动普通自动记账或商品库授权。旧程序不能识别普通组尚未转交的自主找货源任务，未核清前保留兼容读取版本，不强行降级或删除记录。

以下仅适用于首次部署共用账本。

1. 备份并在隔离库恢复，逐行核对主键、登记号、对象、状态和步骤。原程序停写后应用 0039 和 0040。按发布脚本检查没有旧写入进程。0040 在 PostgreSQL 并发建索引并核对定义、有效状态。索引冲突或失效时停下检查，不绕过。
2. 核对每个来源、对象和店铺至多一条未关闭记录。0041 再移除旧唯一约束。先不开外部登记，核对 13 号在组、离组、补价和待核实，再开单店影子登记。检查跨店不串、同事件重试、回执乱序、签收与回读。
3. 异常时关外部登记、日统计及商品库发送，保留现有任务、确认、统计和业务流程。不能在已有多店数据时恢复旧唯一键或启用不识别新状态的旧写入器。带数据禁止降级删表。恢复旧库前先比对切换后的业务增量，禁止直接覆盖。
