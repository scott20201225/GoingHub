package dispatch

import (
	"slices"
	"strings"
	"time"
)

// Catalog returns only concrete IDs permitted by both account and key.
// It never allocates a lease, changes affinity or consumes quota.
func Catalog(cfg Config, secret, realm string, aliases map[string]string) ([]string, bool) {
	k, ok := authenticate(cfg.Keys, secret)
	if !ok {
		return nil, false
	}
	if k.Realm != "" {
		realm = k.Realm
	}
	// A key restricted to a client-facing alias / unified name must keep that
	// alias's target in the concrete set, otherwise the alias entry appended
	// below has no source and the model disappears from discovery.
	allowedTargets := make(map[string]bool)
	for alias, target := range aliases {
		if alias != "" && target != "" && allows(k.Models, strings.ToLower(alias)) {
			allowedTargets[strings.ToLower(target)] = true
		}
	}
	now := time.Now().Unix()
	ids := make(map[string]bool)
	for _, a := range cfg.Accounts {
		if !a.Enabled || a.Expires > 0 && a.Expires <= now || realm != "" && a.Realm != realm ||
			len(k.Accounts) > 0 && !slices.Contains(k.Accounts, a.UID) {
			continue
		}
		for _, model := range a.Models {
			if model == "" || strings.ContainsAny(model, "*?[]") {
				continue
			}
			lower := strings.ToLower(model)
			if !allows(k.Models, lower) && !allowedTargets[lower] {
				continue
			}
			ids[model] = true
		}
	}
	concrete := make(map[string]bool, len(ids))
	for id := range ids {
		concrete[strings.ToLower(id)] = true
	}
	for alias, target := range aliases {
		if alias != "" && concrete[strings.ToLower(target)] && allows(k.Models, strings.ToLower(alias)) {
			ids[alias] = true
		}
	}
	list := make([]string, 0, len(ids))
	for id := range ids {
		list = append(list, id)
	}
	slices.Sort(list)
	return list, true
}
