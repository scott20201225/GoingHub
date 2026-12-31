package main

import (
	"crypto/sha256"
	"crypto/subtle"
	"encoding/json"
	"math"
	"net/http"
	"net/url"
	"os"
	"slices"
	"strconv"
	"strings"
	"time"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
	"workbuddy2api-hub/wb-gateway/internal/ledger"
)

// serveAux precedes panelPath. A recognized path never falls back to panel auth.
func (g *gateway) serveAux(w http.ResponseWriter, r *http.Request) bool {
	path := r.URL.Path
	method := http.MethodGet
	switch path {
	case "/v1/balance-summary", "/v1/media/models", "/media/models", "/v1/media/tasks":
	case "/v1/tools/search", "/v1/tools/fetch", "/v1/tools/search_fetch", "/v1/images/strip-watermark", "/mcp":
		method = http.MethodPost
	default:
		return false
	}
	w.Header().Set("Cache-Control", "no-store")
	fail := func(code int, msg string) bool { nativeError(streamWriter{w}, "chat", code, false, msg); return true }
	if r.Method != method {
		w.Header().Set("Allow", method)
		return fail(405, "method not allowed")
	}
	if r.Header.Get("Upgrade") != "" {
		return fail(400, "upgrade not supported")
	}
	g.mu.Lock()
	if g.draining {
		g.mu.Unlock()
		return fail(503, "gateway draining")
	}
	g.active.Add(1)
	g.mu.Unlock()
	defer g.active.Done()
	d := g.deep
	if d == nil {
		return fail(503, "policy unavailable")
	}
	p := d.policy.Load()
	if !p.current() {
		return fail(503, "policy unavailable")
	}
	if p.deniedRequest(r) {
		return fail(403, "access denied")
	}
	q, err := url.ParseQuery(r.URL.RawQuery)
	if err != nil {
		return fail(400, "invalid query")
	}
	secret := deepSecret(r)
	if secret == "" {
		return fail(401, "invalid API key")
	}
	// Authenticate the credential before checking the ledger block so missing
	// or wrong keys always surface as 401 instead of 503.
	if len(p.Keys) > 0 {
		matched := false
		for _, k := range p.Keys {
			if k.Enabled && k.Secret == secret {
				matched = true
				break
			}
		}
		if !matched {
			return fail(401, "invalid API key")
		}
	}
	if d.blocked.Load() {
		return fail(503, "policy unavailable")
	}
	// Keep duplicate IDs, disabled keys and ambiguous secrets under dispatch's rules.
	if _, ok := dispatch.Catalog(dispatch.Config{Keys: p.Keys}, secret, "", nil); !ok || strings.TrimSpace(secret) != secret || strings.ContainsAny(secret, "\r\n\x00") {
		return fail(401, "invalid API key")
	}
	if method == http.MethodPost {
		if path == "/mcp" {
			owner := sha256.Sum256([]byte(secret))
			key := auxMatchKey(p.Keys, owner)
			g.serveMCP(w, r, p, key, secret, owner)
			return true
		}
		if g.panel != nil && strings.HasPrefix(path, "/v1/tools/") {
			// Only forward the API identity to the authenticated private worker.
			c := r.Clone(r.Context())
			c.Header = make(http.Header)
			c.Header.Set("Authorization", "Bearer "+secret)
			c.Header.Set("Content-Type", "application/json")
			if realm := r.Header.Get("X-Realm"); realm != "" {
				c.Header.Set("X-Realm", realm)
			}
			c.URL.RawQuery = ""
			c.URL.RawPath = ""
			c.RequestURI = path
			g.panel.serve(w, c)
			return true
		}
		serveAuxPost(w, r, p)
		return true
	}
	owner := sha256.Sum256([]byte(secret))
	key := auxMatchKey(p.Keys, owner)
	cfg := p.Config
	if p.local != nil {
		cfg = p.local.filter(p, cfg)
	}
	realm := key.Realm
	if realm == "" {
		realm = r.Header.Get("X-Realm")
	}
	if realm == "" {
		realm = q.Get("realm")
	}
	balance := path == "/v1/balance-summary"
	if !balance && diskMediaScope(os.Getenv("WB_POOL_SCOPE")) == "text" && os.Getenv("WB_POOL_SCOPE") != "" {
		return fail(403, "media pool unavailable")
	}
	if realm == "" && balance {
		realm = p.Default
	}
	var accounts []dispatch.Account
	now := time.Now().Unix()
	for _, a := range cfg.Accounts {
		if !a.Enabled || a.Expires > 0 && a.Expires <= now || len(key.Accounts) > 0 && !slices.Contains(key.Accounts, a.UID) {
			continue
		}
		if realm != "" && a.Realm != realm && !(balance && realm == "all" && key.Realm == "" && a.Realm != "embeddings") {
			continue
		}
		accounts = append(accounts, a)
	}
	if key.PoolScope == "media" && !balance {
		var scoped []dispatch.Account
		for _, a := range accounts {
			if a.PoolScope == "media" {
				scoped = append(scoped, a)
			}
		}
		if path == "/v1/media/tasks" || len(scoped) > 0 {
			accounts = scoped
		}
	}
	var result any
	if balance {
		result = auxBalanceWithStore(accounts, realm, d.store)
	} else {
		if realm != "" && realm != "cn" && realm != "intl" {
			return fail(400, "invalid media realm")
		}
		result = d.auxMedia(p, key, accounts, realm, q, path == "/v1/media/tasks", owner)
	}
	if d.blocked.Load() || d.policy.Load() != p || !p.current() {
		return fail(503, "policy changed")
	}
	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(result)
	return true
}

