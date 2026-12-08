// Package hub routes hints to connections by topic.
//
// One Hub per process. The bus calls Publish for each hint; every connection (SSE or WS)
// is a Client registered for the topics its ticket grants. Publish never blocks: each
// client has a fixed buffer, and a client whose buffer is full is cut off so one slow
// browser can't hold up the rest. Recent hints are kept in a ring so a reconnecting
// client can resume from its Last-Event-ID.
package hub

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	mrand "math/rand/v2"
	"strconv"
	"strings"
	"sync"
	"time"

	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/auth"
	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/event"
	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/metrics"
)

// Limit errors, mapped to HTTP statuses by the transports.
var (
	ErrUserLimit = errors.New("too many connections for this user")
	ErrIPLimit   = errors.New("too many connections from this address")
	ErrFull      = errors.New("server is at its connection limit")
	ErrClosed    = errors.New("hub is shutting down")
	// ErrCutOff: the ticket was issued at or before a Disconnect that matches it, so it may
	// belong to a session that has since ended. The transports answer 401 ticket_cut_off.
	ErrCutOff = errors.New("ticket issued before a disconnect")
)

// Close reasons.
const (
	ReasonSlow     = "slow_consumer"
	ReasonShutdown = "shutdown"
	// ReasonReauth: the stream reached its maximum age, or a pulse_control NOTIFY ended it.
	// The browser must ask Flask for a new ticket, which Flask refuses to a revoked session
	// or when real time is switched off.
	ReasonReauth = "reauth"
)

// Delivery is one hint as sent to a client, with its resume id.
type Delivery struct {
	ID      string
	Kind    string
	Data    []byte
	Control bool // a pulse.* control message (resync), with no id and no hint
}

// Client is one open stream.
type Client struct {
	User, Org, IP string
	Topics        []string
	send          chan Delivery
	done          chan struct{}
	once          sync.Once
	reason        string // set before done is closed
	registered    bool   // guarded by Hub.mu

	// Issued is the ticket's iat. Register refuses the client if a matching Disconnect came at
	// or after it; the zero time skips that check.
	Issued time.Time
}

// NewClient makes a client with a send buffer of size buf.
func NewClient(user, org, ip string, topics []string, buf int) *Client {
	return &Client{User: user, Org: org, IP: ip, Topics: topics, send: make(chan Delivery, buf), done: make(chan struct{})}
}

// Send yields hints queued for this client.
func (c *Client) Send() <-chan Delivery { return c.send }

// Done is closed when the hub cuts the client off; Reason then says why.
func (c *Client) Done() <-chan struct{} { return c.done }

// Reason is why the client was cut off ("" while it is open).
func (c *Client) Reason() string {
	select {
	case <-c.done:
		return c.reason
	default:
		return ""
	}
}

func (c *Client) close(reason string) {
	c.once.Do(func() {
		c.reason = reason
		close(c.done)
	})
}

// CloseAs marks the client closed with reason, if nothing closed it first. A transport uses
// it when it ends the stream itself (at its maximum age), so its close log says why.
func (c *Client) CloseAs(reason string) { c.close(reason) }

// AgeLimit is a timer for a stream's maximum age, with up to 10% random jitter so streams
// opened together (after a deploy) don't all come back for tickets at the same moment. A
// zero or negative max gives a timer that never fires.
func AgeLimit(max time.Duration) *time.Timer {
	if max <= 0 {
		t := time.NewTimer(time.Hour)
		t.Stop()
		return t
	}
	return time.NewTimer(max + mrand.N(max/10+1))
}

type entry struct {
	seq   uint64
	topic string
	d     Delivery
}

// Limits bound the hub.
type Limits struct {
	PerUser, PerIP, Total int
}

// Hub is safe for concurrent use.
type Hub struct {
	mu      sync.Mutex
	epoch   string
	seq     uint64
	ring    []entry // circular, len == cap once full
	head    int     // next write position
	topics  map[string]map[*Client]struct{}
	perUser map[string]int
	perIP   map[string]int
	total   int
	closed  bool
	limits  Limits
	m       *metrics.Metrics
	active  int           // stream handlers still running (Enter/Leave), registered or not
	drained chan struct{} // closed once the hub is shut down and active reaches 0
	cutoffs []cutoff      // recent Disconnects, kept while a ticket issued before them could be live
}

// cutoff is one Disconnect: an empty user or org matches any, as in Disconnect.
type cutoff struct {
	user, org string
	at        time.Time
}

