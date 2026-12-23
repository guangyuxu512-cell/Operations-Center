# 智能店长单店对照试算

开发分支，默认关闭。复用原候选权限、采集快照、设备队列、租约、回执幂等和工作站实例认证。无新增页面，原找货源、补价、移组、账本和转库不写入。本通道没有关联供应商、创建订单或修改商品的操作。

## 配置

运行前需按原有发版流程对生产数据库备份并验证可恢复。Alembic 0052 在 `ops_rpa_tasks` 增加可空结果列，扩展任务种类和排队状态，继续使用已有队列和唯一索引。两个已有直连和原生工作站开关必须都打开。仅在试验环境配置 `OPS_JIANCENT_SHADOW_TARGET` 为 `设备UUID/工作站本地店铺编号/抖店编号`。工作站使用同一个抖店编号声明能力。旧客户端不会领到新任务。

## 管理员试算

在候选的 `/api/v1/candidates/{candidate_id}/sourcing/jiancent` 路由操作，复用现有管理员认证。

1. POST 提交 `{"operation":"search","skuId":"采集规格编号","requestId":"本次请求的UUID"}`。优先用规格图，缺图时只取前两张可用主图，排除视频。来源为候选已采集快照。
2. GET 上述路径加 `/{taskId}`。检查 `state` 与 `receipt`。done 表示收到了结果或租约到期，有 error 仍未获得有效报价。原顺序的 rank 从 1 开始，仅返回可以抖音密文代发且有库存的可识别规格。
3. 选择同一候选和采集版本下的规格后 POST `{"operation":"preview","searchId":"搜索taskId","offerId":"货源商品编号","skuId":"货源规格编号","requestId":"新UUID"}`。系统从原搜索取规格及基准价，不接受外部单价。仅支持数量 1、广东揭阳榕城 445202。金额为分，unitFen 加 shippingFen 必须与 totalFen 一致。priceChanged 表示报价与搜索单价不同。
4. 网络中断时原内容带相同 requestId 重发，返回同一任务。换内容需新编号。先核实失败原因再另行发起，试算超时不自动重开。正式任务优先。

## 验收和回退

运行 `python -m pytest backend/tests/test_jiancent.py backend/tests/test_jiancent_migration.py backend/tests/test_rpa_direct_queue.py`。部署时先升级接收端，再升级工作站，最后按需开放单店。回退时先停新试算请求，确认试算无在途和待交回执后关闭两端试算配置。保留已登记任务和结果，旧版回退不降库。有试算数据时迁移拒绝删除结果列。无需变更原 1688 流程。
