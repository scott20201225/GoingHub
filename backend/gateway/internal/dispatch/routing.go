package dispatch

import (
	"slices"
	"strings"
	"time"
)

// RouteKey uses the same authentication rules as admission. A missing or
// ambiguous credential cannot contribute an exit preference.
func RouteKey(cfg Config, secret string) (Key, bool) { return authenticate(cfg.Keys, secret) }

func (k Key) Serves(a Account, model string) bool {
	model = strings.ToLower(model)
	return a.Enabled && (a.Expires <= 0 || a.Expires > time.Now().Unix()) &&
		(len(k.Accounts) == 0 || slices.Contains(k.Accounts, a.UID)) &&
		allows(k.Models, model) && len(a.Models) > 0 && allows(a.Models, model)
}
