import threading

import grpc
from concurrent import futures

from pb import chat_pb2, chat_pb2_grpc
from transformers import AutoTokenizer, AutoModelForCausalLM, TextIteratorStreamer, StoppingCriteria
from threading import Thread
import socket

path = "qwen-model"
tokenizer = AutoTokenizer.from_pretrained(path)
model = AutoModelForCausalLM.from_pretrained(path)

# 从 go 端定义的参数在哪里获取: 从 request 里获取

class CancelCriteria(StoppingCriteria):
    def __init__(self, cancel_event):
        self.cancel_event = cancel_event

    def __call__(self, input_ids, scores, **kwargs):
        return self.cancel_event.is_set()

class ChatService(chat_pb2_grpc.ChatServiceServicer):
    def StreamChat(self, request, context):
        # 测试打印信息
        print(socket.gethostname(), request.request_id)
        # 构建标准的对话信息
        messages = [
            {"role": "user", "content": request.prompt}
        ]
        # 让 tokenizer 自动套用 Qwen 的对话模板
        text = tokenizer.apply_chat_template(
            messages,
            tokenize=False,
            add_generation_prompt=True

        )
        inputs = tokenizer(text, return_tensors="pt")
        streamer = TextIteratorStreamer(tokenizer, skip_prompt=True, skip_special_tokens=True)
        cancel_event = threading.Event()
        criteria = CancelCriteria(cancel_event)
        generation_kwargs = dict(
            **inputs,
            streamer=streamer,
            max_new_tokens=50,
            stopping_criteria=[criteria],
            do_sample=True,
            temperature=0.7,
        )
        # 这个 thread 会再开一个线程跑模型
        containerExp = []
        containerRes = []
        def threadFunc(model, kwargs, streamer, containerExp, containerRes):
            try:
                containerRes.append(model.generate(**kwargs))
            except Exception as e:
                containerExp.append(e)
                streamer.end()

        thread = Thread(target=threadFunc, kwargs={"model": model, "kwargs": generation_kwargs,
                                                   "streamer": streamer, "containerExp": containerExp,
                                                   "containerRes": containerRes})
        thread.start()

        while True:
            try:
                token = next(streamer)

                if not context.is_active():
                    cancel_event.set()
                    break
                yield chat_pb2.ChatResponse(
                    request_id=request.request_id,
                    token=token,
                    finish_reason="",
                    error_msg=""
                )
            except StopIteration:
                # 保证返回值真的能够被写进去
                '''
                generate 内部生成完最后一个 token，往 streamer 队列里写入“结束”信号
                主循环的 next(streamer) 立刻抛 StopIteration，跳出
                与此同时，generate 才刚要把返回值返回到 threadFunc
                threadFunc 才执行 containerRes.append(model.generate(**kwargs))
                '''
                thread.join()

                # 先分流：异常时 containerRes 一定是空的，必须先判断
                if len(containerExp) != 0:
                    context.abort(grpc.StatusCode.INTERNAL, str(containerExp[0]))

                # 判断是自然结束还是撞了 max_new_tokens
                eos = model.generation_config.eos_token_id
                if isinstance(eos, int):
                    eos = [eos]

                last_token = containerRes[0][-1][-1]
                finish_reason = "stop" if last_token in eos else "length"

                yield chat_pb2.ChatResponse(
                    request_id=request.request_id,
                    token="",
                    finish_reason=finish_reason,
                    error_msg=""
                )
                break


def serve():
    # grpc.server 用来创建 gRPC服务器实例， 线性池：futures.ThreadPoolExecutor(max_workers=10)，总共准备了10个线程
    # 比如 go 端发来十个并发请求，grpc 会分配这 10 个线程去分别执行stream chat函数
    server_options = [
        ("grpc.max_connection_age_ms", 60000),
        # grace 只决定旧连接何时真正关闭，不影响 GOAWAY 何时发出（age 决定），
        # 所以拉长它不拖慢扩容，只是给在跑的流更多时间。
        # 依据：实测单流总延迟 P99 65s，grace 取 2 倍余量
        ("grpc.max_connection_age_grace_ms", 120000),
    ]

    server = grpc.server(futures.ThreadPoolExecutor(max_workers=2), options=server_options)
    # 这个函数的作用是绑定，以后收到的请求都交给类里的 StreamChat方法处理
    chat_pb2_grpc.add_ChatServiceServicer_to_server(ChatService(), server)
    # 绑定端口，这里的 insecure表示不加密（明文传输），但之后必须得改
    server.add_insecure_port('[::]:50051')
    # 开始监听窗口
    server.start()
    # 如果没有这一句，程序执行完 start() 后就会直接退出（进程结束）。加上这句，主线程就会在这里死等（挂起），直到你按 Ctrl+C 把服务器关掉。
    server.wait_for_termination()

if __name__ == '__main__':
    serve()