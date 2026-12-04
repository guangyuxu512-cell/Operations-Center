# 抖店营销接口（开发中）

此文档描述待验收的接口，不代表已发布。抖店营销技能支持已有的单一折扣满减活动和
指定商品的新人礼金活动；不创建活动，单品直降尚未接入。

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
