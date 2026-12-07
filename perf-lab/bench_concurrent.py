"""
并发基准：同一设备上 N 个流同时跑，看吞吐能不能叠加。

为什么必须测这个：
  单流延迟低 ≠ 吞吐高。生产是 10 并发，如果多个流在同一个 GPU 上
  互相抢占、解码间隔翻倍，那总吞吐并不会涨。GPU 的价值在于
  "并发时更容易打满"，CPU 的价值在于"每核独立、不互相干扰"。
"""

import argparse
import statistics
import time
from concurrent.futures import ThreadPoolExecutor

import torch
from transformers import AutoModelForCausalLM, AutoTokenizer, TextIteratorStreamer

from bench_device import DTYPES, MODEL_PATH, sync


def one_stream(model, tokenizer, prompt, max_new_tokens, device):
    messages = [{"role": "user", "content": prompt}]
    text = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
    inputs = tokenizer(text, return_tensors="pt")
    inputs = {k: v.to(device) for k, v in inputs.items()}

    streamer = TextIteratorStreamer(tokenizer, skip_prompt=True, skip_special_tokens=True)
    kwargs = dict(**inputs, streamer=streamer, max_new_tokens=max_new_tokens,
                  do_sample=True, temperature=0.7)

    t0 = time.perf_counter()
    from threading import Thread
    th = Thread(target=model.generate, kwargs=kwargs)
    th.start()

    stamps = []
    for _ in streamer:
        sync(device)
        stamps.append(time.perf_counter() - t0)
    th.join()
    sync(device)
    total = time.perf_counter() - t0
    return {"ttft": stamps[0] if stamps else float("nan"), "total": total, "tokens": len(stamps)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--device", default="xpu", choices=["cpu", "xpu"])
    ap.add_argument("--dtype", default="bfloat16", choices=list(DTYPES))
    ap.add_argument("--threads", type=int, default=0)
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--rounds", type=int, default=2)
    ap.add_argument("--max-new-tokens", type=int, default=50)
    ap.add_argument("--prompt", default="用三句话解释什么是 gRPC 流式传输。")
    args = ap.parse_args()

    if args.threads > 0:
        torch.set_num_threads(args.threads)

    tokenizer = AutoTokenizer.from_pretrained(MODEL_PATH)
    model = AutoModelForCausalLM.from_pretrained(MODEL_PATH, dtype=DTYPES[args.dtype])
    model = model.to(args.device)
    model.eval()
    sync(args.device)

    # 冷启动那 40 多秒的 JIT 必须先跑掉，否则会算进并发结果里
    print(f"[warmup] 预热中（XPU 首次 JIT 需要 40s 左右）...")
    one_stream(model, tokenizer, args.prompt, args.max_new_tokens, args.device)
    one_stream(model, tokenizer, args.prompt, args.max_new_tokens, args.device)

    print(f"[env] device={args.device} dtype={args.dtype} threads={torch.get_num_threads()} "
          f"concurrency={args.concurrency}")

    for r in range(args.rounds):
        wall0 = time.perf_counter()
        with ThreadPoolExecutor(max_workers=args.concurrency) as ex:
            futs = [ex.submit(one_stream, model, tokenizer, args.prompt,
                              args.max_new_tokens, args.device)
                    for _ in range(args.concurrency)]
            results = [f.result() for f in futs]
        wall = time.perf_counter() - wall0

        total_tokens = sum(x["tokens"] for x in results)
        ttfts = [x["ttft"] for x in results]
        totals = [x["total"] for x in results]
        print(f"[round {r+1}] wall={wall:.2f}s  tokens={total_tokens}  "
              f"throughput={total_tokens/wall:.2f} tok/s  "
              f"ttft_median={statistics.median(ttfts)*1000:.0f}ms  "
              f"ttft_max={max(ttfts)*1000:.0f}ms  "
              f"stream_total_median={statistics.median(totals):.2f}s")


if __name__ == "__main__":
    main()