func auxBalance(accounts []dispatch.Account, realm string) map[string]any {
	return auxBalanceWithStore(accounts, realm, nil)
}

func auxBalanceWithStore(accounts []dispatch.Account, realm string, store *ledger.Store) map[string]any {
	var balance, updated any
	var total, latest float64
	known := 0
	seen := map[string]bool{}
	for _, a := range accounts {
		if seen[a.UID] || a.Realm == "embeddings" {
			continue
		}
		seen[a.UID] = true
		g := a.Guard
		var rem *float64
		var upd float64
		if g != nil && g.Remain != nil {
			rem = g.Remain
			upd = g.Updated
		} else if a.CachedRemain != nil {
			rem = a.CachedRemain
			upd = a.CachedUpdated
		}
		if rem == nil || !(*rem >= 0) || math.IsInf(*rem, 0) {
			continue
		}
		spent := 0.0
		if g != nil && g.Spent > 0 {
			spent = g.Spent
		}
		if store != nil && upd > 0 {
			if liveSpent, err := store.AccountSpend(a.UID, upd); err == nil && liveSpent > spent {
				spent = liveSpent
			}
		}
		eff := max(0.0, *rem-spent)
		known++
		total += eff
		latest = max(latest, upd)
	}
	if known > 0 {
		balance = math.Round(total*100) / 100
	}
	if latest > 0 {
		updated = latest
	}
	return map[string]any{"realm": realm, "balance": balance, "unit": "credit", "accounts_enabled": len(seen), "accounts_with_credit_data": known, "updated_at": updated}
}

