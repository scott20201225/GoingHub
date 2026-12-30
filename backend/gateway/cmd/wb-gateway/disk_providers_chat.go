package main

import (
	"crypto/sha256"
	"encoding/json"
	"os"
	"strconv"
	"strings"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

// Only the offline, non-benefit CodeArts seeds are safe before discovery.
// Raccoon permits sn- direct requests only when the whole family is usable.
var diskCodeArtsSeeds = []string{
	"GLM-5.2", "GLM-5.2-ArkTS-SPARK", "GLM-5.1", "GLM-4.7",
	"glm-5.3-flash",
	"OpenPangu-2.0-Pro", "OpenPangu-2.0-Flash",
	"Qwen3-VL-235B", "Qwen3.5-397B-A17B-VL", "Qwen3.6-27B-VL",
}

const defaultRaccoonUserAgent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) RaccoonDesktop/1.3.2 Chrome/146.0.7680.72 Electron/41.0.1 Safari/537.36"

func raccoonUserAgent() string {
	if v := strings.TrimSpace(os.Getenv("WB_RACCOON_USER_AGENT")); v != "" {
		return v
	}
	return defaultRaccoonUserAgent
}

type diskThirdPartyConfig struct {
	endpoint, version string
	hidden            bool
	ttl               float64
	maxConcurrent     int
	hourlyLimit       int
}

func diskThirdPartySettings(realm string, cfg diskFields) (diskThirdPartyConfig, error) {
	c := diskThirdPartyConfig{hidden: true, ttl: 1800}
	if realm == "codearts" {
		c.maxConcurrent = 1
		base := os.Getenv("WB_CODEARTS_SNAP_HOST")
		if base == "" {
			base = "https://snap-access.cn-north-4.myhuaweicloud.com"
		}
		c.endpoint = strings.TrimRight(base, "/") + "/api/v2/chat/completions"
		if !cfg.read("model_unusable_ttl_seconds", &c.ttl) || c.ttl < 0 || c.ttl > 604800 {
			return c, errDiskPolicy
		}
		if !cfg.read("max_concurrent", &c.maxConcurrent) || c.maxConcurrent < 0 || c.maxConcurrent > 20 {
			return c, errDiskPolicy
		}
	} else {
		c.maxConcurrent = 2
		// The vendor's account-level rolling-window ceiling was observed at
		// ~50+ calls/hour in production; default 0 disables the local guard so
		// normal accounts are not falsely throttled, while 200109/200108
		// account-level cooldowns still park risky accounts. WB_RACCOON_HOURLY_LIMIT overrides.
		c.hourlyLimit = 0
		if !cfg.read("hourly_limit", &c.hourlyLimit) || c.hourlyLimit < 0 || c.hourlyLimit > 50 {
			return c, errDiskPolicy
		}
		if v := strings.TrimSpace(os.Getenv("WB_RACCOON_HOURLY_LIMIT")); v != "" {
			n, err := strconv.Atoi(v)
			if err != nil || n < 0 || n > 50 {
				return c, errDiskPolicy
			}
			c.hourlyLimit = n
		}
		base := os.Getenv("WB_RACCOON_LLM_BASE")
		if base == "" {
			base = "https://xiaohuanxiong.com/api/web/llm/v2"
		}
		c.endpoint = strings.TrimRight(base, "/") + "/chat/completions"
		if !cfg.read("include_upstream_hidden", &c.hidden) || !cfg.read("client_version", &c.version) {
			return c, errDiskPolicy
		}
		if !cfg.read("max_concurrent", &c.maxConcurrent) || c.maxConcurrent < 0 || c.maxConcurrent > 10 {
			return c, errDiskPolicy
		}
		c.version = strings.TrimSpace(c.version)
		if c.version == "" {
			c.version = "v1.3.2"
		}
		if !strings.HasPrefix(c.version, "v") {
			c.version = "v" + c.version
		}
		if !diskProviderText(c.version) {
			return c, errDiskPolicy
		}
	}
	if !diskProviderURL(c.endpoint, false) {
		return c, errDiskPolicy
	}
	return c, nil
}

// Python persists CodeArts model_unusable as [reason, unix_seconds].
// Read the same state revision as providerState.apply, never a mixed pair.
func diskProviderDenials(state providerState, ttl float64, now int64) (map[string]map[string]bool, bool) {
	denied := map[string]map[string]bool{}
	if state.file.sum == ([32]byte{}) {
		return denied, state.file.current()
	}
	raw, ok := localRead(state.file.path)
	var rows []struct {
		Name     string
		Unusable map[string][]json.RawMessage `json:"model_unusable"`
	}
	if !ok || sha256.Sum256(raw) != state.file.sum || json.Unmarshal(raw, &rows) != nil {
		return nil, false
	}
	for _, row := range rows {
		blocked := map[string]bool{}
		for mid, pair := range row.Unusable {
			var at float64
			if len(pair) != 2 || string(pair[1]) == "null" || json.Unmarshal(pair[1], &at) != nil {
				return nil, false
			}
			if at+ttl > float64(now) {
				blocked[strings.ToLower(strings.TrimSpace(mid))] = true
			}
		}
		denied[row.Name] = blocked
	}
	return denied, true
}

