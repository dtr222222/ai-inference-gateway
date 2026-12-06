package middleware

import (
	"ai-inference-gateway/internal/handler"
	"net/http/httptest"
	"sync/atomic"
	"testing"

	"github.com/gin-gonic/gin"
)

func TestShutdownMiddleware(t *testing.T) {
	var isShuttingDown atomic.Bool
	gin.SetMode(gin.TestMode)
	router := gin.New()
	router.Use(ShutdownMiddleware(&isShuttingDown))
	router.GET("/healthz", handler.HealthHandler())
	router.GET("/readyz", handler.ReadyHandler(&isShuttingDown))

	isShuttingDown.Store(false)

	w1 := httptest.NewRecorder()
	w2 := httptest.NewRecorder()
	req1 := httptest.NewRequest("GET", "/healthz", nil)
	req2 := httptest.NewRequest("GET", "/readyz", nil)
	router.ServeHTTP(w1, req1)
	router.ServeHTTP(w2, req2)

	if w1.Code != 200 {
		t.Errorf("w1 want 200, got %v", w1.Code)
	}

	if w2.Code != 200 {
		t.Errorf("w2 want 200, got %v", w2.Code)
	}

	isShuttingDown.Store(true)

	w3 := httptest.NewRecorder()
	w4 := httptest.NewRecorder()
	req3 := httptest.NewRequest("GET", "/healthz", nil)
	req4 := httptest.NewRequest("GET", "/readyz", nil)
	router.ServeHTTP(w3, req3)
	router.ServeHTTP(w4, req4)

	if w3.Code != 200 {
		t.Errorf("w3 want 200, got %v", w3.Code)
	}

	if w4.Code != 503 {
		t.Errorf("w4 does want 503, got %v", w4.Code)
	}
}
