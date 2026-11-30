package bus

import (
	"bytes"
	"encoding/json"
	"errors"
	"regexp"
)

// ControlChannel carries instructions to Pulse itself, not hints for browsers. Flask's
// app/core/realtime/control.py sends them; keep the two in step.
//
//	{"action":"disconnect"}                       every open stream
//	{"action":"disconnect","user":"<uuid>"}       that user's streams
//	{"action":"disconnect","org":"<uuid>"}        that organisation's streams
//
// A disconnected stream gets pulse.reauth: the browser asks Flask for a new ticket, which
// Flask refuses when real time is switched off or the session is no longer valid.
const ControlChannel = "pulse_control"

// MaxControlBytes bounds a control payload.
const MaxControlBytes = 256

// Control is one parsed control message.
type Control struct {
	Action string `json:"action"`
	User   string `json:"user,omitempty"`
	Org    string `json:"org,omitempty"`
}

var controlUUID = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)

var errControl = errors.New("invalid control message")

func parseControl(b []byte) (Control, error) {
	var c Control
	if len(b) == 0 || len(b) > MaxControlBytes {
		return c, errControl
	}
	dec := json.NewDecoder(bytes.NewReader(b))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&c); err != nil || dec.More() || c.Action != "disconnect" {
		return Control{}, errControl
	}
	if (c.User != "" && !controlUUID.MatchString(c.User)) || (c.Org != "" && !controlUUID.MatchString(c.Org)) {
		return Control{}, errControl
	}
	return c, nil
}
