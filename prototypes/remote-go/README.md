# Remote Go 协议原型（隔离验证）

这是 HASHI Next 的零 CGO Windows 原型。-fixture 模式展示合成 /health。-shadow-upstream 模式在隔离环境运行 Go HTTP/SSE/WebSocket 监听，实际路由、配对、签名和 nonce 状态仍由其独立 Python Remote 上游处理。

| 向量 | 当前证据 |
|---|---|
| C01 | Python 固定向量的规范 URL、请求签名及响应 nonce 绑定相符。输入为设计报告定义的合成密钥、UTF-8 和重复查询项。JSON 复杂数值与异常编码全集尚待跨实现覆盖。 |
| C02 | 过期、内容变更、身份不符和重复 nonce 被拒，失败不占用 nonce。16 个并发相同 nonce 恰接受一次。 |
| C03 | 由 Python 当前分支的真实 ASGI 路由生成 six wire views。三组快照（ready/degraded/disabled、Core 离线、不同接口）各做可信和公开投影，动态 ts 单独校验。另验已签名请求和重放后的公开视图。生产网络/peer 状态所有者尚未接入。 |
| C04 | 本地 TLS WSS 夹具通过指定子协议、拒绝跳转与断开后重新连接。经签名的 SSE 回环夹具通过首事件直通、下游取消传播及 Last-Event-ID 后续请求。C04 混合契约另以 Go WSS 对接现有 Python SQLite 接纳器及 outbox：接纳成功后断线，重连重投复用 inbox 键，仅在 Go 发 ACK 并经对端观测后调度一次。对端验证重试帧逐字节不变。出站状态由现有 Python reader 消费真实 WSS receipt 更新；验证另一条消息先确认、未知回执、迟到和重复回执，只有同一消息的 delivered 回执才结束重试。慢消费者夹具以逆序消息 ID 填满 100 个槽，第 101 帧触发 1013，已排队帧保持到达顺序。常驻 Go 的 publish、重试调度和背压仍是原型边界。 |
| C05 | 隔离更新测试运行四个独立构建。连续两个健康升级，候选探活失败后上一代进程未停止，再显式回退到前一已验版本。Node 哨兵 PID 和地址持续可访问；该用例覆盖隔离回滚契约，线上安装器与真实 Workbench 后续另验。 |

## 复跑

使用 Windows Go 1.27.5 及隔离缓存，设置 CGO_ENABLED=0。在本目录运行 go test -count=3 ./... 和 go vet ./...。以 go build -trimpath -o 指定隔离目录内输出。用 -fixture ready 启动合成探活模式；标准输出包含随机端口和 /health 地址。TLS WSS 和 SSE 为独立回环测试，通过 go test 启动并销毁夹具。

testdata/capture_health.py 使用当前 Python 源生成 testdata/python_health.json。生成时仅使用合成状态和临时目录。testdata/bench_health.py --go-binary 指向隔离区产物即可在本机按 20 次预热、120 个样本复跑 Python 与 Go 的 TCP loopback HTTP。基准只覆盖同等快照投影及 HTTP 编解码，不能外推整体服务内存或延迟。PowerShell 在隔离目录执行，输出 JSON 保留样本。首次采集误用了 Windows venv 重定向进程 PID，已改以实际基解释器运行 Py 服务并重新采样。

同机复测（Python→Go）中位 0.6573→0.3767 ms，p95 0.8554→0.4906 ms，工作集 66.957→9.688 MiB，私有提交 51.047→46.352 MiB。现有 Python 的 WSS/协议及 Workbench Gateway 定向测试 60 项通过，作为后续对照。

C04 混合契约设置 HASHI_EXCHANGE_TEST_PYTHON 指向安装了 HASHI 与 pytest 依赖的解释器。Go 测试通过 TLS 回环运行并使用本次测试临时 SQLite；不发送真实 Agent 消息。C05 先使用 go build -trimpath -ldflags "-X main.fixtureRelease=<版本>" 分别构建 g1.exe、g2.exe、g3.exe、bad.exe，再运行 testdata/upgrade_contract.py，参数 --binaries、--node、--scratch 分别指向候选目录、Node 可执行文件及隔离临时根。
## P2-A 影子流量

使用 Windows Go 构建隔离产物后，运行 testdata/shadow_parity.py --go-binary <Go可执行文件> --scratch <隔离临时目录>。脚本启动两套各自有独立状态的 Python Remote 和一个 Go 进程，把同一合成用例分别发往 Python 直连和 Go 监听。Python 两端使用现有真实 Remote 路由及测试用 Backend API，完全独立于现有运行中的服务。指定 --lan-ip <本机私有测试IPv4> 可附加 HTTPS LAN 验收，使用临时证书和独立的手动配对上游。依赖现有 Remote Python 环境中的 aiohttp、httpx、cryptography，以及支持 websockets-sansio 的 Uvicorn 和 websockets。

影子监听的默认绑定是 127.0.0.1 随机端口。可显式指定 -shadow-listen、-shadow-tls-cert 和 -shadow-tls-key。LAN 绑定前检查上游能区分本机与转发来源，并检查上游关闭 LAN 免认证和自动配对。Go 从连接取得转发来源。影子监听收到停机信号后先拒绝新请求，给在途 HTTP 留出短暂结算窗口，随后取消长 SSE 和升级连接；Python 上游由自己的进程管理器控制。

| 隔离验证 | 实测 |
|---|---|
| 真实 Python Remote 直连与经 Go 的 HTTP/SSE | 13 组结果逐项相符，覆盖 HMAC 签名和重放、二进制请求、签名回执、配对及附件写盘、语音字节、通话路由与 SSE 首段在尾段释放前送达。两条路径的现有 Python 网关均未把 Last-Event-ID 传给 Backend API。 |
| TLS LAN | 拒绝明文绑定，校验证书，拒绝伪造回环来源，正确签名得到可信视图，未批准配对保持 pending。使用实际私有地址的同机连接和合成的上游本地地址集合。 |
| Go WebSocket 与停机 | 真实 WebSocket 二进制帧和子协议透传，已接纳 HTTP 完成后关闭升级连接两端，超出停机窗口的 SSE 被取消。WebSocket 正向透传使用合成上游。以同一客户端请求 Python Remote 与 Go 影子的实际 WebSocket 升级时，当前 Python 基准两条路径均返回 403。 |
| 预热后的 120 次 /health 样本 | Python 直连 0.7325 ms 中位、0.9405 ms p95、70.72 MiB 工作集。Go 路径 0.8960 ms 中位、1.2191 ms p95，Go 14.11 MiB 加 Python 上游 70.73 MiB 工作集。两端各预热 20 次；结果是影子转发开销。 |

现有 Go 原型仍需要原生接管配对、运行态与完整路由所有权，并以真实 chat、语音、通话及 WebSocket 上游验证端到端契约。影子路径的测量范围为合成状态上的传输等价。

聊天影子回归通过真实 Remote 路由提交合成 Run，经 SSE 通知读取答复 feed。脚本读到首增量后才释放后续答复，核对两个增量的顺序、请求身份和完成态。Backend API 使用可控夹具。
