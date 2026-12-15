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
	now := time.Now().Unix()
	ids := make(map[string]bool)
	for _, a := range cfg.Accounts {
		if !a.Enabled || a.Expires > 0 && a.Expires <= now || realm != "" && a.Realm != realm ||
			len(k.Accounts) > 0 && !slices.Contains(k.Accounts, a.UID) {
			continue
		}
		for _, model := range a.Models {
			if model == "" || strings.ContainsAny(model, "*?[]") || !allows(k.Models, strings.ToLower(model)) {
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
		if alias != "" && concrete[strings.ToLower(target)] {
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
