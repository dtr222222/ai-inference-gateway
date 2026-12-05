package main

import (
	"bufio"
	"bytes"
	"encoding/json"
	"flag"
	"fmt"
	"log/slog"
	"math"
	"net/http"
	"os"
	"slices"
	"strings"
	"sync"
	"time"
)

// TODO: 队列监测扩容

var client = &http.Client{
	Timeout: 120 * time.Second,
	Transport: &http.Transport{
		DisableKeepAlives:   true,
		MaxIdleConns:        100,
		MaxIdleConnsPerHost: 100,
	},
}

type Request struct {
	Prompt string `json:"prompt"`
}

// result 每个 worker 独占一个，不需要加锁
type result struct {
	first []int64 // 首字延迟，毫秒
	end   []int64 // 整条流耗时，毫秒
	ok    int64
	fail  int64
}

func worker(url string, jsonData []byte, deadline time.Time, res *result) {
	// 上游挂掉时失败是瞬时的，不限流会把日志刷满、把 CPU 烧在重连上
	const (
		maxErrLog = 3
		errDelay  = 100 * time.Millisecond
	)

	for time.Now().Before(deadline) {
		start := time.Now()

		resp, err := client.Post(url, "application/json", bytes.NewBuffer(jsonData))
		if err != nil {
			if res.fail < maxErrLog {
				slog.Error("请求失败", "error", err)
			}
			res.fail++
			time.Sleep(errDelay)
			continue
		}

		var (
			first     int64
			streamErr bool
		)

		scanner := bufio.NewScanner(resp.Body)
		for scanner.Scan() {
			line := scanner.Text()
			if line == "" {
				continue
			}
			if first == 0 {
				first = time.Since(start).Milliseconds()
			}
			if strings.HasPrefix(line, "event: stream_error") {
				streamErr = true
			}
		}
		scanErr := scanner.Err()
		resp.Body.Close()

		if resp.StatusCode != http.StatusOK || streamErr || scanErr != nil {
			if res.fail < maxErrLog {
				slog.Error("响应异常", "status", resp.StatusCode, "stream_error", streamErr, "scan", scanErr)
			}
			res.fail++
			time.Sleep(errDelay)
			continue
		}

		res.ok++
		res.end = append(res.end, time.Since(start).Milliseconds())
		if first > 0 {
			res.first = append(res.first, first)
		}
	}
}

// percentile 用 nearest-rank 法：第 p 百分位取排序后 ceil(p%*n)-1 处的值
func percentile(sorted []int64, p float64) int64 {
	if len(sorted) == 0 {
		return 0
	}
	idx := int(math.Ceil(p/100*float64(len(sorted)))) - 1
	idx = max(0, min(idx, len(sorted)-1))
	return sorted[idx]
}

func summary(name string, data []int64) string {
	if len(data) == 0 {
		return fmt.Sprintf("%s  n=0（无样本）", name)
	}
	slices.Sort(data)
	return fmt.Sprintf("%s  n=%d  P50=%dms  P90=%dms  P99=%dms  min=%dms  max=%dms",
		name, len(data),
		percentile(data, 50), percentile(data, 90), percentile(data, 99),
		data[0], data[len(data)-1])
}

func main() {
	url := flag.String("url", "http://go-service:8080/api/chat", "网关地址")
	concurrency := flag.Int("concurrency", 10, "并发 worker 数")
	duration := flag.Duration("duration", 5*time.Minute, "压测时长")
	prompt := flag.String("prompt", "写一首短诗", "请求的 prompt")
	flag.Parse()

	jsonData, err := json.Marshal(Request{Prompt: *prompt})
	if err != nil {
		fmt.Println("序列化失败:", err)
		os.Exit(1)
	}

	results := make([]result, *concurrency)
	deadline := time.Now().Add(*duration)

	var wg sync.WaitGroup
	for i := range results {
		wg.Go(func() {
			worker(*url, jsonData, deadline, &results[i])
		})
	}

	begin := time.Now()
	wg.Wait()
	elapsed := time.Since(begin)

	var (
		first, end []int64
		ok, fail   int64
	)
	for _, r := range results {
		first = append(first, r.first...)
		end = append(end, r.end...)
		ok += r.ok
		fail += r.fail
	}

	fmt.Printf("配置    并发=%d  时长=%s  目标=%s\n", *concurrency, *duration, *url)
	fmt.Printf("总量    请求=%d  成功=%d  失败=%d  耗时=%.1fs  RPS=%.2f\n",
		ok+fail, ok, fail, elapsed.Seconds(), float64(ok)/elapsed.Seconds())
	fmt.Println(summary("首字延迟", first))
	fmt.Println(summary("总延迟  ", end))
}