func (c diskThirdPartyConfig) account(d diskCredential, realm, proxy string) (dispatch.Account, bool) {
	a := dispatch.Account{UID: d.UID, Realm: realm, Enabled: true, URL: c.endpoint, Proxy: proxy}
	if realm == "codearts" {
		if !diskProviderText(d.CloudToken) || !diskProviderText(d.AccessKey) || !diskProviderText(d.SecretKey) {
			return a, false
		}
		// The transport signs each request after serializing its body.
		a.Signing = map[string]string{"access_key_id": d.AccessKey, "secret_access_key": d.SecretKey, "security_token": d.CloudToken}
		a.Headers = map[string]string{"Content-Type": "application/json", "Accept": "text/event-stream",
			"x-auth-token": d.CloudToken, "X-Language": "zh-cn", "app-id": "CodeAgent3.0", "is_confidential": "false"}
	} else {
		token := strings.TrimPrefix(d.RaccoonToken, "Bearer ")
		if !diskProviderText(token) || len(token) > 8192 || strings.Contains(token, " ") {
			return a, false
		}
		a.Headers = map[string]string{"Authorization": "Bearer " + token, "Accept": "application/json", "Cache-Control": "no-cache",
			"x-client-name": "@raccoon/office-desktop", "x-client-platform": "desktop-windows-x64",
			"x-client-version": c.version, "x-client-channel": "official"}
		// raccoonUserAgent() still overrides management calls (catalog, credits).
		// The chat path replaces it with the Python SDK identity (see
		// raccoonRequestHeaders) and drops the control-plane device id.
		a.Headers["User-Agent"] = raccoonUserAgent()
		a.HourlyLimit = c.hourlyLimit
	}
	return a, true
}

func diskThirdPartyRows(dir, realm string, cfg diskFields, slots map[string]string, p *deepPolicy, now int64) ([]dispatch.Account, error) {
	c, err := diskThirdPartySettings(realm, cfg)
	if err != nil {
		return nil, err
	}
	if !localDirectory(dir) {
		return nil, nil
	}
	state := readProviderState(dir)
	if state.entries == nil {
		return nil, nil
	}
	unavailable, ok := diskProviderDenials(state, c.ttl, now)
	if !ok {
		return nil, nil
	}
	docs := readCredentials(dir, realm)
	catalog := readProviderCatalogModels(dir)
	var rows []dispatch.Account
	for _, id := range diskProviderIDs(docs) {
		d := docs[id]
		raw, valid := localRead(d.file.path)
		var info struct {
			Slot               string `json:"proxy_slot"`
			Disabled           bool
			Manual             bool     `json:"manual_disabled"`
			Relogin            bool     `json:"needs_relogin"`
			DisabledModels     []string `json:"disabled_models"`
			Priority           int
			CreditExpire       int64   `json:"credit_expire"`
			CreditExpirePoints float64 `json:"credit_expire_points"`
		}
		if !valid || sha256.Sum256(raw) != d.file.sum || json.Unmarshal(raw, &info) != nil || info.Disabled || info.Manual || info.Relogin {
			continue
		}
		if info.Slot != "" {
			if d.ProxySlot != "" && d.ProxySlot != info.Slot {
				continue
			}
			d.ProxySlot = info.Slot
		}
		proxy, ok := diskProviderProxy(d, slots)
		if !ok {
			continue
		}
		a, ok := c.account(d, realm, proxy)
		if !ok {
			continue
		}
		stamp, ok := d.bind(localSource(p, a), a, p, now)
		if !ok || stamp.until <= now+10 || !state.apply(&stamp, id, now) {
			continue
		}
		a.Weight = max(1, min(100, stamp.weight))
		a.Priority = info.Priority
		a.Expires = stamp.until
		a.MaxConcurrent = c.maxConcurrent
		if realm == "raccoon" && info.CreditExpire > now && info.CreditExpirePoints > 0 {
			a.Schedule.SoonestUntil = info.CreditExpire
		}
		for _, mid := range info.DisabledModels {
			stamp.denied[strings.ToLower(strings.TrimSpace(mid))] = true
		}
		for mid := range unavailable[id] {
			stamp.denied[mid] = true
		}
		discovered := catalog[id]
		if len(discovered) > 0 {
			for _, mid := range discovered {
				if !stamp.denied[strings.ToLower(mid)] {
					a.Models = append(a.Models, mid)
				}
			}
		} else if realm == "codearts" {
			for _, mid := range diskCodeArtsSeeds {
				if !stamp.denied[strings.ToLower(mid)] {
					a.Models = append(a.Models, mid)
				}
			}
		} else {
			if !stamp.denied["raccoon-8c4485"] {
				a.Models = append(a.Models, "raccoon-8c4485")
			}
			// A positive glob cannot express a denied subset. The autonomy
			// filter also discards wildcard grants when any denial is present.
			if c.hidden && len(stamp.denied) == 0 {
				a.Models = append(a.Models, "raccoon-*", "sn-?*")
			}
		}
		if len(a.Models) > 0 {
			rows = append(rows, a)
		}
	}
	return rows, nil
}
