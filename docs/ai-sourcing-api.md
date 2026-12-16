# AI 找货源接口

正式 Base：`https://center.mysiyuai.top/operations`。使用运营中心的 AI Token；完整流程需要
`candidate.write`、`candidate.read`、`candidate.source`、`collection.submit`、`collection.read`
以及相应分组范围。1688 采集程序使用独立的 `sourcing.worker` Token，账号和 Session 只保存在执行电脑。

## 1. 选品写入找货源组

`POST /api/v1/candidates`

```json
{"productId":"123456789","categoryPath":["家居","厨房"]}
```

不传 `groupId` 默认写入“找货源”；需要其他组时可显式传入其 UUID。可选 `selectionRunId` 保留实际榜单筛选条件。
保留返回的 `candidateId`。不要因为重复写入失败就自动删除或移动已有候选。

## 2. 采集并读取商品 SKU

`POST /api/v1/candidates/{candidateId}/collection` 提交采集；
`GET /api/v1/candidates/{candidateId}/collection` 查询状态。
采集完成后 `GET /api/v1/candidates/{candidateId}/capture` 读取 `captureVersion`、
`product.mainImages` 和 `product.skus`。每个可识别 SKU 的 `merchantCode` 由系统稳定生成，
已有有效编码优先保留。不要重新编造或更换这些编码；无法唯一识别的规格要先核对。
采集的 `priceSource: preset` 是默认售价，不是货源价。

无需上架、确实没有货源的 SKU 可直接删除，操作方式和幂等要求见 `ai-operations-workflow.md`。删除后请重新读取 `captureVersion` 并仅对剩余 SKU 匹配和定价；已有商品库商品不会被此操作删除。
历史商家编码原样保留；新采集且没有编码的 SKU 使用 `SY`、末级类目拼音首字母和递增序号，
例如 `SYCF000001`。没有类目时使用 `SYWFL`；编码一经生成即固定，类目变更不重编。

## 3. 图搜和读取货源详情

`POST /api/v1/candidates/{candidateId}/sourcing/jobs`：

```json
{"operation":"search"}
```

AI 可先用 `GET /api/v1/candidates/{candidateId}/capture` 读取采集资料，再通过 `imageUrl` 指定任意一张已采集的主图、详情图或 SKU 图片：

```json
{"operation":"search","imageUrl":"<采集资料里的图片地址>"}
```

也可以使用原商品 `product.skus[].skuId` 指定对应 SKU：

```json
{"operation":"search","skuId":"<采集商品的SKU ID>"}
```

指定的 SKU 必须属于当前商品且已采集到图片；一个 SKU 有多张不同图片时，同时传 `skuId` 和所选 `imageUrl`。
指定的图片必须属于当前商品的采集资料，并且传入 SKU 时必须属于该 SKU；找不到 SKU 返回 404，缺图、图片不匹配或多图未指定时返回 409，不会自动改用其他图片。
不同图片或不同 SKU 的搜索任务分别排队，完全相同的在途请求复用同一任务；回执会包含指定的 `skuId` 和 `imageUrl`。
1688 采集程序 0.1.13 起，所有选中的图片均使用全图搜索，不裁剪为自动识别主体。旧调用不传图片时仍使用第一张主图，已有任务不受影响。

使用返回的 `jobId` 轮询 `GET /api/v1/candidates/{candidateId}/sourcing/jobs/{jobId}`。
当 `state` 为 `queued` 且返回 `waitingReason: "VERIFICATION_REQUIRED"` 或
`"SESSION_EXPIRED"` 或 `"NO_AVAILABLE_ACCOUNT"` 时，任务正在等待可用账号；继续查询原 `jobId`，不要新建重复任务。
1688 采集程序 0.1.15 起，会在本机账号重新确认后尝试领取原任务；单任务总执行次数最多 3 次，
仍未恢复时返回 `failed` 和原错误码。没有可用账号而未执行平台请求，不消耗平台执行次数。
旧版采集程序不能自动领取此类等待任务；部署前已经失败的任务
也不会自动重跑。页面超时、网络错误和其他业务错误不视作会话失效。
一次图搜最多返回 10 条；这个数字不是候选货源总数的限制。成功结果的每个 `offer` 中，
`monthlyDropshipText` 和 `sevenDayDropshipText` 分别是 1688 显示的月代发和 7 天代发原文，
例如 `"月代发900+"`、`"7天代发100内"`。它们是平台区间，不能当作精确数量；
`null` 或字段缺失表示未知，不是零。旧任务结果和旧版采集程序可能没有这两个字段。
AI 查看原商品和候选图片、标题及代发区间后，可以对多个链接分别读取详情：

