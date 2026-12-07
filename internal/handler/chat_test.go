package handler

import (
	"bytes"
	"encoding/json"
	"strings"
	"testing"
)

type flushSpy struct {
	bytes.Buffer
	flushes int
}

func (s *flushSpy) Flush() {
	s.flushes++
}

func regular(w *flushSpy) string {
	v := w.String()
	v = strings.TrimPrefix(v, "data: ")
	v = strings.TrimSuffix(v, "\n\n")
	return v
}

func TestWriteSSE(t *testing.T) {
	cases := []struct {
		name  string
		token string
	}{{"换行", "\n"}, {"回车", "\r"}, {"window换行", "\r\n"}, {"连续换行", "\n\n"},
		{"单个引号", `"`}, {"单斜杠", `\`}, {"制表符", "\t"}, {"双引号", `""`},
		{"汉字", "测试"}}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var w flushSpy
			writeSSE(&w, "", tc.token)
			s := regular(&w)
			var v string
			json.Unmarshal([]byte(s), &v)
			if tc.token != v {
				t.Errorf("want %q but got %q", tc.token, v)
			}
		})
	}

}