func (d *deepEngine) auxMedia(p *deepPolicy, key dispatch.Key, accounts []dispatch.Account, realm string, q url.Values, tasks bool, owner [32]byte) map[string]any {
	visible := map[string][]string{}
	catalogs := map[string]map[string]map[string]any{}
	for _, a := range accounts {
		if a.Realm != "cn" && a.Realm != "intl" {
			continue
		}
		routes := p.RouteModels[a.UID]
		ids, _ := dispatch.Catalog(dispatch.Config{Keys: []dispatch.Key{key}, Accounts: []dispatch.Account{a}}, key.Secret, a.Realm, nil)
		for _, id := range ids {
			image, video := slices.Contains(routes["image"], id), slices.Contains(routes["video"], id)
			if video {
				visible[a.UID] = append(visible[a.UID], id)
			}
			if tasks || !image && !video {
				continue
			}
			price := p.MediaBudgets[a.UID][id]
			tags := []string{}
			for _, tag := range price.tags {
				if image && (tag == "text-to-image" || tag == "image-to-image") || video && (tag == "text-to-video" || tag == "image-to-video") {
					tags = append(tags, tag)
				}
			}
			row := map[string]any{"id": id, "tags": tags}
			if image && price.Image > 0 {
				row["creditPerImage"] = price.Image
				row["creditPerImageMeasured"] = price.imageMeasured
			}
			if video {
				v := price.Generation
				row["videoGeneration"] = map[string]any{"defaultSeconds": v.DefaultSeconds, "minSeconds": v.MinSeconds, "maxSeconds": v.MaxSeconds, "resolutions": v.Resolutions, "defaultResolution": v.DefaultResolution, "audioMode": v.AudioMode, "defaultEnableAudio": v.DefaultEnableAudio}
				row["creditPerSecond"] = nil
			}
			if catalogs[a.Realm] == nil {
				catalogs[a.Realm] = map[string]map[string]any{}
			}
			catalogs[a.Realm][id] = row
		}
	}
	if tasks {
		return d.auxTasks(visible, owner, key.ID, q.Get("limit"))
	}
	if realm == "" {
		realm = p.Default
		if realm != "intl" {
			realm = "cn"
		}
		if len(catalogs[realm]) == 0 && len(catalogs) > 0 {
			if len(catalogs["cn"]) > 0 {
				realm = "cn"
			} else if len(catalogs["intl"]) > 0 {
				realm = "intl"
			}
		}
	}
	rows := []map[string]any{}
	for _, row := range catalogs[realm] {
		if tag := q.Get("tag"); tag == "" || slices.Contains(row["tags"].([]string), tag) {
			rows = append(rows, row)
		}
	}
	slices.SortFunc(rows, func(a, b map[string]any) int { return strings.Compare(a["id"].(string), b["id"].(string)) })
	return map[string]any{"realm": realm, "enabled": true, "models": rows}
}

func (d *deepEngine) auxTasks(visible map[string][]string, owner [32]byte, keyID, rawLimit string) map[string]any {
	limit, err := strconv.Atoi(rawLimit)
	if err != nil {
		limit = 50
	}
	rows := []map[string]any{}
	counts := map[string]int{}
	v := &d.videos
	v.Lock()
	for _, j := range v.byID {
		if j.Owner != owner || j.KeyID != keyID || time.Since(j.Created) >= 24*time.Hour || !slices.Contains(visible[j.UID], j.Model) {
			continue
		}
		// Polling owns the gate during upstream I/O. Never wait with the store locked.
		select {
		case <-j.gate:
		default:
			continue
		}
		status, _ := j.Public["status"].(string)
		row := map[string]any{"id": j.ID, "object": "video", "model": j.Model, "created_at": j.Created.Unix(), "status": status}
		for _, k := range []string{"seconds", "resolution", "completed_at", "credit"} {
			if value, ok := j.Public[k]; ok {
				row[k] = value
			}
		}
		if status == "completed" {
			row["url"] = "/v1/videos/" + j.ID + "/content"
		}
		j.gate <- struct{}{}
		counts[status]++
		rows = append(rows, row)
	}
	v.Unlock()
	slices.SortFunc(rows, func(a, b map[string]any) int {
		if x, y := a["created_at"].(int64), b["created_at"].(int64); x != y {
			if x > y {
				return -1
			}
			return 1
		}
		return strings.Compare(a["id"].(string), b["id"].(string))
	})
	return map[string]any{"tasks": rows[:min(len(rows), max(1, limit))], "stats": map[string]any{"total": len(rows), "pending": counts["in_progress"], "by_status": counts}}
}

func auxMatchKey(keys []dispatch.Key, owner [32]byte) dispatch.Key {
	var key dispatch.Key
	for _, k := range keys {
		sum := sha256.Sum256([]byte(k.Secret))
		if k.Enabled && subtle.ConstantTimeCompare(owner[:], sum[:]) == 1 {
			key = k
		}
	}
	return key
}
