package main

import (
	"encoding/json"
	"net/http"
	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

// Resident clients retain model discovery while the management worker restarts.
func (d *deepEngine) catalog(w http.ResponseWriter, r *http.Request) {
	p := d.policy.Load()
	fail := func(status int, msg string) { nativeError(streamWriter{w}, "chat", status, false, msg) }
	if !p.current() {
		fail(503, "policy unavailable")
		return
	}
	if p.denied(r.RemoteAddr) {
		fail(403, "access denied")
		return
	}
	realm := r.Header.Get("X-Realm")
	if realm == "" {
		realm = r.URL.Query().Get("realm")
	}
	if realm == "" {
		realm = p.Default
	}
	cfg := p.Config
	cfg.Accounts = nil
	for _, a := range p.Accounts {
		if a.Realm == "embeddings" {
			continue
		}
		if byRoute, ok := p.RouteModels[a.UID]; ok {
			a.Models = byRoute["chat"]
		}
		if len(a.Models) > 0 {
			cfg.Accounts = append(cfg.Accounts, a)
		}
	}
	if p.local != nil {
		cfg = p.local.filter(p, cfg)
	}
	secret := deepSecret(r)
	if k, ok := dispatch.RouteKey(cfg, secret); ok && k.Realm != "" {
		realm = k.Realm
	}
	models, ok := dispatch.Catalog(cfg, secret, routeLower(realm), catalogAliases(p, routeLower(realm)))
	if !ok {
		fail(401, "invalid API key")
		return
	}
	data := make([]map[string]string, 0, len(models))
	for _, id := range models {
		data = append(data, map[string]string{"id": id, "object": "model", "owned_by": "workbuddy"})
	}
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(map[string]any{"object": "list", "data": data})
}