```json
{"operation":"detail","offerId":"123456789"}
```

也可以使用 `offerUrl` 提供标准 1688 详情链接。详情返回 SKU 标识、规格、图片、
库存和价格；仅 `priceSource: dropship_selector` 的非空 `unitPrice` 是实际读取的代发规格价。
新版详情中 `shippingRegionCode` 是采集账号当时页面显示的收货地区代码，每个 SKU 的
`shipping` 是该地区一件代发的预估运费。价格已含包邮时为 `0`，另付运费时为平台报价；
运费未知时为 `null`，不要当作包邮。旧任务可能没有这两个字段。一件数量的 AI 匹配若未填写
运费，会带入该 SKU 已确认的报价；其他数量需要另行确认运费，不能直接套用一件报价。
历史详情不会自动改写，旧版价格可能是多件价；填写货源价格前须重新创建详情任务，等待新版结果后再匹配。
AI 需要比较实际图片及规格、颜色和数量，
不应只比较图片地址或标题。

## 4. 写入多个货源和逐 SKU 对应

`PUT /api/v1/candidates/{candidateId}/sourcing/ai-draft`

以下只演示一个原商品 SKU。实际请求必须包含采集结果的全部 SKU；
`offers` 可以包含更多参考链接；每个 SKU 的 `candidates` 可有多条备选，
匹配成功时恰好一条 `selected: true`。

```json
{
  "captureVersion":"<采集版本>",
  "offers":[
    {"platform":"1688","url":"https://detail.1688.com/offer/123456789.html","title":"供应商 A","aiScore":96},
    {"platform":"1688","url":"https://detail.1688.com/offer/987654321.html","title":"供应商 B","aiScore":91}
  ],
  "skus":[{
    "skuId":"<采集商品的 SKU ID>",
    "status":"matched",
    "salePrice":"20.00",
    "reason":"图片、颜色和数量一致",
    "candidates":[
      {"offerUrl":"https://detail.1688.com/offer/123456789.html","supplierSkuId":"<A 的 SKU ID>",
       "supplierSpec":"白色两只装","unitPrice":"8.50","shipping":null,"quantity":1,"aiScore":96,"selected":true},
      {"offerUrl":"https://detail.1688.com/offer/987654321.html","supplierSkuId":"<B 的 SKU ID>",
       "supplierSpec":"白色两只装","unitPrice":"9.00","shipping":null,"quantity":1,"aiScore":91,"selected":false}
    ]
  }]
}
```

金额及分数只是示例。1688 的每个候选需要先完成对应详情任务，货源 SKU、规格和已填写的代发价
必须与详情一致；`aiScore` 为 0–100 的整数，可省略。原商品或货源 SKU 没有图片时仍可写入匹配结果；图片缺失按原样返回，不自动补图。
`status` 可为 `matched`、`uncertain` 或 `not_found`；未确认的 SKU 不得选用货源或填写售价。
其他平台链接也可保存；AI 提供的其他平台价格标记为 `ai_supplied`，不冒充已验证的 1688 代发价。
手工修改货源规格、单价、数量或运费后，来源标记为 `manual`；如需确认当前代发价，请重新读取详情。
`salePrice` 仍按旧契约作为转入商品库的上货价，旧版单货源 `offerUrl` 输入继续可用。

### 商品优惠与 SKU 定价

用 `GET /api/v1/candidates/{candidateId}/sourcing/pricing-plan` 一次读取商品折扣、全部阶段及各 SKU 的常规售价、上货价和货源成本。
SKU 的 `supplierGoodsCost` 是货源单价乘份数，不含运费；`supplierCost` 仅在运费已知或已单独填写预计退货运费时返回含运费的成本。`shipping` 是本次定价使用的运费，`shippingEstimated: true` 表示预计退货运费，并非确认的 1688 运费。页面在运费未知但货款已知时显示明确标注“未计运费”的预估毛利；这不会把未知运费保存为零。
候选分组、`candidate.read` 和 `collection.read` 权限用于读取。写入还需要 `candidate.source`。
先匹配要定价的 SKU，再提交商品共用的折扣和阶段。只需在 `skuPrices` 中列出本次要设置常规售价的规格。

