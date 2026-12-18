package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"
)

var testNow = time.Date(2026, 12, 1, 17, 4, 5, 987_000_000, time.FixedZone("UTC+2", 2*60*60))

const testEnqueuedAt = "2026-12-01T15:04:05Z"

func fixture(t *testing.T, name string) string {
	t.Helper()
	data, err := os.ReadFile("testdata/" + name + ".json")
	if err != nil {
		t.Fatalf("read fixture: %v", err)
	}
	return string(data)
}

// edit returns the opened fixture with the value at a dotted path replaced, or
// removed when value is the remove marker.
func edit(t *testing.T, path string, value any) string {
	t.Helper()
	var payload map[string]any
	if err := json.Unmarshal([]byte(fixture(t, "pull_request.opened")), &payload); err != nil {
		t.Fatalf("decode fixture: %v", err)
	}
	keys := strings.Split(path, ".")
	object := payload
	for _, key := range keys[:len(keys)-1] {
		next, ok := object[key].(map[string]any)
		if !ok {
			t.Fatalf("fixture has no object %q in %q", key, path)
		}
		object = next
	}
	last := keys[len(keys)-1]
	if _, ok := object[last]; !ok {
		t.Fatalf("fixture has no field %q", path)
	}
	if value == (remove{}) {
		delete(object, last)
	} else {
		object[last] = value
	}
	data, err := json.Marshal(payload)
	if err != nil {
		t.Fatalf("encode payload: %v", err)
	}
	return string(data)
}

type remove struct{}

