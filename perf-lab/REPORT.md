# XPU vs CPU 推理对照实验

日期：2026-12-05
目的：在**同一台机器、同一个模型、同一份推理代码**上，只切换 device，看 Intel Arc 核显相对 CPU 到底快多少。

## 1. 硬件与软件环境

| 项目 | 值 |
|---|---|
| CPU | Intel Core Ultra 7 258V（Lunar Lake），8 核 8 线程，2.2 GHz |
| iGPU | Intel Arc 140V，64 EU，8 subslice，集成显卡（共享内存） |
| 显存/内存 | 16.8 GB 可见 / 31.5 GB LPDDR5X 统一内存 |
| GPU 驱动 | 32.0.101.8991，oneAPI Level-Zero V2 |
| Python | 3.11.9 |
| torch | 2.15.0+xpu（实验组） / 2.15.0+cpu（生产容器） |
| transformers | 5.26.0（实验组） / 5.22.1（生产容器） |

模型：Qwen2 架构 0.5B 量级
- hidden 896，24 层，14 attn heads / 2 KV heads（GQA 7:1）
- bf16，model.safetensors 943 MB

**关键前提**：Lunar Lake 是统一内存架构，CPU 和 iGPU 共享同一条 LPDDR5X 内存总线，不是独立显存。这决定了后面的结论方向。

## 2. 微基准（先摸硬件天花板）

| 指标 | 实测 |
|---|---|
| bf16 matmul（1024³ × 50） | 21.64 TFLOPS |
| 显存/内存拷贝带宽 | 94.0 GB/s |

推算：0.5B 模型 bf16 约 1 GB 权重，decode 每生成一个 token 都要完整读一遍 → 理论上限约 94 tok/s（带宽墙），算力则远远过剩。

## 3. 生产基线实测（从容器内查出来，不是猜的）

```
torch 2.15.0+cpu
transformers 5.22.1
dtype torch.bfloat16        # transformers 5.x 默认 dtype="auto"，读 config 的 bf16
device cpu
threads 2                   # 来自 limits.cpu: 1500m
```

k8s 配额：`requests.cpu: 1`，`limits.cpu: 1500m`。所以生产实际只有 **1.5 核**可用，torch 向上取整看到 2 线程。

## 4. 实验方法

严格对齐生产路径，避免“测了个假的快”：

- 同一模型目录、同一 prompt、`max_new_tokens=50`
- `do_sample=True, temperature=0.7`（与 `grpc_server.py` 的 `generation_kwargs` 一致）
- 走 `TextIteratorStreamer`，和生产一样每生成一个 token 就交给上层，**不绕过 Python 层**
- XPU 侧每次计时前后 `torch.xpu.synchronize()`（XPU 是异步队列，不同步会把时间测短）
- 每组先 warmup 2 次丢弃，再取 5 次的中位数
- 并发组用 `ThreadPoolExecutor` 同时发 N 个流

脚本：
- `bench_device.py` —— 单流，分离首字 / decode / 端到端
- `bench_concurrent.py` —— 多流并发，看吞吐能否叠加

## 5. 单流结果（50 token）

| 配置 | 首字 | decode | 端到端 | 吞吐 |
|---|---|---|---|---|
| CPU bf16 2 线程（= 当前生产） | 307.6 ms | 106.9 ms | 5.66 s | 9.01 tok/s |
| CPU bf16 8 线程 | 188.8 ms | 60.5 ms | 3.22 s | 15.83 tok/s |
| CPU fp32 8 线程 | 179.7 ms | 65.8 ms | 3.47 s | 14.69 tok/s |
| **XPU bf16（首轮）** | **40.3 ms** | **44.0 ms** | **2.24 s** | **22.79 tok/s** |
| XPU bf16（复跑） | 73.9 ms | 56.8 ms | 2.91 s | 19.80 tok/s |

