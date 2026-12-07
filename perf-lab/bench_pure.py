"""
纯 kernel 基准：绕开 generate() / TextIteratorStreamer 框架，手动跑 forward 循环。

目的：把"模型本身算一个 token 要多久"和"框架开销有多大"分开。
  - 第一次 forward  = prefill（整个 prompt 一遍）
  - 后续每次 forward = decode（单 token，走 KV cache，贪婪取 argmax）

和 bench_device.py 的 generate 结果对比：
  generate_decode - pure_decode = 采样 + streamer + Python 循环的开销
"""

import statistics
import time

import torch
from transformers import AutoModelForCausalLM, AutoTokenizer

MODEL_PATH = r"D:\Go\project\ai-inference-gateway\python-service\qwen-model"

DTYPES = {
    "float32": torch.float32,
    "float16": torch.float16,
    "bfloat16": torch.bfloat16,
}


def sync(device):
    if device == "xpu":
        torch.xpu.synchronize()


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--device", default="xpu", choices=["cpu", "xpu"])
    ap.add_argument("--dtype", default="bfloat16", choices=list(DTYPES))
    ap.add_argument("--threads", type=int, default=0)
    ap.add_argument("--max-new-tokens", type=int, default=50)
    ap.add_argument("--warmup", type=int, default=3)
    ap.add_argument("--repeat", type=int, default=3)
    ap.add_argument("--prompt", default="用三句话解释什么是 gRPC 流式传输。")
    args = ap.parse_args()

    if args.threads > 0:
        torch.set_num_threads(args.threads)

    tokenizer = AutoTokenizer.from_pretrained(MODEL_PATH)
    model = AutoModelForCausalLM.from_pretrained(MODEL_PATH, dtype=DTYPES[args.dtype])
    model = model.to(args.device)
    model.eval()
    sync(args.device)

    messages = [{"role": "user", "content": args.prompt}]
    text = tokenizer.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
    inputs = tokenizer(text, return_tensors="pt")
    input_ids = inputs["input_ids"].to(args.device)
    prompt_len = input_ids.shape[1]

    def run_once():
        past = None
        cur = input_ids
        prefill_t = None
        decode_ts = []
        with torch.no_grad():
            for i in range(args.max_new_tokens):
                if args.device == "xpu":
                    torch.xpu.synchronize()
                t0 = time.perf_counter()
                out = model(input_ids=cur, past_key_values=past, use_cache=True)
                sync(args.device)
                dt = time.perf_counter() - t0
                if i == 0:
                    prefill_t = dt
                else:
                    decode_ts.append(dt)
                past = out.past_key_values
                cur = out.logits[:, -1:].argmax(dim=-1)
        return prefill_t, decode_ts

    print(f"[env] device={args.device} dtype={args.dtype} threads={torch.get_num_threads()} "
          f"prompt_tokens={prompt_len}")

    for i in range(args.warmup):
        p, d = run_once()
        print(f"[warmup {i+1}] prefill={p*1000:.1f}ms decode_avg={statistics.mean(d)*1000:.2f}ms")

    results = []
    for i in range(args.repeat):
        p, d = run_once()
        results.append((p, d))
        print(f"[run {i+1}] prefill={p*1000:.1f}ms decode_avg={statistics.mean(d)*1000:.2f}ms "
              f"decode_min={min(d)*1000:.2f}ms decode_max={max(d)*1000:.2f}ms")

    prefill_med = statistics.median([r[0] for r in results])
    decode_med = statistics.median([statistics.mean(r[1]) for r in results])
    print("\n=== summary ===")
    print(f"prefill (prompt {prompt_len} tokens) median={prefill_med*1000:.1f}ms")
    print(f"decode  (pure kernel, no sampling, no streamer) median={decode_med*1000:.2f}ms/token "
          f"-> {1/decode_med:.2f} tok/s")


if __name__ == "__main__":
    main()
