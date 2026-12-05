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
data: "something goes wrong"
```

`event: stream_error` 是自定义事件名。**不能用 `event: error`**——`EventSource` 内置的同名事件会在连接异常时自动触发，客户端无法区分「服务端报告的错误」和「浏览器自己的重连信号」。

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

## 🚀 云原生部署

### 前置要求

- Docker Desktop（启用内置 Kubernetes）
- `kubectl`

### 构建镜像

```bash
docker build -t ai-gateway-go:dev.$(date +%m%d%H%M) .
docker build -t ai-gateway-python:dev.$(date +%m%d%H%M) -f python-service/Dockerfile python-service/
```

模型权重不打进镜像，通过 `HF_ENDPOINT` 从镜像源拉取，避免镜像膨胀到 GB 级。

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

- **推理跑在 CPU 上**，单次请求首字延迟约 19s、完整回复约 33s。架构层面的优化（连接轮换、限流、探针）已经生效，但数据面的绝对延迟受限于硬件。
- **无鉴权**，`/api/chat` 对集群内外都开放。
- **gRPC 明文传输**（`insecure`），仅适用于可信内网。
- **不做批处理**：当前是一请求一线程一 `generate`，并发能力受 Python 线程池（`max_workers=2`）和 GIL 限制。
- **`max_new_tokens` 不可由客户端指定**，服务端固定 50。这是有意的资源保护：允许客户端决定生成长度等于把 GPU 时长交给调用方。
- **限流维度是客户端 IP**，NAT 后的场景会误伤。

---

## 📄 License

[MIT](https://choosealicense.com/licenses/mit/)
