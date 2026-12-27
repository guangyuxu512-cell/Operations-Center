# 运营中心

1688 采集程序使用既有 `sourcing.worker` Token 通过 `PUT /api/v1/sourcing/worker/presence` 上报本机账号别名、会话状态、工作状态和验证时间。状态不包含账号密码或 Session；超过 90 秒未上报显示离线，上次会话结果保留。跨设备状态读取由管理员使用 `GET /api/v1/sourcing/worker/overview`，不与抖店设备绑定。

`GET /api/v1/sourcing/worker/releases/manifest` 和 `/blobs/{sha256}` 使用同一独立 Worker Token 分发预先签名的 1688 更新包。服务只读取状态目录 `sourcing-releases/` 内的签名清单和内容寻址包，不持有签名私钥。

AI 找货源调用方式见 [AI 找货源接口](docs/ai-sourcing-api.md)。新采集的商品和 SKU 从运营中心读取；AI 选择货源并填价后，才调用转入商品库接口。

店铺商品管理及自建分组调用方式见 [AI 店铺商品接口](docs/ai-store-products-api.md)。店铺商品使用 RPA 本机店铺会话只读获取，不上传 Session。

独立的选品与运营业务服务。启用直连后，任务由运营中心管理并由 RPA 后台直接领取、回传；中控提供设备、店铺状态及设备身份校验。参见 [直连执行契约](docs/direct-rpa-execution.md)。

采集窗口列表 `/api/v1/collection/windows` 的 `hasActiveTask` 标示该窗口是否仍有未完成的采集任务；心跳过期时该字段仍保留，供守护程序判断是否可以恢复对应比特窗口。

采集插件 0.4.6 起在原有同步请求头上报实际加载版本 X-Collector-Version。更新时仅空闲窗口暂停领单并携带 X-Collector-Update。全范围只读窗口列表对在线窗口返回 extensionVersion，只有暂停、没有在途任务和本次回执时才回显 updateTicket。旧插件、过期心跳或不合法的字段不参与更新确认，采集回执格式不变。0042_collector_version 为现有窗口表增加可空观察字段。上线时先备份并恢复验证，先迁移再升级服务，回退保留新增列。

## 当前进度

- 候选池和分组可保存，列表显示商品所属分组；商品可直接存入或移入「待采集」，货源可在任意阶段确认。
- 候选池支持单条或批量删除；采集未完成或结果待确认的候选不可删除，删除不会操作商品库。
- 策略支持保存、编辑、启停和手动发起选品。先选择 Worker 映射的店铺，类目和榜单使用该店铺的本机会话；商品补充信息仍可分配给其他可用店铺。旧策略保留，未指定店铺的策略需先编辑选择店铺才能发起新任务；已在途任务按原规则完成。
- 各分组的候选商品均可显式提交采集插件，采集插件按其现有配置接入商品库；保存候选或货源不会自动采集，该对接默认关闭。
- 策略定时可由运营中心执行，默认关闭；切换时核对旧计划和在途任务，不会自动恢复停用计划。
- 独立 Token 接口支持权限、分组范围、撤销及授权查看可恢复的 Token。统一 Token 管理前端尚未接入。
- 不连接生产环境，不迁移旧记录，不修改中控的旧选品功能。

## 本地开发

需要 Python 3.12、Node.js 24 和 pnpm（版本见 `package.json`）。依次安装：

```powershell
python -m pip install -e 'backend[test]'
pnpm install --frozen-lockfile
```

启动后端前，在当前进程安全设置 `OPS_ADMIN_TOKEN`（至少 32 字节）、`OPS_TOKEN_RECOVERY_KEY`（至少 32 字节）以及 `OPS_LOCAL_INIT_SCHEMA=1`。开发数据默认存放在项目的 `.runtime`；也可用 `OPS_STATE_DIR` 和 `OPS_DATABASE_URL` 指定独立位置。不要使用生产凭据作为本地测试数据。

生产使用独立数据库和受保护的环境文件，先用迁移账号执行 Alembic，再以受限应用账号运行 `deploy/production/compose.yaml`。服务仅监听本机 18521；前端发布到现有域名的 `/operations/`，具体路由由中控反向代理提供。应用的直连和本地定时配置默认关闭；生产 Compose 显式启用它们并关闭中控选品定时代理，因此必须先确认 RPA 版本和迁移，再部署生产 Compose。

```powershell
cd backend
python -m uvicorn app.main:app --host 127.0.0.1 --port 8115
```

