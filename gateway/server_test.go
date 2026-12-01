package main

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

type fakePinger struct{ err error }

func (f fakePinger) Ping(context.Context) error { return f.err }

func TestRoutes(t *testing.T) {
	down := errors.New("connection refused")

	tests := []struct {
		name     string
		method   string
		path     string
		redisErr error
		wantCode int
		wantBody string
	}{
		{"healthz", "GET", "/healthz", nil, http.StatusOK, `{"status":"ok"}`},
		{"healthz ignores redis", "GET", "/healthz", down, http.StatusOK, `{"status":"ok"}`},
		{"readyz redis up", "GET", "/readyz", nil, http.StatusOK, `{"status":"ready"}`},
		{"readyz redis down", "GET", "/readyz", down, http.StatusServiceUnavailable, `{"status":"unavailable"}`},
		{"webhook unsigned", "POST", "/webhooks/github", nil, http.StatusUnauthorized, `{"status":"unauthorized"}`},
		{"webhook wrong method", "GET", "/webhooks/github", nil, http.StatusMethodNotAllowed, ""},
		{"unknown path", "GET", "/nope", nil, http.StatusNotFound, ""},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			handler := newHandler(fakePinger{tt.redisErr}, &fakeQueue{}, []byte(testSecret))
			rec := httptest.NewRecorder()
			handler.ServeHTTP(rec, httptest.NewRequest(tt.method, tt.path, strings.NewReader("{}")))

			if rec.Code != tt.wantCode {
				t.Fatalf("status = %d, want %d", rec.Code, tt.wantCode)
			}
			if tt.wantBody == "" {
				return
			}
			if got := strings.TrimSpace(rec.Body.String()); got != tt.wantBody {
				t.Errorf("body = %s, want %s", got, tt.wantBody)
			}
			if got := rec.Header().Get("Content-Type"); got != "application/json" {
				t.Errorf("Content-Type = %q, want application/json", got)
			}
		})
	}
}
