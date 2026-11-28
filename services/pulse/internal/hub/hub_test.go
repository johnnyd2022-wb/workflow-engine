package hub_test

import (
	"errors"
	"fmt"
	"strings"
	"sync"
	"testing"
	"time"

	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/event"
	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/hub"
	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/metrics"
)

var big = hub.Limits{PerUser: 100, PerIP: 100, Total: 1000}

func ev(topic string, n int) event.Event {
	return event.Event{Topic: topic, Kind: "test.ping", IDs: []string{}, Cursor: fmt.Sprint(n)}
}

func recv(t *testing.T, c *hub.Client) (hub.Delivery, bool) {
	t.Helper()
	select {
	case d := <-c.Send():
		return d, true
	case <-time.After(50 * time.Millisecond):
		return hub.Delivery{}, false
	}
}

// AC5: a hint reaches every client granted its topic and none that isn't.
func TestFanOutByTopic(t *testing.T) {
	h := hub.New(16, big, nil)
	a1 := hub.NewClient("ua", "oa", "ip", []string{"org:A:demo", "user:ua"}, 8)
	a2 := hub.NewClient("ua2", "oa", "ip", []string{"org:A:demo"}, 8)
	b := hub.NewClient("ub", "ob", "ip", []string{"org:B:demo"}, 8)
	for _, c := range []*hub.Client{a1, a2, b} {
		if _, err := h.Register(c, ""); err != nil {
			t.Fatal(err)
		}
	}
	h.Publish(ev("org:A:demo", 1))
	for _, c := range []*hub.Client{a1, a2} {
		if d, ok := recv(t, c); !ok || !strings.Contains(string(d.Data), `"org:A:demo"`) {
			t.Fatalf("granted client missed the hint: %+v %v", d, ok)
		}
	}
	if d, ok := recv(t, b); ok {
		t.Fatalf("org B received org A's hint: %s", d.Data)
	}
	h.Publish(ev("org:B:demo", 2))
	if _, ok := recv(t, b); !ok {
		t.Fatal("org B missed its own hint")
	}
	if _, ok := recv(t, a1); ok {
		t.Fatal("org A received org B's hint")
	}
}

// AC6: a full buffer cuts that client off; the rest still get the hint and Publish never blocks.
func TestSlowConsumerIsDropped(t *testing.T) {
	m := metrics.New()
	h := hub.New(16, big, m)
	slow := hub.NewClient("slow", "o", "ip", []string{"user:x"}, 2)
	fast := hub.NewClient("fast", "o", "ip", []string{"user:x"}, 64)
	_, _ = h.Register(slow, "")
	_, _ = h.Register(fast, "")

	done := make(chan struct{})
	go func() {
		for i := 0; i < 10; i++ {
			h.Publish(ev("user:x", i))
		}
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("Publish blocked on a slow client")
	}
	select {
	case <-slow.Done():
	default:
		t.Fatal("slow client not cut off")
	}
	if slow.Reason() != hub.ReasonSlow {
		t.Fatalf("reason %q", slow.Reason())
	}
	for i := 0; i < 10; i++ {
		if _, ok := recv(t, fast); !ok {
			t.Fatalf("fast client missed hint %d", i)
		}
	}
	if h.Count() != 1 || m.ClientsDropped.Load() != 1 {
		t.Fatalf("count=%d dropped=%d", h.Count(), m.ClientsDropped.Load())
	}
	h.Unregister(slow) // the handler's deferred call: must be harmless
	if h.Count() != 1 {
		t.Fatalf("double unregister changed the count: %d", h.Count())
	}
}

// AC7: resume replays what was missed, for the client's topics only.
func TestResumeReplaysMissedHints(t *testing.T) {
	h := hub.New(16, big, nil)
	first := h.Publish(ev("user:x", 1))
	h.Publish(ev("user:other", 2))
	third := h.Publish(ev("user:x", 3))
	c := hub.NewClient("u", "o", "ip", []string{"user:x"}, 8)
	res, err := h.Register(c, first.ID)
	if err != nil {
		t.Fatal(err)
	}
	if res.Resync || len(res.Replay) != 1 || res.Replay[0].ID != third.ID {
		t.Fatalf("replay = %+v", res)
	}
	h.Unregister(c)
	res, _ = h.Register(c, third.ID)
	if res.Resync || len(res.Replay) != 0 {
		t.Fatalf("up to date client got %+v", res)
	}
}

