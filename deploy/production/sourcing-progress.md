# 1688 分组进度

管理员使用现有 GET `/api/v1/sourcing/worker/overview`。原 `items` 继续提供设备和账号数据。新增的 `progress` 以 `observedAt` 标注服务器读取时间，`groups` 按运营中心分组 ID 返回，不传商品 ID、图片或账号信息。原管理员权限与客户端领取接口不变。

- `guestSearch`、`guestDetail` 只取当前游客批次，只按可关联的候选 ID 汇总。45 秒无新记录、文件缺失或错误时不显示运行中。未配置时 `guestState` 为空。
- `loginDetail` 包括北京时间今日处理且有客户端领取记录的详情任务及尚未结束的详情任务。无领取记录的导入结果不计入。租约过期、采集版本不一致、超过 90 秒无新进度时不显示正在执行。待账号恢复与账号限额分开。
- 各段 `total` 为任务数，`done` 包括已处理失败项，`failed` 单列。各段分母不能相加为商品数量。
- 客户端心跳可选 `accounts[].detailWait`，仅采信有效空闲账号报告的 quota 或 cooldown 及未来一小时内的 `until` 秒级时间。旧客户端沿用原字段。等待不会延长登录状态的核验时间。
- 部署只读使用 `compose.sourcing-progress.yaml`，令 `OPERATIONS_GUEST_PROGRESS_DIR` 指向游客服务专用 `data/progress` 目录，目录内仅限进度文件。原生产配置及采集图片挂载保持。回滚时撤下该覆盖文件并恢复原镜像，无数据库迁移。
