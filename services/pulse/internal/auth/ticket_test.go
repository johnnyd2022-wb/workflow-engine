package auth_test

import (
	"encoding/base64"
	"encoding/json"
	"strings"
	"testing"
	"time"

	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/auth"
	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/testutil"
)

var (
	user = testutil.UUID()
	org  = testutil.UUID()
)

func valid() auth.Claims { return testutil.Claims(user, org, "user:"+user) }

func TestVerifyAcceptsAValidTicket(t *testing.T) {
	c := valid()
	got, err := auth.Verify(testutil.Secret, testutil.Ticket(c), time.Now())
	if err != nil {
		t.Fatalf("valid ticket refused: %v", err)
	}
	if got.Sub != user || got.Org != org || !got.Grants("user:"+user) || got.Grants("user:other") {
		t.Fatalf("claims not carried through: %+v", got)
	}
}

// AC1: every way a ticket can be wrong is a rejection with a fixed reason.
func TestVerifyRejects(t *testing.T) {
	now := time.Now()
	mutate := func(f func(*auth.Claims)) string {
		c := valid()
		f(&c)
		return testutil.Ticket(c)
	}
	good := testutil.Ticket(valid())
	parts := strings.Split(good, ".")
	body, _ := base64.RawURLEncoding.DecodeString(parts[1])
	var m map[string]any
	_ = json.Unmarshal(body, &m)
	m["sub"] = testutil.UUID() // change a claim but keep the old signature
	tampered, _ := json.Marshal(m)

	cases := []struct {
		name, ticket, reason string
	}{
		{"empty", "", auth.ReasonMalformed},
		{"no prefix", strings.TrimPrefix(good, "v1."), auth.ReasonMalformed},
		{"garbage", "v1.!!!.???", auth.ReasonMalformed},
		{"oversize", "v1." + strings.Repeat("a", auth.MaxTicketBytes), auth.ReasonMalformed},
		{"forged signature", parts[0] + "." + parts[1] + "." + base64.RawURLEncoding.EncodeToString([]byte("not the mac at all, 32 bytes...!")), auth.ReasonSignature},
		{"other secret", mustSign(t, []byte(strings.Repeat("z", 40)), valid()), auth.ReasonSignature},
		{"changed claim", parts[0] + "." + base64.RawURLEncoding.EncodeToString(tampered) + "." + parts[2], auth.ReasonSignature},
		{"wrong audience", mutate(func(c *auth.Claims) { c.Aud = "flask" }), auth.ReasonClaims},
		{"wrong version", mutate(func(c *auth.Claims) { c.V = 2 }), auth.ReasonClaims},
		{"bad sub", mutate(func(c *auth.Claims) { c.Sub = "1" }), auth.ReasonClaims},
		{"bad org", mutate(func(c *auth.Claims) { c.Org = "" }), auth.ReasonClaims},
		{"bad jti", mutate(func(c *auth.Claims) { c.JTI = "short" }), auth.ReasonClaims},
		{"no topics", mutate(func(c *auth.Claims) { c.Topics = nil }), auth.ReasonClaims},
		{"bad topic", mutate(func(c *auth.Claims) { c.Topics = []string{"User:x"} }), auth.ReasonClaims},
		{"too many topics", mutate(func(c *auth.Claims) {
			for i := 0; i <= auth.MaxTopics; i++ {
				c.Topics = append(c.Topics, "user:"+user)
			}
		}), auth.ReasonClaims},
		{"expired", mutate(func(c *auth.Claims) { c.IAT = now.Add(-2 * time.Minute).Unix(); c.Exp = now.Add(-time.Minute).Unix() }), auth.ReasonExpired},
		{"expires exactly now", mutate(func(c *auth.Claims) { c.IAT = now.Add(-time.Minute).Unix(); c.Exp = now.Unix() }), auth.ReasonExpired},
		{"lifetime over 60s", mutate(func(c *auth.Claims) { c.Exp = c.IAT + 61 }), auth.ReasonLifetime},
		{"exp before iat", mutate(func(c *auth.Claims) { c.Exp = c.IAT - 1 }), auth.ReasonLifetime},
		{"issued in the future", mutate(func(c *auth.Claims) { c.IAT = now.Add(time.Minute).Unix(); c.Exp = c.IAT + 60 }), auth.ReasonFuture},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			_, err := auth.Verify(testutil.Secret, tc.ticket, now)
			if err == nil {
				t.Fatal("accepted")
			}
			if got := auth.ReasonOf(err); got != tc.reason {
				t.Fatalf("reason = %q, want %q", got, tc.reason)
			}
			if strings.Contains(err.Error(), tc.ticket) && tc.ticket != "" {
				t.Fatal("error text contains the ticket")
			}
		})
	}
}