// Every outcome of the filter, through the handler with a signed request.
func TestWebhookFiltering(t *testing.T) {
	const (
		ignored    = `{"status":"ignored"}`
		badRequest = `{"status":"bad_request"}`
		// A reviewable pull request is queued.
		accepted = queuedBody
	)
	opened := fixture(t, "pull_request.opened")

	type testCase struct {
		name     string
		event    string
		delivery string
		body     string
		wantCode int
		wantBody string
	}
	pr := func(name, body string, code int, want string) testCase {
		return testCase{name, "pull_request", "delivery-123", body, code, want}
	}
	ok := func(name, body string) testCase { return pr(name, body, http.StatusAccepted, accepted) }
	skip := func(name, body string) testCase { return pr(name, body, http.StatusOK, ignored) }
	bad := func(name, body string) testCase { return pr(name, body, http.StatusBadRequest, badRequest) }

	tests := []testCase{
		ok("opened", opened),
		ok("synchronize", fixture(t, "pull_request.synchronize")),
		ok("reopened from a fork", fixture(t, "pull_request.reopened")),
		ok("ready_for_review", fixture(t, "pull_request.ready_for_review")),
		ok("draft field absent", edit(t, "pull_request.draft", remove{})),

		{"ping event", "ping", "delivery-123", fixture(t, "ping"), http.StatusOK, ignored},
		{"push event", "push", "delivery-123", fixture(t, "push"), http.StatusOK, ignored},
		{"review event with accepted action", "pull_request_review", "delivery-123", opened, http.StatusOK, ignored},
		{"event name differs in case", "Pull_Request", "delivery-123", opened, http.StatusOK, ignored},
		{"missing event header", "", "delivery-123", opened, http.StatusOK, ignored},
		{"other event, body not JSON", "push", "delivery-123", "not json", http.StatusOK, ignored},
		{"other event, no delivery header", "ping", "", fixture(t, "ping"), http.StatusOK, ignored},

		skip("closed action", fixture(t, "pull_request.closed")),
		skip("labeled action", fixture(t, "pull_request.labeled")),
		skip("unknown action", edit(t, "action", "something_new")),
		skip("action differs in case", edit(t, "action", "Opened")),
		skip("ignored action without pull request", `{"action":"closed"}`),

		skip("draft opened", fixture(t, "pull_request.opened_draft")),
		skip("draft synchronize", fixture(t, "pull_request.synchronize_draft")),
		skip("draft without other fields", `{"action":"opened","pull_request":{"draft":true}}`),

		bad("empty body", ""),
		bad("not JSON", "not json"),
		bad("truncated JSON", opened[:len(opened)/2]),
		bad("trailing data", opened+"{}"),
		bad("form encoded", "payload=%7B%22action%22%3A%22opened%22%7D"),
		bad("JSON array", "[]"),
		bad("JSON null", "null"),
		bad("empty object", "{}"),
		bad("missing action", edit(t, "action", remove{})),
		bad("empty action", edit(t, "action", "")),
		bad("action is a number", edit(t, "action", 1)),
		bad("missing pull_request", edit(t, "pull_request", remove{})),
		bad("null pull_request", edit(t, "pull_request", nil)),
		bad("draft is a string", edit(t, "pull_request.draft", "false")),
		bad("missing repository", edit(t, "repository", remove{})),
		bad("missing full_name", edit(t, "repository.full_name", remove{})),
		bad("full_name without owner", edit(t, "repository.full_name", "widget-service")),
		bad("full_name with empty name", edit(t, "repository.full_name", "owner/")),
		bad("full_name with extra segment", edit(t, "repository.full_name", "owner/name/extra")),
		bad("full_name with dot segment", edit(t, "repository.full_name", "owner/..")),
		bad("full_name with query", edit(t, "repository.full_name", "owner/name?x=1")),
		bad("missing number", edit(t, "pull_request.number", remove{})),
		bad("zero number", edit(t, "pull_request.number", 0)),
		bad("negative number", edit(t, "pull_request.number", -1)),
		bad("fractional number", edit(t, "pull_request.number", 4.5)),
		bad("number is a string", edit(t, "pull_request.number", "42")),
		bad("missing head", edit(t, "pull_request.head", remove{})),
		bad("missing head sha", edit(t, "pull_request.head.sha", remove{})),
		bad("short head sha", edit(t, "pull_request.head.sha", "1a2b3c4")),
		bad("long head sha", edit(t, "pull_request.head.sha", strings.Repeat("a", 41))),
		bad("head sha not hex", edit(t, "pull_request.head.sha", strings.Repeat("g", 40))),
		{"missing delivery header", "pull_request", "", opened, http.StatusBadRequest, badRequest},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			logs := captureLogs(t)
			req := httptest.NewRequest("POST", "/webhooks/github", strings.NewReader(tt.body))
			if tt.event != "" {
				req.Header.Set("X-GitHub-Event", tt.event)
			}
			if tt.delivery != "" {
				req.Header.Set("X-GitHub-Delivery", tt.delivery)
			}
			req.Header.Set("X-Hub-Signature-256", sign(testSecret, tt.body))
			rec := httptest.NewRecorder()
			newHandler(fakePinger{}, &fakeQueue{}, []byte(testSecret)).ServeHTTP(rec, req)

			if rec.Code != tt.wantCode {
				t.Fatalf("status = %d, want %d; log: %s", rec.Code, tt.wantCode, logs)
			}
			if got := strings.TrimSpace(rec.Body.String()); got != tt.wantBody {
				t.Errorf("body = %s, want %s", got, tt.wantBody)
			}
			if want := `"delivery_id":"` + tt.delivery + `"`; !strings.Contains(logs.String(), want) {
				t.Errorf("log lacks %s: %s", want, logs)
			}
		})
	}
}

func TestJobMapping(t *testing.T) {
	tests := []struct {
		fixture string
		want    job
	}{
		{"pull_request.opened", job{PRNumber: 42, Action: "opened",
			HeadSHA: "1a2b3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d"}},
		{"pull_request.synchronize", job{PRNumber: 42, Action: "synchronize",
			HeadSHA: "2b3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d5e"}},
		// From a fork: repo is the base repository, not the head's.
		{"pull_request.reopened", job{PRNumber: 7, Action: "reopened",
			HeadSHA: "3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d5e6f"}},
		{"pull_request.ready_for_review", job{PRNumber: 43, Action: "ready_for_review",
			HeadSHA: "4d5e6f708192a3b4c5d6e7f8091a2b3c4d5e6f70"}},
	}

	for _, tt := range tests {
		t.Run(tt.fixture, func(t *testing.T) {
			want := tt.want
			want.DeliveryID = "delivery-123"
			want.Repo = "rl-fixture-org/widget-service"
			want.EnqueuedAt = testEnqueuedAt

			got, ignored, err := mapEvent("pull_request", "delivery-123",
				[]byte(fixture(t, tt.fixture)), testNow)
			if err != nil || ignored != "" {
				t.Fatalf("ignored = %q, err = %v", ignored, err)
			}
			if got != want {
				t.Errorf("job = %+v, want %+v", got, want)
			}
		})
	}
}

