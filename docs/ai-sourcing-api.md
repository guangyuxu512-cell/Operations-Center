# AI 找货源接口

使用运营中心现有 Base 和 Token。AI Token 需要 `candidate.read`、`candidate.source`、`collection.read`，并覆盖候选商品所在分组。1688 账号 Worker 使用独立的 `sourcing.worker` Token；账号、Cookie 和浏览器资料只留在执行电脑。

## 1. 读取运营中心采集商品

`GET /api/v1/candidates/{candidateId}/capture`

取 `product.mainImages`、`product.skus` 和各 SKU 的图片、规格。`captureVersion` 从图搜或详情任务的响应中获取，写回草稿时使用该版本。`priceSource: preset` 的价格是采集默认值，不是货源价。没有采集结果或 SKU 标识不完整时先处理采集问题。

## 2. 图搜与货源详情

`POST /api/v1/candidates/{candidateId}/sourcing/jobs`

```json
{"operation":"search"}
```

使用返回的 `jobId` 轮询 `GET /api/v1/candidates/{candidateId}/sourcing/jobs/{jobId}`。`state` 为 `success` 时读取 `result.offers`，最多十个；`failed` 时查看 `errorCode`。不要把失败或空结果当作找到同款。

由 AI 实际读取原商品和候选货源的图片内容，结合标题判断候选；不能只比较图片 URL。需要详情时对搜索结果中的 `offerId` 发起：

```json
{"operation":"detail","offerId":"123456789"}
```

也可以用 `offerUrl` 提供标准 1688 详情链接，无需先图搜。查询参数会被忽略；写入草稿时使用不带查询参数的标准链接。

以相同方式轮询。详情返回 `imageUrls`、`skus[].skuId`、`spec`、`imageUrl`、`stock`、`unitPrice`。仅 `priceSource: dropship_selector` 时，非空 `unitPrice` 才是从代发规格接口读取的价格；运费单独核实。未知图片、库存或价格不要猜测。

## 3. AI 逐个 SKU 判断并填写价格

`PUT /api/v1/candidates/{candidateId}/sourcing/ai-draft`

```json
{
  "captureVersion": "<采集版本>",
  "offerUrl": "https://detail.1688.com/offer/123456789.html",
  "skus": [{
    "skuId": "<运营中心采集的 SKU ID>",
    "status": "matched",
    "supplierSkuId": "<1688 详情中的 SKU ID>",
    "supplierSpec": "<1688 详情中的规格原文>",
    "unitPrice": "8.50",
    "shipping": null,
    "salePrice": "20.00",
    "reason": "图片与规格一致"
  }]
}
```

以上金额仅为接口示例。必须列出采集商品的全部 SKU；无法确认的 SKU 用 `uncertain` 或 `not_found`，不填写货源 SKU 和销售价。`unitPrice` 必须与刚读取的代发 SKU 价格一致；`salePrice` 由 AI 根据用户指定规则计算并填写，接口不预设加价。`shipping: null` 表示未知，不等于包邮。可通过 `GET .../sourcing/ai-draft` 读取结果。

## 4. 转入商品库

所有 SKU 已匹配且 AI 已填写价格时，草稿返回 `ready: true`。调用：

`POST /api/v1/candidates/{candidateId}/sourcing/transfer`

```json
{"groupId":"<商品库目标分组 UUID>"}
```

无需分组时可传 `null`。完成后返回 `productId`；重复提交相同结果会复用同一商品。若采集数据或匹配结果已变化、商品库已有其他同源商品、资料不完整或授权不可用，接口返回错误，不覆盖商品。商品库接收采集到的标题、图片、SKU、AI 填写的价格及货源链接和对应关系；采集端没有提供的类目 ID、平台属性等字段不能凭空补造。
