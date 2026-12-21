package main

import (
	"errors"
	"log/slog"
	"net"
	"net/http"
	"os"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/collectors"
	"github.com/prometheus/client_golang/prometheus/promhttp"
)

// M4-02: Prometheus metrics, served on a port of their own (never the webhook
// port, never behind the Ingress).
//
// Labels come from the fixed sets below and from nothing else: no repository,
// pull request, delivery id, user, signature or token ever becomes a label
// value. A failure in here never changes a response: every update is guarded.

const defaultMetricsAddr = ":9100"

// outcomes is the complete set of values of the "outcome" label.
var outcomes = []string{"accepted", "duplicate", "ignored", "bad_signature",
	"too_large", "busy", "invalid", "enqueue_failed"}

// routes is the complete set of values of the "route" label.
var routes = []string{"webhook", "healthz", "readyz"}

type metrics struct {
	registry        *prometheus.Registry
	webhooks        *prometheus.CounterVec
	requestDuration *prometheus.HistogramVec
	enqueueDuration prometheus.Histogram
}

func newMetrics() *metrics {
	m := &metrics{
		registry: prometheus.NewRegistry(),
		webhooks: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "reviewloop_gateway_webhooks_total",
			Help: "Webhook requests by outcome.",
		}, []string{"outcome"}),
		requestDuration: prometheus.NewHistogramVec(prometheus.HistogramOpts{
			Name:    "reviewloop_gateway_request_duration_seconds",
			Help:    "Time from the start of a request to its answer, by route.",
			Buckets: []float64{.001, .005, .01, .025, .05, .1, .25, .5, 1, 2.5, 5, 10},
		}, []string{"route"}),
		enqueueDuration: prometheus.NewHistogram(prometheus.HistogramOpts{
			Name:    "reviewloop_gateway_enqueue_duration_seconds",
			Help:    "Time spent handing a job to Redis.",
			Buckets: []float64{.0005, .001, .005, .01, .025, .05, .1, .25, .5, 1},
		}),
	}
	m.registry.MustRegister(m.webhooks, m.requestDuration, m.enqueueDuration,
		collectors.NewGoCollector(), collectors.NewProcessCollector(collectors.ProcessCollectorOpts{}))
	// Every series exists from the start, so a rate() of a rare outcome works
	// and the label sets stay fixed.
	for _, o := range outcomes {
		m.webhooks.WithLabelValues(o)
	}
	for _, r := range routes {
		m.requestDuration.WithLabelValues(r)
	}
	return m
}

// safe runs an update and swallows any panic: a metrics bug must not fail a request.
func (m *metrics) safe(update func()) {
	if m == nil {
		return
	}
	defer func() { _ = recover() }()
	update()
}

func (m *metrics) outcome(name string) {
	m.safe(func() { m.webhooks.WithLabelValues(name).Inc() })
}

func (m *metrics) observeRequest(route string, start time.Time) {
	m.safe(func() { m.requestDuration.WithLabelValues(route).Observe(time.Since(start).Seconds()) })
}

func (m *metrics) observeEnqueue(start time.Time) {
	m.safe(func() { m.enqueueDuration.Observe(time.Since(start).Seconds()) })
}

// watchLimiter exposes the request body bytes held right now.
func (m *metrics) watchLimiter(l *bodyLimiter) {
	m.safe(func() {
		err := m.registry.Register(prometheus.NewGaugeFunc(prometheus.GaugeOpts{
			Name: "reviewloop_gateway_body_bytes_in_flight",
			Help: "Request body bytes reserved by requests being read.",
		}, func() float64 { return float64(l.inFlight()) }))
		var already prometheus.AlreadyRegisteredError
		if err != nil && !errors.As(err, &already) {
			slog.Warn("metrics: could not register the body gauge")
		}
	})
}

func (m *metrics) handler() http.Handler {
	return promhttp.HandlerFor(m.registry, promhttp.HandlerOpts{ErrorHandling: promhttp.ContinueOnError})
}

// metricsAddr is where the metrics are served. METRICS_ADDR "off" turns them off.
func metricsAddr() string {
	switch addr := os.Getenv("METRICS_ADDR"); addr {
	case "":
		return defaultMetricsAddr
	case "off":
		return ""
	default:
		return addr
	}
}

// startMetricsServer serves /metrics and nothing else. An empty address starts
// nothing. An error is for the caller to log: the gateway runs without metrics.
func startMetricsServer(addr string, m *metrics) (*http.Server, string, error) {
	if addr == "" {
		return nil, "", nil
	}
	listener, err := net.Listen("tcp", addr)
	if err != nil {
		return nil, "", err
	}
	mux := http.NewServeMux()
	mux.Handle("GET /metrics", m.handler())
	server := &http.Server{
		Handler:           mux,
		ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout:       10 * time.Second,
		WriteTimeout:      10 * time.Second,
		IdleTimeout:       60 * time.Second,
	}
	go func() {
		if err := server.Serve(listener); err != nil && !errors.Is(err, http.ErrServerClosed) {
			slog.Warn("metrics server stopped", "error", err.Error())
		}
	}()
	return server, listener.Addr().String(), nil
}
