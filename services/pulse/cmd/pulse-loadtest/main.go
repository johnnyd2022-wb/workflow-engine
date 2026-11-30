// Command pulse-loadtest opens many SSE clients against a running Pulse, publishes hints
// through real Postgres NOTIFY, and reports delivery latency and Pulse's memory.
//
//	PULSE_TICKET_SECRET=… go run ./cmd/pulse-loadtest -url http://127.0.0.1:8090 \
//	    -metrics http://127.0.0.1:9090 -dsn postgres://… -clients 5000 -events 50
//
// Pulse must allow that many connections from one address (PULSE_MAX_CONNS_PER_IP).
// Every client gets its own user, so the per-user limit is not what is measured. Half the
// hints are broadcast to an org topic every client holds (fan-out to all); the other half
// go to one user's own topic each (the Hub DM shape).
package main

import (
	"bufio"
	"context"
	"crypto/rand"
	"encoding/hex"
	"flag"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/jackc/pgx/v5"

	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/auth"
)

func uuid() string {
	var b [16]byte
	_, _ = rand.Read(b[:])
	h := hex.EncodeToString(b[:])
	return h[0:8] + "-" + h[8:12] + "-4" + h[13:16] + "-a" + h[17:20] + "-" + h[20:32]
}

func jti() string {
	var b [16]byte
	_, _ = rand.Read(b[:])
	return hex.EncodeToString(b[:])
}

var cursorRe = regexp.MustCompile(`"cursor":"(\d+)"`)

type client struct {
	user string
}

