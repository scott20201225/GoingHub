package main

import (
	"encoding/json"
	"net/http/httptest"
	"testing"
	"time"
	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

func TestCodexModelListProjectionAndVersionGate(t *testing.T) {
	entries := []map[string]any{
		{
			"id":                       "intl:gpt-5.4",
			"name":                     "GPT 5.4",
			"description_en":           "Coding flagship",
			"context_length":           272000,
			"supports_vision":          true,
			"reasoning_efforts":        []string{"low", "medium", "high", "xhigh", "max", "disabled"},
			"default_reasoning_effort": "max",
		},
		{
			"id":                "plain-text",
			"reasoning_efforts": []string{"off", "high"},
		},
		{
			"id":   "img-gen",
			"mode": "image_generation",
		},
		{
			"id":   "vid-gen",
			"type": "video_generation",
		},
		{
			"id":           "embed-1",
			"mode":         "embeddings",
			"capabilities": map[string]any{"chat": false},
		},
	}

	legacy := codexModelList(entries, "0.137.9")
	if len(legacy) != 2 {
		t.Fatalf("expected 2 non-media models, got %d", len(legacy))
	}
	first := legacy[0]
	if first["slug"] != "intl:gpt-5.4" || first["display_name"] != "GPT 5.4" {
		t.Fatalf("unexpected identity: %#v", first)
	}
	if first["description"] != "Coding flagship" {
		t.Fatalf("unexpected description: %#v", first["description"])
	}
	if first["context_window"] != 272000 {
		t.Fatalf("unexpected context_window: %#v", first["context_window"])
	}
	if _, hasDefault := first["default_reasoning_level"]; hasDefault {
		t.Fatalf("max default should be omitted on <0.138.0, got %#v", first["default_reasoning_level"])
	}
	levels := first["supported_reasoning_levels"].([]map[string]string)
	if len(levels) != 5 || levels[4]["effort"] != "none" {
		t.Fatalf("expected [low,medium,high,xhigh,none], got %#v", levels)
	}
	mods := first["input_modalities"].([]string)
	if len(mods) != 2 || mods[0] != "text" || mods[1] != "image" {
		t.Fatalf("expected vision modalities, got %#v", mods)
	}
	second := legacy[1]
	if second["display_name"] != "plain-text" {
		t.Fatalf("expected fallback display_name, got %#v", second["display_name"])
	}
	if _, hasCtx := second["context_window"]; hasCtx {
		t.Fatalf("zero context_window should be omitted: %#v", second)
	}
	secondMods := second["input_modalities"].([]string)
	if len(secondMods) != 1 || secondMods[0] != "text" {
		t.Fatalf("expected text-only modality, got %#v", secondMods)
	}

	modern := codexModelList(entries, "0.145.0")
	modernLevels := modern[0]["supported_reasoning_levels"].([]map[string]string)
	if len(modernLevels) != 6 || modernLevels[4]["effort"] != "max" || modern[0]["default_reasoning_level"] != "max" {
		t.Fatalf("expected max preserved on >=0.138.0, got %#v (default=%#v)", modernLevels, modern[0]["default_reasoning_level"])
	}
}

func TestCodexCatalogHTTP(t *testing.T) {
	d := &deepEngine{resident: true}
	p := &deepPolicy{
		Default:    "intl",
		ValidUntil: time.Now().Add(time.Minute).Unix(),
		Config: dispatch.Config{
			Keys: []dispatch.Key{{ID: "k1", Secret: "sk-test", Enabled: true}},
			Accounts: []dispatch.Account{
				{UID: "u1", Realm: "intl", Enabled: true, Models: []string{"gpt-5.4"}},
			},
		},
	}
	d.policy.Store(p)

	w401 := httptest.NewRecorder()
	r401 := httptest.NewRequest("GET", "/codex/models", nil)
	d.codexCatalog(w401, r401)
	if w401.Code != 401 {
		t.Fatalf("expected 401 without key, got %d", w401.Code)
	}

	w200 := httptest.NewRecorder()
	r200 := httptest.NewRequest("GET", "/codex/models?client_version=0.140.0", nil)
	r200.Header.Set("Authorization", "Bearer sk-test")
	d.codexCatalog(w200, r200)
	if w200.Code != 200 {
		t.Fatalf("expected 200, got %d: %s", w200.Code, w200.Body.String())
	}
	var body struct {
		Models []map[string]any `json:"models"`
	}
	if err := json.Unmarshal(w200.Body.Bytes(), &body); err != nil {
		t.Fatalf("invalid json: %v", err)
	}
	if len(body.Models) != 1 || body.Models[0]["slug"] != "gpt-5.4" {
		t.Fatalf("unexpected models payload: %#v", body.Models)
	}
}
