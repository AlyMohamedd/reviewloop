package main

import (
	"bytes"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"testing/iotest"
)

const testSecret = "test-secret"

// captureLogs redirects the default logger to a buffer for one test.
func captureLogs(t *testing.T) *bytes.Buffer {
	t.Helper()
	var buf bytes.Buffer
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(&buf, nil)))
	t.Cleanup(func() { slog.SetDefault(previous) })
	return &buf
}

func postWebhook(secret string, body io.Reader, signature string) *httptest.ResponseRecorder {
	req := httptest.NewRequest("POST", "/webhooks/github", body)
	req.Header.Set("X-GitHub-Delivery", "delivery-123")
	if signature != "" {
		req.Header.Set("X-Hub-Signature-256", signature)
	}
	rec := httptest.NewRecorder()
	newHandler(fakePinger{}, &fakeQueue{}, []byte(secret)).ServeHTTP(rec, req)
	return rec
}

func TestWebhookSignature(t *testing.T) {
	const body = `{"action":"opened"}`
	valid := sign(testSecret, body)
	const unauthorized = `{"status":"unauthorized"}`
	// postWebhook sends no X-GitHub-Event, so an authentic request is ignored.
	const authentic = `{"status":"ignored"}`

	tests := []struct {
		name      string
		secret    string
		body      string
		signature string
		wantCode  int
		wantBody  string
	}{
		{"valid signature", testSecret, body, valid, http.StatusOK, authentic},
		// Nothing is parsed before or during verification.
		{"valid signature, body is not JSON", testSecret, "not json", sign(testSecret, "not json"), http.StatusOK, authentic},
		{"wrong signature", testSecret, body, sign("other-secret", body), http.StatusUnauthorized, unauthorized},
		{"missing header", testSecret, body, "", http.StatusUnauthorized, unauthorized},
		{"malformed header", testSecret, body, "sha256=not-hex", http.StatusUnauthorized, unauthorized},
		{"body altered after signing", testSecret, `{"action":"closed"}`, valid, http.StatusUnauthorized, unauthorized},
		{"unsigned malformed JSON", testSecret, "not json", "", http.StatusUnauthorized, unauthorized},
		{"empty secret", "", body, valid, http.StatusUnauthorized, unauthorized},
		{"empty secret, signed with empty key", "", body, sign("", body), http.StatusUnauthorized, unauthorized},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			logs := captureLogs(t)
			rec := postWebhook(tt.secret, strings.NewReader(tt.body), tt.signature)

			if rec.Code != tt.wantCode {
				t.Fatalf("status = %d, want %d", rec.Code, tt.wantCode)
			}
			if got := strings.TrimSpace(rec.Body.String()); got != tt.wantBody {
				t.Errorf("body = %s, want %s", got, tt.wantBody)
			}
			assertLogsClean(t, logs.String(), tt.secret, tt.signature, sign(tt.secret, tt.body))
		})
	}
}

// assertLogsClean checks the delivery ID is logged and no secret material is.
func assertLogsClean(t *testing.T, logs, secret string, signatures ...string) {
	t.Helper()
	if !strings.Contains(logs, `"delivery_id":"delivery-123"`) {
		t.Errorf("log lacks delivery_id: %s", logs)
	}
	if secret != "" && strings.Contains(logs, secret) {
		t.Errorf("log contains the secret: %s", logs)
	}
	for _, signature := range signatures {
		digest := strings.TrimPrefix(signature, "sha256=")
		if digest != "" && strings.Contains(logs, digest) {
			t.Errorf("log contains a signature: %s", logs)
		}
	}
}

func TestWebhookBodyLimit(t *testing.T) {
	atLimit := strings.Repeat("a", maxBodyBytes)
	overLimit := atLimit + "a"

	tests := []struct {
		name      string
		body      string
		signature string
		wantCode  int
	}{
		{"at the limit", atLimit, sign(testSecret, atLimit), http.StatusOK},
		{"over the limit, signed", overLimit, sign(testSecret, overLimit), http.StatusRequestEntityTooLarge},
		{"over the limit, unsigned", overLimit, "", http.StatusRequestEntityTooLarge},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			captureLogs(t)
			rec := postWebhook(testSecret, strings.NewReader(tt.body), tt.signature)
			if rec.Code != tt.wantCode {
				t.Fatalf("status = %d, want %d", rec.Code, tt.wantCode)
			}
		})
	}
}

// endless yields bytes forever and counts how many were taken.
type endless struct{ read int }

func (e *endless) Read(p []byte) (int, error) {
	e.read += len(p)
	return len(p), nil
}

func TestWebhookStopsReadingAtTheLimit(t *testing.T) {
	captureLogs(t)
	body := &endless{}
	if rec := postWebhook(testSecret, body, ""); rec.Code != http.StatusRequestEntityTooLarge {
		t.Fatalf("status = %d, want 413", rec.Code)
	}
	if body.read > maxBodyBytes+1 {
		t.Errorf("read %d bytes, want at most %d", body.read, maxBodyBytes+1)
	}
}

func TestWebhookBodyReadError(t *testing.T) {
	captureLogs(t)
	rec := postWebhook(testSecret, iotest.ErrReader(errors.New("connection reset")), "")
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("status = %d, want 400", rec.Code)
	}
}

func TestWebhookSecretFromEnv(t *testing.T) {
	tests := []struct {
		name     string
		value    string
		wantWarn bool
	}{
		{"set", testSecret, false},
		{"empty", "", true},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			t.Setenv("WEBHOOK_SECRET", tt.value)
			logs := captureLogs(t)

			if got := string(webhookSecret()); got != tt.value {
				t.Errorf("secret = %q, want %q", got, tt.value)
			}
			warned := strings.Contains(logs.String(), `"level":"WARN"`) &&
				strings.Contains(logs.String(), "WEBHOOK_SECRET")
			if warned != tt.wantWarn {
				t.Errorf("warned = %v, want %v; log: %s", warned, tt.wantWarn, logs)
			}
			if tt.value != "" && strings.Contains(logs.String(), tt.value) {
				t.Errorf("log contains the secret: %s", logs)
			}
		})
	}
}
