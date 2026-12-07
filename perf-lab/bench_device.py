"""
CPU / XPU 对照基准测试

设计约束（和生产端对齐）：
  - 同一个模型目录、同一个 prompt、同一个 max_new_tokens
  - do_sample=True / temperature=0.7，与 grpc_server.py 的 generation_kwargs 一致
  - 走 TextIteratorStreamer，和生产一样"每生成一个 token 就交给上层"

测量点：
  t0            发起 generate
  stamps[0]     第一个 token 到达 → 首字延迟（prefill + 第一次 decode + 排队）
  stamps[-1]    最后一个 token 到达
  total         generate 线程 join 完成 → 端到端

用法：
  python bench_device.py --device cpu --dtype float32 --repeat 5
  python bench_device.py --device xpu --dtype bfloat16 --repeat 5
"""

import argparse
import statistics
import time
from threading import Thread

import torch
from transformers import AutoModelForCausalLM, AutoTokenizer, TextIteratorStreamer

MODEL_PATH = r"D:\Go\project\ai-inference-gateway\python-service\qwen-model"

DTYPES = {
    "float32": torch.float32,
    "float16": torch.float16,
    "bfloat16": torch.bfloat16,
}


def sync(device):
    """XPU 是异步队列，不同步就计时会假快；CPU 是同步的，无需操作。"""
    if device == "xpu":
        torch.xpu.synchronize()


def one_run(model, tokenizer, prompt, max_new_tokens, device):
    messages = [{"role": "user", "content": prompt}]
    text = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
    inputs = tokenizer(text, return_tensors="pt")
    inputs = {k: v.to(device) for k, v in inputs.items()}

    streamer = TextIteratorStreamer(tokenizer, skip_prompt=True, skip_special_tokens=True)
    kwargs = dict(
        **inputs,
        streamer=streamer,
        max_new_tokens=max_new_tokens,
        do_sample=True,
        temperature=0.7,
    )

    # 每步都要落一次 Python 层，这是生产真实路径，不能为了刷分绕开
    t0 = time.perf_counter()
    th = Thread(target=model.generate, kwargs=kwargs)
    th.start()

    stamps = []
    n_tokens = 0
    for _ in streamer:
        sync(device)
        stamps.append(time.perf_counter() - t0)
        n_tokens += 1

    th.join()
    sync(device)
    total = time.perf_counter() - t0

    ttft = stamps[0] if stamps else float("nan")
    if len(stamps) > 1:
        decode_intervals = [stamps[i] - stamps[i - 1] for i in range(1, len(stamps))]
        decode_mean = statistics.mean(decode_intervals)
    else:
        decode_mean = float("nan")

    return {
        "ttft": ttft,
        "total": total,
        "tokens": n_tokens,
        "decode_mean": decode_mean,
        "tps": n_tokens / total if total > 0 else 0.0,
    }


def pct(values, q):
    if not values:
        return float("nan")
    s = sorted(values)
    idx = min(int(round((len(s) - 1) * q)), len(s) - 1)
    return s[idx]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--device", default="cpu", choices=["cpu", "xpu"])
    ap.add_argument("--dtype", default="float32", choices=list(DTYPES))
    ap.add_argument("--max-new-tokens", type=int, default=50)
    ap.add_argument("--repeat", type=int, default=5)
    ap.add_argument("--warmup", type=int, default=2)
    ap.add_argument("--threads", type=int, default=0,
                    help="torch CPU 线程数；0 表示沿用默认。生产容器 limits.cpu=1500m，torch 实际看到 2")
    ap.add_argument("--prompt", default="用三句话解释什么是 gRPC 流式传输。")
    args = ap.parse_args()

    # 必须在加载模型之前设置，否则 BLAS 已经用默认线程数初始化了
    if args.threads > 0:
        torch.set_num_threads(args.threads)

    if args.device == "xpu" and not torch.xpu.is_available():
        raise SystemExit("torch.xpu.is_available() == False，这台机器跑不了 XPU")

    print(f"[env] torch {torch.__version__}  device={args.device}  dtype={args.dtype}")
    if args.device == "xpu":
        print(f"[env] xpu count={torch.xpu.device_count()}  name={torch.xpu.get_device_name(0)}")
    print(f"[env] threads={torch.get_num_threads()}")

    t_load0 = time.perf_counter()
    tokenizer = AutoTokenizer.from_pretrained(MODEL_PATH)
    model = AutoModelForCausalLM.from_pretrained(MODEL_PATH, dtype=DTYPES[args.dtype])
    model = model.to(args.device)
    model.eval()
    sync(args.device)
    load_s = time.perf_counter() - t_load0
    print(f"[env] load+dtype_cast+to({args.device}): {load_s:.2f}s")

    if args.device == "xpu":
        print(f"[mem] xpu allocated={torch.xpu.memory_allocated()/2**30:.3f} GiB  "
              f"reserved={torch.xpu.memory_reserved()/2**30:.3f} GiB")

    # warmup：首次跑有内核编译/内存池分配，必须丢掉
    for i in range(args.warmup):
        r = one_run(model, tokenizer, args.prompt, args.max_new_tokens, args.device)
        print(f"[warmup {i+1}] ttft={r['ttft']:.3f}s total={r['total']:.3f}s tokens={r['tokens']}")

    runs = []
    for i in range(args.repeat):
        r = one_run(model, tokenizer, args.prompt, args.max_new_tokens, args.device)
        runs.append(r)
        print(f"[run {i+1}] ttft={r['ttft']:.3f}s total={r['total']:.3f}s "
              f"tokens={r['tokens']} decode={r['decode_mean']*1000:.1f}ms/tok tps={r['tps']:.2f}")

    ttfts = [r["ttft"] for r in runs]
    totals = [r["total"] for r in runs]
    decodes = [r["decode_mean"] for r in runs]
    tok_counts = [r["tokens"] for r in runs]

    print("\n=== summary ===")
    print(f"device={args.device} dtype={args.dtype} repeat={args.repeat} "
          f"max_new_tokens={args.max_new_tokens}")
    print(f"tokens_generated   median={statistics.median(tok_counts):.0f}")
    print(f"TTFT      median={statistics.median(ttfts)*1000:.1f}ms  "
          f"p90={pct(ttfts,0.9)*1000:.1f}ms  min={min(ttfts)*1000:.1f}ms")
    print(f"decode    median={statistics.median(decodes)*1000:.2f}ms/token")
    print(f"total     median={statistics.median(totals):.3f}s  "
          f"p90={pct(totals,0.9):.3f}s  min={min(totals):.3f}s")
    print(f"throughput median={statistics.median([r['tps'] for r in runs]):.2f} tok/s")


if __name__ == "__main__":
    main()