// AC7: an id from another process, from the future, or older than the ring is a resync.
func TestResumeResyncs(t *testing.T) {
	h := hub.New(4, big, nil)
	old := h.Publish(ev("user:x", 0))
	for i := 1; i <= 10; i++ {
		h.Publish(ev("user:x", i))
	}
	for name, id := range map[string]string{
		"other epoch": "abcdef012345-3",
		"future":      h.Epoch() + "-999",
		"evicted":     old.ID,
		"garbage":     "nonsense",
	} {
		c := hub.NewClient("u", "o", "ip", []string{"user:x"}, 8)
		res, _ := h.Register(c, id)
		if !res.Resync || len(res.Replay) != 0 {
			t.Fatalf("%s: got %+v", name, res)
		}
		h.Unregister(c)
	}
	// The ring wrapped (it holds 8..11): everything after 7 is still served, in order.
	c := hub.NewClient("u", "o", "ip", []string{"user:x"}, 8)
	res, _ := h.Register(c, h.Epoch()+"-7")
	if res.Resync || len(res.Replay) != 4 { // seqs 8..11 (eleven published)
		t.Fatalf("wrapped ring replay = %+v", res)
	}
	for i, d := range res.Replay {
		if want := fmt.Sprintf("%s-%d", h.Epoch(), 8+i); d.ID != want {
			t.Fatalf("replay[%d] = %s, want %s", i, d.ID, want)
		}
	}
}

// AC8: per-user, per-IP and total limits.
func TestLimits(t *testing.T) {
	h := hub.New(4, hub.Limits{PerUser: 2, PerIP: 3, Total: 4}, nil)
	reg := func(user, ip string) error {
		_, err := h.Register(hub.NewClient(user, "o", ip, []string{"user:" + user}, 1), "")
		return err
	}
	for i := 0; i < 2; i++ {
		if err := reg("a", "1"); err != nil {
			t.Fatalf("connection %d under the limit refused: %v", i+1, err)
		}
	}
	if err := reg("a", "2"); !errors.Is(err, hub.ErrUserLimit) {
		t.Fatalf("third for user: %v", err)
	}
	if reg("b", "1") != nil {
		t.Fatal("other user refused")
	}
	if err := reg("c", "1"); !errors.Is(err, hub.ErrIPLimit) {
		t.Fatalf("fourth from ip: %v", err)
	}
	if reg("d", "9") != nil {
		t.Fatal("fourth overall refused")
	}
	if err := reg("e", "8"); !errors.Is(err, hub.ErrFull) {
		t.Fatalf("fifth overall: %v", err)
	}
}

func TestShutdownCutsEveryoneOff(t *testing.T) {
	h := hub.New(4, big, nil)
	c := hub.NewClient("u", "o", "ip", []string{"user:u"}, 1)
	_, _ = h.Register(c, "")
	h.Shutdown()
	<-c.Done()
	if c.Reason() != hub.ReasonShutdown || h.Count() != 0 {
		t.Fatalf("reason %q count %d", c.Reason(), h.Count())
	}
	if _, err := h.Register(hub.NewClient("u", "o", "ip", []string{"user:u"}, 1), ""); !errors.Is(err, hub.ErrClosed) {
		t.Fatalf("register after shutdown: %v", err)
	}
}

func TestResyncAllReachesEachClientOnce(t *testing.T) {
	h := hub.New(4, big, nil)
	c := hub.NewClient("u", "o", "ip", []string{"user:u", "org:o:demo"}, 4)
	_, _ = h.Register(c, "")
	h.ResyncAll()
	d, ok := recv(t, c)
	if !ok || !d.Control || d.Kind != "pulse.resync" {
		t.Fatalf("got %+v", d)
	}
	if _, ok := recv(t, c); ok {
		t.Fatal("resync sent twice to a client with two topics")
	}
}

// Many publishers and registrations at once: run with -race.
func TestConcurrentUse(t *testing.T) {
	h := hub.New(64, hub.Limits{PerUser: 1000, PerIP: 1000, Total: 1000}, nil)
	var wg sync.WaitGroup
	for i := 0; i < 20; i++ {
		wg.Add(2)
		go func(i int) {
			defer wg.Done()
			c := hub.NewClient(fmt.Sprint(i), "o", "ip", []string{"user:x"}, 4)
			res, _ := h.Register(c, h.Epoch()+"-0")
			_ = res
			for j := 0; j < 50; j++ {
				select {
				case <-c.Send():
				case <-c.Done():
				default:
				}
			}
			h.Unregister(c)
		}(i)
		go func(i int) {
			defer wg.Done()
			for j := 0; j < 50; j++ {
				h.Publish(ev("user:x", j))
			}
		}(i)
	}
	wg.Wait()
	if h.Count() != 0 {
		t.Fatalf("leaked %d clients", h.Count())
	}
}
