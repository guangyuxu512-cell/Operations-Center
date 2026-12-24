# 智能店长找货源和单店对照

默认关闭。复用原候选权限、采集快照、设备队列、租约、回执幂等和工作站实例认证。管理员的单店试算独立运行。小批找货源只用智能店长，记录工作站任务、报价和账本。不会自行确认供应商、改价、移组或转库。本通道没有关联供应商、创建订单或修改商品的操作。

## 配置

运行前需按原有发版流程对生产数据库备份并验证可恢复。Alembic 0052 在 `ops_rpa_tasks` 增加可空结果列，扩展任务种类和排队状态，继续使用已有队列和唯一索引。两个已有直连和原生工作站开关必须都打开。仅在试验环境配置 `OPS_JIANCENT_SHADOW_TARGET` 为 `设备UUID/工作站本地店铺编号/抖店编号`。工作站使用同一个抖店编号声明能力。旧客户端不会领到新任务。

## 工作站直连小批

生产只启用 OPS_JIANCENT_PILOT，不能同时设置单店试算。复用本地队列，0052 为按设备查冷却与按店查轮换序号增加索引。配置是受限 JSON，对象有 batch、device（UUID），shops 数组的每项含 local、platform（已核对的工作站本地店铺及抖店编号），items 以最多 30 个候选 UUID 为键，值为该件的 version（采集 SHA256）与 skus（本次规格编号数组）。任何凭据都不在这里。

调用方需要原候选权限 candidate.source、collection.read 和相应分组可见范围。以 /api/v1/candidates/{candidate_id}/sourcing/jiancent/pilot 为根路径。

1. POST 根路径，参数同下方搜索。小批按批次、候选、规格防重，重复提交返回原任务。若有未关闭的其他轮次，先核对原业务。GET /{taskId} 查本次进度。
2. 工作站只在原业务空闲时处理。每店分开限速，搜索序号在领取时分配，工作站对当时本店商品编号去重排序后依序选取。仅明确单店受限或不可用时，搜索允许换另一家已授权店一次。验证或整体限流暂停 30 分钟。结果不明只查询原任务，不另发。
3. AI 查看搜索结果中可代发的商品图及规格，先判同款再逐规格核。POST /{taskId}/decision 传 requestId（新 UUID）、match、sameProduct、sameSpec。三者都为 true 时传 basis=image_and_spec、offerId、skuId。拒绝匹配时 basis 选 appearance_differs、spec_differs 或 insufficient，不传货源编号。价格不作为判同款的依据。
4. 读取 receipt.nextTaskId 跟踪本店报价或下一张图。依次用 SKU 图、第一张主图、第二张主图，排除重复图和详情图。有候选时可直接读取 receipt.offers 中的商品和规格，等待调用方自行判定。
5. 最后一张可用图片返回空结果或调用方明确拒绝匹配时，原回执增加 receipt.imagesExhausted=true，账本标为待核实。此时停止派单，不自动转 1688，也不判定无货源。已有回执中的 fallbackJobId 仅用于查询历史。
6. 价格变化、授权异常和未知结果需复核。单件预览的地址范围同下方。所有核准规格均得到报价才完成这一轮报价。原 AI 草稿可显式带 quoteId，后台复核规格、版本、数量、单价和运费。仅查询报价不会覆盖已有匹配。

验收入口为 backend/tests/test_jiancent_pilot.py。回退时停止入口，确认在途回执都已妥善处理，撤销批次配置，先回退客户端再回退接收端；保留数据库和回执。检查未处理请求，禁止重复投递。

## 管理员试算

在候选的 `/api/v1/candidates/{candidate_id}/sourcing/jiancent` 路由操作，复用现有管理员认证。

1. POST 提交 `{"operation":"search","skuId":"采集规格编号","requestId":"本次请求的UUID"}`。优先用规格图，缺图时只取前两张可用主图，排除视频。来源为候选已采集快照。
2. GET 上述路径加 `/{taskId}`。检查 `state` 与 `receipt`。done 表示收到了结果或租约到期，有 error 仍未获得有效报价。原顺序的 rank 从 1 开始，仅返回可以抖音密文代发且有库存的可识别规格。
3. 选择同一候选和采集版本下的规格后 POST `{"operation":"preview","searchId":"搜索taskId","offerId":"货源商品编号","skuId":"货源规格编号","requestId":"新UUID"}`。系统从原搜索取规格及基准价，不接受外部单价。仅支持数量 1、广东揭阳榕城 445202。金额为分，unitFen 加 shippingFen 必须与 totalFen 一致。priceChanged 表示报价与搜索单价不同。
4. 网络中断时原内容带相同 requestId 重发，返回同一任务。换内容需新编号。先核实失败原因再另行发起，试算超时不自动重开。正式任务优先。

## 验收和回退

运行 `python -m pytest backend/tests/test_jiancent.py backend/tests/test_jiancent_migration.py backend/tests/test_rpa_direct_queue.py`。部署时先升级接收端，再升级工作站，最后按需开放单店。回退时先停新试算请求，确认试算无在途和待交回执后关闭两端试算配置。保留已登记任务和结果，旧版回退不降库。有试算数据时迁移拒绝删除结果列。无需变更原 1688 流程。
