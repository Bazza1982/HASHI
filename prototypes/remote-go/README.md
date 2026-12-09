# Remote Go 协议原型（隔离验证）

这是 HASHI Next 的零 CGO Windows 原型。它只以显式 synthetic fixture 在回环随机端口展示 /health。现有 Python Remote 继续负责真实路由、Exchange、安装更新及所有既有功能。该原型不具备生产替换资格。

| 向量 | 当前证据 |
|---|---|
| C01 | Python 固定向量的规范 URL、请求签名及响应 nonce 绑定相符。输入为设计报告定义的合成密钥、UTF-8 和重复查询项。JSON 复杂数值与异常编码全集尚待跨实现覆盖。 |
| C02 | 过期、内容变更、身份不符和重复 nonce 被拒，失败不占用 nonce。16 个并发相同 nonce 恰接受一次。 |
| C03 | 由 Python 当前分支的真实 ASGI 路由生成 six wire views。三组快照（ready/degraded/disabled、Core 离线、不同接口）各做可信和公开投影，动态 ts 单独校验。另验已签名请求和重放后的公开视图。生产网络/peer 状态所有者尚未接入。 |
| C04 | 本地 TLS WSS 夹具通过指定子协议、拒绝跳转与断开后重新连接。经签名的 SSE 回环夹具通过首事件直通、下游取消传播及 Last-Event-ID 后续请求。C04 混合契约另以 Go WSS 对接现有 Python SQLite 接纳器及 outbox：接纳成功后断线，重连重投复用 inbox 键，仅在 Go 发 ACK 并经对端观测后调度一次。对端验证重试帧逐字节不变。出站状态由现有 Python reader 消费真实 WSS receipt 更新；验证另一条消息先确认、未知回执、迟到和重复回执，只有同一消息的 delivered 回执才结束重试。慢消费者夹具以逆序消息 ID 填满 100 个槽，第 101 帧触发 1013，已排队帧保持到达顺序。常驻 Go 的 publish、重试调度和背压仍是原型边界。 |
| C05 | 隔离更新测试运行四个独立构建。连续两个健康升级，候选探活失败后上一代进程未停止，再显式回退到前一已验版本。Node 哨兵 PID 和地址持续可访问；该用例覆盖隔离回滚契约，线上安装器与真实 Workbench 后续另验。 |

## 复跑

使用 Windows Go 1.27.5 及隔离缓存，设置 CGO_ENABLED=0。在本目录运行 go test -count=3 ./... 和 go vet ./...。以 go build -trimpath -o 指定隔离目录内输出。必须明确给二进制 -fixture ready 才会监听本机回环地址；标准输出包含随机端口和 /health 地址。TLS WSS 和 SSE 为独立回环测试，通过 go test 启动并销毁夹具。

testdata/capture_health.py 使用当前 Python 源生成 testdata/python_health.json。生成时仅使用合成状态和临时目录。testdata/bench_health.py --go-binary 指向隔离区产物即可在本机按 20 次预热、120 个样本复跑 Python 与 Go 的 TCP loopback HTTP。基准只覆盖同等快照投影及 HTTP 编解码，不能外推整体服务内存或延迟。PowerShell 在隔离目录执行，输出 JSON 保留样本。首次采集误用了 Windows venv 重定向进程 PID，已改以实际基解释器运行 Py 服务并重新采样。

同机复测（Python→Go）中位 0.6573→0.3767 ms，p95 0.8554→0.4906 ms，工作集 66.957→9.688 MiB，私有提交 51.047→46.352 MiB。现有 Python 的 WSS/协议及 Workbench Gateway 定向测试 60 项通过，作为后续对照。

C04 混合契约设置 HASHI_EXCHANGE_TEST_PYTHON 指向安装了 HASHI 与 pytest 依赖的解释器。Go 测试通过 TLS 回环运行并使用本次测试临时 SQLite；不发送真实 Agent 消息。C05 先使用 go build -trimpath -ldflags "-X main.fixtureRelease=<版本>" 分别构建 g1.exe、g2.exe、g3.exe、bad.exe，再运行 testdata/upgrade_contract.py，参数 --binaries、--node、--scratch 分别指向候选目录、Node 可执行文件及隔离临时根。