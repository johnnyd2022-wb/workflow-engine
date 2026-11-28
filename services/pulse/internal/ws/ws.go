// Package ws serves hints over WebSocket, from the same hub as SSE.
//
// Each hint is one text message: the hint's JSON with Pulse's resume id added,
// {"id":"<epoch>-<seq>","topic":…,"kind":…,"ids":[…],"cursor":…}. Control messages are
// {"control":"pulse.resync"} and {"control":"pulse.shutdown"}. Messages from the client are
// reserved for later two-way features and are read and discarded, capped at 4096 bytes.
package ws

import (
	"context"
	"log/slog"
	"net/http"
	"net/url"
	"time"

	"github.com/coder/websocket"

	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/gate"
	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/hub"
)

// MaxMessageBytes caps a message read from a client.
const MaxMessageBytes = 4096

// Handler is the GET /ws endpoint.
type Handler struct {
	Gate         *gate.Gate
	Hub          *hub.Hub
	Heartbeat    time.Duration
	WriteTimeout time.Duration
	ReadTimeout  time.Duration // a ping must be answered within this
	SendBuffer   int
	Log          *slog.Logger
}

func (h *Handler) originPatterns() []string {
	var out []string
	for o := range h.Gate.Origins {
		if u, err := url.Parse(o); err == nil {
			out = append(out, u.Host)
		}
	}
	return out
}

func (h *Handler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	adm, err := h.Gate.Admit(r)
	if err != nil {
		h.Gate.Write(w, r, err)
		return
	}
	c := hub.NewClient(adm.Claims.Sub, adm.Claims.Org, adm.IP, adm.Topics, h.SendBuffer)
	resume, err := h.Hub.Register(c, adm.LastID)
	if err != nil {
		h.Gate.Write(w, r, gate.LimitRefusal(err, h.Gate.Metrics))
		return
	}
	defer h.Hub.Unregister(c)

	// The gate already matched Origin exactly; the library checks it again by host.
	conn, err := websocket.Accept(w, r, &websocket.AcceptOptions{OriginPatterns: h.originPatterns()})
	if err != nil {
		return // Accept has answered the request
	}
	defer conn.CloseNow()
	conn.SetReadLimit(MaxMessageBytes)

	log := h.Log.With("user_id", adm.Claims.Sub, "org_id", adm.Claims.Org, "topics", len(adm.Topics))
	log.Info("pulse_ws_open", "resume", adm.LastID != "", "resync", resume.Resync, "replayed", len(resume.Replay))
	defer func() { log.Info("pulse_ws_close", "reason", c.Reason()) }()

	ctx, cancel := context.WithCancel(r.Context())
	defer cancel()

	// Reader: needed for pongs and close frames. An oversize message makes Read fail and
	// the library close with 1009 (message too big).
	go func() {
		defer cancel()
		for {
			if _, _, err := conn.Read(ctx); err != nil {
				return
			}
		}
	}()
	// Liveness: a ping that isn't answered within ReadTimeout ends the connection.
	go func() {
		defer cancel()
		t := time.NewTicker(h.Heartbeat)
		defer t.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-t.C:
				pctx, pcancel := context.WithTimeout(ctx, h.ReadTimeout)
				err := conn.Ping(pctx)
				pcancel()
				if err != nil {
					return
				}
			}
		}
	}()

	write := func(b []byte) bool {
		wctx, wcancel := context.WithTimeout(ctx, h.WriteTimeout)
		defer wcancel()
		return conn.Write(wctx, websocket.MessageText, b) == nil
	}
	if resume.Resync && !write(control("pulse.resync")) {
		return
	}
	for _, d := range resume.Replay {
		if !write(message(d)) {
			return
		}
	}
	for {
		select {
		case d := <-c.Send():
			if !write(message(d)) {
				return
			}
		case <-c.Done():
			if c.Reason() == hub.ReasonShutdown {
				write(control("pulse.shutdown"))
				conn.Close(websocket.StatusGoingAway, "shutdown")
			} else {
				conn.Close(websocket.StatusPolicyViolation, "too slow")
			}
			return
		case <-ctx.Done():
			return
		}
	}
}

func control(kind string) []byte { return []byte(`{"control":"` + kind + `"}`) }

func message(d hub.Delivery) []byte {
	if d.Control {
		return control(d.Kind)
	}
	// d.Data is a JSON object starting with '{'; splice the id in front of its keys.
	out := make([]byte, 0, len(d.Data)+len(d.ID)+8)
	out = append(out, `{"id":"`...)
	out = append(out, d.ID...)
	out = append(out, `",`...)
	return append(out, d.Data[1:]...)
}
