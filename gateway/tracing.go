package main

import (
	"context"
	"strings"
	"time"

	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/exporters/otlp/otlptrace/otlptracehttp"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/sdk/resource"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/trace"
)

// Tracing (ticket M4-04). Off unless OTEL_EXPORTER_OTLP_ENDPOINT is set: a nil
// *tracing does nothing and costs nothing.
//
// What a span holds is fixed: its name and, for the webhook span, which of the
// outcomes of the metrics it ended with. Never a repository, a pull request, a
// delivery id, a signature or any part of a body. The trace id goes into the job's
// log lines instead, and the traceparent travels in the stream entry so the
// worker's span joins the same trace.
//
// Tracing never fails or delays a request: finished spans wait in a bounded
// queue and a background goroutine exports them with a short timeout; when the
// collector is down they are dropped.

const (
	tracingEndpointVariable = "OTEL_EXPORTER_OTLP_ENDPOINT"
	traceMaxQueue           = 512
	traceExportInterval     = 2 * time.Second
	traceExportTimeout      = 2 * time.Second
)

type tracing struct {
	provider *sdktrace.TracerProvider
	tracer   trace.Tracer
}

// newTracing returns nil when tracing is off or cannot be set up.
func newTracing(getenv func(string) string) *tracing {
	if strings.TrimSpace(getenv(tracingEndpointVariable)) == "" {
		return nil
	}
	exporter, err := otlptracehttp.New(context.Background(),
		otlptracehttp.WithTimeout(traceExportTimeout),
		otlptracehttp.WithRetry(otlptracehttp.RetryConfig{Enabled: false}))
	if err != nil {
		return nil
	}
	// An unreachable collector is not worth a log line per dropped batch.
	otel.SetErrorHandler(otel.ErrorHandlerFunc(func(error) {}))
	return newTracingWith(sdktrace.NewBatchSpanProcessor(exporter,
		sdktrace.WithMaxQueueSize(traceMaxQueue),
		sdktrace.WithBatchTimeout(traceExportInterval),
		sdktrace.WithExportTimeout(traceExportTimeout)))
}

func newTracingWith(processor sdktrace.SpanProcessor) *tracing {
	provider := sdktrace.NewTracerProvider(sdktrace.WithSpanProcessor(processor),
		sdktrace.WithResource(resource.NewSchemaless(attribute.String("service.name", "reviewloop-gateway"))))
	return &tracing{provider: provider, tracer: provider.Tracer("reviewloop.gateway")}
}

// shutdown sends what is queued, within the context's bound.
func (t *tracing) shutdown(ctx context.Context) {
	if t != nil {
		_ = t.provider.Shutdown(ctx)
	}
}

// start opens a span. With tracing off it returns ctx and a span that records nothing.
func (t *tracing) start(ctx context.Context, name string) (context.Context, trace.Span) {
	if t == nil {
		return ctx, trace.SpanFromContext(context.Background())
	}
	return t.tracer.Start(ctx, name)
}

func setOutcome(span trace.Span, outcome string) {
	span.SetAttributes(attribute.String("reviewloop.outcome", outcome))
}

// traceID of the span in ctx, or "" when there is none.
func traceID(ctx context.Context) string {
	if sc := trace.SpanContextFromContext(ctx); sc.IsValid() {
		return sc.TraceID().String()
	}
	return ""
}

// traceparentOf is the W3C traceparent of the span in ctx, "" when there is none.
func traceparentOf(ctx context.Context) string {
	carrier := propagation.MapCarrier{}
	propagation.TraceContext{}.Inject(ctx, carrier)
	return carrier.Get("traceparent")
}
