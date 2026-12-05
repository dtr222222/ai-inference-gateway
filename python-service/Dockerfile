FROM python:3.11-slim

# 设置镜像源，hugging face 的transformers中的代码会获取这个环境变量
ENV HF_ENDPOINT=https://hf-mirror.com

# 设置不生成 .pyc 文件，让控制台输出直接打印（不缓存）
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .

# 把 pip 下载的缓存文件删除
RUN pip install --no-cache-dir -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple

# 模型权重单独一层（约 988MB）。放在源码之前，改代码时这一层可以命中缓存，
# 不必每次重新拷贝整个模型
COPY qwen-model ./qwen-model

# 业务代码放最后一层：这部分改动最频繁，缓存失效的代价最小
COPY pb ./pb
COPY *.py ./

EXPOSE 50051

CMD ["python", "grpc_server.py"]