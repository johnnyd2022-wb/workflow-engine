package server_test

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"sort"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/coder/websocket"

	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/config"
	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/event"
	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/gate"
	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/logx"
	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/server"
	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/testutil"
)

type env struct {
	srv   *server.Server
	ts    *httptest.Server
	ready atomic.Bool
}

func newEnv(t *testing.T, tweak func(*config.Config)) *env {
	t.Helper()
	cfg := config.Defaults()
	cfg.Secret = testutil.Secret
	cfg.AllowedOrigins = map[string]bool{testutil.Origin: true}
	cfg.Heartbeat = time.Hour
	if tweak != nil {
		tweak(&cfg)
	}
	e := &env{}
	e.srv = server.New(cfg, logx.New(io.Discard, "error"), e.ready.Load)
	e.ts = httptest.NewServer(e.srv.Public())
	t.Cleanup(func() { e.srv.Hub.Shutdown(); e.ts.Close() })
	return e
}

func (e *env) sseURL(ticket string, q url.Values) string {
	if q == nil {
		q = url.Values{}
	}
	q.Set("ticket", ticket)
	return e.ts.URL + "/sse?" + q.Encode()
}

func (e *env) get(t *testing.T, rawURL, origin string, hdr map[string]string) *http.Response {
	t.Helper()
	req, _ := http.NewRequest(http.MethodGet, rawURL, nil)
	if origin != "" {
		req.Header.Set("Origin", origin)
	}
	for k, v := range hdr {
		req.Header.Set(k, v)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	return resp
}

// open connects an SSE stream and waits until the hub has registered it.
func (e *env) open(t *testing.T, ticket string, q url.Values, hdr map[string]string) *testutil.SSEReader {
	t.Helper()
	before := e.srv.Hub.Count()
	resp := e.get(t, e.sseURL(ticket, q), testutil.Origin, hdr)
	if resp.StatusCode != http.StatusOK {
		b, _ := io.ReadAll(resp.Body)
		t.Fatalf("SSE status %d: %s", resp.StatusCode, b)
	}
	t.Cleanup(func() { resp.Body.Close() })
	r := testutil.NewSSEReader(resp)
	if c, ok := r.NextAny(2 * time.Second); !ok || c.Comment != "ok" {
		t.Fatalf("no opening comment: %+v", c)
	}
	waitFor(t, func() bool { return e.srv.Hub.Count() > before })
	return r
}

func waitFor(t *testing.T, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for !cond() {
		if time.Now().After(deadline) {
			t.Fatal("condition not met in 2s")
		}
		time.Sleep(5 * time.Millisecond)
	}
}

func status(t *testing.T, resp *http.Response) (int, string) {
	t.Helper()
	defer resp.Body.Close()
	var body struct{ Error string }
	_ = json.NewDecoder(resp.Body).Decode(&body)
	return resp.StatusCode, body.Error
}

func hint(topic string) event.Event {
	return event.Event{Topic: topic, Kind: "hub.message", IDs: []string{"c1"}, Cursor: "42"}
}

func TestSSEDeliversAHint(t *testing.T) {
	e := newEnv(t, nil)
	u := testutil.UUID()
	r := e.open(t, testutil.Ticket(testutil.Claims(u, testutil.UUID(), "user:"+u)), nil, nil)
	if got := r.Resp.Header.Get("Content-Type"); got != "text/event-stream" {
		t.Fatalf("content type %q", got)
	}
	if got := r.Resp.Header.Get("Access-Control-Allow-Origin"); got != testutil.Origin {
		t.Fatalf("ACAO %q", got)
	}
	e.srv.Hub.Publish(hint("user:" + u))
	ev, ok := r.Next(2 * time.Second)
	if !ok || ev.Event != "hub.message" || !strings.HasPrefix(ev.ID, e.srv.Hub.Epoch()+"-") {
		t.Fatalf("got %+v", ev)
	}
	// AC27: the data line holds exactly the hint keys.
	var m map[string]any
	if err := json.Unmarshal([]byte(ev.Data), &m); err != nil {
		t.Fatal(err)
	}
	var keys []string
	for k := range m {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	if strings.Join(keys, ",") != "cursor,ids,kind,topic" {
		t.Fatalf("data keys %v", keys)
	}
}

// AC1, AC2 over HTTP: forged, expired and replayed tickets are 401.
func TestSSETicketRejections(t *testing.T) {
	e := newEnv(t, nil)
	u, o := testutil.UUID(), testutil.UUID()
	expired := testutil.Claims(u, o, "user:"+u)
	expired.IAT -= 120
	expired.Exp -= 120
	good := testutil.Ticket(testutil.Claims(u, o, "user:"+u))
	forged := good[:len(good)-4] + "AAAA"
	for name, ticket := range map[string]string{
		"missing": "", "forged": forged, "expired": testutil.Ticket(expired),
	} {
		code, reason := status(t, e.get(t, e.sseURL(ticket, nil), testutil.Origin, nil))
		if code != http.StatusUnauthorized || !strings.HasPrefix(reason, "ticket_") {
			t.Fatalf("%s: %d %s", name, code, reason)
		}
	}
	e.open(t, good, nil, nil)
	code, reason := status(t, e.get(t, e.sseURL(good, nil), testutil.Origin, nil))
	if code != http.StatusUnauthorized || reason != "ticket_replayed" {
		t.Fatalf("replay: %d %s", code, reason)
	}
	if e.srv.Metrics.TicketsRejected("replayed") != 1 || e.srv.Metrics.TicketsRejected("signature") != 1 {
		t.Fatal("rejections not counted by reason")
	}
}

// AC3: a topic the ticket doesn't grant is 403, on SSE and on WS.
func TestWrongTopicRejected(t *testing.T) {
	e := newEnv(t, nil)
	u := testutil.UUID()
	tk := testutil.Ticket(testutil.Claims(u, testutil.UUID(), "user:"+u))
	q := url.Values{"topics": {"user:" + u + ",user:someone-else"}}
	if code, reason := status(t, e.get(t, e.sseURL(tk, q), testutil.Origin, nil)); code != 403 || reason != "topic_not_granted" {
		t.Fatalf("SSE: %d %s", code, reason)
	}
	_, resp, err := websocket.Dial(context.Background(), wsURL(e, testutil.Ticket(testutil.Claims(u, testutil.UUID(), "user:"+u)), q),
		&websocket.DialOptions{HTTPHeader: http.Header{"Origin": {testutil.Origin}}})
	if err == nil || resp == nil || resp.StatusCode != 403 {
		t.Fatalf("WS: err=%v resp=%v", err, resp)
	}
}

// A subset of the granted topics is honoured: the stream hears only what it asked for.
func TestTopicSubset(t *testing.T) {
	e := newEnv(t, nil)
	u, o := testutil.UUID(), testutil.UUID()
	tk := testutil.Ticket(testutil.Claims(u, o, "user:"+u, "org:"+o+":demo"))
	r := e.open(t, tk, url.Values{"topics": {"org:" + o + ":demo"}}, nil)
	e.srv.Hub.Publish(hint("user:" + u))
	e.srv.Hub.Publish(hint("org:" + o + ":demo"))
	ev, ok := r.Next(2 * time.Second)
	if !ok || !strings.Contains(ev.Data, `"org:`+o+`:demo"`) {
		t.Fatalf("got %+v", ev)
	}
}

// AC4: a missing or unlisted Origin is 403 on SSE and WS, and the ticket is not spent.
func TestOriginRejectedBeforeTicketSpent(t *testing.T) {
	e := newEnv(t, nil)
	u := testutil.UUID()
	tk := testutil.Ticket(testutil.Claims(u, testutil.UUID(), "user:"+u))
	for _, origin := range []string{"", "https://evil.test", "https://app.test.evil.test", "http://app.test"} {
		if code, reason := status(t, e.get(t, e.sseURL(tk, nil), origin, nil)); code != 403 || reason != "origin_not_allowed" {
			t.Fatalf("SSE origin %q: %d %s", origin, code, reason)
		}
		resp := e.get(t, e.sseURL(tk, nil), origin, nil)
		if resp.Header.Get("Access-Control-Allow-Origin") != "" {
			t.Fatalf("ACAO sent to %q", origin)
		}
		resp.Body.Close()
		_, wresp, err := websocket.Dial(context.Background(), wsURL(e, tk, nil),
			&websocket.DialOptions{HTTPHeader: http.Header{"Origin": {origin}}})
		if err == nil || wresp == nil || wresp.StatusCode != 403 {
			t.Fatalf("WS origin %q: err=%v", origin, err)
		}
	}
	e.open(t, tk, nil, nil) // the same ticket still works from the right origin
}

// AC7: Last-Event-ID (header or query) replays; an unservable id gives pulse.resync.
func TestResumeOverHTTP(t *testing.T) {
	e := newEnv(t, nil)
	u, o := testutil.UUID(), testutil.UUID()
	first := e.srv.Hub.Publish(hint("user:" + u))
	second := e.srv.Hub.Publish(hint("user:" + u))
	tk := func() string { return testutil.Ticket(testutil.Claims(u, o, "user:"+u)) }

	r := e.open(t, tk(), nil, map[string]string{"Last-Event-ID": first.ID})
	if ev, ok := r.Next(time.Second); !ok || ev.ID != second.ID {
		t.Fatalf("header resume got %+v", ev)
	}
	r = e.open(t, tk(), url.Values{"last_event_id": {first.ID}}, nil)
	if ev, ok := r.Next(time.Second); !ok || ev.ID != second.ID {
		t.Fatalf("query resume got %+v", ev)
	}
	r = e.open(t, tk(), url.Values{"last_event_id": {"0123456789ab-1"}}, nil)
	if ev, ok := r.Next(time.Second); !ok || ev.Event != "pulse.resync" {
		t.Fatalf("other epoch got %+v", ev)
	}
}

// AC6 end to end: a stalled reader is cut off and its stream ends.
func TestSlowSSEClientDropped(t *testing.T) {
	e := newEnv(t, func(c *config.Config) { c.SendBuffer = 1; c.WriteTimeout = 200 * time.Millisecond })
	u := testutil.UUID()
	tk := testutil.Ticket(testutil.Claims(u, testutil.UUID(), "user:"+u))
	resp := e.get(t, e.sseURL(tk, nil), testutil.Origin, nil) // never read
	defer resp.Body.Close()
	waitFor(t, func() bool { return e.srv.Hub.Count() == 1 })
	// Fill the socket buffers, then the 1-slot queue.
	pad := strings.Repeat("a", 64)
	for i := 0; i < 20000 && e.srv.Hub.Count() == 1; i++ {
		e.srv.Hub.Publish(event.Event{Topic: "user:" + u, Kind: "k", IDs: []string{pad, pad, pad, pad}})
	}
	waitFor(t, func() bool { return e.srv.Hub.Count() == 0 })
	if e.srv.Metrics.ClientsDropped.Load() == 0 && e.srv.Metrics.Connections.Load() != 0 {
		t.Fatal("slow client neither dropped nor closed")
	}
}

// AC8: per-user and per-IP limits answer 429.
func TestConnectionLimits(t *testing.T) {
	e := newEnv(t, func(c *config.Config) { c.MaxConnsPerUser = 1; c.MaxConnsPerIP = 2 })
	u, o := testutil.UUID(), testutil.UUID()
	e.open(t, testutil.Ticket(testutil.Claims(u, o, "user:"+u)), nil, nil)
	code, reason := status(t, e.get(t, e.sseURL(testutil.Ticket(testutil.Claims(u, o, "user:"+u)), nil), testutil.Origin, nil))
	if code != 429 || reason != "user_connection_limit" {
		t.Fatalf("user limit: %d %s", code, reason)
	}
	u2 := testutil.UUID()
	e.open(t, testutil.Ticket(testutil.Claims(u2, o, "user:"+u2)), nil, nil)
	u3 := testutil.UUID()
	code, reason = status(t, e.get(t, e.sseURL(testutil.Ticket(testutil.Claims(u3, o, "user:"+u3)), nil), testutil.Origin, nil))
	if code != 429 || reason != "ip_connection_limit" {
		t.Fatalf("ip limit: %d %s", code, reason)
	}
}

// AC8b: CF-Connecting-IP counts only when trusted and the peer is the local tunnel.
func TestCFConnectingIP(t *testing.T) {
	e := newEnv(t, func(c *config.Config) { c.MaxConnsPerIP = 1; c.TrustCFHeader = true })
	o := testutil.UUID()
	for _, ip := range []string{"203.0.113.1", "203.0.113.2"} {
		u := testutil.UUID()
		e.open(t, testutil.Ticket(testutil.Claims(u, o, "user:"+u)), nil, map[string]string{"CF-Connecting-IP": ip})
	}
	u := testutil.UUID()
	code, _ := status(t, e.get(t, e.sseURL(testutil.Ticket(testutil.Claims(u, o, "user:"+u)), nil), testutil.Origin,
		map[string]string{"CF-Connecting-IP": "203.0.113.1"}))
	if code != 429 {
		t.Fatalf("same CF ip twice: %d", code)
	}

	r, _ := http.NewRequest("GET", "/", nil)
	r.RemoteAddr = "198.51.100.7:5555" // a public peer can't claim another address
	r.Header.Set("CF-Connecting-IP", "203.0.113.9")
	if got := gate.ClientIP(r, true); got != "198.51.100.7" {
		t.Fatalf("public peer: %s", got)
	}
	r.RemoteAddr = "127.0.0.1:5555"
	if got := gate.ClientIP(r, false); got != "127.0.0.1" {
		t.Fatalf("untrusted header honoured: %s", got)
	}
}

// AC13: heartbeat comments arrive at the configured interval.
func TestHeartbeat(t *testing.T) {
	e := newEnv(t, func(c *config.Config) { c.Heartbeat = 50 * time.Millisecond })
	u := testutil.UUID()
	r := e.open(t, testutil.Ticket(testutil.Claims(u, testutil.UUID(), "user:"+u)), nil, nil)
	start := time.Now()
	for i := 0; i < 3; i++ {
		c, ok := r.NextAny(time.Second)
		if !ok || c.Comment != "hb" {
			t.Fatalf("heartbeat %d: %+v", i, c)
		}
	}
	if el := time.Since(start); el < 100*time.Millisecond || el > 900*time.Millisecond {
		t.Fatalf("three heartbeats took %v", el)
	}
}

// AC12 (handler part): shutdown sends pulse.shutdown and ends the stream.
func TestShutdownEvent(t *testing.T) {
	e := newEnv(t, nil)
	u := testutil.UUID()
	r := e.open(t, testutil.Ticket(testutil.Claims(u, testutil.UUID(), "user:"+u)), nil, nil)
	e.srv.Hub.Shutdown()
	if ev, ok := r.Next(time.Second); !ok || ev.Event != "pulse.shutdown" {
		t.Fatalf("got %+v", ev)
	}
	if !r.Closed(time.Second) {
		t.Fatal("stream still open after shutdown")
	}
}

// AC14 and AC26: health, readiness and no metrics on the public port.
func TestHealthReadyMetrics(t *testing.T) {
	e := newEnv(t, nil)
	check := func(path string, want int) {
		t.Helper()
		resp, err := http.Get(e.ts.URL + path)
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		if resp.StatusCode != want {
			t.Fatalf("%s = %d, want %d", path, resp.StatusCode, want)
		}
	}
	check("/healthz", 200)
	check("/readyz", 503)
	e.ready.Store(true)
	check("/readyz", 200)
	e.ready.Store(false)
	check("/readyz", 503)
	check("/metrics", 404)

	rec := httptest.NewRecorder()
	e.srv.Internal().ServeHTTP(rec, httptest.NewRequest("GET", "/metrics", nil))
	body := rec.Body.String()
	for _, name := range []string{"pulse_connections", "pulse_events_received_total", "pulse_events_dropped_total",
		"pulse_clients_dropped_total", "pulse_tickets_rejected_total"} {
		if !strings.Contains(body, name) {
			t.Fatalf("metrics lack %s", name)
		}
	}
}

func wsURL(e *env, ticket string, q url.Values) string {
	return "ws" + strings.TrimPrefix(strings.Replace(e.sseURL(ticket, q), "/sse?", "/ws?", 1), "http")
}

func dialWS(t *testing.T, e *env, ticket string) *websocket.Conn {
	t.Helper()
	conn, _, err := websocket.Dial(context.Background(), wsURL(e, ticket, nil),
		&websocket.DialOptions{HTTPHeader: http.Header{"Origin": {testutil.Origin}}})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { conn.CloseNow() })
	waitFor(t, func() bool { return e.srv.Hub.Count() > 0 })
	return conn
}

// WS gets the same hints, with the resume id spliced in.
func TestWSDeliversAHint(t *testing.T) {
	e := newEnv(t, nil)
	u := testutil.UUID()
	conn := dialWS(t, e, testutil.Ticket(testutil.Claims(u, testutil.UUID(), "user:"+u)))
	d := e.srv.Hub.Publish(hint("user:" + u))
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	_, msg, err := conn.Read(ctx)
	if err != nil {
		t.Fatal(err)
	}
	var m map[string]any
	if err := json.Unmarshal(msg, &m); err != nil {
		t.Fatalf("%s: %v", msg, err)
	}
	if m["id"] != d.ID || m["topic"] != "user:"+u || m["kind"] != "hub.message" || len(m) != 5 {
		t.Fatalf("message %s", msg)
	}
}

// AC9: a message over 4096 bytes closes the connection with 1009.
func TestWSMessageTooBig(t *testing.T) {
	e := newEnv(t, nil)
	u := testutil.UUID()
	conn := dialWS(t, e, testutil.Ticket(testutil.Claims(u, testutil.UUID(), "user:"+u)))
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	if err := conn.Write(ctx, websocket.MessageText, []byte(strings.Repeat("x", 4097))); err != nil {
		t.Fatal(err)
	}
	_, _, err := conn.Read(ctx)
	var ce websocket.CloseError
	if !errors.As(err, &ce) || ce.Code != websocket.StatusMessageTooBig {
		t.Fatalf("got %v, want close 1009", err)
	}
	waitFor(t, func() bool { return e.srv.Hub.Count() == 0 })
}

// AC9: an unanswered ping ends the connection after the read timeout.
func TestWSReadDeadline(t *testing.T) {
	e := newEnv(t, func(c *config.Config) { c.Heartbeat = 50 * time.Millisecond; c.WSReadTimeout = 100 * time.Millisecond })
	u := testutil.UUID()
	conn := dialWS(t, e, testutil.Ticket(testutil.Claims(u, testutil.UUID(), "user:"+u)))
	_ = conn // never Read: the client library answers pings only while reading
	waitFor(t, func() bool { return e.srv.Hub.Count() == 0 })
}

func TestWSShutdown(t *testing.T) {
	e := newEnv(t, nil)
	u := testutil.UUID()
	conn := dialWS(t, e, testutil.Ticket(testutil.Claims(u, testutil.UUID(), "user:"+u)))
	e.srv.Hub.Shutdown()
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	_, msg, err := conn.Read(ctx)
	if err != nil || string(msg) != `{"control":"pulse.shutdown"}` {
		t.Fatalf("got %s %v", msg, err)
	}
	_, _, err = conn.Read(ctx)
	if websocket.CloseStatus(err) != websocket.StatusGoingAway {
		t.Fatalf("close: %v", err)
	}
}

// A stream lives no longer than PULSE_MAX_STREAM_AGE: it then gets pulse.reauth and ends, so the
// browser must ask Flask for a fresh ticket. A session Flask has since revoked gets no new one.
func TestSSEStreamMaxAgeSendsReauth(t *testing.T) {
	e := newEnv(t, func(c *config.Config) { c.MaxStreamAge = 150 * time.Millisecond })
	u := testutil.UUID()
	r := e.open(t, testutil.Ticket(testutil.Claims(u, testutil.UUID(), "user:"+u)), nil, nil)
	ev, ok := r.Next(2 * time.Second)
	if !ok || ev.Event != "pulse.reauth" {
		t.Fatalf("got %+v, want pulse.reauth", ev)
	}
	if !r.Closed(time.Second) {
		t.Fatal("stream still open after its maximum age")
	}
	waitFor(t, func() bool { return e.srv.Hub.Count() == 0 })
}

func TestWSStreamMaxAgeSendsReauth(t *testing.T) {
	e := newEnv(t, func(c *config.Config) { c.MaxStreamAge = 150 * time.Millisecond })
	u := testutil.UUID()
	conn := dialWS(t, e, testutil.Ticket(testutil.Claims(u, testutil.UUID(), "user:"+u)))
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	_, msg, err := conn.Read(ctx)
	if err != nil || string(msg) != `{"control":"pulse.reauth"}` {
		t.Fatalf("got %s %v", msg, err)
	}
	_, _, err = conn.Read(ctx)
	if websocket.CloseStatus(err) != websocket.StatusGoingAway {
		t.Fatalf("close: %v", err)
	}
}

// The kill switch and a revoked session reach streams that are already open: Disconnect
// (driven by a pulse_control NOTIFY) ends the matching streams with pulse.reauth.
func TestDisconnectEndsOnlyMatchingStreams(t *testing.T) {
	e := newEnv(t, nil)
	orgA, orgB := testutil.UUID(), testutil.UUID()
	a, b, c := testutil.UUID(), testutil.UUID(), testutil.UUID()
	ra := e.open(t, testutil.Ticket(testutil.Claims(a, orgA, "user:"+a)), nil, nil)
	rb := e.open(t, testutil.Ticket(testutil.Claims(b, orgA, "user:"+b)), nil, nil)
	rc := e.open(t, testutil.Ticket(testutil.Claims(c, orgB, "user:"+c)), nil, nil)

	if n := e.srv.Hub.Disconnect(a, ""); n != 1 {
		t.Fatalf("disconnected %d by user, want 1", n)
	}
	if ev, ok := ra.Next(time.Second); !ok || ev.Event != "pulse.reauth" {
		t.Fatalf("user a got %+v", ev)
	}
	if n := e.srv.Hub.Disconnect("", orgA); n != 1 {
		t.Fatalf("disconnected %d by org, want 1 (b)", n)
	}
	if ev, ok := rb.Next(time.Second); !ok || ev.Event != "pulse.reauth" {
		t.Fatalf("user b got %+v", ev)
	}
	e.srv.Hub.Publish(hint("user:" + c))
	if ev, ok := rc.Next(time.Second); !ok || ev.Event != "hub.message" {
		t.Fatalf("org B's stream should be untouched, got %+v", ev)
	}
	if n := e.srv.Hub.Disconnect("", ""); n != 1 {
		t.Fatalf("disconnect all ended %d, want 1", n)
	}
	if ev, ok := rc.Next(time.Second); !ok || ev.Event != "pulse.reauth" {
		t.Fatalf("user c got %+v", ev)
	}
}

// PULSE-LOGOUT-REVOKE: a ticket minted before a disconnect (a logout) and not yet spent can't
// open a stream after it, or that stream would run to its maximum age. On SSE and WS alike, it
// is refused for that user in that org only; a ticket minted after the cut (another device of
// the same person, re-ticketing on its still-valid session) gets in.
func TestATicketIssuedBeforeADisconnectOpensNoStream(t *testing.T) {
	e := newEnv(t, nil)
	org, otherOrg := testutil.UUID(), testutil.UUID()
	u, other := testutil.UUID(), testutil.UUID()
	early := func(user, o string) string { return testutil.Ticket(testutil.Claims(user, o, "user:"+user)) }
	mintedBefore, mintedBeforeWS := early(u, org), early(u, org)
	otherUser, otherOrgTicket := early(other, org), early(u, otherOrg)

	e.srv.Hub.Disconnect(u, org)

	if code, msg := status(t, e.get(t, e.sseURL(mintedBefore, nil), testutil.Origin, nil)); code != http.StatusUnauthorized || msg != "ticket_cut_off" {
		t.Fatalf("SSE with a ticket minted before the cut: %d %q", code, msg)
	}
	_, resp, err := websocket.Dial(context.Background(), wsURL(e, mintedBeforeWS, nil),
		&websocket.DialOptions{HTTPHeader: http.Header{"Origin": {testutil.Origin}}})
	if err == nil || resp == nil || resp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("WS with a ticket minted before the cut: %v %+v", err, resp)
	}
	if got := e.srv.Gate.Metrics.TicketsRejected("cut_off"); got != 2 {
		t.Fatalf("cut_off rejections %d, want 2", got)
	}
	if e.srv.Hub.Count() != 0 {
		t.Fatalf("%d streams registered", e.srv.Hub.Count())
	}

	e.open(t, otherUser, nil, nil)
	e.open(t, otherOrgTicket, nil, nil)
	after := testutil.Claims(u, org, "user:"+u)
	after.IAT, after.Exp = after.IAT+1, after.Exp+1 // the next second: minted after the cut
	e.open(t, testutil.Ticket(after), nil, nil)
}

// Drain waits for every stream handler, WS included, to finish after Shutdown.
func TestDrainWaitsForWSHandlers(t *testing.T) {
	e := newEnv(t, nil)
	u := testutil.UUID()
	conn := dialWS(t, e, testutil.Ticket(testutil.Claims(u, testutil.UUID(), "user:"+u)))
	e.srv.Hub.Shutdown()
	// The client has not read the close frame yet, so the handler is still in its close handshake.
	quick, qcancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer qcancel()
	if err := e.srv.Hub.Drain(quick); err == nil {
		t.Fatal("Drain returned while a WS handler was still closing")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	drained := make(chan error, 1)
	go func() { drained <- e.srv.Hub.Drain(ctx) }()
	_, msg, _ := conn.Read(ctx)
	if string(msg) != `{"control":"pulse.shutdown"}` {
		t.Fatalf("got %s", msg)
	}
	if _, _, err := conn.Read(ctx); websocket.CloseStatus(err) != websocket.StatusGoingAway {
		t.Fatalf("close: %v", err)
	}
	if err := <-drained; err != nil {
		t.Fatalf("Drain: %v", err)
	}
}
