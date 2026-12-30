package main

import (
	"testing"
	"time"
)

func TestDiskSettingsSlowModeValidation(t *testing.T) {
	p := &deepPolicy{}
	valid := []byte(`{"api_keys":[],"slow_mode":{"enabled":true,"realms":["cn","codearts","CN"],"max_concurrent":6,"single_connection":true,"prefer_expiring":true}}`)
	if err := diskSettings(valid, p); err != nil {
		t.Fatalf("valid slow_mode rejected: %v", err)
	}
	if !p.SlowMode.Enabled || !p.SlowMode.Active("cn") || !p.SlowMode.Active("codearts") || p.SlowMode.Active("intl") {
		t.Fatalf("unexpected slow_mode active flags: %+v", p.SlowMode)
	}
	if p.SlowMode.MaxConcurrent != 6 || !p.SlowMode.SingleConnection || !p.SlowMode.PreferExpiring {
		t.Fatalf("unexpected slow_mode limits: %+v", p.SlowMode)
	}

	// Upper boundary 100 accepted.
	pMax := &deepPolicy{}
	if err := diskSettings([]byte(`{"api_keys":[],"slow_mode":{"enabled":true,"realms":["cn"],"max_concurrent":100}}`), pMax); err != nil {
		t.Fatalf("max_concurrent=100 rejected: %v", err)
	}
	if pMax.SlowMode.MaxConcurrent != 100 || pMax.SlowMode.Limit() != 100 {
		t.Fatalf("expected MaxConcurrent=100, got %+v", pMax.SlowMode)
	}

	// Default max_concurrent=1 and single_connection=true when omitted.
	pDef := &deepPolicy{}
	defaults := []byte(`{"api_keys":[],"slow_mode":{"enabled":true,"realms":["intl"]}}`)
	if err := diskSettings(defaults, pDef); err != nil {
		t.Fatalf("minimal slow_mode rejected: %v", err)
	}
	if pDef.SlowMode.MaxConcurrent != 1 || !pDef.SlowMode.SingleConnection {
		t.Fatalf("unexpected defaults: %+v", pDef.SlowMode)
	}

	// Invalid cases rejected.
	invalid := []string{
		`{"api_keys":[],"slow_mode":{"enabled":true,"realms":["cn"],"max_concurrent":0}}`,
		`{"api_keys":[],"slow_mode":{"enabled":true,"realms":["cn"],"max_concurrent":101}}`,
		`{"api_keys":[],"slow_mode":{"enabled":true,"realms":["unknown"]}}`,
		`{"api_keys":[],"slow_mode":{"enabled":true,"realms":["cn"],"extra":1}}`,
		`{"api_keys":[],"slow_mode":"on"}`,
	}
	for _, raw := range invalid {
		if err := diskSettings([]byte(raw), &deepPolicy{}); err == nil {
			t.Fatalf("expected invalid slow_mode rejected: %s", raw)
		}
	}
}

func TestAccountTransportPoolSingleConnectionToggle(t *testing.T) {
	base := newUpstreamTransport()
	pool := newAccountTransportPool(8)

	trSingle := pool.getWithMode("u1", base, true)
	if trSingle.MaxConnsPerHost != 1 || trSingle.MaxIdleConnsPerHost != 1 || trSingle.MaxIdleConns != 1 {
		t.Fatalf("expected single-connection limits 1/1/1, got conns=%d idlePerHost=%d idle=%d",
			trSingle.MaxConnsPerHost, trSingle.MaxIdleConnsPerHost, trSingle.MaxIdleConns)
	}
	if pool.getWithMode("u1", base, true) != trSingle {
		t.Fatal("expected cached single-connection transport reused")
	}

	trNorm := pool.getWithMode("u1", base, false)
	if trNorm == trSingle {
		t.Fatal("expected mode switch to retire old clone and build new transport")
	}
	if trNorm.MaxConnsPerHost != 0 || trNorm.MaxIdleConns != accountMaxIdleConns || trNorm.MaxIdleConnsPerHost != accountMaxIdleConnsPerHost {
		t.Fatalf("expected normal limits restored, got conns=%d idle=%d idlePerHost=%d",
			trNorm.MaxConnsPerHost, trNorm.MaxIdleConns, trNorm.MaxIdleConnsPerHost)
	}
}

func TestCreditScheduleSetsSoonestUntilOutsideWindow(t *testing.T) {
	now := time.Date(2026, 12, 30, 12, 0, 0, 0, time.UTC)
	raw := []byte(`{"remain":100,"packages":[{"package_code":"p1","unit":"credits","expire_time":"2027-01-20 12:00:00","remain":50,"status":0}]}`)
	// expiring_window_days=3 excludes it from Until, yet SoonestUntil must still be set!
	sched := creditSchedule(raw, now, 3, 70, false)
	if sched.Until != 0 {
		t.Fatalf("expected Until=0 outside 3d window, got %d", sched.Until)
	}
	if sched.SoonestUntil <= now.Unix() {
		t.Fatalf("expected SoonestUntil > now, got %d", sched.SoonestUntil)
	}
}
