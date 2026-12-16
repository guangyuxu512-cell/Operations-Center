# 抖店营销接口（开发中）

此文档描述待验收的接口，不代表已发布。抖店营销技能支持已有的单一折扣满减活动、
指定商品的新人礼金活动和普通降价促销（单品直降）；满减不创建活动，
新人礼金与普通降价促销可创建活动。

调用方使用运营中心独立 Token；查看与提交分别需要 `marketing.read` 和 `marketing.write`。
限定候选分组的 Token 不能访问店铺营销。设备身份、店铺会话和签名由已授权工作站处理，
调用方不接收、传递或保存店铺 Cookie、Session、签名和设备 Token。

1. `GET /api/v1/marketing/shops` 读取具备该能力的在线工作站和已映射店铺。
2. `POST /api/v1/marketing/runs` 显式提交查询活动任务。每次新任务指定新的 `requestKey`，
   对同一请求重试沿用同一 UUID：

```json
{"requestKey":"00000000-0000-4000-8000-000000000001","deviceId":"00000000-0000-4000-8000-000000000002","localShopId":"示例店铺","platformShopId":"10001","operation":"list","page":1,"pageSize":20}
```

3. 用返回的 `runId` 调用 `GET /api/v1/marketing/runs/{runId}`。查询完成后，结果包含活动
   ID、名称、折扣、状态、时间和分页；平台未返回商品数量时是 `null`，不写成 0。
4. 确认要使用的现有活动后，显式提交商品 ID 和期望折扣，例如 `discount: "4.5"` 表示
   4.5 折。每次最多提交 50 个商品；相同请求的 `requestKey` 不得更换内容：

```json
{"requestKey":"00000000-0000-4000-8000-000000000003","deviceId":"00000000-0000-4000-8000-000000000002","localShopId":"示例店铺","platformShopId":"10001","operation":"add","activityId":"20001","discount":"4.5","productIds":["30001","30002"]}
```

## 新人礼金

店铺清单中的 `newcomerGiftAvailable` 为 `true` 时，才向对应工作站提交新人礼金任务。
该能力要求已验证的营销技能版本不低于 `2.0.0`，并且工作站不低于 `0.6.0-dev.113`；
旧版不会领取新人礼金任务。查询使用同一个任务接口，显式指定 `promotionType`：

```json
{"requestKey":"00000000-0000-4000-8000-000000000004","deviceId":"00000000-0000-4000-8000-000000000002","localShopId":"示例店铺","platformShopId":"10001","promotionType":"newcomer_gift","operation":"list","page":1,"pageSize":20}
```

任务完成后，通过 `GET /api/v1/marketing/runs/{runId}` 读取活动列表。`result.items` 的
`activity_id` 是提交到下列接口的活动记录标识；不得用其他平台内部活动 ID 替代。
需要查看某个活动的商品及金额时，仍使用 `operation: "list"`，另提供 `activityId`、
`page`、`pageSize`。返回商品列表及 `total`；`amount_fen` 为平台原始分值，整元时
`amount_yuan` 为整数，历史非整元金额则为 `null`，不会自动改变。

为已有活动添加商品或修改已在活动中的商品金额时，按商品分别指定整数元：

```json
{"requestKey":"00000000-0000-4000-8000-000000000005","deviceId":"00000000-0000-4000-8000-000000000002","localShopId":"示例店铺","platformShopId":"10001","promotionType":"newcomer_gift","operation":"add","activityId":"20001","giftProducts":[{"productId":"30001","amountYuan":1},{"productId":"30002","amountYuan":2}]}
```

每次最多 50 件，金额必须是大于零的整数元，小数和数字字符串均不接受；工作站将元转换
为分并以平台预检结果为准。结果分别给出新增、调整和原金额已一致的商品，并核对未指定
商品的原金额。新人礼金仅支持指定商品活动；不自动更改全店券或转移互斥活动。

新建新人礼金活动使用 `operation: "create"`，不带 `activityId`。该能力要求已验证的
营销技能版本不低于 `3.1.0`（能力版本 v3），店铺清单中的 `newcomerGiftCreateAvailable`
为 `true` 时才可提交；旧版工作站不会领取新建任务。`title` 最多 25 字，`durationDays`
1–180（默认 90），`renewSwitchOn` 为自动续期开关（默认 `false`），`giftProducts`
同添加商品的整数元金额：

```json
{"requestKey":"00000000-0000-4000-8000-000000000007","deviceId":"00000000-0000-4000-8000-000000000002","localShopId":"示例店铺","platformShopId":"10001","promotionType":"newcomer_gift","operation":"create","title":"新人礼金","durationDays":90,"renewSwitchOn":false,"giftProducts":[{"productId":"30001","amountYuan":1},{"productId":"30002","amountYuan":2}]}
```

成功后结果给出新 `activity_id`、逐商品金额回读与 `after_count`，任务的 `activityId`
同步回填新活动。回读金额与请求不一致时状态为 `unknown` 并锁定该店新建，人工核对
流程与普通降价相同；同一店铺同时只允许一个新建任务执行中或待确认。新人礼金不支持
移除商品（`remove`），满减不支持新建与移除。

