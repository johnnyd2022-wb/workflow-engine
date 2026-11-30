package main

import (
	"context"
	"net"
	"net/http"
	"net/url"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/coder/websocket"

	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/testutil"
)

func freeAddr(t *testing.T) string {
	t.Helper()
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer l.Close()
	return l.Addr().String()
}

// AC12: SIGTERM sends pulse.shutdown to open streams and run() returns within the
// shutdown timeout. The bus points at a closed port: shutdown must not wait on it.
func TestSIGTERMShutsDownCleanly(t *testing.T) {
	addr := freeAddr(t)
	t.Setenv("PULSE_ADDR", addr)
	t.Setenv("PULSE_METRICS_ADDR", freeAddr(t))
	t.Setenv("PULSE_TICKET_SECRET", string(testutil.Secret))
	t.Setenv("PULSE_DATABASE_URL", "postgres://nobody@127.0.0.1:1/none?connect_timeout=1")
	t.Setenv("PULSE_ALLOWED_ORIGINS", testutil.Origin)
	t.Setenv("PULSE_SHUTDOWN_TIMEOUT", "3s")
	t.Setenv("PULSE_LOG_LEVEL", "error")

	done := make(chan error, 1)
	go func() { done <- run() }()

	u := testutil.UUID()
	q := url.Values{"ticket": {testutil.Ticket(testutil.Claims(u, testutil.UUID(), "user:"+u))}}
	var resp *http.Response
	deadline := time.Now().Add(5 * time.Second)
	for {
		req, _ := http.NewRequest("GET", "http://"+addr+"/sse?"+q.Encode(), nil)
		req.Header.Set("Origin", testutil.Origin)
		var err error
		resp, err = http.DefaultClient.Do(req)
		if err == nil {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("pulse never came up: %v", err)
		}
		time.Sleep(20 * time.Millisecond)
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		t.Fatalf("status %d", resp.StatusCode)
	}
	sr := testutil.NewSSEReader(resp)
	if c, ok := sr.NextAny(2 * time.Second); !ok || c.Comment != "ok" {
		t.Fatal("no open comment")
	}

	start := time.Now()
	if err := syscall.Kill(syscall.Getpid(), syscall.SIGTERM); err != nil {
		t.Fatal(err)
	}
	ev, ok := sr.Next(3 * time.Second)
	if !ok || ev.Event != "pulse.shutdown" {
		t.Fatalf("got %+v", ev)
	}
	select {
	case err := <-done:
		if err != nil && !strings.Contains(err.Error(), "closed") {
			t.Fatalf("run: %v", err)
		}
	case <-time.After(4 * time.Second):
		t.Fatal("run() did not return within the shutdown timeout")
	}
	if el := time.Since(start); el > 3500*time.Millisecond {
		t.Fatalf("shutdown took %v", el)
	}
}

// Finding 7 of the MR !778 review: run() must not return while a WebSocket handler is still
// sending pulse.shutdown and closing with 1001. The client here is slow to read the close frame.
func TestSIGTERMWaitsForWebSocketClose(t *testing.T) {
	addr := freeAddr(t)
	t.Setenv("PULSE_ADDR", addr)
	t.Setenv("PULSE_METRICS_ADDR", freeAddr(t))
	t.Setenv("PULSE_TICKET_SECRET", string(testutil.Secret))
	t.Setenv("PULSE_DATABASE_URL", "postgres://nobody@127.0.0.1:1/none?connect_timeout=1")
	t.Setenv("PULSE_ALLOWED_ORIGINS", testutil.Origin)
	t.Setenv("PULSE_SHUTDOWN_TIMEOUT", "4s")
	t.Setenv("PULSE_LOG_LEVEL", "error")

	done := make(chan error, 1)
	go func() { done <- run() }()

	u := testutil.UUID()
	q := url.Values{"ticket": {testutil.Ticket(testutil.Claims(u, testutil.UUID(), "user:"+u))}}
	var conn *websocket.Conn
	deadline := time.Now().Add(5 * time.Second)
	for {
		var err error
		conn, _, err = websocket.Dial(context.Background(), "ws://"+addr+"/ws?"+q.Encode(),
			&websocket.DialOptions{HTTPHeader: http.Header{"Origin": {testutil.Origin}}})
		if err == nil {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("pulse never came up: %v", err)
		}
		time.Sleep(20 * time.Millisecond)
	}
	defer conn.CloseNow()
	time.Sleep(100 * time.Millisecond) // let the handler register

	if err := syscall.Kill(syscall.Getpid(), syscall.SIGTERM); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	if _, msg, err := conn.Read(ctx); err != nil || string(msg) != `{"control":"pulse.shutdown"}` {
		t.Fatalf("got %s %v", msg, err)
	}
	time.Sleep(400 * time.Millisecond) // a slow client: the close frame is still unread
	select {
	case <-done:
		t.Fatal("run() returned before the WebSocket finished closing")
	default:
	}
	if _, _, err := conn.Read(ctx); websocket.CloseStatus(err) != websocket.StatusGoingAway {
		t.Fatalf("close: %v, want 1001", err)
	}
	select {
	case <-done:
	case <-time.After(4 * time.Second):
		t.Fatal("run() did not return after the WebSocket closed")
	}
}
