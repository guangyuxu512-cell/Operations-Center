# 运营中心自动入池、历史商品属性补齐和状态汇总

运营中心 API Base：`https://center.mysiyuai.top/operations/api/v1`。认证使用运营中心独立 API Token；凭据由运行环境安全提供，不写进手册、结果或日志。商品库仍使用自己的 Token。

## 罗盘类目与 AI 分配

先按平台店铺编号查类目，再决定用哪家店选品。能看到类目，只代表罗盘返回了这条路径。是否能取到榜单，以当次平台结果为准。以下请求沿用运营中心的鉴权方式。

1. 调用 `POST /api/v1/selection-categories/refresh`，无需请求体，需要 `selection.run`。只对已核验且缺少有效类目的店铺补查。命中缓存或已有查询时复用。忙碌的店返回 `busy`，不打断原任务。已有明确失败的店保留失败原因，不在批量查询中反复试。这个接口只查类目，不跑榜单、不入池。
2. 用 `GET /api/v1/selection-categories` 看 `shops`。沿用查看选品结果和店铺列表所需的 `selection.read`、`selection.run`。每店返回 `platformShopId`、`shopName`、`state`。成功时按 `queryId` 调用 `GET /api/v1/selection-categories/{queryId}` 取这家店的 `data.nodes`，逐级读取 `category_id`、`name` 和 `children`。行业根节点存在时，根编号作为 `industryId`，其下完整路径作为 `categoryIds`。没有行业根节点时使用 `data.industry_id`。
3. 对已有计划直接用 `GET /api/v1/selection-categories?includePlans=true`。另需 `strategy.read` 与 `strategy.schedule`。只列有权查看且已启用的本地定时计划。每一行的 `platformShopId` 是原店，`matchingShopIds` 是当前能看到完整路径的店铺编号。用 `shops` 对应店名。AI 自行选择店铺，接口不修改计划、不改派、不创建选品任务。
4. `matched` 表示原店匹配，`not_visible` 表示原店当前没有这条完整路径。缺少记录 `missing`、不可用 `unavailable`、查询中 `creating/pending/running`、数据异常 `invalid`、查询失败 `failed` 都不能当成无类目。查失败时看 `reason` 与 `platformCode`，不凭错误码猜关权。查询中先按原编号读结果。核实后如需单独重查失败的店，调用 `POST /api/v1/selection-categories`，请求体示例为 `{"platformShopId":"123"}`。

下面是一个原店看不到、另两家店可见的示例。

```json
{"scheduleId":"…","strategyId":"…","platformShopId":"123","industryId":"7","categoryIds":["101","202"],"state":"not_visible","matchingShopIds":["456","789"]}
```

正常选品开工时，若接单工作站的本机店铺没有可用记录，自动先查类目。按设备、本机店铺和平台店铺核对同一份真实回执，`fetchedAt` 和 `expiresAt` 为 Unix 秒，有效期 24 小时。历史任务复制的类目不续期。每次查询不重跑计划。已开工的榜单沿用该轮已核验的类目。

## 长期策略自动入候选池

先调用 `GET /capabilities`，确认 `selectionExecution` 和 `selectionAutoWriteback` 都为 true。`GET /groups` 读取分组，长期策略的 `targetGroupId` 指定目标候选分组；省略时为“待采集”。创建 `POST /strategies` 或带 `expectedVersion` 更新 `PUT /strategies/{strategyId}` 时设置 `autoWriteback: true`。Token 需要相应的 `strategy.read`、`strategy.write`、`group.read` 等权限，只能选择自身范围内的分组。旧策略的自动入池默认关闭，临时选品不自动入池。

榜单运行的条件和目标组在触发时固定；策略后续修改不改变已在途运行。运行状态 `succeeded` 或 `partial` 后，结果中的商品由后台自动入组，无需 AI 为每件商品重复调用创建接口。被平台支持的榜单条件会生效；`aiCriteria` 和受限基础信息条件没有自动判断能力，不能与自动入池一起启用，也不要将它们当作已筛选。`selectionContext` 保存本次 `selectionRunId`、品牌、价格段和 `actualDateRange`。

`GET /selection-runs/{runId}?offset=0&limit=200` 的 `itemsTotal` 是当前结果总数；`writebackState` 为 `disabled`、`pending`、`running`、`completed` 或 `partial`。终态 `written`、`dup`、`skippedTerminal`、`failed` 的总和等于该次全部结果条数；它们是整次运行的汇总，不是当前分页的条数。`dup` 为池中已有商品，`skippedTerminal` 为已记录淘汰、无货源或已转入。若 `writebackState=partial`，有 `selection.run` 和 `candidate.write` 的 Token 可调用 `POST /selection-runs/{runId}/writeback/retry` 重试失败项；重复处理不会重复建候选。

旧数据中仍存在的淘汰、无货源和已转入记录会在迁移时登记终局；此前已被彻底删除且没有留下记录的历史商品无法反推。自动入池只负责写入运营中心候选组，不表示已采集或已转入商品库。

## 无货源 SKU 直接删除

