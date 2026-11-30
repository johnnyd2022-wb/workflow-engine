package bus_test

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"sync/atomic"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"

	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/bus"
	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/config"
	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/logx"
	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/server"
	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/testutil"
)

// dsn is the Postgres the integration tests LISTEN on. They skip without one: an absent
// dependency is a skip with a reason, never a failure (suite-warden's rule).
func dsn(t *testing.T) string {
	t.Helper()
	d := os.Getenv("PULSE_TEST_DATABASE_URL")
	if d == "" {
		t.Skip("PULSE_TEST_DATABASE_URL not set: no Postgres for the NOTIFY integration test")
	}
	return d
}

type rig struct {
	srv      *server.Server
	ts       *httptest.Server
	listener *bus.Listener
	notify   *pgx.Conn
}

func newRig(t *testing.T) *rig {
	t.Helper()
	d := dsn(t)
	cfg := config.Defaults()
	cfg.Secret = testutil.Secret
	cfg.AllowedOrigins = map[string]bool{testutil.Origin: true}
	log := logx.New(io.Discard, "error")
	l := &bus.Listener{DSN: d, Log: log, IdleCheck: 200 * time.Millisecond}
	srv := server.New(cfg, log, l.Ready)
	l.Metrics, l.Out = srv.Metrics, srv.Hub
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { defer close(done); l.Run(ctx) }()
	ts := httptest.NewServer(srv.Public())
	conn, err := pgx.Connect(context.Background(), d)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		conn.Close(context.Background())
		srv.Hub.Shutdown()
		ts.Close()
		cancel()
		<-done
	})
	deadline := time.Now().Add(5 * time.Second)
	for !l.Ready() {
		if time.Now().After(deadline) {
			t.Fatal("listener never became ready")
		}
		time.Sleep(10 * time.Millisecond)
	}
	return &rig{srv: srv, ts: ts, listener: l, notify: conn}
}

func (r *rig) stream(t *testing.T, topic string) *testutil.SSEReader {
	t.Helper()
	u := testutil.UUID()
	q := url.Values{"ticket": {testutil.Ticket(testutil.Claims(u, testutil.UUID(), "user:"+u, topic))}}
	req, _ := http.NewRequest("GET", r.ts.URL+"/sse?"+q.Encode(), nil)
	req.Header.Set("Origin", testutil.Origin)
	resp, err := http.DefaultClient.Do(req)
	if err != nil || resp.StatusCode != 200 {
		t.Fatalf("open: %v %v", err, resp)
	}
	t.Cleanup(func() { resp.Body.Close() })
	sr := testutil.NewSSEReader(resp)
	if c, ok := sr.NextAny(2 * time.Second); !ok || c.Comment != "ok" {
		t.Fatalf("no open comment")
	}
	return sr
}

func (r *rig) pgNotify(t *testing.T, payload string) {
	t.Helper()
	if _, err := r.notify.Exec(context.Background(), "SELECT pg_notify($1, $2)", bus.Channel, payload); err != nil {
		t.Fatal(err)
	}
}

// AC10: a real NOTIFY reaches an SSE client.
func TestNotifyReachesSSE(t *testing.T) {
	r := newRig(t)
	topic := "org:" + testutil.UUID() + ":demo"
	sr := r.stream(t, topic)
	start := time.Now()
	r.pgNotify(t, `{"topic":"`+topic+`","kind":"demo.changed","ids":["a1"],"cursor":"7"}`)
	ev, ok := sr.Next(2 * time.Second)
	if !ok || ev.Event != "demo.changed" {
		t.Fatalf("got %+v", ev)
	}
	t.Logf("NOTIFY to SSE in %v", time.Since(start))
}

// AC15's other half: NOTIFY inside a rolled-back transaction delivers nothing.
func TestRolledBackNotifyIsNotDelivered(t *testing.T) {
	r := newRig(t)
	topic := "org:" + testutil.UUID() + ":demo"
	sr := r.stream(t, topic)
	ctx := context.Background()
	tx, err := r.notify.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := tx.Exec(ctx, "SELECT pg_notify($1, $2)", bus.Channel, `{"topic":"`+topic+`","kind":"demo.rolled_back","ids":[]}`); err != nil {
		t.Fatal(err)
	}
	_ = tx.Rollback(ctx)
	r.pgNotify(t, `{"topic":"`+topic+`","kind":"demo.committed","ids":[]}`)
	ev, ok := sr.Next(2 * time.Second)
	if !ok || ev.Event != "demo.committed" {
		t.Fatalf("first event %+v (a rolled-back NOTIFY must never arrive)", ev)
	}
}

