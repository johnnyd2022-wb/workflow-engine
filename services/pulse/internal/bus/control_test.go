package bus

import "testing"

func TestParseControl(t *testing.T) {
	u, o := "0f8c1a52-4b8e-4a7e-a3a1-7d1c2b3e4f50", "1f8c1a52-4b8e-4a7e-a3a1-7d1c2b3e4f50"
	ok := map[string][2]string{
		`{"action":"disconnect"}`:                                      {"", ""},
		`{"action":"disconnect","user":"` + u + `"}`:                   {u, ""},
		`{"action":"disconnect","org":"` + o + `"}`:                    {"", o},
		`{"action":"disconnect","user":"` + u + `","org":"` + o + `"}`: {u, o},
	}
	for p, want := range ok {
		c, err := parseControl([]byte(p))
		if err != nil || c.User != want[0] || c.Org != want[1] {
			t.Fatalf("%s: got %+v %v", p, c, err)
		}
	}
	for _, p := range []string{``, `null`, `{}`, `{"action":"shutdown"}`, `{"action":"disconnect","user":"bob"}`,
		`{"action":"disconnect","org":"` + o + `x"}`, `{"action":"disconnect","topic":"user:1"}`, `{"action":"disconnect"} {}`} {
		if _, err := parseControl([]byte(p)); err == nil {
			t.Fatalf("%s: accepted", p)
		}
	}
}