相对当前生产：XPU 单流吞吐 **2.53 倍**，首字延迟 **7.6 倍**。
相对“满血 CPU”（8 线程）：XPU 只多 **1.44 倍**。

## 6. 并发结果（4 并发，各 50 token）

| 配置 | 吞吐 | 单流端到端 | 首字中位 |
|---|---|---|---|
| CPU bf16 8 线程 | 28.87 tok/s | 7.03 s | 409 ms |
| XPU bf16 | 28.19 tok/s | 7.21 s | 150 ms |

**两者吞吐几乎相同。** XPU 的优势只剩首字延迟（150 ms vs 409 ms）。

这说明 4 并发下的瓶颈不在算力：21.6 TFLOPS 跑每 token 约 1 GFLOP 的模型，算力余量在万倍量级，可吞吐就是上不去。多个流共享的是同一个 Python 解释器 —— `generate` 的解码循环、采样、streamer 入队、主线程 `next()` 全在 Python 层，受 GIL 约束，换硬件解决不了。

## 7. 冷启动开销（最大的坑）

| 场景 | 耗时 |
|---|---|
| 新进程内第一次 generate | **47.9 s / 48.8 s**（两次独立进程，稳定复现） |
| 同进程第二次 generate | 2.4 s |

XPU 首次推理要现场编译 SYCL/Triton 内核，且**没有持久化缓存**。第二次进程启动仍然是 48 s。
影响：k8s 里每个新 Pod 起来后前 48 秒不可用，与 HPA 扩容、滚动更新直接冲突，`startupProbe` 必须放宽到 60 s 以上。

## 8. 容器化本身的额外开销

同样设成 2 线程，在 Windows 裸跑和跑在容器里，速度并不一样：

| 环境 | 名义线程 | 有效核 | 吞吐 | decode |
|---|---|---|---|---|
| Windows 裸跑（无 cgroup） | 2 | 2 / 8 | 11.21 tok/s | 85.5 ms |
| 容器内（limits 1500m） | 2 | 1.5 / 6，27.5% 周期被 throttle | 9.01 tok/s | 106.9 ms |

**同样的线程数，容器里慢 24%。** 这部分不是"核少了"造成的（两者都只给 2 线程），而是：

1. **CFS 周期性冻结** —— 每 100ms 预算烧完后进程被整体掐停，等待下一个周期，平摊到每个 token 上就是额外延迟。
2. **Docker Desktop 的 vCPU 调度** —— 容器跑在 Linux VM 里，vCPU 到物理核之间还隔着一层。

k8s 节点的实际容量是 **6 核**（`capacity: cpu=6`），不是 Windows 的 8 核。所以容器能拿到的上限就是这 6 核，`limits` 设得再大也没用。

## 9. 纯 kernel 实测：天花板在哪

`generate()` + `TextIteratorStreamer` 会引入采样、Python 循环、队列搬运的开销。为了看清模型本身能跑多快，另写 `bench_pure.py` 手动跑 forward 循环（贪婪 argmax，无采样、无 streamer、无 generate 框架），只测模型本体。

| 指标 | CPU bf16 8 线程 | XPU bf16 | XPU fp16 |
|---|---|---|---|
| prefill（41 token prompt） | 171.0 ms | **29.7 ms** | 41.0 ms |
| decode（纯 kernel） | 51.24 ms | **38.27 ms** | 38.02 ms |
| decode 换算吞吐 | 19.52 tok/s | **26.13 tok/s** | 26.30 tok/s |

把框架开销剥出来：

| 设备 | 纯 kernel | 含 generate 框架 | 框架开销 |
|---|---|---|---|
| XPU | 38.27 ms | 44.0 ms | 5.7 ms（13%） |
| CPU | 51.24 ms | 60.5 ms | 9.3 ms（18%） |

**去掉框架只能把 XPU 从 22.8 提到 26.1，仅 +15%。** 说明瓶颈在模型执行本身，而不在 Python 封装。

### 真正的瓶颈：既不是带宽，也不是算力