```http
PUT /api/v1/candidates/{candidateId}/sourcing/pricing-plan
Content-Type: application/json

{"captureVersion":"<采集版本>","expectedVersion":0,"discountZhe":"5.00",
 "stages":[{"id":"early","name":"前期","gift":10},{"id":"later","name":"后期","gift":5}],
 "skuPrices":[{"skuId":"<原商品SKU ID>","normalPrice":"20.00"}]}
```

`discountZhe` 为商品折数，5 表示五折。`stages` 按传入顺序保存，支持 0 至 50 个阶段。
`normalPrice` 是折扣后、使用领取的新人礼金前的常规售价。上货价按常规售价除以折扣系数计算并四舍五入到分，转库前写入草稿的 `salePrice`。
商品和单 SKU 定价的 `stages[].gift` 只接受非负整数元，0 表示无礼金。金额带角分会整单返回 422，不会自动取整。回读仍使用两位小数金额字符串，`"6.00"` 可原样提交。

**修正已转入商品的礼金**时，用商品级 GET 读取最新方案，PUT 到同一路径。原样传 `captureVersion`、`discountZhe`，用商品方案的 `version` 填 `expectedVersion`，保留各阶段的 `id`、`name` 和顺序，将所有带角分的礼金改为确认的整数，`skuPrices` 传空数组。保存后回读核对各阶段和 SKU 价格。旧小数可读，不会自动改写。此操作只调整运营中心方案，不下发店铺活动。

已转入商品也可根据既有上货价更新统一折扣，此时 `skuPrices` 传空数组。仅改礼金时兼容同时原样带回已匹配 SKU 的当前常规售价。改动已转入的 SKU 价格仍返回 409。

读取返回的 `version` 作为下次的 `expectedVersion`。并发覆盖、采集资料变化或转库尚待确认会返回 409。券额超过已定价的任一 SKU 常规售价时返回 422。
同商品旧 SKU 的折扣与阶段一致时返回 `legacy`，可首次保存为商品方案。旧规则不一致时返回 `needs_review`，需要一次明确的商品定价。

按单个原商品 SKU 调用 `GET /api/v1/candidates/{candidateId}/sourcing/skus/{skuId}/pricing-plan`，
返回共用阶段下该规格的 `buyerPrice`、`grossProfit` 和 `grossMarginPercent`。
参考毛利按新人到手价乘 `0.92`，再减去货源单价乘数量及已知或预计退货运费；毛利先四舍五入到分，再除以新人到手价得到毛利率。缺少货源价或运费时该单 SKU 接口的成本与毛利为 `null`；页面会在货款已知时展示标注“未计运费”的预估值。
平台执行以店铺商品为单位设置折扣和当前阶段新人礼金，规格编码用于查询价格与利润。历史单 SKU 写入接口继续支持单规格商品及多规格商品共用同一优惠的修改。

转库完成后，使用 `GET /api/v1/sourcing/products/{productLibraryId}/skus/{merchantCode}/pricing`
按商品库商品 ID 和商家 SKU 编码读取阶段计划。路径参数应分别做 URL 编码；
运营中心会先核对商品库当前的 SKU 身份和编码，成功返回 `productLibrarySkuId` 与
`productLibraryVersion`。`not_configured` 表示已关联但未配置；404 表示没有可见的关联或 SKU，
不得从名字猜测；409 表示编码不一致或关联不唯一，需核对；503 表示商品库暂不可用，不应当作未配置。
未经运营中心转库关联的商品可以继续在商品库使用；查不到运营中心方案时由 AI 跳过该定价环节。
店铺商品 ID 和店铺 SKU ID 与商品库身份属于不同标识；现有上架回执没有店铺 SKU 对应明细，
不得把 `productLibrarySkuId` 当成已验证的店铺 SKU ID。

### 已转入商品的定价修正

以下接口用于修正运营中心的既有定价和预计退货运费，不修改商品库价格、货源匹配或原转入回执：

```http
POST /api/v1/candidates/{candidateId}/sourcing/pricing-correction
Content-Type: application/json

{"captureVersion":"<采集版本>","expectedVersion":1,"requestId":"<本次请求UUID>",
 "skus":[{"skuId":"<原商品SKU ID>","normalPrice":"23.64","shipping":"3.00",
           "expectedGoodsCost":"11.50"}]}
```