// cutoffMemory is how long a Disconnect is remembered: the longest a ticket issued before it
// stays usable (its lifetime, plus the skew allowed past exp).
const cutoffMemory = auth.MaxLifetime + auth.ClockSkew

// New makes a hub keeping ringSize recent hints.
func New(ringSize int, limits Limits, m *metrics.Metrics) *Hub {
	var b [6]byte
	_, _ = rand.Read(b[:])
	if m == nil {
		m = metrics.New()
	}
	return &Hub{
		epoch:   hex.EncodeToString(b[:]),
		ring:    make([]entry, 0, ringSize),
		topics:  map[string]map[*Client]struct{}{},
		perUser: map[string]int{},
		perIP:   map[string]int{},
		limits:  limits,
		m:       m,
		drained: make(chan struct{}),
	}
}

// Epoch identifies this process's id space.
func (h *Hub) Epoch() string { return h.epoch }

// Resume is what Register found for a Last-Event-ID.
type Resume struct {
	Replay []Delivery // hints after the id, oldest first
	Resync bool       // the id could not be served; the client must refetch
}

// Register adds c and, if lastID is set, collects what it missed. Registration and the
// replay are taken under one lock with Publish, so nothing is missed or repeated between
// them: everything in Replay predates everything that arrives on c.Send().
func (h *Hub) Register(c *Client, lastID string) (Resume, error) {
	h.mu.Lock()
	defer h.mu.Unlock()
	switch {
	case h.closed:
		return Resume{}, ErrClosed
	case h.total >= h.limits.Total:
		return Resume{}, ErrFull
	case h.perUser[c.User] >= h.limits.PerUser:
		return Resume{}, ErrUserLimit
	case h.perIP[c.IP] >= h.limits.PerIP:
		return Resume{}, ErrIPLimit
	case h.cutOffLocked(c):
		return Resume{}, ErrCutOff
	}
	for _, t := range c.Topics {
		set := h.topics[t]
		if set == nil {
			set = map[*Client]struct{}{}
			h.topics[t] = set
		}
		set[c] = struct{}{}
	}
	h.perUser[c.User]++
	h.perIP[c.IP]++
	h.total++
	c.registered = true
	h.m.Connections.Add(1)
	if lastID == "" {
		return Resume{}, nil
	}
	return h.resumeLocked(c, lastID), nil
}

func (h *Hub) resumeLocked(c *Client, lastID string) Resume {
	epoch, seqStr, ok := strings.Cut(lastID, "-")
	last, err := strconv.ParseUint(seqStr, 10, 64)
	if !ok || err != nil || epoch != h.epoch || last > h.seq {
		h.m.ResyncsSent.Add(1)
		return Resume{Resync: true}
	}
	if last == h.seq {
		return Resume{}
	}
	oldest := h.seq - uint64(len(h.ring)) + 1 // seq of the oldest kept entry
	if last+1 < oldest {
		h.m.ResyncsSent.Add(1)
		return Resume{Resync: true}
	}
	want := make(map[string]bool, len(c.Topics))
	for _, t := range c.Topics {
		want[t] = true
	}
	var out []Delivery
	n := len(h.ring)
	start := 0
	if n == cap(h.ring) {
		start = h.head
	}
	for i := 0; i < n; i++ {
		e := h.ring[(start+i)%n]
		if e.seq > last && want[e.topic] {
			out = append(out, e.d)
		}
	}
	return Resume{Replay: out}
}

// Unregister removes c. Safe to call more than once and after the hub cut c off.
func (h *Hub) Unregister(c *Client) {
	h.mu.Lock()
	h.removeLocked(c)
	h.mu.Unlock()
}

func (h *Hub) removeLocked(c *Client) {
	if !c.registered {
		return
	}
	c.registered = false
	for _, t := range c.Topics {
		if set := h.topics[t]; set != nil {
			delete(set, c)
			if len(set) == 0 {
				delete(h.topics, t)
			}
		}
	}
	if h.perUser[c.User]--; h.perUser[c.User] <= 0 {
		delete(h.perUser, c.User)
	}
	if h.perIP[c.IP]--; h.perIP[c.IP] <= 0 {
		delete(h.perIP, c.IP)
	}
	h.total--
	h.m.Connections.Add(-1)
}

