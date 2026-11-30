// Package bus is the one global watcher: a single Postgres LISTEN connection per Pulse
// instance. Flask issues pg_notify('pulse_events', …) inside the writing transaction, so
// a hint arrives only for a committed write.
package bus

import (
	"context"
	"errors"
	"log/slog"
	"sync/atomic"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgconn/ctxwatch"

	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/event"
	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/metrics"
)

// Channel is the NOTIFY channel. Flask's app/core/realtime/events.py uses the same name.
const Channel = "pulse_events"

// Publisher is the part of the hub the listener uses; *hub.Hub satisfies it.
type Publisher interface {
	PublishEvent(event.Event)
	ResyncAll()
	Disconnect(user, org string) int
}

// Listener holds the LISTEN connection and reconnects when it drops.
type Listener struct {
	DSN     string
	Out     Publisher
	Metrics *metrics.Metrics
	Log     *slog.Logger
	// IdleCheck is how often an idle connection is pinged (default 30s).
	IdleCheck time.Duration
	ready     atomic.Bool
}

// Ready reports whether LISTEN is up.
func (l *Listener) Ready() bool { return l.ready.Load() }

// Run listens until ctx is done, reconnecting with backoff (0.5s doubling to 10s).
func (l *Listener) Run(ctx context.Context) {
	backoff := 500 * time.Millisecond
	first := true
	for ctx.Err() == nil {
		err := l.session(ctx, !first)
		l.setReady(false)
		if ctx.Err() != nil {
			return
		}
		if err != nil {
			l.Log.Warn("pulse_bus_disconnected", "error", errorKind(err), "retry_in_ms", backoff.Milliseconds())
		}
		first = false
		select {
		case <-ctx.Done():
			return
		case <-time.After(backoff):
		}
		if backoff *= 2; backoff > 10*time.Second {
			backoff = 10 * time.Second
		}
	}
}

func (l *Listener) setReady(v bool) {
	l.ready.Store(v)
	if v {
		l.Metrics.BusConnected.Store(1)
	} else {
		l.Metrics.BusConnected.Store(0)
	}
}

func (l *Listener) session(ctx context.Context, reconnect bool) error {
	cfg, err := pgx.ParseConfig(l.DSN)
	if err != nil {
		return err
	}
	// A deadline (not a server-side cancel request) ends an idle wait, so the periodic
	// liveness check doesn't open a new connection to Postgres every IdleCheck.
	cfg.BuildContextWatcherHandler = func(pc *pgconn.PgConn) ctxwatch.Handler {
		return &pgconn.DeadlineContextWatcherHandler{Conn: pc.Conn()}
	}
	cctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	conn, err := pgx.ConnectConfig(cctx, cfg)
	cancel()
	if err != nil {
		return err
	}
	defer conn.Close(context.Background())
	for _, ch := range []string{ControlChannel, Channel} {
		if _, err := conn.Exec(ctx, "LISTEN "+ch); err != nil {
			return err
		}
	}
	l.setReady(true)
	l.Log.Info("pulse_bus_listening", "channel", Channel, "reconnect", reconnect)
	if reconnect {
		// Hints sent while we were away are gone; every client refetches once.
		l.Metrics.BusReconnects.Add(1)
		l.Out.ResyncAll()
	}
	idle := l.IdleCheck
	if idle <= 0 {
		idle = 30 * time.Second
	}
	for {
		wctx, wcancel := context.WithTimeout(ctx, idle)
		n, err := conn.WaitForNotification(wctx)
		wcancel()
		if err != nil {
			if ctx.Err() != nil {
				return nil
			}
			if errors.Is(err, context.DeadlineExceeded) || pgconn.Timeout(err) {
				pctx, pcancel := context.WithTimeout(ctx, 5*time.Second)
				perr := conn.Ping(pctx)
				pcancel()
				if perr != nil {
					return perr
				}
				continue
			}
			return err
		}
		if n.Channel == ControlChannel {
			l.control(n.Payload)
			continue
		}
		e, err := event.Parse([]byte(n.Payload))
		if err != nil {
			l.Metrics.EventsInvalid.Add(1)
			// The payload is not logged: a malformed hint is exactly where content would hide.
			l.Log.Warn("pulse_bus_payload_rejected", "bytes", len(n.Payload))
			continue
		}
		l.Metrics.EventsReceived.Add(1)
		l.Out.PublishEvent(e)
	}
}

func (l *Listener) control(payload string) {
	c, err := parseControl([]byte(payload))
	if err != nil {
		l.Log.Warn("pulse_control_rejected", "bytes", len(payload))
		return
	}
	n := l.Out.Disconnect(c.User, c.Org)
	l.Log.Info("pulse_control_disconnect", "user_id", c.User, "org_id", c.Org, "streams", n)
}

func errorKind(err error) string {
	var pgErr *pgconn.PgError
	if errors.As(err, &pgErr) {
		return "postgres_" + pgErr.Code
	}
	if pgconn.Timeout(err) {
		return "timeout"
	}
	return "connection"
}