需要候选所在分组的 `candidate.read`、`candidate.source` 和 `collection.read`。先读取上面的商品定价方案，使用返回的 `captureVersion`、`version` 和各 `skuId`；`expectedGoodsCost` 是独立审计的货款（实际单价乘本规格需要的份数），只用于核对，不会覆盖单价或数量。请先比较审计结果与返回的 `supplierGoodsCost`，不一致时停止该 SKU 并核对规格及份数，不要猜测。

每个请求可以包含同一商品的一个或多个 SKU，所有 SKU 在同一事务中成功或失败。服务按已有折扣计算上货价，只在商品库对应商家编码唯一、商品库现价等于上货价加 1 元，且核验期间商品库版本未变化时写入；转入中、编码/金额不一致、货款不一致或旧版本返回 409，商品库不可用返回 503。服务只读商品库，不发送改价请求。此校验反映请求当时的商品库状态；批量修正期间不要并行改动相同商品的商品库价格，完成后再次回读。

`shipping` 是本次定价的预计退货运费，会以 `shippingEstimated: true` 显示，不覆盖原始 `SourceMatch.shipping` 或改写转入快照。生效的 `normalPrice` 和运费保存在独立的定价修正记录中；旧方案原值和原转入草稿保留为回执及回退证据，定价接口优先返回已核验的修正值。旧版不显示修正值；如旧版随后修改了原定价方案，新版会标记 `pricingCorrectionStale: true` 并要求重新核对，不继续显示过期结果。阶段礼金和折扣不会被此接口修改。成功返回最新定价方案、`correctionRequestId`、`productLibraryVersion` 和 `replayed`。请求超时后原样重发相同 `requestId` 与完整请求体；不能用同一 `requestId` 提交不同内容。每件商品成功后重新读取版本再处理下一次修改。

`GET /api/v1/candidates/{candidateId}/sourcing/ai-draft` 和
`GET /api/v1/candidates/{candidateId}/sourcing` 读取同一套链接与对应关系。
1688 对应关系中的 `supplierSkuImageUrl` 是该货源 SKU 的规格图片；选中项和备选项各自返回，
没有可确认的图片时为 `null`。图片按货源、采集版本、SKU 和规格核对，不用商品主图代替。
可用已有 `PATCH .../sourcing/matches/{matchId}/selection` 切换选用货源。
商品方案已计算的上货价通过修改常规售价重新生成。历史未定价草稿仍可以使用旧的 `sale-price` 入口填写上货价。
按编码读取：`GET /api/v1/sourcing/sku/{merchantCode}`，返回选用及备选，
需要 `candidate.read`、`collection.read` 与候选所在分组权限；`stale: true` 的关系不能当成当前有效匹配。

## 5. 转入商品库

全部 SKU 已匹配并填写售价时，草稿返回 `ready: true`。调用：

```http
POST /api/v1/candidates/{candidateId}/sourcing/transfer
Content-Type: application/json

{"groupId":null}
```

指定商品库分组时传商品库目标分组 UUID，不能使用运营中心分组 UUID。商品库接收商品资料、每个 SKU 的商家编码和售价；
货源链接、供应商 SKU、AI 评分和成本留在运营中心。成功后返回 `productId`，
同一转入重复提交会复用结果；连接中断可安全重试。采集版本变化、SKU 未匹配或价格不全时，
先处理实际错误，不覆盖已有商品。

采集资料带有选品类目 ID 时，转入前从商品库类目树核对该 ID 和完整平台路径；
运营中心分组名称不会写成平台类目。商品库的转入凭据需要 `category.read` 权限。
核对失败会返回错误，不会以猜测的类目创建商品。已采集的属性按属性 ID 和原始值写入；
旧采集资料没有属性时仍可转入，缺少属性 ID 的值不会被伪造。商品库明确返回目标分组不存在时，
转入记录会释放，修改为商品库实际分组后可重新提交。

## 6. 使用边界

找货源、读取详情和转库必须由用户授权的 AI 显式发起，不因查看页面自动执行。
商家编码能否在各店铺上架和订单里原样返回，需要分别验证；本接口不代表拍单对接已经完成。
