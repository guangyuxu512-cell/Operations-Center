# AI 找货源接口

正式 Base：`https://center.mysiyuai.top/operations`。使用运营中心的 AI Token；完整流程需要
`candidate.write`、`candidate.read`、`candidate.source`、`collection.submit`、`collection.read`
以及相应分组范围。智能店长只在已授权的工作站执行。账号和登录资料只保存在执行电脑。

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

## 3. 用智能店长查询同款、逐规格代发价和运费

按[智能店长请求说明](jiancent-shadow.md#工作站请求技能)发起 search 和 preview。旧 1688 详情派单已退役，不要调用旧接口。货源链接仍用供应商商品的标准链接。已保存的旧版详情只用于兼容原来的业务数据。

1. AI 选择图片和供方，逐个核对候选商品的规格与供方规格。图搜所用的 SKU 只说明图片来源。同件同采集版本的其他规格可以使用该次图搜的其他报价。
2. 每个选定的供方规格使用对应 preview 的 `taskId` 作为 `quoteId`，不填图搜编号或任务账本编号。核对 `offerId`、`skuId`、`specId`、`unitFen`、`shippingFen`、`totalFen`。报价数量为 1，配送地区 445202。金额从分转为元，运费 0 表示已确认包邮，缺失不能填 0。
3. 写回时 `skuId` 是原商品规格号，`supplierSkuId` 和 `supplierSpec` 是 AI 选择的供方规格号和规格名。平铺格式将 `quoteId` 放在 `skus[]` 上，多个供方按下例放在各自的 `candidates[]` 中。不要两种格式混写。上货价沿用原判定。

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
       "supplierSpec":"白色两只装","quoteId":"<A 的报价 taskId>","unitPrice":"8.50","shipping":"0.00","quantity":1,"aiScore":96,"selected":true},
      {"offerUrl":"https://detail.1688.com/offer/987654321.html","supplierSkuId":"<B 的 SKU ID>",
       "supplierSpec":"白色两只装","quoteId":"<B 的报价 taskId>","unitPrice":"9.00","shipping":"2.00","quantity":1,"aiScore":91,"selected":false}
    ]
  }]
}
```

智能店长试算回执的数量是 1。写回的 `quantity` 是 AI 判定卖一套需要的供方份数，默认 1。单货源填在规格上，多货源填在对应候选货源上。原始报价保留不变。比如一个规格按 6 只配套，原始单价 2.22 元、运费 2.50 元，填 `quantity=6`、`unitPrice="2.22"`、`shipping="2.50"`。货款 13.32 元，运费只算一次，成本 15.82 元。这个运费来自单件试算，不能当作平台已另报过 6 只的整单运费。

金额及分数只是示例。省略报价号时，只在本轮已记账的智能店长报价中按供方商品、供方规格号、规格名、代发价及已填的运费核对。报价不唯一时提供明确的 `quoteId`。变价需 AI 重新核实并显式引用该报价和实际单价。已失效、被替代或证据不符的报价不写回。`aiScore` 为 0–100 的整数，可省略。原商品或货源 SKU 没有图片时仍可写入匹配结果；图片缺失按原样返回，不自动补图。
`status` 可为 `matched`、`uncertain` 或 `not_found`；未确认的 SKU 不得选用货源或填写售价。
其他平台链接也可保存；AI 提供的其他平台价格标记为 `ai_supplied`，不冒充已验证的 1688 代发价。
手工修改货源规格、单价、数量或运费后，来源标记为 `manual`；如需确认当前代发价，请核对智能店长实际报价。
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

写后 GET 同一路径，逐个核对选中项的 `quoteId`、供方规格、代发价、运费及上货价。原请求重发不重复记账。若期间已修改定价或匹配，先回读当前草稿，避免覆盖后续操作。

## 5. 转入商品库

全部 SKU 已匹配并填写售价时，草稿返回 `ready: true`。调用：

```http
POST /api/v1/candidates/{candidateId}/sourcing/transfer
Content-Type: application/json

{"groupId":null}
```

指定商品库分组时传商品库目标分组 UUID，不能使用运营中心分组 UUID。商品库接收商品资料、每个 SKU 的商家编码和售价；
货源链接、供应商 SKU、AI 评分和成本留在运营中心。成功后返回 `productId`，
新写回的智能店长草稿在转入时会回读来源商品、候选编号、采集版本和草稿摘要。重复提交同一草稿及目标组复用原结果。连接中断时按原请求核实，别换组、改价或新建候选。采集版本变化、SKU 未匹配或价格不全时，
先处理实际错误，不覆盖已有商品。

采集资料带有选品类目 ID 时，转入前从商品库类目树核对该 ID 和完整平台路径；
运营中心分组名称不会写成平台类目。商品库的转入凭据需要 `category.read` 权限。
核对失败会返回错误，不会以猜测的类目创建商品。已采集的属性按属性 ID 和原始值写入；
旧采集资料没有属性时仍可转入，缺少属性 ID 的值不会被伪造。商品库明确返回目标分组不存在时，
转入记录会释放，修改为商品库实际分组后可重新提交。

## 6. 使用边界

找货源、查询报价和转库必须由用户授权的 AI 显式发起，不因查看页面自动执行。
商家编码能否在各店铺上架和订单里原样返回，需要分别验证；本接口不代表拍单对接已经完成。
