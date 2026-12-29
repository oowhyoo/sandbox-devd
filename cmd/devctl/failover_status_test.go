package main

import "testing"

func TestIsFailoverStatus(t *testing.T) {
	cases := []struct {
		code          int
		wantFailover  bool
		wantPreOrigin bool
		wantAmbiguous bool
	}{
		{200, false, false, false},
		{401, false, false, false},
		{404, false, false, false},
		{500, false, false, false},
		{502, true, false, true},
		{503, true, false, true},
		{504, true, false, true},
		{520, true, false, true},
		{521, true, true, false},
		{522, true, true, false},
		{523, true, true, false},
		{524, true, false, true},
		{525, true, true, false},
		{526, true, true, false},
		{530, true, true, false},
	}
	for _, tc := range cases {
		if got := isFailoverStatus(tc.code); got != tc.wantFailover {
			t.Errorf("isFailoverStatus(%d) = %v, want %v", tc.code, got, tc.wantFailover)
		}
		if got := isPreOriginStatus(tc.code); got != tc.wantPreOrigin {
			t.Errorf("isPreOriginStatus(%d) = %v, want %v", tc.code, got, tc.wantPreOrigin)
		}
		if got := isAmbiguousGatewayStatus(tc.code); got != tc.wantAmbiguous {
			t.Errorf("isAmbiguousGatewayStatus(%d) = %v, want %v", tc.code, got, tc.wantAmbiguous)
		}
	}
}