## 普通降价促销（单品直降）

店铺清单中的 `singleDiscountAvailable` 为 `true` 时，才向对应工作站提交普通降价任务。
该能力要求已验证的营销技能版本不低于 `3.0.0`（能力版本 v3，同时包含新人礼金）；
旧版工作站不会领取普通降价任务。`promotionType` 为 `single_discount`，支持四种操作：

- `list`：不带 `activityId` 时列出普通降价活动（模式、状态、起止时间、商品数、自动续期）；
  带 `activityId` 时返回该活动逐商品逐 SKU 的原价、活动价与每人限购。
- `create`：新建常驻活动。`title` 最多 25 字，`durationDays` 1–365（默认 365），
  `discountProducts` 每件商品逐 SKU 给出 `listingPriceFen`（上货价分）与 `activityPriceFen`
  （一口价分）；服务端校验直降额至少 1 元且达到 99 折。成功后结果给出新 `activity_id`
  与逐 SKU 活动价回读。
- `add`：向已有活动添加商品或修正已在活动 SKU 的活动价，字段同 `create` 的
  `discountProducts`，另需 `activityId`。结果分别给出新增与本来已在活动且价格一致的商品，
  并逐 SKU 回读活动价。
- `create` 与 `add` 的结果 `sku_prices` 逐 SKU 给出活动价 `activity_price_fen`，并可带
  工作站提交前读取的买家到手价预览：`general_final_price_fen`（一般到手价，分）与
  `lowest_final_price_fen`（最低到手价，分）；旧版技能回执可不带这两字段，此时为 `null`。
- `remove`：从活动移除 `productIds` 中的商品；结果给出已移除与本来不在活动的商品。

```json
{"requestKey":"00000000-0000-4000-8000-000000000006","deviceId":"00000000-0000-4000-8000-000000000002","localShopId":"示例店铺","platformShopId":"10001","promotionType":"single_discount","operation":"add","activityId":"20001","discountProducts":[{"productId":"30001","skus":[{"skuId":"40001","listingPriceFen":4694,"activityPriceFen":4594}]}]}
```

每次最多 50 件商品，只接受带商家编码的 SKU。工作站提交前读取活动详情并沿用其原有
优惠模式（一口价或直降金额），保留全部原有商品，只提交一次；提交后重新读取活动逐 SKU
核对活动价。商品若已参加其他单品直降活动，系统会拒绝添加，不会自行把它从其他活动移走。
写结果不明确时状态为 `unknown`，人工核对流程与新人礼金相同。

部署需要运营中心迁移 `0033_single_discount`。回退旧版应用前须先暂停普通降价新建和领取，
等待在途读写结束；数据库保留 `0033`，队列中未领取的普通降价任务不会被旧服务误领；
仅在没有普通降价排队、营销任务运行及未确认回执时才允许尝试迁移降级。

工作站在设备侧核对店铺身份、活动折扣、商品资格和平台预检，保留当前商品后只提交一次；
随后重新读取活动，核对原商品、折扣与新增商品。结果列出新增及本来已存在的商品。
商品若已参加互斥活动，系统会拒绝添加，不会自行把它从其他活动移走。
请求结果不明确时状态为 `unknown`，不得自动重复提交，同一活动的新写入会被阻止。
工作站离线且写入租约过期时，后台会独立将任务转为待核对；同一次尝试的迟到回执
仍可由服务端校验接收，不重新执行平台操作。

人工先确认原工作站任务已经结束、平台没有其他人同时编辑该活动，再到平台核对结果。
具有独立 `marketing.reconcile` 权限的操作员可调用
`POST /api/v1/marketing/runs/{runId}/acknowledge`，传入
`{"observedState":"applied","executionStopped":true}`（状态亦可为 `not_applied` 或 `other`）。
`executionStopped` 是操作员的确认，不代表系统能证明远程操作已停止。这只记录人工核对并释放
阻塞，状态为 `resolved`，不会把原未知结果改写为系统验证成功，也不会自动重试。

平台当前接口提交的是整个活动商品列表。工作站提交前会再次读取并比较活动，提交后再检查；
这不能与平台网页或其他系统的同时编辑形成原子锁。操作同一活动时应避免并发人工编辑；
若检查不一致则停止并人工核对。正文超过 4 MiB 时明确失败，不能丢弃原有商品凑大小。

部署需要运营中心 `0029_marketing_v2_queue`。回退旧版应用前须先暂停新人礼金新建和领取，
等待在途读写结束，并确认所有设备待补营销回执已经被兼容服务接收；无法确认离线设备时
保持兼容服务，不以删除回执代替确认。数据库保留 `0029`，队列中未领取的礼金不会被旧服务
误领；仅在没有礼金排队、营销任务运行及未确认回执时才允许尝试迁移降级，历史任务和备份必须保留。
