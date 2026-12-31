package main

import (
	"testing"
)

func TestDiskUpstreamInferenceDirectValidation(t *testing.T) {
	p := &deepPolicy{}
	if err := diskSettings([]byte(`{"api_keys":[],"upstream":{"inference_direct":true}}`), p); err != nil {
		t.Fatalf("valid inference_direct rejected: %v", err)
	}
	if !p.Upstream.InferenceDirect {
		t.Fatal("expected InferenceDirect=true")
	}

	pFalse := &deepPolicy{}
	if err := diskSettings([]byte(`{"api_keys":[],"upstream":{"inference_direct":false}}`), pFalse); err != nil {
		t.Fatalf("valid inference_direct=false rejected: %v", err)
	}
	if pFalse.Upstream.InferenceDirect {
		t.Fatal("expected InferenceDirect=false")
	}

	pDefault := &deepPolicy{}
	if err := diskSettings([]byte(`{"api_keys":[]}`), pDefault); err != nil {
		t.Fatalf("default settings rejected: %v", err)
	}
	if pDefault.Upstream.InferenceDirect {
		t.Fatal("expected default InferenceDirect=false")
	}

	if err := diskSettings([]byte(`{"api_keys":[],"upstream":{"inference_direct":"yes"}}`), &deepPolicy{}); err == nil {
		t.Fatal("expected non-bool inference_direct rejected")
	}
}
