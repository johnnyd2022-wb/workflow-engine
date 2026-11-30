package event_test

import (
	"encoding/json"
	"errors"
	"sort"
	"strings"
	"testing"

	"gitlab.com/whistlebird/workflow-engine/services/pulse/internal/event"
)

func TestParseAcceptsAHint(t *testing.T) {
	e, err := event.Parse([]byte(`{"topic":"user:3f2a","kind":"hub.message","ids":["c1","m-2"],"cursor":"123"}`))
	if err != nil {
		t.Fatal(err)
	}
	if e.Topic != "user:3f2a" || e.Kind != "hub.message" || len(e.IDs) != 2 || e.Cursor != "123" {
		t.Fatalf("parsed %+v", e)
	}
}

// AC11 and AC27: anything that is not a well-formed hint is refused; content can't ride along.
func TestParseRejects(t *testing.T) {
	big := `{"topic":"user:a","kind":"k","ids":["` + strings.Repeat("a", event.MaxPayloadBytes) + `"]}`
	manyIDs := make([]string, event.MaxIDs+1)
	for i := range manyIDs {
		manyIDs[i] = "x"
	}
	many, _ := json.Marshal(map[string]any{"topic": "user:a", "kind": "k", "ids": manyIDs})
	cases := map[string]string{
		"body field":       `{"topic":"user:a","kind":"hub.message","ids":[],"body":"hello"}`,
		"text field":       `{"topic":"user:a","kind":"hub.message","ids":[],"text":"secret"}`,
		"oversize":         big,
		"no topic":         `{"kind":"k","ids":[]}`,
		"bad topic":        `{"topic":"user","kind":"k","ids":[]}`,
		"topic with space": `{"topic":"user:a b","kind":"k","ids":[]}`,
		"upper topic":      `{"topic":"USER:a","kind":"k","ids":[]}`,
		"bad kind":         `{"topic":"user:a","kind":"Hub Message","ids":[]}`,
		"bad id":           `{"topic":"user:a","kind":"k","ids":["<script>"]}`,
		"id not string":    `{"topic":"user:a","kind":"k","ids":[{"x":1}]}`,
		"too many ids":     string(many),
		"bad cursor":       `{"topic":"user:a","kind":"k","ids":[],"cursor":"a b"}`,
		"cursor number":    `{"topic":"user:a","kind":"k","ids":[],"cursor":5}`,
		"trailing":         `{"topic":"user:a","kind":"k","ids":[]}{}`,
		"not json":         `hello`,
		"array":            `[]`,
	}
	for name, payload := range cases {
		t.Run(name, func(t *testing.T) {
			if _, err := event.Parse([]byte(payload)); !errors.Is(err, event.ErrInvalid) {
				t.Fatalf("accepted or wrong error: %v", err)
			}
		})
	}
}

// AC27: what a client receives decodes to exactly topic, kind, ids, cursor.
func TestEncodeHoldsOnlyHintKeys(t *testing.T) {
	for _, e := range []event.Event{
		{Topic: "user:a", Kind: "k"},
		{Topic: "org:o:demo", Kind: "hub.message", IDs: []string{"1"}, Cursor: "9"},
	} {
		var m map[string]any
		if err := json.Unmarshal(e.Encode(), &m); err != nil {
			t.Fatal(err)
		}
		var keys []string
		for k := range m {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		for _, k := range keys {
			if k != "topic" && k != "kind" && k != "ids" && k != "cursor" {
				t.Fatalf("unexpected key %q in %s", k, e.Encode())
			}
		}
		if _, ok := m["ids"].([]any); !ok {
			t.Fatalf("ids must always be a list: %s", e.Encode())
		}
	}
}
