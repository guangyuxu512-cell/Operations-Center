# 智能店长找货源和单店对照

默认关闭。复用原候选权限、采集快照、设备队列、租约、回执幂等和工作站实例认证。管理员的单店试算独立运行。小批找货源只用智能店长，记录工作站任务、报价和账本。不会自行确认供应商、改价、移组或转库。本通道没有关联供应商、创建订单或修改商品的操作。

## 配置

运行前需按原有发版流程对生产数据库备份并验证可恢复。Alembic 0052 在 `ops_rpa_tasks` 增加可空结果列，扩展任务种类和排队状态，继续使用已有队列和唯一索引。两个已有直连和原生工作站开关必须都打开。仅在试验环境配置 `OPS_JIANCENT_SHADOW_TARGET` 为 `设备UUID/工作站本地店铺编号/抖店编号`。工作站使用同一个抖店编号声明能力。旧客户端不会领到新任务。

## 工作站直连小批

生产只启用 OPS_JIANCENT_PILOT，不能同时设置单店试算。复用本地队列，0052 为按设备查冷却与按店查轮换序号增加索引。配置是受限 JSON，对象有 batch、device（UUID），shops 数组的每项含 local、platform（已核对的工作站本地店铺及抖店编号），items 以最多 30 个候选 UUID 为键，值为该件的 version（采集 SHA256）与 skus（本次规格编号数组）。任何凭据都不在这里。

调用方需要 candidate.source、collection.read 和相应分组可见范围。以 `/api/v1/candidates/{candidate_id}/sourcing/jiancent/pilot` 为根路径。本节仅适用于运营中心与支持 page-v1 的工作站同时升级后。旧版回执可继续查询。新请求只分配给声明 `X-Jiancent-Results: page-v1` 的受管工作站，先升级接收端，再升级工作站，确认两端版本后才开放新请求。

1. AI 选图，对根路径 POST `{"operation":"search","skuId":"采集规格编号","imageUrl":"本次选择的采集图原地址","requestId":"新UUID"}`。只接受当前候选、当前采集版本内允许的 SKU 图、主图或详情图。工作站按授权店铺和商品池取数，一次只查这张图。
2. AI 已在账本领活时需 ledger.report，同时附带 `ledgerTaskId`（原子任务编号）和 `attemptId`（本次领取编号）。权限和租约按原规则校验。请求号对应一次读取，工作站任务号对应这次执行。同一轮商品共用一个账本编号。用同一请求号及原参数补取响应，换参数会返回冲突。待确认的同一查询不能换号重提。
3. GET `/{taskId}` 查询。核对商品、采集版本、规格、账本编号。账本如在补记，ledgerTaskId 暂时为空，回读原任务。done 仅表示本次读取结束。异常、验证、失效或超时先核实原任务。没有返回、未查到、字段缺失和真实零值分开处理。
4. AI 读取 receipt.offers[]。按平台返回页顺序保留候选、规格、价格、库存、代发支持及密文支持。缺失数值为 null。空结果不自动选图、不判无货源、不投递旧 1688 采集。是否继续由 AI 决定。旧 decision 入口只回读已存在的相同判定，历史 fallbackJobId 也仅供查询。
5. AI 明确选中货源规格后，向同一根路径 POST `{"operation":"preview","searchId":"原图搜taskId","offerId":"货源商品编号","skuId":"货源规格编号","requestId":"新UUID"}`。领取中的任务同样传原 ledgerTaskId 和 attemptId。本次报价固定数量 1，配送至广东省揭阳市榕城区 445202。unitFen、shippingFen、totalFen 均为分。priceChanged 表示代发价发生变化，须重新核实。
6. 搜索和试算只提供证据。AI 领取的账本任务由 AI 走原账本事件接口回报。普通业务可用原 AI 匹配草稿显式引用已核实的 quoteId。工作站不做选择、不改商品、不结案。抖店及服务授权由原店铺浏览器管理，接口及日志不传登录资料。

验收入口为 backend/tests/test_jiancent_pilot.py。回退时先停新请求，保留未收回执，确认无在途后关闭小批配置。旧版有自动切回采集的逻辑，回退期间不对外放行新请求。回退客户端后再回退接收端，不降库，不重放历史记录。

### 店铺限流

仅本店明确限流的图搜允许系统用同一张图在另一家已授权店铺再读一次。原店冷却 30 分钟。按原请求回读 receipt.nextTaskId 指向的下一次执行。报价用实际搜到结果的执行编号，仍绑定原报价店铺。同一请求只交接一次，AI 不另发请求。遇到通用限流、验证、超时或状态不明，禁止换号重试。各店依现有队列间隔 30 至 60 秒，店内按持久序号轮换商品编号。

## 管理员试算

在候选的 `/api/v1/candidates/{candidate_id}/sourcing/jiancent` 路由操作，复用现有管理员认证。

1. POST 提交 `{"operation":"search","skuId":"采集规格编号","requestId":"本次请求的UUID"}`。优先用规格图，缺图时只取前两张可用主图，排除视频。来源为候选已采集快照。
2. GET 上述路径加 `/{taskId}`。检查 `state` 与 `receipt`。done 表示收到了结果或租约到期，有 error 仍未获得有效报价。原顺序的 rank 从 1 开始，仅返回可以抖音密文代发且有库存的可识别规格。
3. 选择同一候选和采集版本下的规格后 POST `{"operation":"preview","searchId":"搜索taskId","offerId":"货源商品编号","skuId":"货源规格编号","requestId":"新UUID"}`。系统从原搜索取规格及基准价，不接受外部单价。仅支持数量 1、广东揭阳榕城 445202。金额为分，unitFen 加 shippingFen 必须与 totalFen 一致。priceChanged 表示报价与搜索单价不同。
4. 网络中断时原内容带相同 requestId 重发，返回同一任务。换内容需新编号。先核实失败原因再另行发起，试算超时不自动重开。正式任务优先。

## 验收和回退

运行 `python -m pytest backend/tests/test_jiancent.py backend/tests/test_jiancent_migration.py backend/tests/test_rpa_direct_queue.py`。部署时先升级接收端，再升级工作站，最后按需开放单店。回退时先停新试算请求，确认试算无在途和待交回执后关闭两端试算配置。保留已登记任务和结果，旧版回退不降库。有试算数据时迁移拒绝删除结果列。无需变更原 1688 流程。