// The JSON field names are the contract with the worker.
func TestJobContractJSON(t *testing.T) {
	mapped, _, err := mapEvent("pull_request", "delivery-123",
		[]byte(fixture(t, "pull_request.opened")), testNow)
	if err != nil {
		t.Fatalf("map event: %v", err)
	}
	got, err := json.Marshal(mapped)
	if err != nil {
		t.Fatalf("encode job: %v", err)
	}
	const want = `{"delivery_id":"delivery-123","repo":"rl-fixture-org/widget-service","pr_number":42,` +
		`"head_sha":"1a2b3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d","action":"opened",` +
		`"enqueued_at":"2026-12-01T15:04:05Z"}`
	if string(got) != want {
		t.Errorf("job JSON = %s\nwant %s", got, want)
	}
}

// withInstallation returns the opened fixture with an installation object.
func withInstallation(t *testing.T, installation any) string {
	t.Helper()
	var payload map[string]any
	if err := json.Unmarshal([]byte(fixture(t, "pull_request.opened")), &payload); err != nil {
		t.Fatalf("decode fixture: %v", err)
	}
	payload["installation"] = installation
	data, err := json.Marshal(payload)
	if err != nil {
		t.Fatalf("encode payload: %v", err)
	}
	return string(data)
}

// M2-GA-1: the installation of a GitHub App webhook travels in the job.
func TestInstallationIDIsCarriedWhenPresent(t *testing.T) {
	mapped, ignored, err := mapEvent("pull_request", "d-1",
		[]byte(withInstallation(t, map[string]any{"id": 98765, "node_id": "x"})), testNow)
	if err != nil || ignored != "" {
		t.Fatalf("mapEvent: ignored %q, err %v", ignored, err)
	}
	if mapped.InstallationID != 98765 {
		t.Errorf("InstallationID = %d, want 98765", mapped.InstallationID)
	}
	got, _ := json.Marshal(mapped)
	if !strings.Contains(string(got), `"installation_id":98765`) {
		t.Errorf("job JSON %s lacks installation_id", got)
	}
}

func TestInstallationIDIsLeftOutWhenAbsent(t *testing.T) {
	for name, body := range map[string]string{
		"no installation": fixture(t, "pull_request.opened"),
		"null":            withInstallation(t, nil),
	} {
		t.Run(name, func(t *testing.T) {
			mapped, _, err := mapEvent("pull_request", "d-1", []byte(body), testNow)
			if err != nil {
				t.Fatalf("mapEvent: %v", err)
			}
			got, _ := json.Marshal(mapped)
			if mapped.InstallationID != 0 || strings.Contains(string(got), "installation") {
				t.Errorf("job JSON = %s, want no installation_id", got)
			}
		})
	}
}

func TestInvalidInstallationIDIsRejected(t *testing.T) {
	for name, installation := range map[string]any{
		"zero":       map[string]any{"id": 0},
		"negative":   map[string]any{"id": -4},
		"string":     map[string]any{"id": "12"},
		"fraction":   map[string]any{"id": 1.5},
		"boolean":    map[string]any{"id": true},
		"no id":      map[string]any{},
		"null id":    map[string]any{"id": nil},
		"not object": 12,
		"too large":  map[string]any{"id": 1e30},
	} {
		t.Run(name, func(t *testing.T) {
			_, ignored, err := mapEvent("pull_request", "d-1",
				[]byte(withInstallation(t, installation)), testNow)
			if err == nil || ignored != "" || !strings.Contains(err.Error(), "installation.id") {
				t.Errorf("ignored %q, err %v; want an installation.id error", ignored, err)
			}
		})
	}
}
