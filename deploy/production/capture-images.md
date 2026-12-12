# 采集图片存储与验收

原生采集图片使用运营中心专用的持久存储目录。宿主机将该目录挂载到运营中心独有的本地父目录下的 `nas`。容器只绑定这个父目录，使用 `rslave` 接收后续挂载，底层暂不可用时仍能启动并处理其它接口。部署前核对父目录所在挂载为 `shared`，并在实际挂载确认后，以运营中心容器用户验证写入。

1. 在为运营中心授权的 NAS 目录写入 `.operations-capture-images-v1`，内容为 `operations-capture-images-v1` 及换行。宿主机的空挂载点只保留目录。
2. 在生产运营中心目录准备 `capture-media.env`，配置 `OPERATIONS_CAPTURE_STORAGE_SOURCE` 为专用 NAS 目录，`OPERATIONS_CAPTURE_MOUNT_PARENT` 为稳定的本地父目录。创建其 `nas` 子目录。安装同目录的 `capture-media-bind.sh` 和 `operations-capture-media.service`、`operations-capture-media.timer`。先执行一次该服务，验证挂载，再启用定时恢复。
3. 生产发布先在隔离环境验证 `0031_native_capture_images`，随后使用迁移账号应用到运营中心数据库。合并 `compose.capture-images.yaml` 覆盖文件。`OPERATIONS_CAPTURE_PUBLIC_BASE` 设为运营中心域下已有代理能转发的 `/api/v1/collection/images` HTTPS 完整地址。`OPERATIONS_CAPTURE_MIN_FREE_BYTES` 配置按共享存储保留的字节数。
4. 先用 `OPERATIONS_CAPTURE_PROCESSING_ENABLED=0` 验证部署。通过公网无凭据 GET 和 HEAD 验证一张合成测试图可下载、MIME 类型和 SHA-256 一致。核对部署前后采集资料、运营中心健康及既有业务接口。完成验证后再开启 `OPERATIONS_CAPTURE_PROCESSING_ENABLED=1`。

启用后，运维可把处理开关设回 `0` 暂停新图片处理及队列，已发布图片仍可通过同一 HTTPS 地址访问。已有队列和原始采集回执保留，再启用时恢复处理。已有商品引用运营中心图片时，保留读路由及 NAS 绑定。需要回退到没有图片读路由的旧镜像时，先保留对既有图片链接的同地址服务。迁移存在待处理或失败的原始资料时会拒绝降级。

公开图片读取使用进程内 LRU 缓存：每进程最多 128 MiB 图片内容、2048 张，最多同时回源读取 32 张，最多等待 256 个不同文件；相同文件的并发请求共享一次读取。只缓存文件名 SHA-256 与实际字节一致的图片，读取失败和不存在的文件不缓存，后续请求可重试。缓存不写本机磁盘、不修改 NAS 正本，地址与既有公开访问方式不变。NAS 暂时不可用时，仍可读取已经校验并缓存的图片；未命中图片返回 503，NAS 恢复后可重新读取。进程重启后缓存为空，首次访问仍受 NAS 读取速度影响；多进程部署时上述容量按进程分别计算。
