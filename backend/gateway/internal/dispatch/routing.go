package dispatch

import (
	"slices"
	"strings"
	"time"
)

// RouteKey uses the same authentication rules as admission. A missing or
// ambiguous credential cannot contribute an exit preference.
func RouteKey(cfg Config, secret string) (Key, bool) { return authenticate(cfg.Keys, secret) }

// Serves reports whether the key and account can serve model. clientNames are
// additional client-facing spellings (operator alias / unified name) accepted
// by the key restriction; the account must still serve model itself.
func (k Key) Serves(a Account, model string, clientNames ...string) bool {
	model = strings.ToLower(model)
	if !a.Enabled || (a.Expires > 0 && a.Expires <= time.Now().Unix()) ||
		len(k.Accounts) > 0 && !slices.Contains(k.Accounts, a.UID) ||
		len(a.Models) == 0 || !allows(a.Models, model) {
		return false
	}
	if allows(k.Models, model) {
		return true
	}
	for _, name := range clientNames {
		if allows(k.Models, strings.ToLower(strings.TrimSpace(name))) {
			return true
		}
	}
	return false
}

// ServesUnlisted reports whether an account with AllowUnlistedChat can serve
// a model absent from every realm's catalog while still enforcing key and
// per-account restrictions.
func (k Key) ServesUnlisted(a Account, model string, clientNames ...string) bool {
	model = strings.ToLower(strings.TrimSpace(model))
	if !a.Enabled || !a.AllowUnlistedChat || (a.Expires > 0 && a.Expires <= time.Now().Unix()) ||
		len(k.Accounts) > 0 && !slices.Contains(k.Accounts, a.UID) ||
		!a.AllowsModel(model) {
		return false
	}
	if allows(k.Models, model) {
		return true
	}
	for _, name := range clientNames {
		if allows(k.Models, strings.ToLower(strings.TrimSpace(name))) {
			return true
		}
	}
	return false
}
