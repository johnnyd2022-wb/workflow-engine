// Package sse serves hints as Server-Sent Events.
//
// Wire format, one hint per event:
//
//	id: <epoch>-<seq>
//	event: <kind>
//	data: {"topic":"…","kind":"…","ids":[…],"cursor":"…"}
//
// A ": hb" comment every heartbeat keeps Cloudflare (which cuts idle streams at ~100s)
// from closing the stream. "pulse.resync" tells the client to refetch; "pulse.shutdown"
// tells it to reconnect elsewhere.
package sse

import (
	"io"
	"log/slog"
	"net/http"
	"time"

	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/gate"
	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/hub"
)

// Handler is the GET /sse endpoint.
type Handler struct {
	Gate         *gate.Gate
	Hub          *hub.Hub
	Heartbeat    time.Duration
	WriteTimeout time.Duration
	MaxAge       time.Duration // then pulse.reauth and close (config.MaxStreamAge); 0 means no limit
	SendBuffer   int
	Log          *slog.Logger
}

func (h *Handler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if r.Method == http.MethodOptions {
		// EventSource never preflights; answer cleanly rather than 405 for probes.
		h.Gate.CORS(w, r)
		w.WriteHeader(http.StatusNoContent)
		return
	}
	if r.Method != http.MethodGet {
		w.Header().Set("Allow", "GET")
		http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
		return
	}
	if !h.Hub.Enter() {
		h.Gate.Write(w, r, gate.LimitRefusal(hub.ErrClosed, h.Gate.Metrics))
		return
	}
	defer h.Hub.Leave()
	adm, err := h.Gate.Admit(r)
	if err != nil {
		h.Gate.Write(w, r, err)
		return
	}
	c := hub.NewClient(adm.Claims.Sub, adm.Claims.Org, adm.IP, adm.Topics, h.SendBuffer)
	c.Issued = time.Unix(adm.Claims.IAT, 0)
	resume, err := h.Hub.Register(c, adm.LastID)
	if err != nil {
		h.Gate.Write(w, r, gate.LimitRefusal(err, h.Gate.Metrics))
		return
	}
	defer h.Hub.Unregister(c)

	rc := http.NewResponseController(w)
	h.Gate.CORS(w, r)
	hd := w.Header()
	hd.Set("Content-Type", "text/event-stream")
	hd.Set("Cache-Control", "no-store")
	hd.Set("X-Accel-Buffering", "no")
	w.WriteHeader(http.StatusOK)

	// net/http already buffers the response (4 KB per connection), so write straight to it
	// and flush; a second buffer here would cost another 4 KB for every open stream.
	bw := &errWriter{w: w, rc: rc, timeout: h.WriteTimeout}
	flush := func() bool {
		bw.arm() // covers a flush with nothing written since the last one (none today, but cheap)
		ok := bw.err == nil && rc.Flush() == nil
		bw.armed = false
		return ok
	}
	log := h.Log.With("user_id", adm.Claims.Sub, "org_id", adm.Claims.Org, "topics", len(adm.Topics))
	log.Info("pulse_sse_open", "resume", adm.LastID != "", "resync", resume.Resync, "replayed", len(resume.Replay))
	defer func() { log.Info("pulse_sse_close", "reason", c.Reason()) }()

	_, _ = bw.WriteString(": ok\n\n")
	if resume.Resync {
		writeControl(bw, "pulse.resync")
	}
	for _, d := range resume.Replay {
		writeDelivery(bw, d)
	}
	if !flush() {
		return
	}

	tick := time.NewTicker(h.Heartbeat)
	defer tick.Stop()
	expire := hub.AgeLimit(h.MaxAge)
	defer expire.Stop()
	for {
		select {
		case d := <-c.Send():
			writeDelivery(bw, d)
			// Coalesce whatever else is already queued into the same flush.
			for more := true; more; {
				select {
				case d := <-c.Send():
					writeDelivery(bw, d)
				default:
					more = false
				}
			}
			if !flush() {
				return
			}
		case <-tick.C:
			_, _ = bw.WriteString(": hb\n\n")
			if !flush() {
				return
			}
		case <-expire.C:
			c.CloseAs(hub.ReasonReauth)
			writeControl(bw, "pulse.reauth")
			flush()
			return
		case <-c.Done():
			switch c.Reason() {
			case hub.ReasonShutdown:
				writeControl(bw, "pulse.shutdown")
				flush()
			case hub.ReasonReauth:
				writeControl(bw, "pulse.reauth")
				flush()
			}
			return
		case <-r.Context().Done():
			return
		}
	}
}

// errWriter remembers the first write error so the event writers can stay simple, and
// sets the write deadline before the first write of each batch: a write that fills
// net/http's buffer reaches the socket, so it must already be bounded.
type errWriter struct {
	w       http.ResponseWriter
	rc      *http.ResponseController
	timeout time.Duration
	armed   bool
	err     error
}

func (e *errWriter) arm() {
	if !e.armed {
		_ = e.rc.SetWriteDeadline(time.Now().Add(e.timeout))
		e.armed = true
	}
}

func (e *errWriter) WriteString(s string) (int, error) {
	if e.err != nil {
		return 0, e.err
	}
	e.arm()
	n, err := io.WriteString(e.w, s)
	e.err = err
	return n, err
}

func (e *errWriter) Write(b []byte) (int, error) {
	if e.err != nil {
		return 0, e.err
	}
	e.arm()
	n, err := e.w.Write(b)
	e.err = err
	return n, err
}

func writeDelivery(bw *errWriter, d hub.Delivery) {
	if d.Control {
		writeControl(bw, d.Kind)
		return
	}
	_, _ = bw.WriteString("id: ")
	_, _ = bw.WriteString(d.ID)
	_, _ = bw.WriteString("\nevent: ")
	_, _ = bw.WriteString(d.Kind)
	_, _ = bw.WriteString("\ndata: ")
	_, _ = bw.Write(d.Data) // compact JSON: never contains a newline
	_, _ = bw.WriteString("\n\n")
}

func writeControl(bw *errWriter, kind string) {
	_, _ = bw.WriteString("event: ")
	_, _ = bw.WriteString(kind)
	_, _ = bw.WriteString("\ndata: {}\n\n")
}