// Publish sends e to every client granted its topic, and keeps it for resume.
func (h *Hub) Publish(e event.Event) Delivery {
	data := e.Encode()
	h.mu.Lock()
	defer h.mu.Unlock()
	h.seq++
	d := Delivery{ID: h.epoch + "-" + strconv.FormatUint(h.seq, 10), Kind: e.Kind, Data: data}
	en := entry{seq: h.seq, topic: e.Topic, d: d}
	if len(h.ring) < cap(h.ring) {
		h.ring = append(h.ring, en)
		h.head = len(h.ring) % cap(h.ring)
	} else if cap(h.ring) > 0 {
		h.ring[h.head] = en
		h.head = (h.head + 1) % cap(h.ring)
	}
	for c := range h.topics[e.Topic] {
		select {
		case c.send <- d:
			h.m.EventsDelivered.Add(1)
		default:
			h.m.ClientsDropped.Add(1)
			h.removeLocked(c)
			c.close(ReasonSlow)
		}
	}
	return d
}

// PublishEvent is Publish without the result, for the bus.
func (h *Hub) PublishEvent(e event.Event) { h.Publish(e) }

// ResyncAll tells every client to refetch, for when the bus was down and hints may have
// been missed. A client with a full buffer is cut off, as in Publish.
func (h *Hub) ResyncAll() {
	d := Delivery{Kind: "pulse.resync", Control: true}
	h.mu.Lock()
	defer h.mu.Unlock()
	seen := map[*Client]bool{}
	for _, set := range h.topics {
		for c := range set {
			if seen[c] {
				continue
			}
			seen[c] = true
			select {
			case c.send <- d:
				h.m.ResyncsSent.Add(1)
			default:
				h.m.ClientsDropped.Add(1)
				h.removeLocked(c)
				c.close(ReasonSlow)
			}
		}
	}
}

// Shutdown refuses new clients and cuts off every open one with ReasonShutdown.
func (h *Hub) Shutdown() {
	h.mu.Lock()
	defer h.mu.Unlock()
	if !h.closed && h.active == 0 {
		close(h.drained)
	}
	h.closed = true
	for _, set := range h.topics {
		for c := range set {
			h.removeLocked(c)
			c.close(ReasonShutdown)
		}
	}
}

// Disconnect cuts off every client of user and org with ReasonReauth; an empty user or org
// matches any. It returns how many were cut off.
//
// It also refuses, for cutoffMemory, any matching stream whose ticket was issued in or before
// this second. Otherwise a ticket minted just before a logout, and not yet spent, could open a
// stream after the cut that runs to its maximum age (PULSE-LOGOUT-REVOKE). A ticket carries
// whole seconds, so a fresh ticket minted in the same second is refused too; the browser
// backs off and its next ticket gets in.
func (h *Hub) Disconnect(user, org string) int {
	h.mu.Lock()
	defer h.mu.Unlock()
	now := time.Now()
	kept := h.cutoffs[:0]
	for _, c := range h.cutoffs {
		if now.Sub(c.at) < cutoffMemory {
			kept = append(kept, c)
		}
	}
	h.cutoffs = append(kept, cutoff{user: user, org: org, at: now})
	n := 0
	for _, set := range h.topics {
		for c := range set {
			if (user == "" || c.User == user) && (org == "" || c.Org == org) {
				h.removeLocked(c)
				c.close(ReasonReauth)
				n++
			}
		}
	}
	return n
}

func (h *Hub) cutOffLocked(c *Client) bool {
	if c.Issued.IsZero() {
		return false
	}
	for _, k := range h.cutoffs {
		if (k.user == "" || c.User == k.user) && (k.org == "" || c.Org == k.org) && c.Issued.Unix() <= k.at.Unix() {
			return true
		}
	}
	return false
}

// Enter records a stream handler starting. It returns false once the hub is shut down; the
// handler must then refuse the request. Every true Enter needs one Leave.
func (h *Hub) Enter() bool {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.closed {
		return false
	}
	h.active++
	return true
}

// Leave records a stream handler finishing, after its last write and close.
func (h *Hub) Leave() {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.active--
	if h.closed && h.active == 0 {
		close(h.drained)
	}
}

// Drain waits, after Shutdown, until every stream handler has left: SSE and WS handlers alike
// have sent pulse.shutdown and closed. http.Server.Shutdown doesn't wait for hijacked (WS)
// connections, so the process waits here. It returns ctx's error if the deadline comes first.
func (h *Hub) Drain(ctx context.Context) error {
	select {
	case <-h.drained:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

// Count is the number of registered clients.
func (h *Hub) Count() int {
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.total
}
