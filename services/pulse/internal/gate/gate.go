// Package gate admits a stream request: Origin, ticket, topics, then the client address.
// SSE and WebSocket share it so the two transports can't drift apart on security.
package gate

import (
	"errors"
	"log/slog"
	"net"
	"net/http"
	"net/netip"
	"strings"
	"time"

	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/auth"
	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/hub"
	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/metrics"
)

// Gate holds what admission needs.
type Gate struct {
	Secret        []byte
	Origins       map[string]bool
	Replay        *auth.ReplayCache
	TrustCFHeader bool
	Metrics       *metrics.Metrics
	Log           *slog.Logger
	Now           func() time.Time
}

// Admission is an admitted request.
type Admission struct {
	Claims *auth.Claims
	Topics []string // the subset asked for, or every granted topic
	IP     string
	LastID string
}

// Refusal is a request turned away, with the status to answer.
type Refusal struct {
	Status int
	Code   string // fixed string, safe to log and to send
}

func (r *Refusal) Error() string { return r.Code }

// Admit checks r. The ticket is spent only after Origin, signature, claims and topics
// all pass, so a request refused for its Origin never burns the browser's ticket.
func (g *Gate) Admit(r *http.Request) (*Admission, error) {
	now := time.Now
	if g.Now != nil {
		now = g.Now
	}
	origin := strings.ToLower(r.Header.Get("Origin"))
	if origin == "" || !g.Origins[origin] {
		g.Metrics.OriginsRejected.Add(1)
		g.Log.Warn("pulse_origin_rejected", "origin_present", origin != "")
		return nil, &Refusal{http.StatusForbidden, "origin_not_allowed"}
	}
	q := r.URL.Query()
	claims, err := auth.Verify(g.Secret, q.Get("ticket"), now())
	if err != nil {
		return nil, g.ticketRefused(auth.ReasonOf(err))
	}
	topics := claims.Topics
	if raw := q.Get("topics"); raw != "" {
		topics = nil
		seen := map[string]bool{}
		for _, t := range strings.Split(raw, ",") {
			if !claims.Grants(t) {
				g.Metrics.TicketRejected("topic_not_granted")
				g.Log.Warn("pulse_topic_not_granted", "user_id", claims.Sub, "org_id", claims.Org)
				return nil, &Refusal{http.StatusForbidden, "topic_not_granted"}
			}
			if !seen[t] {
				seen[t] = true
				topics = append(topics, t)
			}
		}
	}
	if err := g.Replay.Spend(claims, now()); err != nil {
		return nil, g.ticketRefused(auth.ReasonOf(err))
	}
	lastID := r.Header.Get("Last-Event-ID")
	if lastID == "" {
		lastID = q.Get("last_event_id")
	}
	if len(lastID) > 64 {
		lastID = "bad" // forces a resync rather than parsing a huge value
	}
	return &Admission{Claims: claims, Topics: topics, IP: ClientIP(r, g.TrustCFHeader), LastID: lastID}, nil
}

func (g *Gate) ticketRefused(reason string) error {
	if reason == "" {
		reason = auth.ReasonMalformed
	}
	g.Metrics.TicketRejected(reason)
	g.Log.Warn("pulse_ticket_rejected", "reason", reason)
	return &Refusal{http.StatusUnauthorized, "ticket_" + reason}
}

// LimitRefusal maps an error from hub.Register to a refusal.
func LimitRefusal(err error, m *metrics.Metrics) *Refusal {
	if errors.Is(err, hub.ErrCutOff) {
		// Not a limit: the ticket predates a disconnect (a logout). The browser re-tickets,
		// and Flask refuses a session that has ended.
		m.TicketRejected("cut_off")
		return &Refusal{http.StatusUnauthorized, "ticket_cut_off"}
	}
	m.ConnsRefused.Add(1)
	switch {
	case errors.Is(err, hub.ErrUserLimit):
		return &Refusal{http.StatusTooManyRequests, "user_connection_limit"}
	case errors.Is(err, hub.ErrIPLimit):
		return &Refusal{http.StatusTooManyRequests, "ip_connection_limit"}
	default:
		return &Refusal{http.StatusServiceUnavailable, "unavailable"}
	}
}

// CORS sets the CORS response headers when r's Origin is allowed, and nothing otherwise.
// No credentials: Pulse never reads cookies, the ticket is the only credential.
func (g *Gate) CORS(w http.ResponseWriter, r *http.Request) {
	origin := strings.ToLower(r.Header.Get("Origin"))
	if origin != "" && g.Origins[origin] {
		w.Header().Set("Access-Control-Allow-Origin", r.Header.Get("Origin"))
		w.Header().Add("Vary", "Origin")
	}
}

// Write answers a refusal as JSON, with CORS for an allowed origin so a browser script can
// read why (an EventSource can't, but fetch-based probes and tests can).
func (g *Gate) Write(w http.ResponseWriter, r *http.Request, err error) {
	var ref *Refusal
	if !errors.As(err, &ref) {
		ref = &Refusal{http.StatusInternalServerError, "error"}
	}
	g.CORS(w, r)
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(ref.Status)
	_, _ = w.Write([]byte(`{"error":"` + ref.Code + `"}`))
}

// ClientIP is the TCP peer, or CF-Connecting-IP when trusted and the peer is the local
// cloudflared tunnel (loopback or a private address). A public peer can't set it.
func ClientIP(r *http.Request, trustCF bool) string {
	host, _, err := net.SplitHostPort(r.RemoteAddr)
	if err != nil {
		host = r.RemoteAddr
	}
	peer, perr := netip.ParseAddr(host)
	if trustCF && perr == nil && (peer.IsLoopback() || peer.IsPrivate()) {
		if cf, err := netip.ParseAddr(strings.TrimSpace(r.Header.Get("CF-Connecting-IP"))); err == nil {
			return cf.String()
		}
	}
	if perr == nil {
		return peer.String()
	}
	return host
}
