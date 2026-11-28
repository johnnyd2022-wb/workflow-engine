// Package auth verifies the short-lived tickets Flask mints for a browser.
//
// A ticket is "v1.<base64url(claims)>.<base64url(HMAC-SHA256(secret, "v1."+claims))>".
// Flask's app/core/realtime/tickets.py signs it; keep the two in step.
package auth

import (
	"bytes"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"regexp"
	"strings"
	"sync"
	"time"

	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/event"
)

const (
	// MaxLifetime is the longest a ticket may live (exp - iat).
	MaxLifetime = 60 * time.Second
	// ClockSkew is how far in the future iat may be, and how long past exp a jti is kept.
	ClockSkew = 5 * time.Second
	// MaxTopics is the most topics one ticket may grant.
	MaxTopics = 32
	// MaxTicketBytes bounds the work done on a hostile ticket before it is rejected.
	MaxTicketBytes = 4096
	audience       = "pulse"
	prefix         = "v1."
)

// Reasons are fixed strings, safe for logs and metric labels. The ticket itself never is.
const (
	ReasonMalformed = "malformed"
	ReasonSignature = "signature"
	ReasonClaims    = "claims"
	ReasonExpired   = "expired"
	ReasonFuture    = "not_yet_valid"
	ReasonLifetime  = "lifetime"
	ReasonReplayed  = "replayed"
)

// Error is a rejected ticket.
type Error struct{ Reason string }

func (e *Error) Error() string { return "ticket rejected: " + e.Reason }

func reject(reason string) error { return &Error{Reason: reason} }

// ReasonOf returns the rejection reason of err, or "" if err is not a ticket error.
func ReasonOf(err error) string {
	var te *Error
	if errors.As(err, &te) {
		return te.Reason
	}
	return ""
}

// Claims are what a valid ticket grants.
type Claims struct {
	V      int      `json:"v"`
	Aud    string   `json:"aud"`
	JTI    string   `json:"jti"`
	Sub    string   `json:"sub"`
	Org    string   `json:"org"`
	Topics []string `json:"topics"`
	IAT    int64    `json:"iat"`
	Exp    int64    `json:"exp"`
}

// Grants reports whether the ticket lists topic.
func (c *Claims) Grants(topic string) bool {
	for _, t := range c.Topics {
		if t == topic {
			return true
		}
	}
	return false
}

var (
	uuidRe = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
	jtiRe  = regexp.MustCompile(`^[0-9a-f]{32}$`)
)

var b64 = base64.RawURLEncoding

// Sign makes a ticket. Pulse only verifies in production; Sign exists for tests and the
// load generator, and mirrors Flask's signer byte for byte.
func Sign(secret []byte, c Claims) (string, error) {
	body, err := json.Marshal(c)
	if err != nil {
		return "", err
	}
	payload := prefix + b64.EncodeToString(body)
	return payload + "." + b64.EncodeToString(MAC(secret, payload)), nil
}

// MAC is the ticket signature over payload ("v1." + base64url(claims)).
func MAC(secret []byte, payload string) []byte {
	h := hmac.New(sha256.New, secret)
	h.Write([]byte(payload))
	return h.Sum(nil)
}

// Verify checks a ticket's signature and claims at time now. It does not spend the ticket;
// the caller does that with a ReplayCache once every other check has passed.
func Verify(secret []byte, ticket string, now time.Time) (*Claims, error) {
	if len(ticket) > MaxTicketBytes || !strings.HasPrefix(ticket, prefix) {
		return nil, reject(ReasonMalformed)
	}
	dot := strings.LastIndexByte(ticket, '.')
	if dot <= len(prefix) {
		return nil, reject(ReasonMalformed)
	}
	payload, sigPart := ticket[:dot], ticket[dot+1:]
	sig, err := b64.DecodeString(sigPart)
	if err != nil {
		return nil, reject(ReasonMalformed)
	}
	if !hmac.Equal(sig, MAC(secret, payload)) {
		return nil, reject(ReasonSignature)
	}
	body, err := b64.DecodeString(payload[len(prefix):])
	if err != nil {
		return nil, reject(ReasonMalformed)
	}
	var c Claims
	dec := json.NewDecoder(bytes.NewReader(body))
	dec.DisallowUnknownFields()
	if err := dec.Decode(&c); err != nil || dec.More() {
		return nil, reject(ReasonClaims)
	}
	if c.V != 1 || c.Aud != audience || !jtiRe.MatchString(c.JTI) || !uuidRe.MatchString(c.Sub) ||
		!uuidRe.MatchString(c.Org) || len(c.Topics) == 0 || len(c.Topics) > MaxTopics {
		return nil, reject(ReasonClaims)
	}
	for _, t := range c.Topics {
		if !event.ValidTopic(t) {
			return nil, reject(ReasonClaims)
		}
	}
	iat, exp := time.Unix(c.IAT, 0), time.Unix(c.Exp, 0)
	switch {
	case exp.Sub(iat) > MaxLifetime || !exp.After(iat):
		return nil, reject(ReasonLifetime)
	case iat.After(now.Add(ClockSkew)):
		return nil, reject(ReasonFuture)
	case !now.Before(exp):
		return nil, reject(ReasonExpired)
	}
	return &c, nil
}

// ReplayCache remembers spent ticket ids until they could no longer be valid. It is
// per process: see the README on running more than one instance.
type ReplayCache struct {
	mu    sync.Mutex
	spent map[string]time.Time // jti -> when it may be forgotten
	max   int
}

// NewReplayCache holds up to max ids; when full, new tickets are refused rather than
// forgetting a live id (which would reopen replay).
func NewReplayCache(max int) *ReplayCache {
	return &ReplayCache{spent: make(map[string]time.Time), max: max}
}

// Spend marks c's jti used. It fails if it was already used, or the cache is full of
// still-live ids.
func (r *ReplayCache) Spend(c *Claims, now time.Time) error {
	r.mu.Lock()
	defer r.mu.Unlock()
	if _, seen := r.spent[c.JTI]; seen {
		return reject(ReasonReplayed)
	}
	if len(r.spent) >= r.max {
		r.sweepLocked(now)
		if len(r.spent) >= r.max {
			return reject(ReasonReplayed)
		}
	}
	r.spent[c.JTI] = time.Unix(c.Exp, 0).Add(ClockSkew)
	return nil
}

// Sweep forgets ids whose tickets have expired.
func (r *ReplayCache) Sweep(now time.Time) {
	r.mu.Lock()
	r.sweepLocked(now)
	r.mu.Unlock()
}

func (r *ReplayCache) sweepLocked(now time.Time) {
	for jti, until := range r.spent {
		if now.After(until) {
			delete(r.spent, jti)
		}
	}
}

// Len is the number of remembered ids.
func (r *ReplayCache) Len() int {
	r.mu.Lock()
	defer r.mu.Unlock()
	return len(r.spent)
}