// AC11: payloads that break the wire rules are dropped and counted.
func TestInvalidPayloadsDropped(t *testing.T) {
	r := newRig(t)
	topic := "org:" + testutil.UUID() + ":demo"
	sr := r.stream(t, topic)
	for _, p := range []string{
		`{"topic":"` + topic + `","kind":"demo.x","ids":[],"body":"the secret message"}`,
		`not json`,
		`{"topic":"BAD","kind":"demo.x","ids":[]}`,
	} {
		r.pgNotify(t, p)
	}
	r.pgNotify(t, `{"topic":"`+topic+`","kind":"demo.ok","ids":[]}`)
	ev, ok := sr.Next(2 * time.Second)
	if !ok || ev.Event != "demo.ok" {
		t.Fatalf("got %+v", ev)
	}
	if got := r.srv.Metrics.EventsInvalid.Load(); got != 3 {
		t.Fatalf("invalid counted %d, want 3", got)
	}
}

// AC14 and the reconnect path: killing the LISTEN backend flips readiness, the listener
// comes back, and clients are told to resync.
func TestReconnectAfterBackendKilled(t *testing.T) {
	r := newRig(t)
	topic := "org:" + testutil.UUID() + ":demo"
	sr := r.stream(t, topic)
	tag, err := r.notify.Exec(context.Background(),
		"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE query = 'LISTEN "+bus.Channel+"' AND datname = current_database() AND pid <> pg_backend_pid()")
	if err != nil || tag.RowsAffected() == 0 {
		t.Fatalf("could not kill the LISTEN backend: %v %v", err, tag)
	}
	var sawDown atomic.Bool
	deadline := time.Now().Add(10 * time.Second)
	for {
		if !r.listener.Ready() {
			sawDown.Store(true)
		}
		if sawDown.Load() && r.listener.Ready() {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("listener did not go down and come back (down seen: %v)", sawDown.Load())
		}
		time.Sleep(5 * time.Millisecond)
	}
	if ev, ok := sr.Next(3 * time.Second); !ok || ev.Event != "pulse.resync" {
		t.Fatalf("no resync after reconnect: %+v", ev)
	}
	r.pgNotify(t, `{"topic":"`+topic+`","kind":"demo.after","ids":[]}`)
	if ev, ok := sr.Next(2 * time.Second); !ok || ev.Event != "demo.after" {
		t.Fatalf("no delivery after reconnect: %+v", ev)
	}
}

// The idle liveness check keeps an idle connection without reconnecting.
func TestIdleCheckKeepsConnection(t *testing.T) {
	r := newRig(t)
	time.Sleep(700 * time.Millisecond) // several IdleCheck periods
	if !r.listener.Ready() || r.srv.Metrics.BusReconnects.Load() != 0 {
		t.Fatalf("ready=%v reconnects=%d", r.listener.Ready(), r.srv.Metrics.BusReconnects.Load())
	}
}

// A pulse_control NOTIFY ({"action":"disconnect"} with an optional user or org) ends the
// matching open streams with pulse.reauth: how the kill switch reaches streams already open.
func TestControlNotifyDisconnectsStreams(t *testing.T) {
	r := newRig(t)
	topic := "org:" + testutil.UUID() + ":demo"
	sr := r.stream(t, topic)
	for _, bad := range []string{`not json`, `{"action":"explode"}`, `{"action":"disconnect","user":"x y"}`} {
		if _, err := r.notify.Exec(context.Background(), "SELECT pg_notify($1, $2)", bus.ControlChannel, bad); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := r.notify.Exec(context.Background(), "SELECT pg_notify($1, $2)", bus.ControlChannel, `{"action":"disconnect"}`); err != nil {
		t.Fatal(err)
	}
	ev, ok := sr.Next(2 * time.Second)
	if !ok || ev.Event != "pulse.reauth" {
		t.Fatalf("got %+v, want pulse.reauth (malformed controls must be ignored, the valid one obeyed)", ev)
	}
}
