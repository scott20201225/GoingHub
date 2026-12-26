package main

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
	"unicode/utf8"
)

const (
	diskDeviceTokenTTL      = 60 * time.Second
	diskDeviceTokenMaxBytes = 1024
)

type diskUpstreamDeviceConfig struct {
	DeviceToken     string `json:"device_token"`
	DeviceTokenFile string `json:"device_token_file"`
	DeviceTokenIntl bool   `json:"device_token_intl"`
}

type diskDeviceTokenCacheEntry struct {
	path  string
	token string
	at    time.Time
}

var (
	diskDeviceTokenMu    sync.Mutex
	diskDeviceTokenCache diskDeviceTokenCacheEntry
)

func diskDeviceTokenAllowed(cfg diskUpstreamDeviceConfig, realm string) bool {
	switch realm {
	case "cn":
		return true
	case "intl":
		return cfg.DeviceTokenIntl
	default:
		return false
	}
}

func readDiskDeviceTokenFile(path string) string {
	path = strings.TrimSpace(path)
	if path == "" {
		return ""
	}
	now := time.Now()
	diskDeviceTokenMu.Lock()
	if diskDeviceTokenCache.path == path && now.Sub(diskDeviceTokenCache.at) < diskDeviceTokenTTL {
		tok := diskDeviceTokenCache.token
		diskDeviceTokenMu.Unlock()
		return tok
	}
	diskDeviceTokenMu.Unlock()

	var tok string
	if info, err := os.Stat(path); err == nil && info.Mode().IsRegular() && info.Size() <= diskDeviceTokenMaxBytes {
		if raw, err := os.ReadFile(path); err == nil {
			tok = strings.TrimSpace(string(raw))
		}
	}

	diskDeviceTokenMu.Lock()
	diskDeviceTokenCache = diskDeviceTokenCacheEntry{
		path:  path,
		token: tok,
		at:    now,
	}
	diskDeviceTokenMu.Unlock()
	return tok
}

func resetDiskDeviceTokenCache() {
	diskDeviceTokenMu.Lock()
	diskDeviceTokenCache = diskDeviceTokenCacheEntry{}
	diskDeviceTokenMu.Unlock()
}

// resolveDiskDeviceToken resolves X-Device-Token with precedence:
// live device_token_file > account deviceToken > legacy device_token > global literal.
// Returns "" for realms where device tokens are disabled (intl by default).
func resolveDiskDeviceToken(cfg diskUpstreamDeviceConfig, realm, accountTok, legacyTok string) string {
	if !diskDeviceTokenAllowed(cfg, realm) {
		return ""
	}
	if tok := readDiskDeviceTokenFile(cfg.DeviceTokenFile); tok != "" {
		return tok
	}
	if tok := strings.TrimSpace(accountTok); tok != "" {
		return tok
	}
	if tok := strings.TrimSpace(legacyTok); tok != "" {
		return tok
	}
	return strings.TrimSpace(cfg.DeviceToken)
}

func readDiskUpstreamDeviceConfig(dir string) diskUpstreamDeviceConfig {
	var out diskUpstreamDeviceConfig
	if dir == "" || !filepath.IsAbs(dir) {
		return out
	}
	raw, ok := localRead(filepath.Join(dir, "settings.json"))
	if !ok {
		return out
	}
	raw = bytes.TrimPrefix(raw, []byte{0xef, 0xbb, 0xbf})
	if !utf8.Valid(raw) || !unambiguousJSON(raw) {
		return out
	}
	var doc struct {
		Upstream diskUpstreamDeviceConfig `json:"upstream"`
	}
	if json.Unmarshal(raw, &doc) != nil {
		return out
	}
	return doc.Upstream
}
