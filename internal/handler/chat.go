package handler

import (
	chat "ai-inference-gateway/pb"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"

	"github.com/gin-gonic/gin"
)

// ChatRequest 这里的结构体需要与 python 的 GenRequest对应
// 用来接收客户端传来的 JSON
type ChatRequest struct {
	Prompt string `json:"prompt"`
}

type ChatResponse struct {
	Token        string `json:"token"`
	FinishReason string `json:"finish_reason"`
}

// ChatHandler 每一个错误客户端和服务端两端都要记录到
// 客户端模糊，服务端详尽

type ChatErrorFrame struct {
	Err   string `json:"error"`
	ReqID string `json:"req_id"`
}

func PrintErrorFrame(c *gin.Context, flusher http.Flusher, msg, reqId string) {
	// 字段全为 string，Marshal 不会失败
	jsonData, _ := json.Marshal(ChatErrorFrame{
		Err:   msg,
		ReqID: reqId,
	})
	fmt.Fprintf(c.Writer, "event: stream_error\ndata: %s\n\n", jsonData)
	flusher.Flush()
}

func ChatHandler(client chat.ChatServiceClient) gin.HandlerFunc {
	return func(c *gin.Context) {
		myRequest := ChatRequest{}

		// 获取客户端发来的 json 格式请求并解析到 myRequest 上
		if err := c.ShouldBindJSON(&myRequest); err != nil {
			slog.Error("failed to parse JSON request body", "error", err)
			c.JSON(http.StatusBadRequest, "Bad Request")
			return
		}

		// 拿 id
		rawReqID, exist := c.Get("req_id")
		var ReqID string
		if exist {
			ReqID = rawReqID.(string)
		}

		// 设置 SSE 响应头
		// 在写第一行数据之前，得告诉浏览器：这是一个流，如果没这句，浏览器会转圈圈，直到全部生成完才会返回
		// 下面的是告诉浏览器和一些代理不要缓存这个流，否则可能会导致前端一直卡住，直到断联才能看到所有回复
		c.Header("Content-Type", "text/event-stream")
		c.Header("Cache-Control", "no-cache")
		flusher := c.Writer.(http.Flusher)

		req := &chat.ChatRequest{
			RequestId: ReqID,
			Prompt:    myRequest.Prompt,
		}

		streamer, err := client.StreamChat(c.Request.Context(), req)
		if err != nil {
			slog.Error("failed to receive the response", "error", err)
			c.JSON(500, "")
			return
		}

		for {
			// 接受流
			response, err := streamer.Recv()

			// 判断回复是否结束
			if err == io.EOF {
				slog.Error("io eof", "error", err, "id", ReqID)
				PrintErrorFrame(c, flusher, "internal", ReqID)
				break
			}

			// 处理客户端断开连接
			if errors.Is(c.Request.Context().Err(), context.Canceled) {
				// 客户主动断联
				slog.Info("client server disconnected", "error", c.Request.Context().Err(), "id", ReqID)
				break
			}

			// 处理 grpc 返回的错误
			if err != nil {
				// 这个得 slog 错误
				slog.Error("something goes wrong", "id", ReqID, "error", err)
				PrintErrorFrame(c, flusher, "internal", ReqID)
				break
			}

			// 构造 json 格式数据
			chatResp := ChatResponse{
				Token:        response.Token,
				FinishReason: response.FinishReason,
			}

			// 通道、复杂类型以及函数的值无法被编码到 JSON 中。尝试将这些值编码会导致 Marshal 抛出 UnsupportedTypeError 错误。
			jsonData, err := json.Marshal(chatResp)
			if err != nil {
				slog.Error("failed to marshal", "error", err)
				break
			}

			// byte 数组可以直接被 Sprintf 打印
			// 把消息推到前端
			fmt.Fprintf(c.Writer, "data: %s\n\n", jsonData)
			flusher.Flush()

			// finish_reason 非空代表这一帧是结束帧：stop(自然结束) / length(被 max_new_tokens 截断)
			if response.FinishReason != "" {
				break
			}
		}
	}
}
