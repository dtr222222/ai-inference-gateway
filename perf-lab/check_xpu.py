import time

import torch

print("torch:", torch.__version__)
print("xpu available:", torch.xpu.is_available())
print("xpu count:", torch.xpu.device_count())

if not torch.xpu.is_available():
    raise SystemExit(1)

print("device name:", torch.xpu.get_device_name(0))
print("props:", torch.xpu.get_device_properties(0))

a = torch.randn(1024, 1024, dtype=torch.bfloat16, device="xpu")
b = torch.randn(1024, 1024, dtype=torch.bfloat16, device="xpu")
for _ in range(3):
    c = a @ b
torch.xpu.synchronize()

t0 = time.perf_counter()
for _ in range(50):
    c = a @ b
torch.xpu.synchronize()
dt = time.perf_counter() - t0
print(f"bf16 matmul 1024x1024x1024 x50: {dt:.3f}s -> {50 * 2 * 1024**3 / dt / 1e12:.2f} TFLOPS")

# 内存带宽粗测：大张量拷贝，统一内存下这是 decode 阶段的真实瓶颈
x = torch.empty(256 * 1024 * 1024, dtype=torch.uint8, device="xpu")  # 256MB
y = torch.empty_like(x)
torch.xpu.synchronize()
t0 = time.perf_counter()
for _ in range(20):
    y.copy_(x)
torch.xpu.synchronize()
dt = time.perf_counter() - t0
gb = 20 * 2 * x.numel() / 1e9
print(f"copy bandwidth: {gb / dt:.1f} GB/s")
