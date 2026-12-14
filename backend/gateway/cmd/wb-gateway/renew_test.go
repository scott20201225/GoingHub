package main

import "testing"

func TestRenewalWindow(t *testing.T) {
	d := &deepEngine{resident: true}
	p := &deepPolicy{Renew: map[string]int64{"valid": 2000, "due": 1100, "expired": 980}}
	for _, want := range []string{"expired", "due", ""} {
		if got := d.renewDue(p, 1000); got != want {
			t.Fatalf("got %q, want %q", got, want)
		}
	}
	if d.renewDue(p, 1090) != "expired" {
		t.Fatal("retry must be bounded")
	}
	d.resident = false
	if d.renewDue(p, 2000) != "" {
		t.Fatal("non-resident must not rotate credentials")
	}
}
