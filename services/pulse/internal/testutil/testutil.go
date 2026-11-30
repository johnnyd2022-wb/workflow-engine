// Package testutil holds helpers shared by Pulse's tests: ticket minting and an SSE reader.
package testutil

import (
	"bufio"
	"crypto/rand"
	"encoding/hex"
	"io"
	"net/http"
	"strings"
	"time"

	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/auth"
)

// Secret is a test signing key (32+ bytes).
var Secret = []byte("test-secret-test-secret-test-secret!")

// Origin is the allowed origin in tests.
const Origin = "https://app.test"

// UUID returns a random v4-shaped uuid.
func UUID() string {
	var b [16]byte
	_, _ = rand.Read(b[:])
	h := hex.EncodeToString(b[:])
	return h[0:8] + "-" + h[8:12] + "-4" + h[13:16] + "-a" + h[17:20] + "-" + h[20:32]
}

// JTI returns a random ticket id.
func JTI() string {
	var b [16]byte
	_, _ = rand.Read(b[:])
	return hex.EncodeToString(b[:])
}

// Claims returns valid claims for user/org granting topics, issued now.
func Claims(user, org string, topics ...string) auth.Claims {
	now := time.Now().Unix()
	return auth.Claims{V: 1, Aud: "pulse", JTI: JTI(), Sub: user, Org: org, Topics: topics, IAT: now, Exp: now + 60}
}

// Ticket signs c with Secret.
func Ticket(c auth.Claims) string {
	t, err := auth.Sign(Secret, c)
	if err != nil {
		panic(err)
	}
	return t
}

// Event is one parsed SSE event (or comment, when Comment is set).
type Event struct {
	ID, Event, Data, Comment string
}

// SSEReader reads events from a stream.
type SSEReader struct {
	Resp *http.Response
	ch   chan Event
}

// NewSSEReader starts reading resp.Body in the background.
func NewSSEReader(resp *http.Response) *SSEReader {
	r := &SSEReader{Resp: resp, ch: make(chan Event, 1024)}
	go r.loop(resp.Body)
	return r
}

func (r *SSEReader) loop(body io.Reader) {
	defer close(r.ch)
	sc := bufio.NewScanner(body)
	var cur Event
	for sc.Scan() {
		line := sc.Text()
		switch {
		case line == "":
			if cur != (Event{}) {
				r.ch <- cur
			}
			cur = Event{}
		case strings.HasPrefix(line, ":"):
			cur.Comment = strings.TrimSpace(line[1:])
		case strings.HasPrefix(line, "id: "):
			cur.ID = line[4:]
		case strings.HasPrefix(line, "event: "):
			cur.Event = line[7:]
		case strings.HasPrefix(line, "data: "):
			cur.Data = line[6:]
		}
	}
}

// Next returns the next event that is not a comment, or ok=false on timeout or EOF.
func (r *SSEReader) Next(timeout time.Duration) (Event, bool) {
	deadline := time.After(timeout)
	for {
		select {
		case e, ok := <-r.ch:
			if !ok {
				return Event{}, false
			}
			if e.Comment != "" && e.Event == "" {
				continue
			}
			return e, true
		case <-deadline:
			return Event{}, false
		}
	}
}

// NextAny returns the next event or comment.
func (r *SSEReader) NextAny(timeout time.Duration) (Event, bool) {
	select {
	case e, ok := <-r.ch:
		return e, ok
	case <-time.After(timeout):
		return Event{}, false
	}
}

// Closed reports whether the stream ended within timeout.
func (r *SSEReader) Closed(timeout time.Duration) bool {
	deadline := time.After(timeout)
	for {
		select {
		case _, ok := <-r.ch:
			if !ok {
				return true
			}
		case <-deadline:
			return false
		}
	}
}
