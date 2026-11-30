// Package event defines the hint Pulse carries and the rules a hint must follow.
//
// A hint names a topic, a kind, some ids and a cursor. It never carries content: the
// browser fetches the real data from Flask, which does the authorisation. The same rules
// are enforced on the Flask side by app/core/realtime/events.py; keep the two in step.
package event

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
)

// MaxPayloadBytes is the largest encoded hint accepted from the bus.
const MaxPayloadBytes = 2048

// MaxIDs is the most ids one hint may carry.
const MaxIDs = 50

var (
	topicRe  = regexp.MustCompile(`^[a-z][a-z0-9_]{0,31}(:[A-Za-z0-9_-]{1,64}){1,4}$`)
	kindRe   = regexp.MustCompile(`^[a-z][a-z0-9_]{0,31}(\.[a-z][a-z0-9_]{0,31}){0,3}$`)
	idRe     = regexp.MustCompile(`^[A-Za-z0-9_-]{1,64}$`)
	cursorRe = regexp.MustCompile(`^[A-Za-z0-9_.:-]{1,64}$`)
)

// Event is one hint.
type Event struct {
	Topic  string   `json:"topic"`
	Kind   string   `json:"kind"`
	IDs    []string `json:"ids"`
	Cursor string   `json:"cursor,omitempty"`
}

// ErrInvalid is wrapped by every validation failure.
var ErrInvalid = errors.New("invalid event")

func invalid(format string, args ...any) error {
	return fmt.Errorf("%w: %s", ErrInvalid, fmt.Sprintf(format, args...))
}

// ValidTopic reports whether s is a well-formed topic name.
func ValidTopic(s string) bool { return topicRe.MatchString(s) }

// Validate checks e against the wire rules.
func (e Event) Validate() error {
	if !topicRe.MatchString(e.Topic) {
		return invalid("bad topic")
	}
	if !kindRe.MatchString(e.Kind) {
		return invalid("bad kind")
	}
	if len(e.IDs) > MaxIDs {
		return invalid("too many ids")
	}
	for _, id := range e.IDs {
		if !idRe.MatchString(id) {
			return invalid("bad id")
		}
	}
	if e.Cursor != "" && !cursorRe.MatchString(e.Cursor) {
		return invalid("bad cursor")
	}
	return nil
}

// Parse decodes a bus payload strictly: unknown keys, a body field, trailing data or an
// oversize payload are all refused, so content can never ride along on a hint.
func Parse(payload []byte) (Event, error) {
	var e Event
	if len(payload) > MaxPayloadBytes {
		return e, invalid("payload too large")
	}
	dec := json.NewDecoder(bytes.NewReader(payload))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&e); err != nil {
		return Event{}, invalid("decode: %v", err)
	}
	if dec.More() {
		return Event{}, invalid("trailing data")
	}
	if e.IDs == nil {
		e.IDs = []string{}
	}
	if err := e.Validate(); err != nil {
		return Event{}, err
	}
	return e, nil
}

// Encode is the JSON body sent to clients.
func (e Event) Encode() []byte {
	if e.IDs == nil {
		e.IDs = []string{}
	}
	b, _ := json.Marshal(e) // a struct of strings cannot fail to marshal
	return b
}
