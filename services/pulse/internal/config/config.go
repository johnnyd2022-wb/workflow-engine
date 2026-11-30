// Package config reads Pulse's settings from the environment. See the table in
// services/pulse/README.md (and .agents/specs/pulse.md) for every variable.
package config

import (
	"errors"
	"fmt"
	"net/url"
	"os"
	"strconv"
	"strings"
	"time"
)

// MinSecretBytes is the shortest ticket secret Pulse accepts.
const MinSecretBytes = 32

// Config holds every tunable.
type Config struct {
	Addr            string
	MetricsAddr     string
	DatabaseURL     string
	Secret          []byte
	AllowedOrigins  map[string]bool
	Heartbeat       time.Duration
	WriteTimeout    time.Duration
	WSReadTimeout   time.Duration
	ShutdownTimeout time.Duration
	// MaxStreamAge is how long one stream may stay open before Pulse sends pulse.reauth and
	// closes it, so the browser must get a fresh ticket from Flask. Flask refuses one to a session
	// it has since revoked, so this bounds how long a revoked session keeps hearing hints.
	MaxStreamAge    time.Duration
	SendBuffer      int
	RingSize        int
	MaxConnsPerUser int
	MaxConnsPerIP   int
	MaxConns        int
	TrustCFHeader   bool
	LogLevel        string
}

// Defaults are the values used when a variable is unset.
func Defaults() Config {
	return Config{
		Addr:            ":8090",
		MetricsAddr:     "127.0.0.1:9090",
		AllowedOrigins:  map[string]bool{},
		Heartbeat:       25 * time.Second,
		WriteTimeout:    10 * time.Second,
		WSReadTimeout:   60 * time.Second,
		ShutdownTimeout: 10 * time.Second,
		MaxStreamAge:    15 * time.Minute,
		SendBuffer:      64,
		RingSize:        1024,
		MaxConnsPerUser: 8,
		MaxConnsPerIP:   256,
		MaxConns:        20000,
		LogLevel:        "info",
	}
}

// FromEnv reads the configuration from getenv (os.Getenv in production).
func FromEnv(getenv func(string) string) (Config, error) {
	if getenv == nil {
		getenv = os.Getenv
	}
	c := Defaults()
	var errs []error
	str := func(name string, dst *string) {
		if v := strings.TrimSpace(getenv(name)); v != "" {
			*dst = v
		}
	}
	dur := func(name string, dst *time.Duration) {
		if v := strings.TrimSpace(getenv(name)); v != "" {
			d, err := time.ParseDuration(v)
			if err != nil || d <= 0 {
				errs = append(errs, fmt.Errorf("%s: want a positive duration such as 25s", name))
				return
			}
			*dst = d
		}
	}
	num := func(name string, dst *int) {
		if v := strings.TrimSpace(getenv(name)); v != "" {
			n, err := strconv.Atoi(v)
			if err != nil || n <= 0 {
				errs = append(errs, fmt.Errorf("%s: want a positive whole number", name))
				return
			}
			*dst = n
		}
	}
	str("PULSE_ADDR", &c.Addr)
	str("PULSE_METRICS_ADDR", &c.MetricsAddr)
	str("PULSE_DATABASE_URL", &c.DatabaseURL)
	str("PULSE_LOG_LEVEL", &c.LogLevel)
	dur("PULSE_HEARTBEAT", &c.Heartbeat)
	dur("PULSE_WRITE_TIMEOUT", &c.WriteTimeout)
	dur("PULSE_WS_READ_TIMEOUT", &c.WSReadTimeout)
	dur("PULSE_SHUTDOWN_TIMEOUT", &c.ShutdownTimeout)
	dur("PULSE_MAX_STREAM_AGE", &c.MaxStreamAge)
	num("PULSE_SEND_BUFFER", &c.SendBuffer)
	num("PULSE_RING_SIZE", &c.RingSize)
	num("PULSE_MAX_CONNS_PER_USER", &c.MaxConnsPerUser)
	num("PULSE_MAX_CONNS_PER_IP", &c.MaxConnsPerIP)
	num("PULSE_MAX_CONNS", &c.MaxConns)
	if v := strings.TrimSpace(getenv("PULSE_TRUST_CF_HEADER")); v != "" {
		b, err := strconv.ParseBool(v)
		if err != nil {
			errs = append(errs, errors.New("PULSE_TRUST_CF_HEADER: want true or false"))
		}
		c.TrustCFHeader = b
	}

	secret := getenv("PULSE_TICKET_SECRET")
	if len(secret) < MinSecretBytes {
		errs = append(errs, fmt.Errorf("PULSE_TICKET_SECRET: must be set and at least %d bytes", MinSecretBytes))
	}
	c.Secret = []byte(secret)

	if c.DatabaseURL == "" {
		errs = append(errs, errors.New("PULSE_DATABASE_URL: must be set"))
	}
	origins, err := ParseOrigins(getenv("PULSE_ALLOWED_ORIGINS"))
	if err != nil {
		errs = append(errs, err)
	}
	c.AllowedOrigins = origins
	return c, errors.Join(errs...)
}

// ParseOrigins turns "https://a.example, https://b.example:8443" into an exact-match set.
// Each entry must be scheme://host[:port] with nothing else, so a path or wildcard can't
// widen the allowlist by accident.
func ParseOrigins(raw string) (map[string]bool, error) {
	out := map[string]bool{}
	for _, part := range strings.Split(raw, ",") {
		part = strings.TrimSpace(part)
		if part == "" {
			continue
		}
		u, err := url.Parse(part)
		if err != nil || (u.Scheme != "https" && u.Scheme != "http") || u.Host == "" ||
			u.Path != "" || u.RawQuery != "" || u.Fragment != "" || u.User != nil || strings.Contains(part, "*") {
			return nil, fmt.Errorf("PULSE_ALLOWED_ORIGINS: %q is not an origin like https://biz-e.app", part)
		}
		out[strings.ToLower(u.Scheme+"://"+u.Host)] = true
	}
	if len(out) == 0 {
		return nil, errors.New("PULSE_ALLOWED_ORIGINS: must list at least one origin")
	}
	return out, nil
}