先 `GET /candidates/{candidateId}/capture` 取得当前 `captureVersion` 和真实 `product.skus[].skuId`。AI 按用户规则确认不需要的 SKU 后调用 `POST /candidates/{candidateId}/sourcing/skus/delete`，需要 `candidate.source`、`collection.read` 和候选所属分组权限：

```json
{"requestId":"<UUID>","captureVersion":"<当前采集版本>","skuIds":["<需删除的SKU ID>"]}
```

响应含新 `captureVersion`、`deletedSkuIds` 和 `remainingSkuCount`。这是实际从运营中心的待转入资料中删除 SKU，不是隐藏或排除标记；剩余 SKU 的商家编码、货源和定价继续对应。SKU 没有图片仍可处理。网络中断时使用相同 `requestId` 和相同请求体重试；不同请求使用新 UUID。409 时读取最新采集版本和货源任务状态，不可覆盖其他处理。货源任务未结束或转库已开始时不能删除。全部 SKU 删除后不能转入商品库。完成匹配和定价后，现有转库接口只提交剩余 SKU。

## 直接补齐已落盘的标题和主图

已有离线结果时，使用 `POST /candidates/{candidateId}/capture/correction`，每次只处理一件，不重新派单。需要 `collection.submit` 和 `collection.read`，凭据的分组范围必须包括该候选当前所在组。商品编号用字符串，必须与离线结果、候选和原始采集商品一致。下例中的数据仅演示格式。

```json
{
  "productId": "1234567890123456789",
  "source": "guest-backfill",
  "capturedAt": 1797386400,
  "title": "示例商品标题",
  "mainImages": ["https://image.example.com/main.jpg"]
}
```

- `capturedAt` 是该件离线结果的实际采集时间，使用 Unix 秒。保留首次请求的时间和原始图片顺序。来源使用简短名称，最多 64 个字符。禁止传凭据。
- 只传要补的空字段。标题最多 1,000 字，主图为 1–200 个 HTTPS 链接。只缺一项时省略另一项。提供非空旧字段、编号不符、未结束的采集、已终止的候选、已匹配、已有定价或转库等冲突返回 409，整件不写。校验失败返回 422。失败件保留在原组，单独记录候选编号和错误原因。
- 成功返回候选编号、商品编号、`title`、`mainImages`、`captureVersion`、`filledFields`、`missingFields`、`recordedAt` 和 `replayed`。响应丢失时用同一请求原样重试，命中修正记录后返回当前值和 `replayed=true`。不另记采集业绩，不改 SKU、属性、详情图、原采集时间、分组或商品库。
- 批量前先按 `groupId` 固定缺失候选清单，再按商品编号与离线结果逐件对应。候选查询另需 `candidate.read`。先试 50 件，逐件用 `GET /candidates/{candidateId}/capture` 核对 `product.productId`、标题、主图顺序和 `captureVersion`。两项均齐、回读一致、候选仍在原组时，再单独调用 `PATCH /candidates/{candidateId}/group`，请求体为 `{"groupId":"<目标组 UUID>"}`，需要 `candidate.move` 和两组权限。核对移动清单及组内件数后再扩大。移组失败只重试移组，禁止重新派单或重写采集。

## 补采缺失的抖音标题或主图

1. 用 `candidate.read` 和 `collection.read` 请求 `GET /candidates?captureIncomplete=true&today=false&limit=20`。可带当前 `groupId`、榜单日期 `rankingDate` 和分页 `offset`。只统计权限范围内已有原生采集资料、缺标题或主图的候选。不要从榜单缩略图或 SKU 图推断主图齐全。
2. 检查 `collection.missingFields` 中的 `title`、`mainImages`。只对已结束（`state=completed`）且需要补采的商品调用 `POST /candidates/{candidateId}/collection`，请求体 `{"retry":true}`，另需 `collection.submit`。先试一件，记下新 `taskId`。普通提交复用旧任务。不要删候选、移动分组或自动循环重试。
3. 轮询 `GET /candidates/{candidateId}/collection`，确认同一任务已结束、`itemStatus=saved` 且 `missingFields` 为空，再用 `GET /candidates/{candidateId}/capture` 核实。补齐后列表会缩小，分批处理前先固定本批候选 ID，避免翻页漏项。再次缺项会保留已补齐的字段和原资料，状态显示失败，可在核实原因后再试。

补采不增加采集成功件数，不改分组、SKU、属性或详情图，也不写商品库。补入字段后 `captureVersion` 会更新。已有货源匹配、草稿、定价、进行中的找货源任务或转库记录时会阻止覆盖。遇到 409 先刷新核实任务及资料，不要直接重发。

## 补齐历史采集的抖音商品属性

1. 使用现有运营中心 Token。读取需要 `collection.read`，提交需要 `collection.submit`，两者均受分组权限约束。通过 `GET /collection/attribute-backfill?state=missing&limit=100` 查询尚未安排补齐的旧商品，可带 `groupId`。下一页传上页的 `nextCursor` 作为 `cursor`，直到返回空值。商品 ID 用于对账，提交使用 `candidateId`。
2. 通过 `GET /collection/windows` 查看已连接窗口，使用已更新至 0.4.4 或支持采集属性的后续版本。先验证少量商品，再用 `POST /collection/attribute-backfill` 每次提交 1–20 个候选 ID，观察队列后继续。指定已验证的 `browserId` 可以把任务发给该窗口。窗口优先处理正常采集。

