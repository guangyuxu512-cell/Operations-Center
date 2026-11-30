# AI 店铺商品接口

运营中心 Base：`https://center.mysiyuai.top/operations/api/v1`。使用运营中心独立 Token，HTTP 请求头为 `Authorization: Bearer <运营中心Token>`。不要发送或请求店铺 Cookie、Session。

需授予 `store_product.read`（读取）、`store_product.sync`（发起同步）和按需的 `store_product.group`（管理自建分组）。限定在候选池分组的 Token 不自动获得店铺商品范围；需要独立的非候选分组限定 Token。旧 Token 的权限不会自动扩张。

## 读取店铺与同步

1. `GET /store-product-shops`：返回 `shops`，每项含 `deviceId`、`deviceName`、`localShopId`、`platformShopId`、`shopName`、`available` 和不可用原因。店铺来自 RPA 的本机映射，抖店商品读取不要求罗盘会话有效。启用直连后，仅支持具备对应技能、执行端版本不低于 0.5.28 的在线设备。
2. 选一项 `available=true` 的店铺，`POST /store-product-syncs`：

   ```json
   {"deviceId":"<设备UUID>","localShopId":"<本机店铺ID>","platformShopId":"<平台店铺ID>","requestKey":"<本次请求UUID>"}
   ```

   返回 202 和 `syncId`。因网络不确定而重试时复用同一个 `requestKey`；同店已有同步时复用运行中的任务。一次同步读取上架、仓库和草稿，不修改抖店商品。
3. `GET /store-product-syncs/{syncId}` 查询 `state`：`queued`、`running`、`succeeded`、`failed`。失败时查看 `errorCode`；网络失败不视为会话失效。`GET /store-product-syncs?platformShopId=<店铺ID>` 可查询最近一次同步。
4. 同步完整成功才切换为新快照；失败时仍返回上一次完整快照。平台结果在同步期间变化导致分页无法一致时，任务会失败，重新同步即可。Worker 0.5.21 且商品管理技能 1.1.0 及以上每页读取 100 条并回传商品业务字段；旧版本仍以每页 20 条运行，不会因更新而中断。

## 商品与分组

- `GET /store-products?platformShopId=<店铺ID>&state=warehouse&offset=0&limit=20`。`state` 可省略（全部），也可传 `on_sale`、`warehouse`、`offline`、`forbidden`、`draft`；`warehouse` 合并已下架和已封禁。`groupId` 可选。`limit` 最大 200。
- 每个商品包含 `productId`、`name`、`imageUrl`、`productUrl`、`state`、`groupId`、`groupName`、`fetchedAt`、`platformData` 和 `platformDataFetchedAt`。`platformData` 是本次平台商品列表返回的业务字段，可能包括 SKU、价格、库存和销量；字段和值以平台实际返回为准，不代表已读取其他商品详情接口。身份凭据字段不会返回。`platformData` 为 `null` 表示尚未取得；旧 Worker 同步时会保留之前取得的业务数据，并通过 `platformDataFetchedAt` 标明其时间。`includeData=false` 可只读取列表基础字段。`productUrl` 是平台实际返回且通过校验的链接；未提供或不符合校验时为 `null`，不要猜造。商品可能同时存在上架和草稿两个状态。
- `qualityScore` 是平台列表实际返回的 `platformData.quality_score`，无值时为 `null`，包括 `includeData=false` 在内均可读取。
- `publishTime` 是平台列表实际返回的 `platformData.publish_time`，Unix 秒；无值或为 0 时为 `null`，包括 `includeData=false` 在内均可读取。它表示平台提供的上架/发布时间，不保证是商品首次上架时间。历史快照没有业务字段时，需用支持完整数据的 Worker 重新同步后才有值。
- `GET /store-product-groups` 查看自建分组；`POST /store-product-groups`、`PATCH /store-product-groups/{groupId}` 使用 `{"name":"厨房"}`；空分组可用 `DELETE /store-product-groups/{groupId}` 删除。
- `PATCH /store-products/{platformShopId}/{productId}/group` 使用 `{"groupId":"<分组UUID>"}` 移动，传 `null` 清除分组。自建分组与平台状态独立，刷新状态不会覆盖分组。该操作只修改运营中心分组。
- 批量分组：`PATCH /store-products/group`，例如 `{"platformShopId":"123","productIds":["1001","1002"],"groupId":"<分组UUID>"}`；`groupId` 为 `null` 时移出分组，返回 `{"updated":2}`。每次最多 1000 个商品 ID，重复 ID 去重；只允许同一店铺中已读取的商品，任何 ID 不存在时整批不写入。相同商品的上架、下架和草稿状态共用该店铺的一个自建分组。需要 `store_product.group` 权限。

`productId` 和大于 JavaScript 安全整数范围的原始整数按字符串返回，避免精度丢失。运营中心的 `limit` 最大 200 是读取已保存快照的分页限制，与 Worker 请求平台时的分页大小不同。罗盘选品、商品库和采购货源仍由各自原有接口负责。
