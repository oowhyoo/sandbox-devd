package main

import (
	"os"
	"testing"
)

func TestRepoHarness(t *testing.T) {
	orig, err := os.Getwd()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.Chdir(orig) })
	if err := os.Chdir("../.."); err != nil {
		t.Fatal(err)
	}
	warns, errs := runAllChecks(".")
	for _, w := range warns {
		t.Logf("WARN: %s", w)
	}
	for _, e := range errs {
		t.Errorf("FAIL: %s", e)
	}
}
