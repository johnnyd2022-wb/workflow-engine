// Package metrics keeps Pulse's counters and serves them in the Prometheus text format.
// Hand-written to keep the dependency list to pgx and coder/websocket.
package metrics

import (
	"fmt"
	"io"
	"net/http"
	"runtime"
	"sort"
	"sync"
	"sync/atomic"
)

// Metrics is safe for concurrent use.
type Metrics struct {
	Connections     atomic.Int64 // open streams, SSE and WS together
	EventsReceived  atomic.Int64 // valid hints taken off the bus
	EventsInvalid   atomic.Int64 // bus payloads refused by the wire rules
	EventsDelivered atomic.Int64 // hint-to-connection queueings
	ClientsDropped  atomic.Int64 // connections cut because their buffer was full
	ConnsRefused    atomic.Int64 // over a connection limit
	OriginsRejected atomic.Int64
	BusConnected    atomic.Int64 // 1 while LISTEN is up
	BusReconnects   atomic.Int64
	ResyncsSent     atomic.Int64
	mu              sync.Mutex
	ticketsRejected map[string]int64
}

// New returns zeroed metrics.
func New() *Metrics { return &Metrics{ticketsRejected: map[string]int64{}} }

// TicketRejected counts a refused ticket by reason (a fixed string from package auth).
func (m *Metrics) TicketRejected(reason string) {
	m.mu.Lock()
	m.ticketsRejected[reason]++
	m.mu.Unlock()
}

// TicketsRejected returns the count for reason.
func (m *Metrics) TicketsRejected(reason string) int64 {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.ticketsRejected[reason]
}

// Render renders every metric.
func (m *Metrics) Render(w io.Writer) {
	gauge := func(name, help string, v int64) {
		fmt.Fprintf(w, "# HELP %s %s\n# TYPE %s gauge\n%s %d\n", name, help, name, name, v)
	}
	counter := func(name, help string, v int64) {
		fmt.Fprintf(w, "# HELP %s %s\n# TYPE %s counter\n%s %d\n", name, help, name, name, v)
	}
	gauge("pulse_connections", "Open SSE and WebSocket streams.", m.Connections.Load())
	gauge("pulse_bus_connected", "1 while the Postgres LISTEN connection is up.", m.BusConnected.Load())
	counter("pulse_events_received_total", "Valid hints received from the bus.", m.EventsReceived.Load())
	counter("pulse_events_dropped_total", "Bus payloads refused by the wire rules.", m.EventsInvalid.Load())
	counter("pulse_events_delivered_total", "Hints queued to a connection.", m.EventsDelivered.Load())
	counter("pulse_clients_dropped_total", "Connections cut for a full send buffer.", m.ClientsDropped.Load())
	counter("pulse_connections_refused_total", "Connections refused by a limit.", m.ConnsRefused.Load())
	counter("pulse_origins_rejected_total", "Requests refused for their Origin.", m.OriginsRejected.Load())
	counter("pulse_bus_reconnects_total", "Times the LISTEN connection was re-established.", m.BusReconnects.Load())
	counter("pulse_resyncs_total", "Resume ids Pulse could not serve.", m.ResyncsSent.Load())

	m.mu.Lock()
	reasons := make([]string, 0, len(m.ticketsRejected))
	for r := range m.ticketsRejected {
		reasons = append(reasons, r)
	}
	sort.Strings(reasons)
	fmt.Fprintf(w, "# HELP pulse_tickets_rejected_total Tickets refused, by reason.\n# TYPE pulse_tickets_rejected_total counter\n")
	for _, r := range reasons {
		fmt.Fprintf(w, "pulse_tickets_rejected_total{reason=%q} %d\n", r, m.ticketsRejected[r])
	}
	m.mu.Unlock()

	var ms runtime.MemStats
	runtime.ReadMemStats(&ms)
	gauge("pulse_go_goroutines", "Goroutines.", int64(runtime.NumGoroutine()))
	gauge("pulse_go_heap_inuse_bytes", "Heap in use.", int64(ms.HeapInuse))
	gauge("pulse_go_sys_bytes", "Memory obtained from the OS.", int64(ms.Sys))
}

// Handler serves the metrics. Mount it only on the internal listener.
func (m *Metrics) Handler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/plain; version=0.0.4")
		m.Render(w)
	})
}
