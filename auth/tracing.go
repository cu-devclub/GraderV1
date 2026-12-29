package main

import (
	"context"
	"log"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/gin-gonic/gin"
	"go.opentelemetry.io/contrib/instrumentation/github.com/gin-gonic/gin/otelgin"
	"go.opentelemetry.io/otel"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/exporters/otlp/otlptrace/otlptracehttp"
	"go.opentelemetry.io/otel/propagation"
	"go.opentelemetry.io/otel/sdk/resource"
	sdktrace "go.opentelemetry.io/otel/sdk/trace"
)

// initTracing adds request tracing to r when OTEL_ENABLED=true and does nothing otherwise.
func initTracing(r *gin.Engine) {
	if !strings.EqualFold(strings.TrimSpace(os.Getenv("OTEL_ENABLED")), "true") {
		return
	}
	ctx := context.Background()

	// the endpoint comes from OTEL_EXPORTER_OTLP_ENDPOINT, export is asynchronous
	exporter, err := otlptracehttp.New(ctx)
	if err != nil {
		log.Println("Tracing not started:", err)
		return
	}

	// WithFromEnv comes last so OTEL_SERVICE_NAME and OTEL_RESOURCE_ATTRIBUTES win
	res, err := resource.New(ctx,
		resource.WithAttributes(attribute.String("service.name", "grader-auth")),
		resource.WithFromEnv(),
	)
	if err != nil {
		log.Println("Tracing resource incomplete:", err)
	}

	ratio, err := strconv.ParseFloat(os.Getenv("OTEL_SAMPLE_RATIO"), 64)
	if err != nil {
		ratio = 1
	}

	provider := sdktrace.NewTracerProvider(
		sdktrace.WithBatcher(exporter),
		sdktrace.WithResource(res),
		sdktrace.WithSampler(sdktrace.ParentBased(sdktrace.TraceIDRatioBased(ratio))),
	)
	otel.SetTracerProvider(provider)
	// no baggage: nothing uses it and this service is reachable by the public
	otel.SetTextMapPropagator(propagation.TraceContext{})
	r.Use(otelgin.Middleware("grader-auth"))

	// flush buffered spans on shutdown, best effort
	stop := make(chan os.Signal, 1)
	signal.Notify(stop, syscall.SIGTERM, os.Interrupt)
	go func() {
		<-stop
		timeout, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		if err := provider.Shutdown(timeout); err != nil {
			log.Println("Trace flush failed:", err)
		}
		os.Exit(0)
	}()
}
