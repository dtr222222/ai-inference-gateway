# AI Inference Gateway

[![CI/CD](https://github.com/dtr222222/ai-inference-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/dtr222222/ai-inference-gateway/actions/workflows/ci.yml)
[![Go Version](https://img.shields.io/badge/Go-1.27+-00ADD8?style=flat-square&logo=go)](https://go.dev/)
[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?style=flat-square&logo=python)](https://www.python.org/)
[![Kubernetes](https://img.shields.io/badge/Kubernetes-v1.28+-326CE5?style=flat-square&logo=kubernetes)](https://kubernetes.io/)
[![Redis](https://img.shields.io/badge/Redis-7.0-DC382D?style=flat-square&logo=redis)](https://redis.io/)

基于 **Go (Gin) + Python (gRPC)** 的异构大模型推理网关。Go 侧作为控制面负责限流、观测与协议转换，Python 侧作为数据面执行模型推理，两者通过 gRPC server-streaming 通信，网关将 gRPC 流转译为浏览器可直接消费的 SSE。目标是为底层脆弱、昂贵、启动缓慢的 LLM 服务提供流量调度与故障隔离。

## 📖 目录

- [核心特性](#-核心特性)
- [系统架构](#-系统架构)
- [流式协议约定](#-流式协议约定)
- [可观测性](#-可观测性)
- [压测基线](#-压测基线)
- [云原生部署](#-云原生部署)
- [API 文档](#-api-文档)
- [设计决策](#-设计决策)
- [本地开发](#-本地开发)
- [已知限制](#-已知限制)

---

## ✨ 核心特性

- **双协议流式链路**：Python 侧用 gRPC server-streaming 逐 token 推送，Go 网关将其转译为 `text/event-stream`。相比 HTTP + JSON 轮询，省掉了跨语言的序列化开销和缓冲层，token 到达即可下发。
- **流式结束语义**：每一帧都带 `finish_reason`，取值为 `stop`（模型自然收尾）或 `length`（撞上服务端 `max_new_tokens` 上限）。客户端可以据此区分「答完了」和「被截断了」，而不是只拿到一个含义模糊的 `is_finish: true`。
- **流中错误隔离**：流式响应一旦开始写就再也改不了 HTTP 状态码，因此错误通过自定义 SSE 事件 `stream_error` 下发，而不是让客户端面对一个突然断掉的连接。
- **分布式令牌桶限流**：基于 Redis + Lua 实现原子性的令牌桶，惰性补充令牌。Redis 故障或 200ms 内无响应时执行 **Fail-Open**（放行），避免限流器成为单点。
- **HPA 感知的 gRPC 负载均衡**：Python 侧使用 Headless Service + `round_robin`，配合 `max_connection_age` 强制连接轮换，解决「HPA 扩容出的新 Pod 拿不到流量」的问题。
- **零中断发布**：`startupProbe` 为模型加载预留 600s；优雅停机时先置为不健康、等待路由表更新、再释放连接。
- **细粒度可观测性**：Prometheus 指标带 `status` 标签，成功与失败的延迟分布可以分别计算。

---

## 🏗️ 系统架构

```mermaid
graph LR
    Client([客户端])

    subgraph K8s["Kubernetes 集群"]
        SVC_GW["Service: go-service<br/>LoadBalancer :8080"]

        subgraph GoPod["Go 网关 Pod"]
            MW["中间件链<br/>Shutdown → Slog → Metrics → Recovery → RateLimit"]
            Handler["ChatHandler<br/>gRPC → SSE 转译"]
        end

        subgraph PyPods["Python 推理 Pod (HPA 2~3)"]
            Py1["grpc_server<br/>:50051"]
            Py2["grpc_server<br/>:50051"]
        end

        Headless["Service: python-service<br/>Headless, clusterIP: None"]
        RedisPod[("Redis")]
    end

    Client -->|"POST /api/chat"| SVC_GW
    SVC_GW --> MW --> Handler
    Handler -->|"gRPC stream"| Headless
    Headless -.->|"DNS 返回全部 Pod IP"| Py1
    Headless -.-> Py2
    MW -->|"Lua 令牌桶"| RedisPod
    Py1 -->|"SSE 逐帧回传"| Handler
```

关键点：

- `python-service` 是 **Headless Service**（`clusterIP: None`），DNS 查询返回所有就绪 Pod 的 IP，gRPC 的 `dns:///` resolver 才能看到全部端点。
- Go 侧配置 `loadBalancingPolicy: round_robin`，每个 Pod 对应一个 SubConn，请求在连接级别轮询。
- 中间件顺序是刻意排的，理由见[设计决策](#-设计决策)。

---

## 📡 流式协议约定

请求与响应都是流，协议细节比一个 JSON 结构重要得多。三种帧形态：

**① 正常 token 帧**

```
data: {"token":"Hello","finish_reason":""}
```

`finish_reason` 为空表示流还没结束，客户端应继续读。

**② 结束帧**

```
data: {"token":"","finish_reason":"stop"}
```

| 值 | 含义 |
|---|---|
| `stop` | 模型输出了结束符，正常收尾 |
| `length` | 生成被服务端 `max_new_tokens` 截断 |

**③ 错误帧**

```
event: stream_error
data: {"error":"internal","req_id":"e57fbfe6-d45a-4cf0-ab91-fd2b5db4198d"}
```

| 字段 | 含义 |
|---|---|
| `error` | 稳定的错误码，客户端用等值比较做分支，**不要匹配文案** |
| `req_id` | 本次请求的链路 ID，与服务端日志里的 `id` 一致，报障时可直接提供 |

当前只有 `internal` 一个码，含义是「上游推理服务出错，或流被异常关闭」。客户端不需要区分细因——出现它就意味着可以重试。

`event: stream_error` 是自定义事件名。**不能用 `event: error`**——`EventSource` 内置的同名事件会在连接异常时自动触发，客户端无法区分「服务端报告的错误」和「浏览器自己的重连信号」。

**解析约定**：正常帧和错误帧的 `data` 都是 JSON 对象，但结构不同（前者有 `token`/`finish_reason`，后者有 `error`/`req_id`）。推荐按 `event:` 名分流：默认的 `message` 事件走正常帧，`stream_error` 走错误处理。不要假定两者同构。

---

## 📊 可观测性

| 指标 | 类型 | 标签 |
|---|---|---|
| `http_requests_total` | Counter | `method`, `path`, `status` |
| `http_request_duration_seconds` | Histogram | `method`, `path`, `status` |

`status` 标签是必须的：没有它，成功请求和 429 被拒请求的延迟会混进同一个直方图。限流拒绝是在几毫秒内返回的，而真实推理要几十秒，混在一起算 P99 只会得到一个毫无意义的数字。

按状态码分组的 P99：

```promql
histogram_quantile(0.99,
  sum by (le, status) (rate(http_request_duration_seconds_bucket[5m]))
)
```

**注意指标基数**：`path` 用的是路由模板而不是真实 URL，否则每个不同的 URL 都会生成一组新的时间序列。

---

## 📈 压测基线

客户端是 `cmd/benchmark`（逐帧读 SSE，统计失败数与 P50/P90/P99），以 k8s Job 形式跑在集群内，直接打 `go-service`。

**固定条件**：Docker Desktop 单节点，Go 网关 1 副本，Python 2 副本起步（HPA `maxReplicas=3`，测试中触顶），CPU 推理，`max_new_tokens=50`，prompt「写一首短诗」，10 并发 worker，5 分钟。

**唯一变量**：gRPC 的 `max_connection_age` / `max_connection_age_grace`。

| 轮次 | age / grace | 请求 | 失败 | 失败率 | 首字 P50 | 首字 P90 | 总延迟 P50 | 总延迟 P90 | 总延迟 P99 | max |
|---|---|---|---|---|---|---|---|---|---|---|
| 1 | 60s / 30s | 92 | 17 | **18.5%** | 12.3s | 31.5s | 34.1s | 48.9s | 58.8s | 58.8s |
| 2 | 60s / 60s | 90 | 0 | 0 | 18.4s | 38.8s | 36.5s | 57.6s | 65.1s | 65.1s |
| 3 | 60s / 120s | 89 | 0 | 0 | 14.6s | 44.3s | 35.3s | 61.1s | 79.5s | 79.5s |

### 第一轮为什么失败 18.5%

17 个失败全部是同一个错误，且多次落在同一秒（一条连接被强关时带走其上所有在跑的流）：

```
rpc error: code = Unavailable desc = max connection age
```

根因是尺寸没对齐：连接最长寿命 = `age + grace = 90s`，而单条流本身就要 34s（P50）到 59s（P99）。`grace` 比一条流的正常耗时还短，于是任何在连接临近关闭时才发出的流都必然被切断。

### 为什么调 grace 而不调 age

两个参数职责不同：

- **`age`** 决定 GOAWAY 何时发出 → 决定扩容出的新 Pod 多久能分到流量
- **`grace`** 只决定旧连接何时真正关闭 → **只需要大于最长单流耗时**

所以拉长 `grace` 不拖慢扩容，只是给在跑的流留出自然结束的时间。安全的取值规则是 `grace ≥ 实测单流最大值 × 1.5 ~ 2`：第三轮实测 max 79.5s，30s 和 60s 都不满足，120s 留有余量。

### 两轮延迟数字不能直接对比

第 1 轮那 17 个失败是**被中途掐断的慢流**，它们不进延迟样本（只统计成功的），所以第 1 轮的 P90/P99 是“剪掉最慢一批后”的数字，被系统性压低了。跨轮唯一可比的指标是失败率：**18.5% → 0**。延迟绝对值以第三轮为准。

### 方法学

- 89~92 个样本只够支撑 P50/P90；**P99 只是趋势，不要当承诺**。要得到有统计意义的 P99 至少需要几百个样本，而把并发提到 50 会引入 CPU 争抢，测的就不是同一个系统了。
- 交叉验证：每轮结束后对比 `http_requests_total{status="200"}` 的增量与工具统计的请求数，三轮都逐条对齐（93→183→272）。

**已知观测缺口**：流被中断时 HTTP 状态码仍然是 200（响应头早已发出），所以 `http_requests_total` 看不出失败率。要量化断流需要一个独立的 `stream_error` 计数器。

---

## 🚀 云原生部署

### 前置要求

- Docker Desktop（启用内置 Kubernetes）
- `kubectl`

### 构建镜像

**网关镜像由 CI 构建。** push 到 `main` 后 workflow 会跑测试并推送
`ghcr.io/<owner>/<repo>/go-gateway:sha-<commit>`，`k8s-manifests/go-app.yaml`
引用的就是这个 tag，所以部署前需要先等 CI 通过。

**推理服务镜像本地构建**，不进 CI：

```bash
docker build -t ai-gateway-python:dev.$(date +%m%d%H%M) -f python-service/Dockerfile python-service/
```

它进不了 CI，因为构建上下文需要 954MB 模型权重（`python-service/qwen-model/`），
该目录不进版本库，checkout 后不存在，`Dockerfile` 里的 `COPY qwen-model` 会失败。
模型是直接打进镜像的，所以这个镜像约 3.4GB。它更新频率低，本地构建后用
`python-app.yaml` 里的本地 tag 直接引用即可——Docker Desktop 的 k8s 与 Docker
共享镜像存储，不需要推送到 registry。

**本地调试网关**时用临时 tag 覆盖，`apply` 一次就会还原成 CI 的 tag：

```bash
docker build -t ai-gateway-go:dev.$(date +%m%d%H%M) .
kubectl set image deploy/go-deployment go-container=ai-gateway-go:dev.xxxxxxx
```

### 部署

```bash
kubectl apply -f k8s-manifests/
```

### 验证

```bash
kubectl get pods,svc,hpa
```

| 组件 | 地址 |
|---|---|
| Go 网关 API | `http://localhost:8080` |
| Prometheus | `http://localhost:9090` |
| Grafana | `http://localhost:3000`（admin） |

---

## 📡 API 文档

### POST `/api/chat`

**请求**

```json
{ "prompt": "Hello, I am a Go developer" }
```

**响应**：`Content-Type: text/event-stream`，逐帧下发，格式见[流式协议约定](#-流式协议约定)。

```bash
curl -N -X POST http://localhost:8080/api/chat \
  -H "Content-Type: application/json" \
  -d '{"prompt":"Hi"}'
```

`-N` 必须加，否则 curl 会缓冲输出，你会误以为流是最后一次性返回的。

**错误响应**

| 状态码 | 场景 |
|---|---|
| 400 | 请求体不是合法 JSON |
| 429 | 触发令牌桶限流 |
| 500 | gRPC 连接建立失败（流尚未开始） |

流开始之后的错误不再改状态码，改为下发 `stream_error` 事件。

---

## 🧠 设计决策

### 1. `finish_reason` 为什么不能靠长度推断

直觉做法是「生成长度 == `max_new_tokens` 就说明被截断了」。这个判断会误报：模型可能恰好在第 N 个 token 输出了结束符，长度刚好用满上限——这是自然结束，不是截断。

唯一可靠的判据是**看最后一个 token 是不是结束符**。而且结束符不止一个：

```json
"eos_token_id": [151645, 151643]
```

151645 是 `<|im_end|>`（对话模板结束标记），151643 是 `<|endoftext|>`（预训练文本结束符）。`generate` 认为任意一个出现都算结束，所以判断时必须查列表，而且数据源要用 `model.generation_config.eos_token_id` 而不是 `tokenizer.eos_token_id`——后者通常只返回其中一个。

### 2. 为什么 Recovery 要放在限流之前

`Recovery` 的位置决定了两个东西：panic 能不能被捕获，以及日志能不能记录到真实状态码。

中间件是洋葱模型，`defer` 按注册顺序**逆序**执行。如果把 `Recovery` 放在 `RateLimit` 之后：`RateLimit` 里抛出的 panic 确实会被捕获，但如果 `Slog` 在 `Recovery` 外层，它读到 `c.Writer.Status()` 时还是 `200`——因为此时还没人写过状态码。日志会记下一条「200，正常」，然后请求炸了。

取舍是：放到 `Slog` 和 `Metrics` 之后、`RateLimit` 之前。代价是这两个中间件自身的 panic 无法被记录，但它们只做日志和计数，几乎不可能炸；换来的是所有业务逻辑 panic 都有带正确状态码的日志。

### 3. gRPC 端口的探针为什么用 `tcpSocket`

`httpGet` 探针发的是普通 HTTP 请求，而 50051 端口跑的是 gRPC——HTTP 文本探针打上去，服务端解析不了，探针会挂起或误报失败。`tcpSocket` 只做三次握手，判断「端口是否在监听」，与上层协议无关。

另外 `startupProbe` 的 `failureThreshold: 60 × periodSeconds: 10` = 600s，是给 CPU 推理环境的模型加载留的余量。这个值决定了 Pod 什么时候进入 Endpoints——设小了，Pod 会在模型还没加载完时就开始接流量。

### 4. HPA 扩容出的 Pod 为什么拿不到流量

gRPC-Go 的 DNS resolver 是**拉模式**：解析结果缓存在 SubConn 里，只在连接失败时才触发 `ResolveNow()`，且有 `MinResolutionInterval = 30s` 的下限。这意味着一条已经建立好的长连接会一直待在某个 Pod 上，新扩容出来的 Pod 没有连接指向它，CPU 一直是空的。

解法是让连接**主动老化**：

```python
("grpc.max_connection_age_ms", 60000),
("grpc.max_connection_age_grace_ms", 30000),
```

服务端在连接满 60s 后发 GOAWAY，客户端收到后关闭该连接（宽限期 30s 内完成在途 RPC），重新解析 DNS，新 Pod 才有机会被选中。

### 5. 限流的 Fail-Open

Redis 不可用时放行而不是拒绝。理由是：限流是**保护后端**的手段，不是业务功能。限流器自己挂掉时，正确的选择是降级为「不限流」并打出告警日志，而不是把整个网关变成不可用。反过来，如果这是计费或配额系统，就应该 Fail-Close——取舍取决于限流的目的。

---

## 🔧 本地开发

### 调试流程

```bash
# 改代码 → 重新构建 → 递增 tag → apply
docker build -t ai-gateway-go:dev.$(date +%m%d%H%M) .
kubectl set image deployment/go-deployment go-container=ai-gateway-go:dev.$(date +%m%d%H%M)
```

`imagePullPolicy: IfNotPresent` + 每次换新 tag，避免 kubelet 用缓存的旧镜像。

### 常见坑

**本地 8080 被集群的 Service 占用。** `go-service` 是 `LoadBalancer`，Docker Desktop 会在宿主机上监听 8080 并转发到集群。此时本地 `go run ./cmd/gateway` 虽然显示在监听，但请求实际打到了集群里的旧 Pod（症状：响应字段名和本地代码不一致）。

```bash
kubectl delete svc go-service                      # 释放 8080
kubectl apply -f k8s-manifests/go-app.yaml         # 用完恢复
```

**PowerShell 传 JSON 给 curl 会吃掉引号。** 改用文件：

```powershell
'{"prompt":"Hi"}' | Out-File body.json -Encoding ascii -NoNewline
curl.exe -N -X POST http://localhost:8080/api/chat -H "Content-Type: application/json" --data-binary "@body.json"
```

必须是 `-Encoding ascii`，PowerShell 5.1 的 `utf8` 会写 BOM，那个不可见字节会让服务端 JSON 解析失败，报一个看不出原因的 400。

---

## ⚠️ 已知限制

- **推理跑在 CPU 上**，单次请求首字延迟约 15~18s、完整回复约 35s（见[压测基线](#-压测基线)）。架构层面的优化（连接轮换、限流、探针）已经生效，但数据面的绝对延迟受限于硬件。
- **并发能力受限于线程池**：Python 端 `ThreadPoolExecutor(max_workers=2)`，加上 GIL，单进程同时只跑 2 个 `generate`；扩容只能靠加副本。
- **断流不计入 HTTP 错误率**：流中途失败时状态码仍是 200，`http_requests_total` 看不到，需要一个独立的 `stream_error` 计数器。
- **无鉴权**，`/api/chat` 对集群内外都开放。
- **gRPC 明文传输**（`insecure`），仅适用于可信内网。
- **不做批处理**：一请求一线程一 `generate`，没有攒批，因此也没有排队时延摊薄。
- **`max_new_tokens` 不可由客户端指定**，服务端固定 50。这是有意的资源保护：允许客户端决定生成长度等于把 GPU 时长交给调用方。
- **限流维度是客户端 IP**，NAT 后的场景会误伤。

---

## 📄 License

[MIT](https://choosealicense.com/licenses/mit/)
