package main

import "testing"

func TestIsFailoverStatus(t *testing.T) {
	cases := []struct {
		code int
		want bool
	}{
		{200, false},
		{401, false},
		{404, false},
		{500, false},
		{502, true},
		{503, true},
		{504, true},
		{520, true},
		{521, true},
		{522, true},
		{523, true},
		{524, true},
		{525, true},
		{526, true},
		{530, true},
	}
	for _, tc := range cases {
		if got := isFailoverStatus(tc.code); got != tc.want {
			t.Errorf("isFailoverStatus(%d) = %v, want %v", tc.code, got, tc.want)
		}
	}
}
