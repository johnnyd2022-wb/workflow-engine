// Package server wires the hub, gate and transports into the public and internal
// HTTP handlers.
package server

import (
	"log/slog"
	"net/http"

	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/auth"
	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/config"
	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/gate"
	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/hub"
	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/logx"
	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/metrics"
	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/sse"
	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/ws"
)

// ReplayCacheSize bounds the spent-ticket memory. At 60s per ticket this allows over 3,000
// new connections a second before new tickets are refused.
const ReplayCacheSize = 200_000

// Server is one Pulse process's handlers.
type Server struct {
	Hub     *hub.Hub
	Gate    *gate.Gate
	Metrics *metrics.Metrics
	Ready   func() bool
	public  http.Handler
}

// New builds the handlers from cfg. ready reports whether the bus is listening.
func New(cfg config.Config, log *slog.Logger, ready func() bool) *Server {
	m := metrics.New()
	h := hub.New(cfg.RingSize, hub.Limits{PerUser: cfg.MaxConnsPerUser, PerIP: cfg.MaxConnsPerIP, Total: cfg.MaxConns}, m)
	g := &gate.Gate{
		Secret:        cfg.Secret,
		Origins:       cfg.AllowedOrigins,
		Replay:        auth.NewReplayCache(ReplayCacheSize),
		TrustCFHeader: cfg.TrustCFHeader,
		Metrics:       m,
		Log:           logx.Named(log, "gate"),
	}
	s := &Server{Hub: h, Gate: g, Metrics: m, Ready: ready}
	mux := http.NewServeMux()
	mux.Handle("/sse", &sse.Handler{
		Gate: g, Hub: h, Heartbeat: cfg.Heartbeat, WriteTimeout: cfg.WriteTimeout, MaxAge: cfg.MaxStreamAge,
		SendBuffer: cfg.SendBuffer, Log: logx.Named(log, "sse"),
	})
	mux.Handle("/ws", &ws.Handler{
		Gate: g, Hub: h, Heartbeat: cfg.Heartbeat, WriteTimeout: cfg.WriteTimeout,
		ReadTimeout: cfg.WSReadTimeout, MaxAge: cfg.MaxStreamAge, SendBuffer: cfg.SendBuffer, Log: logx.Named(log, "ws"),
	})
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		_, _ = w.Write([]byte("ok\n"))
	})
	mux.HandleFunc("GET /readyz", func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		if s.Ready == nil || !s.Ready() {
			http.Error(w, "bus not listening", http.StatusServiceUnavailable)
			return
		}
		_, _ = w.Write([]byte("ready\n"))
	})
	s.public = securityHeaders(mux)
	return s
}

// Public is the browser-facing handler: /sse, /ws, /healthz, /readyz. No /metrics.
func (s *Server) Public() http.Handler { return s.public }

// Internal is the metrics handler, for the internal listener only.
func (s *Server) Internal() http.Handler {
	mux := http.NewServeMux()
	mux.Handle("GET /metrics", s.Metrics.Handler())
	return mux
}

func securityHeaders(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		h := w.Header()
		h.Set("X-Content-Type-Options", "nosniff")
		h.Set("Referrer-Policy", "no-referrer")
		next.ServeHTTP(w, r)
	})
}
