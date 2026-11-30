// Command pulse is the platform's real-time service. See services/pulse/README.md.
package main

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/bus"
	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/config"
	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/logx"
	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/server"
)

func main() {
	if len(os.Args) == 2 && os.Args[1] == "-healthcheck" {
		os.Exit(healthcheck())
	}
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, "pulse:", err)
		os.Exit(1)
	}
}

// healthcheck is the container's HEALTHCHECK: the image has no shell or curl.
func healthcheck() int {
	addr := os.Getenv("PULSE_ADDR")
	if addr == "" {
		addr = ":8090"
	}
	if strings.HasPrefix(addr, ":") {
		addr = "127.0.0.1" + addr
	}
	c := &http.Client{Timeout: 3 * time.Second}
	resp, err := c.Get("http://" + addr + "/healthz")
	if err != nil {
		return 1
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return 1
	}
	return 0
}

func run() error {
	cfg, err := config.FromEnv(os.Getenv)
	if err != nil {
		return err
	}
	log := logx.New(os.Stdout, cfg.LogLevel)
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	listener := &bus.Listener{DSN: cfg.DatabaseURL, Metrics: nil, Log: logx.Named(log, "bus")}
	srv := server.New(cfg, log, listener.Ready)
	listener.Metrics = srv.Metrics
	listener.Out = srv.Hub

	busCtx, cancelBus := context.WithCancel(context.Background())
	busDone := make(chan struct{})
	go func() { defer close(busDone); listener.Run(busCtx) }()

	// Forget spent tickets once they can no longer be valid.
	go func() {
		t := time.NewTicker(15 * time.Second)
		defer t.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case now := <-t.C:
				srv.Gate.Replay.Sweep(now)
			}
		}
	}()

	public := &http.Server{
		Addr:              cfg.Addr,
		Handler:           srv.Public(),
		ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout:       10 * time.Second, // requests have no body; streams never read after headers
		// No WriteTimeout: streams are long-lived. Each write sets its own deadline.
		IdleTimeout:    60 * time.Second,
		MaxHeaderBytes: 16 << 10,
	}
	internal := &http.Server{Addr: cfg.MetricsAddr, Handler: srv.Internal(), ReadHeaderTimeout: 5 * time.Second}

	errc := make(chan error, 2)
	for _, s := range []*http.Server{public, internal} {
		ln, err := net.Listen("tcp", s.Addr)
		if err != nil {
			cancelBus()
			return err
		}
		go func(s *http.Server, ln net.Listener) {
			if err := s.Serve(ln); err != nil && !errors.Is(err, http.ErrServerClosed) {
				errc <- err
			}
		}(s, ln)
	}
	log.Info("pulse_started", "addr", cfg.Addr, "metrics_addr", cfg.MetricsAddr, "origins", len(cfg.AllowedOrigins))

	select {
	case <-ctx.Done():
	case err := <-errc:
		log.Error("pulse_server_failed", "error", err.Error())
	}

	log.Info("pulse_shutting_down")
	shutdownCtx, cancel := context.WithTimeout(context.Background(), cfg.ShutdownTimeout)
	defer cancel()
	srv.Hub.Shutdown() // every stream gets pulse.shutdown and its handler returns
	_ = public.Shutdown(shutdownCtx)
	// public.Shutdown doesn't wait for hijacked WebSockets: wait for every stream handler to
	// finish its pulse.shutdown and close (1001), up to the same deadline.
	if err := srv.Hub.Drain(shutdownCtx); err != nil {
		log.Warn("pulse_drain_timeout", "error", err.Error())
	}
	_ = internal.Shutdown(shutdownCtx)
	cancelBus()
	select {
	case <-busDone:
	case <-shutdownCtx.Done():
	}
	log.Info("pulse_stopped", "open_streams", srv.Hub.Count())
	return nil
}