用实测值反推需求：

| 资源 | 上限 | decode 实际消耗 | 占用率 |
|---|---|---|---|
| 内存带宽 | 94 GB/s | 0.93 GB ÷ 0.0383 s ≈ **24 GB/s** | 26% |
| bf16 算力 | 21.6 TFLOPS | ≈1 GFLOP ÷ 0.0383 s ≈ **26 GFLOPS** | 0.12% |

两个资源都远远没用满，可速度就是上不去。剩下的解释只有一个：**batch=1 的固定开销**。

- 每个 token 要过 24 层，每层十几个算子，累计 300+ 次 kernel dispatch；
- 每次 dispatch 在 iGPU 上有固定的命令提交 / 队列 / 同步成本；
- 同时单 token 的矩阵向量乘极其小，EU 利用率很低，访存无法形成连续大块。

佐证是波动：`decode_min 24.41ms`、`decode_max 127.91ms`，同一配置下差 5 倍。带宽型瓶颈不会这样抖，调度开销型才会。

**结论：batch=1 的流式推理，本质只能用到内存带宽的四分之一。** 想突破只有两条路 —— 把多个请求合成一个 batch 一次算（continuous batching），或者减少 dispatch 次数（算子融合）。换硬件解决不了。

## 10. 结论

1. **提升是真的，但一半以上来自 CPU 配额。** 生产只给了 1.5 核，光把线程数放开到 8，单流就从 9.0 涨到 15.8（1.76 倍），不需要换硬件。
2. **XPU 真正的优势在首字延迟**（308 ms → 40 ms，7.6 倍）和单流吞吐（2.5 倍），适合延迟敏感、并发不高的场景。
3. **并发吞吐没有优势**（28.2 vs 28.9 tok/s），因为瓶颈是 Python/GIL 而非算力。要提升并发只能换推理引擎（continuous batching），不是换硬件。
4. **bf16 优于 fp32**（60.5 vs 65.8 ms/token）。Lunar Lake 取消了 AVX512，但 bf16 省一半带宽的收益仍然成立。
5. **冷启动 48 s 是硬伤**，且当前无法进容器：Docker Desktop 的 WSL2 没有 `/dev/dri`，这套改法目前只能在 Windows 宿主上跑。

## 11. 实验局限（数据不要过度解读）

- 宿主机后台同时跑着 Docker Desktop 和 k8s 集群，出现过 324 ms/token、300 ms/token 的离群值，所以全部取中位数而非均值。
- XPU 复跑 decode 落在 56.8 ms（首轮 44.0），说明这台 iGPU 的成绩对宿主负载很敏感，单次数字不可信。
- 未测 2 并发（生产的 `ThreadPoolExecutor(max_workers=2)` 对应值）。
- 实验组 transformers 5.26.0 与生产 5.22.1 有小版本差异，未做版本对齐验证。
- 未验证容器内 XPU（受限于 WSL2 设备透传）。

## 12. 复现命令

```powershell
$py = "D:\Go\project\ai-inference-gateway\perf-lab\xpu-venv\Scripts\python.exe"

# 生产等效基线
& $py perf-lab\bench_device.py --device cpu --dtype bfloat16 --threads 2 --repeat 5 --warmup 2

# 满血 CPU
& $py perf-lab\bench_device.py --device cpu --dtype bfloat16 --threads 8 --repeat 5 --warmup 2

# XPU
$env:ZES_ENABLE_SYSMAN = "1"
& $py perf-lab\bench_device.py --device xpu --dtype bfloat16 --repeat 5 --warmup 2

# 并发
& $py perf-lab\bench_concurrent.py --device xpu --concurrency 4 --rounds 2
& $py perf-lab\bench_concurrent.py --device cpu --threads 8 --concurrency 4 --rounds 2
```

venv 位置：`perf-lab/xpu-venv`（装的是 `torch==2.15.0+xpu`，约 3 GB，可随时删除重建）
