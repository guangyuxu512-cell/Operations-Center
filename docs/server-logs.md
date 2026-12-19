# 运营中心的经营汇总日志

默认关闭。原接口与业务上报可独立工作。复用 AIdashboard 的 backend/app/siyu_log_agent.py v1。只读挂载已验收版本。该文件在本次验收时按 Git 原始字节计算的 SHA-256 为 `6f0bcef1a44ba43933e75b403d179cbec80a64c4231293ff8fc3a5a9c0239f58`，版本变化时重新验证。

1. 先完成经营汇总日志迁移和接收端验收。单独创建仅可写 `POST /api/v1/reporting/logs` 的专用凭据并且只绑定 `operations-center`。禁止复用管理凭据。
2. 在原部署组合追加 `deploy/production/compose.server-logs.yaml`。SIYU_LOG_VERSION 填当前软件提交，SIYU_LOG_ORIGIN 填可信汇总 HTTPS 根地址，不含路径、账号或参数。SIYU_LOG_AGENT_FILE 和 SIYU_LOG_KEY_FILE 分别指定主机上的模块与凭据文件。两者只读。SIYU_LOG_HOST_DIR 是本地持久目录，独立授权服务用户写入，不能与别的服务共享。上线前检查文件类型、权限、摘要和模块导入。
3. 无在途任务时再启用 SIYU_LOG_ENABLED=1 并按现有流程切换。到经营汇总的系统日志按来源回读启动记录和真实请求，不生成测试业务。候选移组日志记录原分组、目标组和实际关联的账本行，未关联的操作不猜测任务号。
4. 出现问题先关 SIYU_LOG_ENABLED 并重启服务，保留独立暂存目录，不重放业务。模块或日志存储异常不作为业务失败重试。网络恢复后自动补送日志，HTTP 409 或 422 需查看隔离记录。每个服务暂存最多 10,000 条。日志按固定字段上报，不携带原始报文和密钥。

完整契约和回退见 AIdashboard 的 docs/engineering/server-logs-v1.md。