另开终端在项目根目录执行 `pnpm dev`，前端使用 `http://127.0.0.1:5195/`。API 通过同源 `/api/v1` 调用。

正式环境应使用独立数据库、持久化状态目录和受保护配置，通过 Alembic 显式执行迁移。Token 恢复密钥必须妥善保存；丢失后无法查看原有可恢复 Token。

## 候选商品与采集

- `GET /api/v1/candidates` 可用 `rankingDate=YYYY-MM-DD` 按实际榜单日期范围（含起止日）筛选，并继续使用 `groupId`、`offset`、`limit`；没有可确认榜单日期的记录不匹配日期筛选。不传日期时返回全部。原有入池日期参数 `selectedDate` 和 `today=true` 保持兼容，可与 `rankingDate` 同时使用。
- AI 可通过 `GET /api/v1/groups` 查询「待采集」分组 ID，然后用 `POST /api/v1/candidates` 指定 `productId`、`groupId` 和可选 `categoryPath` 直接保存；货源状态初始为 `pending`。
- 从选品结果加入候选时，可在创建请求中传 `selectionRunId`；服务核对商品属于该次结果并保存该次品牌、筛选价格、周期与实际日期。此操作需要 `candidate.write` 和 `selection.read` 权限。已有候选可用 `PATCH /api/v1/candidates/{candidateId}/selection` 指定 `selectionRunId`。未显式关联的历史候选仅在存在唯一先前榜单记录时显示“历史匹配”，有歧义则不猜测。
- 已有商品可用 `PATCH /api/v1/candidates/{candidateId}/group` 移动分组；货源状态通过 `PATCH /api/v1/candidates/{candidateId}/source` 独立维护，不会因为移动分组自动确认。
- 只有显式调用 `POST /api/v1/candidates/{candidateId}/collection` 才提交采集，允许在找货源等任意已授权分组中提交，需要 `collection.submit` 权限；保存或移动商品不会自动采集或确认货源。重复提交复用原任务，不移动商品分组。
- 启用 `OPS_NATIVE_COLLECTOR_ENABLED=1` 后，新任务直接由运营中心分配给插件窗口，商品标题、SKU、主图及详情图保存在运营中心。`GET /api/v1/candidates/{candidateId}/capture`（`collection.read`）读取采集资料；`GET /api/v1/collection/windows`（全部候选分组范围）读取窗口状态。`groupId` 如有指定，必须是候选商品当前所在的**运营中心分组**。
- 插件读取到商品参数表时，可在 `capture.attributes` 中回传如 `[{"propertyId":"3127","name":"材质","values":["塑料"]}]`。平台没提供属性 ID 时可省略 `propertyId` 或传 `null`，仍保留名称和值。没取得参数表时省略 `attributes`，确认表为空时传 `[]`。采集资料和货源商品接口均在 `product.attributes` 返回已保存的属性；存在同一商品的选品类目记录时，`product.sourceCategory` 返回来源、叶子类目 ID 和可核实的类目路径。
- 每个浏览器配置使用独立运营中心 Token。窗口使用 `collection.worker` 权限进行心跳、领取和回传；为兼容已经签发的 Token，也接受同时具有 `collection.submit` 和 `collection.read` 权限的非管理 Token。一个 Token 绑定一个窗口；已领取的任务不会因窗口离线自动改派。
- 插件更新后本地标识发生变化时，同一窗口的独立 Token 可在旧实例不再在线后自动恢复连接；运营中心对外的窗口 ID、历史任务和回执保持不变。旧实例仍在线时不会抢占；未完成任务必须凭本窗口保存的原任务编号接回或回传结果，无法核对归属时不会自动重采。不要在不同窗口共用同一 Token。
- 同一候选的普通提交复用原任务。明确传入 `{"retry":true}` 可重试失败、跳过的任务，也可[补采缺失的标题或主图](docs/ai-operations-workflow.md#补采缺失的抖音标题或主图)。历史回执按任务 ID 去重。SKU 缺图保持为空，价格与库存按预设 10 元、999 记录并标记来源。
- 已存在的旧中转任务与商品库关联保持原样，不会自动迁移或删除。未启用原生采集时，原有中转模式继续使用其既有商品库分组语义。

### 原生采集的图片处理

服务已配置持久存储并开启图片处理时，插件仍按原协议回传 HTTPS 源地址。运营中心保存原始回执，再异步处理主图、详情图及 SKU 和规格图。全部图片确认有效、每张小于 1,000,000 字节后，采集任务才标记已保存，图片链接按原位置更新。压缩保留透明信息，缩放保持比例。原图短边达到 600 像素时，压缩结果保持至少 600 像素。

处理中可通过原采集状态接口查看。遇到存储中断时保留处理进度并等待恢复。图片确定失败时，通过状态接口查看错误，调用原来的采集提交接口传入 `{"retry":true}`，运营中心使用同一任务的原始资料和已处理图片续跑。经营总览按商品去重累计成功保存，之前的失败可以从历史汇报查到。

生产部署见 [采集图片存储与验收](deploy/production/capture-images.md)。

## 货源链接与 SKU 对应

- 货源匹配只保存候选商品的货源链接、规格对应及价格记录；商品和 SKU 仍由商品库管理。支持 `pinduoduo`、`1688`、`other`，链接可先保存，不自动读取货源平台，也不自动采集或选用。
- `GET /api/v1/candidates/{candidateId}/sourcing` 读取货源、对应关系和历史货源记录，需要 `candidate.read`；`GET /api/v1/candidates/{candidateId}/sourcing/product` 只读关联商品和 SKU，还需要 `collection.read`。分组权限沿用候选商品范围。商品库未连接时仍可保存链接；SKU 对应及选用需先确认 SKU 确属该商品。
- 添加链接：`POST /api/v1/candidates/{candidateId}/sourcing/offers`，例如 `{"platform":"pinduoduo","url":"https://example.com/item","title":"备选货源"}`，需要 `candidate.source`。`PUT` 或 `DELETE /sourcing/offers/{offerId}` 可编辑或删除；已有对应关系时不能把链接改成另一个商品。旧的 `source` 接口和记录保留。
- 添加 SKU 对应：`POST /api/v1/candidates/{candidateId}/sourcing/offers/{offerId}/matches`，例如 `{"libraryProductId":"<商品库ID>","skuId":"<原商品SKU ID>","sourceSpec":"白色单只","unitPrice":"4.00","quantity":2,"shipping":null}`。价格、运费均可为 null；数量表示一份原商品 SKU 需要多少份该货源规格。接口返回精确的 `goodsCost`；运费未知时 `totalCost` 为 null。`PUT /sourcing/matches/{matchId}` 可更新规格、价格和数量。
- 用 `PATCH /sourcing/matches/{matchId}/selection` 和 `{"selected":true}` 显式选用；同一商品 SKU 同时只选用一条，其余仍为备选。设为 false 可取消。`DELETE /sourcing/matches/{matchId}` 删除对应关系。匹配、选用和删除不会修改商品库，也不会提交采集。原商品或 SKU 发生变化时需重新核实，不自动沿用。
- 商品库连接使用 `OPS_PRODUCT_LIBRARY_ORIGIN`（默认 `https://pdc.mysiyuai.top`）和仅供服务读取的 `OPS_PRODUCT_LIBRARY_TOKEN_FILE`；默认凭据文件在状态目录下的 `product-library-read.token`。使用仅有 `product.read` 的独立 Token，不能放进代码、客户端或日志。

## 检查

```powershell
python -m pytest backend/tests -q
pnpm test:frontend
pnpm build
```
# 选品店铺会话

选品只选择 Worker 上报已验证罗盘会话的本机店铺；该标记不代表对所有类目都有权限。策略开工时按接单设备和本机店铺核对最近 24 小时内的真实类目回执，缺失或过期自动补查，通过完整路径校验后再取榜单，不自动请求基础信息。AI 可通过 [类目查询与计划核对](docs/ai-operations-workflow.md) 自行选店。`firstListedOnly` 只过滤榜单中的首次上榜商品。

AI 可以选择长期策略或临时运行：

- 临时选品：`POST /api/v1/selection-runs`，例如 `{"conditions":{"platformShopId":"<店铺ID>","industryId":"7","categoryIds":["<类目ID>"],"period":"7d","rankFrom":1,"rankTo":200},"submissionKey":"<唯一UUID>"}`。`submissionKey` 可省略；提供后可用同一标识安全重试。返回 `runId`，不会新建策略，运行记录显示为“临时选品”。
- 长期使用：`POST /api/v1/strategies` 创建并保存策略，通过 `POST /api/v1/strategies/{strategyId}/runs` 立即运行，也可以使用现有定时接口。
- 两种方式均通过 `GET /api/v1/selection-runs/{runId}` 读取结果，榜单项的 `basicState` 初始为 `not_requested`；需要基础信息时使用下述接口。两种运行都使用所选店铺的类目和榜单权限。

两种立即运行请求的 JSON 顶层都可以传可选 `endDate`（`YYYY-MM-DD`），仅影响本次运行。例如临时运行可传 `{"conditions":{"platformShopId":"<店铺ID>","industryId":"7","categoryIds":["<类目ID>"],"period":"7d"},"endDate":"2026-11-03"}`，查询 10 月 28 日至 11 月 3 日。`1d`、`7d`、`30d` 可指定截止日期；实时榜不接受该参数，也不接受未来日期。指定日期后不自动改查其他日期，平台拒绝时保留错误；不传时继续使用原有日期及回退规则。结果的 `actualDateRange` 为实际获取的日期范围。长期策略和定时规则不保存本次截止日期。

罗盘执行设备可通过 `OPS_COMPASS_DEVICE_ID` 指定工作站的设备 UUID，需启用原生工作站。配置后类目、榜单和基础信息只发给该工作站，其他业务保留原设备范围。设备离线时不改派到其他设备。未配置时沿用原设备范围。

定时选品先核原店。仅在有效类目树确认行业或完整路径不匹配，且本次尚未请求榜单时，从能看到完整路径的可用店中优先选择当前排队和执行计划较少的店，同负载按可用时间排序。没有新鲜类目时按需共用刷新请求。平台拒绝、身份异常不作为类目不匹配的证据。换店仅更新本轮运行，类目快照保留原店、原因和来源查询编号，策略、分组、定时执行编号与按商品去重规则保持不变。手动指定店铺的立即运行不自动换店。

基础信息由人工或 AI 显式提交：

1. `POST /api/v1/selection-basic`，例如 `{"productIds":["123","456"],"runId":"<选品运行ID>","requestKey":"<唯一UUID>"}`。`runId` 可省略；提供时结果会回填该运行，商品必须属于该运行。`requestKey` 可省略；提供后可用同一标识安全重试提交。
2. 使用返回的 `basicRequestId` 查询 `GET /api/v1/selection-basic/{basicRequestId}`。每项包含 `productId`、`basicState`、`basicData`、`errorCode` 和 `cached`；成功的 `basicData` 保留平台的 `first_on_shelf_time` 与 `bad_comment_rate.value.value/unit` 原始值。未请求的榜单项 `basicState` 为 `not_requested`，`basicData` 为 `null`。
3. 可选 `platformShopId` 限定一家店；不传则在可用店铺间分散。每台设备最多 5 个在途，单店串行，默认在上一请求结束至少 30 秒后再次分配该店。明确会话失效或本机会话不可用时，本次运行跳过该店并对商品最多改派 3 次。

每台设备最多同时处理 5 家店的选品请求，同一家店串行；同店不同选品任务间隔随机 30～60 秒，同一次榜单翻页随机 3～6 秒。选中的店铺决定类目和榜单权限，基础信息仍可按已有规则分散到其他可用店铺。真实耗时取决于平台响应和可用店铺数量。

成功结果默认缓存 900 秒，可使用 `OPS_COMPASS_BASIC_CACHE_SECONDS` 调整，设为 0 可关闭。缓存不延长原始获取时间；限定店铺时只复用来自该店的结果。相同商品正在获取时不会重复派发。

当基础信息返回 600002 且平台明确提示“无权限”时，当前商品改派其他店铺；本次运行内同一店铺不再请求该商品所属类目，其他类目不受影响，下次运行会重新尝试。榜单未返回类目 ID 时只对该商品跳过。若以后取得可复核的其他权限业务码，可通过 `OPS_COMPASS_BASIC_PERMISSION_CODES` 指定这些确证值（逗号分隔）。默认不配置额外业务码，错误码及结果结构保持不变。

对于没有明确权限说明的基础信息 600002，只对当前商品尝试其他店铺，仍受最多三次改派限制；不据此认定该店铺或类目无权限，也不扩大到其他业务拒绝码。已完成失败的请求不会自动重跑。


选品策略可在策略列表删除。API 为 `DELETE /api/v1/strategies/{strategyId}`，沿用 `strategy.write` 与目标分组权限。
删除后停止本地定时、释放同名和目标分组占用，已提交的运行与结果仍可在获取记录查看。旧中控定时入口也无法为已删除策略创建新运行。