func main() {
	base := flag.String("url", "http://127.0.0.1:8090", "Pulse public URL")
	metricsURL := flag.String("metrics", "http://127.0.0.1:9090", "Pulse metrics URL")
	dsn := flag.String("dsn", os.Getenv("PULSE_DATABASE_URL"), "Postgres DSN to NOTIFY on")
	origin := flag.String("origin", "https://app.test", "Origin header to send (must be allowed)")
	n := flag.Int("clients", 5000, "concurrent SSE clients")
	events := flag.Int("events", 50, "hints to publish (half broadcast, half to single users)")
	gap := flag.Duration("gap", 100*time.Millisecond, "pause between hints")
	pid := flag.Int("pid", 0, "Pulse's pid, to read its RSS from /proc")
	flag.Parse()
	secret := []byte(os.Getenv("PULSE_TICKET_SECRET"))
	if len(secret) < 32 || *dsn == "" {
		fmt.Fprintln(os.Stderr, "set PULSE_TICKET_SECRET and -dsn")
		os.Exit(2)
	}

	org := uuid()
	broadcast := "org:" + org + ":load"
	tr := &http.Transport{MaxIdleConnsPerHost: -1, DisableCompression: true}
	hc := &http.Client{Transport: tr}

	var (
		mu        sync.Mutex
		latencies []time.Duration
		received  atomic.Int64
		opened    atomic.Int64
		failed    atomic.Int64
	)
	clients := make([]client, *n)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	rssBefore := rss(*pid)
	startOpen := time.Now()
	var wg sync.WaitGroup
	sem := make(chan struct{}, 200) // open 200 at a time
	for i := range clients {
		clients[i].user = uuid()
		wg.Add(1)
		sem <- struct{}{}
		go func(c client) {
			defer wg.Done()
			now := time.Now().Unix()
			ticket, _ := auth.Sign(secret, auth.Claims{V: 1, Aud: "pulse", JTI: jti(), Sub: c.user, Org: org,
				Topics: []string{"user:" + c.user, broadcast}, IAT: now, Exp: now + 60})
			req, _ := http.NewRequestWithContext(ctx, "GET", *base+"/sse?ticket="+url.QueryEscape(ticket), nil)
			req.Header.Set("Origin", *origin)
			resp, err := hc.Do(req)
			<-sem
			if err != nil || resp.StatusCode != 200 {
				failed.Add(1)
				if resp != nil {
					resp.Body.Close()
				}
				return
			}
			opened.Add(1)
			defer resp.Body.Close()
			sc := bufio.NewScanner(resp.Body)
			for sc.Scan() {
				line := sc.Text()
				if !strings.HasPrefix(line, "data: {") {
					continue
				}
				arrived := time.Now()
				if m := cursorRe.FindStringSubmatch(line); m != nil {
					sent, _ := strconv.ParseInt(m[1], 10, 64)
					d := arrived.Sub(time.Unix(0, sent))
					received.Add(1)
					mu.Lock()
					latencies = append(latencies, d)
					mu.Unlock()
				}
			}
		}(clients[i])
	}
	// Wait until every client is open (or failed).
	for opened.Load()+failed.Load() < int64(*n) {
		time.Sleep(50 * time.Millisecond)
	}
	openTook := time.Since(startOpen)
	time.Sleep(2 * time.Second) // let the server settle before measuring memory
	idleMetrics := scrape(*metricsURL)
	rssIdle := rss(*pid)

	conn, err := pgx.Connect(context.Background(), *dsn)
	if err != nil {
		fmt.Fprintln(os.Stderr, "connect:", err)
		os.Exit(1)
	}
	defer conn.Close(context.Background())
	expected := int64(0)
	for i := 0; i < *events; i++ {
		topic := broadcast
		want := opened.Load()
		if i%2 == 1 {
			topic = "user:" + clients[i%len(clients)].user
			want = 1
		}
		payload := fmt.Sprintf(`{"topic":%q,"kind":"load.test","ids":["e%d"],"cursor":"%d"}`, topic, i, time.Now().UnixNano())
		if _, err := conn.Exec(context.Background(), "SELECT pg_notify('pulse_events', $1)", payload); err != nil {
			fmt.Fprintln(os.Stderr, "notify:", err)
			os.Exit(1)
		}
		expected += want
		time.Sleep(*gap)
	}
	deadline := time.Now().Add(10 * time.Second)
	for received.Load() < expected && time.Now().Before(deadline) {
		time.Sleep(50 * time.Millisecond)
	}
	busyMetrics := scrape(*metricsURL)
	rssBusy := rss(*pid)

	mu.Lock()
	sort.Slice(latencies, func(i, j int) bool { return latencies[i] < latencies[j] })
	pct := func(p float64) time.Duration {
		if len(latencies) == 0 {
			return 0
		}
		return latencies[int(float64(len(latencies)-1)*p)]
	}
	fmt.Printf("clients: %d open, %d failed, opened in %v\n", opened.Load(), failed.Load(), openTook.Round(time.Millisecond))
	fmt.Printf("hints: %d published (%d broadcast to all, %d to one user), %d/%d deliveries received\n",
		*events, (*events+1)/2, *events/2, received.Load(), expected)
	fmt.Printf("latency NOTIFY->client: p50 %v  p90 %v  p99 %v  max %v\n",
		pct(0.50).Round(time.Microsecond), pct(0.90).Round(time.Microsecond), pct(0.99).Round(time.Microsecond), pct(1).Round(time.Microsecond))
	mu.Unlock()
	if *pid > 0 {
		fmt.Printf("pulse RSS: %s before clients, %s idle with clients (%s per client), %s after the hints\n",
			mb(rssBefore), mb(rssIdle), kb((rssIdle-rssBefore)/int64(max(1, opened.Load()))), mb(rssBusy))
	}
	for _, k := range []string{"pulse_connections", "pulse_go_goroutines", "pulse_go_heap_inuse_bytes", "pulse_go_sys_bytes"} {
		fmt.Printf("%s: idle %s, after %s\n", k, idleMetrics[k], busyMetrics[k])
	}
	fmt.Printf("pulse_clients_dropped_total after: %s\n", busyMetrics["pulse_clients_dropped_total"])
}

func rss(pid int) int64 {
	if pid <= 0 {
		return 0
	}
	b, err := os.ReadFile(fmt.Sprintf("/proc/%d/status", pid))
	if err != nil {
		return 0
	}
	for _, line := range strings.Split(string(b), "\n") {
		if strings.HasPrefix(line, "VmRSS:") {
			f := strings.Fields(line)
			v, _ := strconv.ParseInt(f[1], 10, 64)
			return v * 1024
		}
	}
	return 0
}

func scrape(u string) map[string]string {
	out := map[string]string{}
	resp, err := http.Get(u + "/metrics")
	if err != nil {
		return out
	}
	defer resp.Body.Close()
	sc := bufio.NewScanner(resp.Body)
	for sc.Scan() {
		line := sc.Text()
		if strings.HasPrefix(line, "#") {
			continue
		}
		if f := strings.Fields(line); len(f) == 2 {
			out[f[0]] = f[1]
		}
	}
	return out
}

func mb(b int64) string { return fmt.Sprintf("%.1f MB", float64(b)/(1<<20)) }
func kb(b int64) string { return fmt.Sprintf("%.1f KB", float64(b)/1024) }
