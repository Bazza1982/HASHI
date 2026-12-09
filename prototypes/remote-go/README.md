# Remote Go 协议原型（隔离验证）

这是 HASHI Next 的零 CGO Windows 原型。它只以显式 synthetic fixture 在回环随机端口展示 /health。现有 Python Remote 继续负责真实路由、Exchange、安装更新及所有既有功能。该原型不具备生产替换资格。

| 向量 | 当前证据 |
|---|---|
| C01 | Python 固定向量的规范 URL、请求签名及响应 nonce 绑定相符。输入为设计报告定义的合成密钥、UTF-8 和重复查询项。JSON 复杂数值与异常编码全集尚待跨实现覆盖。 |
| C02 | 过期、内容变更、身份不符和重复 nonce 被拒，失败不占用 nonce。16 个并发相同 nonce 恰接受一次。 |
| C03 | 由 Python 当前分支的真实 ASGI 路由生成 six wire views。三组快照（ready/degraded/disabled、Core 离线、不同接口）各做可信和公开投影，动态 ts 单独校验。另验已签名请求和重放后的公开视图。生产网络/peer 状态所有者尚未接入。 |
| C04 | 本地 TLS WSS 夹具通过指定子协议、拒绝跳转与断开后重新连接。经签名的 SSE 回环夹具通过首事件直通、下游取消传播及 Last-Event-ID 后续请求。真实 Exchange 的 welcome/publish、durable accept → ACK → schedule、背压和 outbox retry 尚待贯通。 |
| C05 | 尚未连接既有独立更新发布链，因此没有健康失败恢复或与 Workbench 并行运行的验收结果。 |

## 复跑

使用 Windows Go 1.27.5 及隔离缓存，设置 CGO_ENABLED=0。在本目录运行 go test -count=3 ./... 和 go vet ./...。以 go build -trimpath -o 指定隔离目录内输出。必须明确给二进制 -fixture ready 才会监听本机回环地址；标准输出包含随机端口和 /health 地址。TLS WSS 和 SSE 为独立回环测试，通过 go test 启动并销毁夹具。

testdata/capture_health.py 使用当前 Python 源生成 testdata/python_health.json。生成时仅使用合成状态和临时目录。testdata/bench_health.py --go-binary 指向隔离区产物即可在本机按 20 次预热、120 个样本复跑 Python 与 Go 的 TCP loopback HTTP。基准只覆盖同等快照投影及 HTTP 编解码，不能外推整体服务内存或延迟。PowerShell 在隔离目录执行，输出 JSON 保留样本。首次采集误用了 Windows venv 重定向进程 PID，已改以实际基解释器运行 Py 服务并重新采样。

同机复测（Python→Go）中位 0.6573→0.3767 ms，p95 0.8554→0.4906 ms，工作集 66.957→9.688 MiB，私有提交 51.047→46.352 MiB。现有 Python 的 WSS/协议及 Workbench Gateway 定向测试 60 项通过，作为后续对照。