// AC1: an unknown claim is refused even with a good signature.
func TestVerifyRejectsUnknownClaim(t *testing.T) {
	c := valid()
	body, _ := json.Marshal(c)
	var m map[string]any
	_ = json.Unmarshal(body, &m)
	m["admin"] = true
	body, _ = json.Marshal(m)
	ticket := signRaw(testutil.Secret, body)
	if _, err := auth.Verify(testutil.Secret, ticket, time.Now()); auth.ReasonOf(err) != auth.ReasonClaims {
		t.Fatalf("got %v, want claims rejection", err)
	}
}

// AC2: a ticket works once.
func TestReplayCacheSpendsOnce(t *testing.T) {
	rc := auth.NewReplayCache(10)
	c := valid()
	now := time.Now()
	if err := rc.Spend(&c, now); err != nil {
		t.Fatal(err)
	}
	if err := rc.Spend(&c, now.Add(30*time.Second)); auth.ReasonOf(err) != auth.ReasonReplayed {
		t.Fatalf("second use: %v, want replayed", err)
	}
	rc.Sweep(now.Add(2 * time.Minute))
	if rc.Len() != 0 {
		t.Fatalf("expired jti not forgotten: %d", rc.Len())
	}
}

// A full cache refuses new tickets rather than forgetting a live id.
func TestReplayCacheFullRefuses(t *testing.T) {
	rc := auth.NewReplayCache(2)
	now := time.Now()
	for i := 0; i < 2; i++ {
		c := valid()
		if err := rc.Spend(&c, now); err != nil {
			t.Fatal(err)
		}
	}
	c := valid()
	if err := rc.Spend(&c, now); err == nil {
		t.Fatal("full cache accepted a new ticket")
	}
	if err := rc.Spend(&c, now.Add(2*time.Minute)); err != nil {
		t.Fatalf("after expiry the cache should have room: %v", err)
	}
}

func mustSign(t *testing.T, secret []byte, c auth.Claims) string {
	t.Helper()
	s, err := auth.Sign(secret, c)
	if err != nil {
		t.Fatal(err)
	}
	return s
}

// signRaw signs arbitrary claim bytes the way Sign does.
func signRaw(secret, body []byte) string {
	payload := "v1." + base64.RawURLEncoding.EncodeToString(body)
	return payload + "." + base64.RawURLEncoding.EncodeToString(auth.MAC(secret, payload))
}

// MaxTicketBytes is shared with Flask (app/core/realtime/tickets.py MAX_TICKET_BYTES), which refuses
// to mint anything longer. The longest valid ticket within the cap verifies; the next size up,
// otherwise just as valid, is refused on size.
func TestMaxTicketBytesBoundary(t *testing.T) {
	if auth.MaxTicketBytes != 4096 {
		t.Fatalf("MaxTicketBytes is %d: change MAX_TICKET_BYTES in app/core/realtime/tickets.py too", auth.MaxTicketBytes)
	}
	seg := strings.Repeat("x", 64)
	big := "org:" + seg + ":" + seg + ":" + seg // 199 bytes, a valid topic
	ticket := func(k, pad int) string {
		topics := []string{"user:" + user}
		for i := 0; i < k; i++ {
			topics = append(topics, big)
		}
		if pad > 0 { // "pad:<up to 64>:<up to 64>:..." — still a valid topic
			p := "pad"
			for left := pad; left > 0; left -= 64 {
				p += ":" + strings.Repeat("y", min(left, 64))
			}
			topics = append(topics, p)
		}
		return testutil.Ticket(testutil.Claims(user, org, topics...))
	}
	k := 0
	for len(ticket(k+1, 0)) <= auth.MaxTicketBytes {
		k++
	}
	var under, over string
	for pad := 1; pad <= 4*64 && over == ""; pad++ {
		if tk := ticket(k, pad); len(tk) <= auth.MaxTicketBytes {
			under = tk
		} else {
			over = tk
		}
	}
	if under == "" || over == "" {
		t.Fatal("could not build boundary tickets")
	}
	if _, err := auth.Verify(testutil.Secret, under, time.Now()); err != nil {
		t.Fatalf("a %d-byte ticket: %v", len(under), err)
	}
	if _, err := auth.Verify(testutil.Secret, over, time.Now()); auth.ReasonOf(err) != auth.ReasonMalformed {
		t.Fatalf("a %d-byte ticket: %v, want malformed", len(over), err)
	}
}
