// Package logx makes JSON logs in the same shape as the Flask app's structlog output:
// {"timestamp": ISO-8601 UTC, "level": "info", "logger": "pulse.sse", "event": "...", ...}.
package logx

import (
	"io"
	"log/slog"
	"strings"
	"time"
)

// New returns a root logger writing to w at level ("debug", "info", "warning", "error").
func New(w io.Writer, level string) *slog.Logger {
	var lv slog.Level
	switch strings.ToLower(level) {
	case "debug":
		lv = slog.LevelDebug
	case "warn", "warning":
		lv = slog.LevelWarn
	case "error":
		lv = slog.LevelError
	default:
		lv = slog.LevelInfo
	}
	h := slog.NewJSONHandler(w, &slog.HandlerOptions{
		Level: lv,
		ReplaceAttr: func(groups []string, a slog.Attr) slog.Attr {
			if len(groups) > 0 {
				return a
			}
			switch a.Key {
			case slog.TimeKey:
				return slog.String("timestamp", a.Value.Time().UTC().Format(time.RFC3339Nano))
			case slog.LevelKey:
				l := strings.ToLower(a.Value.String())
				if l == "warn" {
					l = "warning"
				}
				return slog.String("level", l)
			case slog.MessageKey:
				return slog.String("event", a.Value.String())
			}
			return a
		},
	})
	return slog.New(h).With("service", "pulse")
}

// Named returns a child logger with structlog's "logger" field.
func Named(l *slog.Logger, name string) *slog.Logger { return l.With("logger", "pulse."+name) }
