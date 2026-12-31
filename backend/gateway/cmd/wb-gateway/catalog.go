package main

import (
	"encoding/json"
	"net"
	"net/http"
	"net/url"
	"os"
	"slices"
	"sort"
	"strings"
	"time"
	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

// Resident clients retain model discovery while the management worker restarts.
func (d *deepEngine) buildCatalog(r *http.Request) ([]map[string]any, string, any, int, string) {
	p := d.policy.Load()
	if !p.current() {
		return nil, "", nil, 503, "policy unavailable"
	}
	if p.deniedRequest(r) {
		return nil, "", nil, 403, "access denied"
	}
	secret := deepSecret(r)
	reqKey, hasKey := dispatch.RouteKey(p.Config, secret)
	filterByKey := p.FilterModelsByKey == nil || *p.FilterModelsByKey
	realm := r.Header.Get("X-Realm")
	if realm == "" {
		realm = r.URL.Query().Get("realm")
	}
	if hasKey && reqKey.PoolScope == "media" {
		target := reqKey.Realm
		if target == "" {
			rl := routeLower(realm)
			if rl == "cn" || rl == "intl" {
				target = rl
			}
		}
		if target == "" {
			target = d.pickMediaCatalogRealm(p, reqKey)
		}
		if target != "cn" && target != "intl" {
			target = "cn"
		}
		data := d.mediaCatalogEntries(p, reqKey, []string{target}, filterByKey)
		return data, target, nil, 200, ""
	}
	if routeLower(realm) == "all" {
		realm = ""
	} else if realm == "" && !goOption("AUTO_ROUTE", p.AutoRoute) {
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
		if allow := p.ExposedModels[a.Realm]; len(allow) > 0 && len(a.Models) > 0 {
			filtered := make([]string, 0, len(a.Models))
			for _, id := range a.Models {
				if slices.Contains(allow, strings.ToLower(strings.TrimSpace(id))) {
					filtered = append(filtered, id)
				}
			}
			a.Models = filtered
		}
		if len(a.Models) > 0 {
			cfg.Accounts = append(cfg.Accounts, a)
		}
	}
	if p.local != nil {
		cfg = p.local.filter(p, cfg)
	}
	if k, ok := dispatch.RouteKey(cfg, secret); ok && k.Realm != "" {
		realm = k.Realm
	}
	realm = routeLower(realm)
	aliases := catalogAliases(p, realm)
	local := panelLoopbackAllowed(r)
	catalogCfg := cfg
	if p.FilterModelsByKey != nil && !*p.FilterModelsByKey {
		keys := make([]dispatch.Key, len(cfg.Keys))
		for i, k := range cfg.Keys {
			k.Models = nil
			keys[i] = k
		}
		catalogCfg.Keys = keys
	}
	models, ok := visibleCatalog(catalogCfg, secret, realm, aliases, local)
	if !ok {
		return nil, "", nil, 401, "invalid API key"
	}
	if p.ModelsOnlyAvailable && d.pool != nil {
		now := time.Now()
		available := make([]string, 0, len(models))
		for _, id := range models {
			target := id
			for step := 0; step < 8; step++ {
				next, found := aliases[strings.ToLower(strings.TrimSpace(target))]
				if !found || next == "" || strings.EqualFold(next, target) {
					break
				}
				target = next
			}
			ready := false
			for _, a := range cfg.Accounts {
				if !a.Enabled || (a.Expires > 0 && a.Expires <= now.Unix()) {
					continue
				}
				if realm != "" && a.Realm != realm {
					continue
				}
				if !a.AllowsModel(target) && !a.AllowsModel(id) {
					continue
				}
				if !d.pool.AccountCooling(a.UID, target, now) {
					ready = true
					break
				}
			}
			if ready {
				available = append(available, id)
			}
		}
		models = available
	}
	if realm != "codearts" && realm != "raccoon" && !(local && secret == "") {
		models = filterCatalogSelection(models, p.AgentModels, aliases)
	}
	meta, source := readCatalogMetadata(p.AccountsDir, realm)
	data := catalogModelEntries(models, aliases, meta, realm)
	if realm == "" {
		// Resolve metadata only through the same account and key filters as discovery.
		// Duplicate IDs prefer the active default, then the stable realm order.
		byID := make(map[string]map[string]any)
		seen := map[string]bool{"": true}
		for _, exit := range []string{p.Default, "intl", "cn", "codearts", "raccoon"} {
			if seen[exit] {
				continue
			}
			seen[exit] = true
			ids, _ := visibleCatalog(cfg, secret, exit, aliases, local)
			if len(ids) == 0 {
				continue
			}
			fields, _ := readCatalogMetadata(p.AccountsDir, exit)
			for _, entry := range catalogModelEntries(ids, aliases, fields, exit) {
				id := entry["id"].(string)
				if byID[id] == nil {
					entry["realm"] = exit
					byID[id] = entry
				}
			}
		}
		for i, id := range models {
			if entry := byID[id]; entry != nil {
				data[i] = entry
			}
		}
	}
	applyCatalogContextWindowOverrides(p.AccountsDir, data)
	if hasKey && reqKey.PoolScope == "all" {
		var mRealms []string
		if realm == "cn" || realm == "intl" {
			mRealms = []string{realm}
		} else if realm == "" {
			for _, cand := range []string{p.Default, "cn", "intl"} {
				if (cand == "cn" || cand == "intl") && !slices.Contains(mRealms, cand) {
					mRealms = append(mRealms, cand)
				}
			}
		}
		if len(mRealms) > 0 {
			existing := make(map[string]bool, len(data))
			for _, entry := range data {
				if id, ok := entry["id"].(string); ok {
					existing[id] = true
				}
			}
			for _, m := range d.mediaCatalogEntries(p, reqKey, mRealms, filterByKey) {
				if id, ok := m["id"].(string); ok && !existing[id] {
					existing[id] = true
					data = append(data, m)
				}
			}
		}
	}
	return data, realm, source, 200, ""
}

func (d *deepEngine) pickMediaCatalogRealm(p *deepPolicy, key dispatch.Key) string {
	now := time.Now().Unix()
	scopedRealms := map[string]bool{}
	anyRealms := map[string]bool{}
	for _, a := range p.Accounts {
		if !a.Enabled || (a.Expires > 0 && a.Expires <= now) || (a.Realm != "cn" && a.Realm != "intl") {
			continue
		}
		if len(key.Accounts) > 0 && !slices.Contains(key.Accounts, a.UID) {
			continue
		}
		routes := p.RouteModels[a.UID]
		if len(routes["image"]) == 0 && len(routes["video"]) == 0 {
			continue
		}
		anyRealms[a.Realm] = true
		if a.PoolScope == "media" {
			scopedRealms[a.Realm] = true
		}
	}
	chosen := scopedRealms
	if len(chosen) == 0 {
		chosen = anyRealms
	}
	if len(chosen) == 1 {
		for r := range chosen {
			return r
		}
	}
	if chosen[p.Default] {
		return p.Default
	}
	if chosen["cn"] {
		return "cn"
	}
	if chosen["intl"] {
		return "intl"
	}
	if p.Default == "intl" {
		return "intl"
	}
	return "cn"
}

func (d *deepEngine) mediaCatalogEntries(p *deepPolicy, key dispatch.Key, realms []string, filterByKey bool) []map[string]any {
	now := time.Now().Unix()
	seen := map[string]bool{}
	var out []map[string]any
	for _, r := range realms {
		if r != "cn" && r != "intl" {
			continue
		}
		var scoped, fallback []dispatch.Account
		for _, a := range p.Accounts {
			if !a.Enabled || (a.Expires > 0 && a.Expires <= now) || a.Realm != r {
				continue
			}
			if len(key.Accounts) > 0 && !slices.Contains(key.Accounts, a.UID) {
				continue
			}
			routes := p.RouteModels[a.UID]
			if len(routes["image"]) == 0 && len(routes["video"]) == 0 {
				continue
			}
			fallback = append(fallback, a)
			if a.PoolScope == "media" {
				scoped = append(scoped, a)
			}
		}
		source := fallback
		if key.PoolScope == "media" && len(scoped) > 0 {
			source = scoped
		}
		byID := map[string]map[string]any{}
		for _, a := range source {
			routes := p.RouteModels[a.UID]
			kCopy := key
			if !filterByKey {
				kCopy.Models = nil
			}
			allowedIDs, _ := dispatch.Catalog(dispatch.Config{Keys: []dispatch.Key{kCopy}, Accounts: []dispatch.Account{a}}, kCopy.Secret, r, nil)
			for _, id := range allowedIDs {
				image, video := slices.Contains(routes["image"], id), slices.Contains(routes["video"], id)
				if !image && !video || id == "image" || id == "video" {
					continue
				}
				if _, exists := byID[id]; exists {
					continue
				}
				price := p.MediaBudgets[a.UID][id]
				tags := []string{}
				for _, tag := range price.tags {
					if image && (tag == "text-to-image" || tag == "image-to-image") || video && (tag == "text-to-video" || tag == "image-to-video") {
						tags = append(tags, tag)
					}
				}
				row := map[string]any{
					"id":       id,
					"object":   "model",
					"created":  0,
					"owned_by": "workbuddy",
					"realm":    r,
					"kind":     "media",
					"tags":     tags,
				}
				if video {
					v := price.Generation
					row["videoGeneration"] = map[string]any{
						"defaultSeconds":     v.DefaultSeconds,
						"minSeconds":         v.MinSeconds,
						"maxSeconds":         v.MaxSeconds,
						"resolutions":        v.Resolutions,
						"defaultResolution":  v.DefaultResolution,
						"audioMode":          v.AudioMode,
						"defaultEnableAudio": v.DefaultEnableAudio,
					}
				}
				byID[id] = row
			}
		}
		ids := make([]string, 0, len(byID))
		for id := range byID {
			ids = append(ids, id)
		}
		sort.Strings(ids)
		for _, id := range ids {
			if !seen[id] {
				seen[id] = true
				out = append(out, byID[id])
			}
		}
	}
	return out
}

func (d *deepEngine) catalog(w http.ResponseWriter, r *http.Request) {
	data, realm, source, status, errMsg := d.buildCatalog(r)
	if status != 200 {
		nativeError(streamWriter{w}, "chat", status, false, errMsg)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("Content-Type", "application/json")
	replyRealm := realm
	if replyRealm == "" {
		replyRealm = "all"
	}
	payload := map[string]any{"object": "list", "data": data, "realm": replyRealm}
	if source != nil {
		payload["catalog"] = source
	}
	if p := d.policy.Load(); p != nil {
		if k, ok := dispatch.RouteKey(p.Config, deepSecret(r)); ok && k.PoolScope != "" {
			payload["pool_scope"] = k.PoolScope
		}
	}
	json.NewEncoder(w).Encode(payload)
}

func visibleCatalog(cfg dispatch.Config, secret, realm string, aliases map[string]string, local bool) ([]string, bool) {
	models, ok := dispatch.Catalog(cfg, secret, realm, aliases)
	if !ok && local {
		ids := map[string]bool{}
		now := time.Now().Unix()
		for _, a := range cfg.Accounts {
			if !a.Enabled || a.Expires > 0 && a.Expires <= now ||
				realm != "" && a.Realm != realm {
				continue
			}
			for _, m := range a.Models {
				if m == "" || strings.ContainsAny(m, "*?[]") {
					continue
				}
				ids[m] = true
			}
		}
		for alias, target := range aliases {
			if ids[target] && alias != "" {
				ids[alias] = true
			}
		}
		models = make([]string, 0, len(ids))
		for id := range ids {
			models = append(models, id)
		}
		sort.Strings(models)
		ok = true
	}
	return models, ok
}

// panelLoopbackAllowed mirrors the Python worker's loopback panel trust used
// by the local dashboard (WB_PANEL_LOOPBACK_OPEN=1). Deliberately narrow:
// loopback peer, loopback Host, and same-origin Origin / Sec-Fetch-Site.
// filterCatalogSelection mirrors wb_http_models.filter_models_by_selection:
// a saved non-empty panel selection is a discovery whitelist; an absent or
// empty list leaves the catalogue unrestricted. Aliases follow their selected
// target because Python filters concrete entries before appending aliases.
func filterCatalogSelection(models []string, selection []string, aliases map[string]string) []string {
	if len(selection) == 0 || len(models) == 0 {
		return models
	}
	chosen := make(map[string]bool, len(selection))
	for _, id := range selection {
		if text := strings.TrimSpace(id); text != "" {
			chosen[text] = true
		}
	}
	if len(chosen) == 0 {
		return models
	}
	base := make(map[string]bool, len(models))
	for _, id := range models {
		if target, alias := aliases[id]; alias && !strings.EqualFold(target, id) {
			continue
		}
		if chosen[id] {
			base[id] = true
		}
	}
	keep := make(map[string]bool, len(models))
	for id := range base {
		keep[id] = true
	}
	for _, id := range models {
		target, alias := aliases[id]
		if !alias {
			continue
		}
		for i := 0; target != "" && i < 8; i++ {
			if base[target] {
				keep[id] = true
				break
			}
			next, ok := aliases[target]
			if !ok {
				break
			}
			target = next
		}
	}
	out := make([]string, 0, len(models))
	for _, id := range models {
		if keep[id] {
			out = append(out, id)
		}
	}
	return out
}

func panelLoopbackAllowed(r *http.Request) bool {
	switch strings.ToLower(strings.TrimSpace(os.Getenv("WB_PANEL_LOOPBACK_OPEN"))) {
	case "1", "on", "true", "yes":
	default:
		return false
	}
	host, _, err := net.SplitHostPort(r.RemoteAddr)
	if err != nil {
		host = r.RemoteAddr
	}
	if host != "127.0.0.1" && host != "::1" && host != "[::1]" {
		return false
	}
	rawHost := r.Host
	if rawHost == "" {
		rawHost = r.Header.Get("Host")
	}
	rawHost = strings.ToLower(strings.TrimSpace(rawHost))
	hostOnly := rawHost
	if strings.HasPrefix(rawHost, "[") {
		if i := strings.Index(rawHost, "]"); i > 0 {
			hostOnly = rawHost[:i+1]
		}
	} else if i := strings.Index(rawHost, ":"); i >= 0 {
		hostOnly = rawHost[:i]
	}
	if hostOnly != "127.0.0.1" && hostOnly != "localhost" && hostOnly != "[::1]" {
		return false
	}
	if origin := strings.ToLower(strings.TrimSpace(r.Header.Get("Origin"))); origin != "" {
		u, err := url.Parse(origin)
		if err != nil {
			return false
		}
		switch strings.ToLower(u.Hostname()) {
		case "127.0.0.1", "localhost", "::1":
		default:
			return false
		}
	}
	if site := strings.ToLower(strings.TrimSpace(r.Header.Get("Sec-Fetch-Site"))); site != "" &&
		site != "same-origin" && site != "same-site" && site != "none" {
		return false
	}
	return true
}
