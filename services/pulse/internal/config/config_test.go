package config_test

import (
	"strings"
	"testing"
	"time"

	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/config"
)

func env(m map[string]string) func(string) string { return func(k string) string { return m[k] } }

func base() map[string]string {
	return map[string]string{
		"PULSE_TICKET_SECRET":   strings.Repeat("s", 32),
		"PULSE_DATABASE_URL":    "postgres://localhost/x",
		"PULSE_ALLOWED_ORIGINS": "https://biz-e.app, https://Test.Biz-e.app:8443",
	}
}

func TestDefaultsAndOverrides(t *testing.T) {
	c, err := config.FromEnv(env(base()))
	if err != nil {
		t.Fatal(err)
	}
	if c.Heartbeat != 25*time.Second || c.SendBuffer != 64 || c.MaxConnsPerUser != 8 || c.MaxConnsPerIP != 256 ||
		c.MetricsAddr != "127.0.0.1:9090" || c.TrustCFHeader {
		t.Fatalf("defaults %+v", c)
	}
	if !c.AllowedOrigins["https://biz-e.app"] || !c.AllowedOrigins["https://test.biz-e.app:8443"] {
		t.Fatalf("origins %v", c.AllowedOrigins)
	}
	m := base()
	m["PULSE_HEARTBEAT"] = "5s"
	m["PULSE_MAX_CONNS_PER_USER"] = "3"
	m["PULSE_TRUST_CF_HEADER"] = "true"
	c, err = config.FromEnv(env(m))
	if err != nil || c.Heartbeat != 5*time.Second || c.MaxConnsPerUser != 3 || !c.TrustCFHeader {
		t.Fatalf("overrides %+v %v", c, err)
	}
}

func TestRefusesUnsafeConfig(t *testing.T) {
	for name, mod := range map[string]func(map[string]string){
		"short secret":    func(m map[string]string) { m["PULSE_TICKET_SECRET"] = "short" },
		"no secret":       func(m map[string]string) { delete(m, "PULSE_TICKET_SECRET") },
		"no database":     func(m map[string]string) { delete(m, "PULSE_DATABASE_URL") },
		"no origins":      func(m map[string]string) { delete(m, "PULSE_ALLOWED_ORIGINS") },
		"wildcard origin": func(m map[string]string) { m["PULSE_ALLOWED_ORIGINS"] = "https://*.biz-e.app" },
		"origin path":     func(m map[string]string) { m["PULSE_ALLOWED_ORIGINS"] = "https://biz-e.app/x" },
		"bad scheme":      func(m map[string]string) { m["PULSE_ALLOWED_ORIGINS"] = "ftp://biz-e.app" },
		"bad duration":    func(m map[string]string) { m["PULSE_HEARTBEAT"] = "-1s" },
		"bad number":      func(m map[string]string) { m["PULSE_SEND_BUFFER"] = "0" },
		"bad bool":        func(m map[string]string) { m["PULSE_TRUST_CF_HEADER"] = "maybe" },
	} {
		t.Run(name, func(t *testing.T) {
			m := base()
			mod(m)
			if _, err := config.FromEnv(env(m)); err == nil {
				t.Fatal("accepted")
			} else if strings.Contains(err.Error(), strings.Repeat("s", 32)) {
				t.Fatal("error text contains the secret")
			}
		})
	}
}

func TestMaxStreamAge(t *testing.T) {
	if got := config.Defaults().MaxStreamAge; got != 15*time.Minute {
		t.Fatalf("default max stream age %v, want 15m", got)
	}
	m := base()
	m["PULSE_MAX_STREAM_AGE"] = "10m"
	c, err := config.FromEnv(env(m))
	if err != nil || c.MaxStreamAge != 10*time.Minute {
		t.Fatalf("got %v %v", c.MaxStreamAge, err)
	}
}