```json
{"candidateIds":["<候选UUID>"],"browserId":"<采集窗口browserId>"}
```

3. 受理返回 HTTP 202。重复提交同一候选返回原任务。以 `GET /collection/attribute-backfill?state=all` 或分状态查询进度。状态为 `missing`、`queued`、`running`、`saved` 或 `failed`。提交响应还可能返回 `already_present`、`no_capture` 或 `not_found`。
4. `saved` 后从 `GET /candidates/{candidateId}/capture` 的 `product.attributes` 读取真实属性，货源工作区也会返回该字段。明确空表为 `[]`，计为已核实。没有返回属性表时记录 `ATTRIBUTES_UNAVAILABLE`；窗口采集失败或跳过会记录 `COLLECTION_FAILED` 或 `COLLECTION_SKIPPED`。若候选在采集中移出窗口可访问分组，记录 `CANDIDATE_SCOPE_CHANGED`。确认原因后仅对失败项用 `retry: true` 送出新尝试。

补齐写回限于运营中心的来源商品属性，原采集版本、图片、SKU、货源和定价在原记录中继续使用。正常采集与商品库统计按原业务事件计算。

## AI 分组状态和汇总

AI 显式上报自己的工作状态：`POST /ai-workflow/group-status`，权限为 `ai.group_status.write`、`group.read`，并限定可访问的候选分组：

```json
{"eventId":"<UUID>","groupId":"<分组UUID>","actorId":"sourcing-ai","actorName":"找货源AI","status":"working","ttlSeconds":120}
```

状态可以是 `working`、`waiting`、`paused`、`idle`、`offline`、`unknown`、`completed` 或 `failed`；`ttlSeconds` 为 30–3600。每次新的状态使用新 `eventId`；网络不确定时原样重试旧事件。响应中的 `stateSequence` 保证同一分组同一 AI 的顺序，`delivery` 显示 `pending`、`delivered` 或 `conflict`。查询 `GET /ai-workflow/group-status?groupId=...&actorId=...`；`leaseState=unconfirmed` 表示状态过期未确认，不等于任务失败。

开始、完成、暂停、异常或换组时立即上报；工作期间建议约每 60 秒自行上报一次，并显式设 `ttlSeconds:180`。用带时区的 `observedAt` 记录实际产生状态的时间，先持久保存请求后发送；断网重试必须原样使用该时间与事件 ID。这样即使迟到送达，也不会把过期的处理中状态当成新心跳。设备时钟超过服务器 30 秒以上，或该组和 AI 已有同一时间或更晚状态时会拒绝新事件，需保留并核对；原事件重试仍幂等。旧客户端不填 `observedAt` 仍沿用服务器接收时间；旧客户端未填租约时仍为 120 秒，避免改变原有重试指纹。AI 编号由调用方提供，必须使用已分配的稳定编号；共享 Token 无法单独证明 AI 身份。等待工具且不能确认仍在工作时不要伪造心跳；超时由大屏显示待确认。

需要说明实际进展时，可在状态中附带 `workId`（同一工作保持不变）、`activity`（简短工作内容）以及成对的 `completedCount`、`totalCount`。异常可附 `reasonCode`。进度与内容只是 AI 自报，不能替代商品业务回执；不放凭据、商品隐私或内部推理。后续同一 `workId` 心跳可省略进度，服务会沿用已有内容及这次变化随事件提供的时间 `progressAt`，不会因单纯续报把进度时间刷新；未提供 `observedAt` 时使用服务端接收时间。工作内容改变而未提供新数量时不沿用旧数量，更换 `workId` 不继承旧进度。旧请求和原事件 ID 的原样重试保持兼容。

运营中心在业务事务中持久保存并异步回传候选创建、采集成功或失败、货源匹配就绪和转入商品库的结果，以及选品运行状态；分组商品数量另以快照汇总。中控汇总读取接口仍按昨晚的统一协议使用。业务事件和 AI 的状态属于不同数据：后台不会臆造哪个 AI 在工作，AI 要显式上报。汇总仅覆盖功能启用后的事件，不自动虚构历史记录；发布和来源绑定的实际状态以部署验收结果为准。

## 候选商品处理状态

具备 `candidate.read` 和 `collection.read` 的 AI 可从 `GET /candidates` 的每条候选读取 `processingStatus`。它根据采集、货源和转入记录自动得出。

- `waiting_collection` 待采集，`collection_queued` 排队采集，`collecting` 采集中，`collected` 旧链路已采集。
- `waiting_sourcing` 待找货源，`sourcing_queued` 等待货源任务，`sourcing` 找货源中。
- `ready_to_transfer` 待转入，`transfer_pending` 转入待确认，`transferred` 已转入。
- `collection_failed` 采集异常，`sourcing_failed` 找货源异常，`rejected` 不符合。异常时可读取 `processingErrorCode`，详情沿用原任务接口。
