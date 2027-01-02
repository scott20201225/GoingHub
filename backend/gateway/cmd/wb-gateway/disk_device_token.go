package main

import (
	"bytes"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
	"unicode/utf8"
)

const (
	diskDeviceTokenTTL          = 5 * time.Second
	diskDeviceTokenMaxBytes     = 131072
	diskDeviceTokenPushFile     = ".wb-device-tokens.state"
	diskDeviceTokenPushMaxBytes = 32 << 20

	linuxClientVersionCN     = "5.11.8"
	linuxCLIVersionCN        = "2.176.0"
	linuxSDKVersionCN        = "6.25.0"
	linuxDeviceTokenError    = "Turing SDK is only supported on desktop macOS and Windows (curre"
	legacy279ClientVersionCN = "5.11.3"
	legacy279CLIVersionCN       = "2.176.0"
	legacy279CLIIdentityVersion = "2.168.2"
	legacy279SDKVersionCN       = "6.25.0"
)

type diskUpstreamDeviceConfig struct {
	DeviceToken       string `json:"device_token"`
	DeviceTokenFile   string `json:"device_token_file"`
	DeviceTokenIntl   bool   `json:"device_token_intl"`
	DeviceTokenStrict bool   `json:"device_token_strict"`
	ClientPlatform    string `json:"client_platform"`
}

func newUUIDv7String() string {
	var b [16]byte
	ms := uint64(time.Now().UnixMilli())
	b[0] = byte(ms >> 40)
	b[1] = byte(ms >> 32)
	b[2] = byte(ms >> 24)
	b[3] = byte(ms >> 16)
	b[4] = byte(ms >> 8)
	b[5] = byte(ms)
	_, _ = rand.Read(b[6:])
	b[6] = (b[6] & 0x0f) | 0x70
	b[8] = (b[8] & 0x3f) | 0x80
	hx := hex.EncodeToString(b[:])
	return hx[0:8] + "-" + hx[8:12] + "-" + hx[12:16] + "-" + hx[16:20] + "-" + hx[20:32]
}

var acpConnectionID = sync.OnceValue(newUUIDv7String)

func normalizeClientPlatform(raw string) string {
	val := strings.ToLower(strings.TrimSpace(raw))
	if env := strings.ToLower(strings.TrimSpace(os.Getenv("WB_CN_CLIENT_PLATFORM"))); env != "" {
		val = env
	}
	switch val {
	case "linux":
		return "linux"
	case "legacy_279", "legacy", "v2.7.9", "2.7.9", "5.11.3":
		return "legacy_279"
	default:
		return ""
	}
}

func diskLinuxCNClient(cfg diskUpstreamDeviceConfig, realm, profile string) bool {
	if realm != "cn" {
		return false
	}
	switch strings.ToLower(strings.TrimSpace(profile)) {
	case "cli", "vscode":
		return false
	}
	return normalizeClientPlatform(cfg.ClientPlatform) == "linux"
}

func diskLegacy279CNClient(cfg diskUpstreamDeviceConfig, realm, profile string) bool {
	if realm != "cn" {
		return false
	}
	if strings.EqualFold(strings.TrimSpace(profile), "vscode") {
		return false
	}
	return normalizeClientPlatform(cfg.ClientPlatform) == "legacy_279"
}

type diskDeviceTokenCacheEntry struct {
	token string
	at    time.Time
}

type diskPushedTokenEntry struct {
	Token     string  `json:"token"`
	UpdatedAt float64 `json:"updated_at"`
	ExpiresAt float64 `json:"expires_at"`
}

type diskPushedState struct {
	Global   *diskPushedTokenEntry           `json:"global"`
	Accounts map[string]diskPushedTokenEntry `json:"accounts"`
}

type diskPushedStateCacheEntry struct {
	state diskPushedState
	at    time.Time
}

type diskUpstreamCfgCacheEntry struct {
	cfg diskUpstreamDeviceConfig
	at  time.Time
}

var (
	diskDeviceTokenMu       sync.Mutex
	diskDeviceTokenFiles    = map[string]diskDeviceTokenCacheEntry{}
	diskDeviceTokenPushes   = map[string]diskPushedStateCacheEntry{}
	diskUpstreamCfgCacheMap = map[string]diskUpstreamCfgCacheEntry{}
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

func sanitizeDiskDeviceTokenUID(uid string) string {
	uid = strings.TrimSpace(uid)
	if uid == "" || len(uid) > 128 {
		return ""
	}
	for i := 0; i < len(uid); i++ {
		c := uid[i]
		if (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '_' || c == '-' {
			continue
		}
		return ""
	}
	return uid
}

func validDiskDeviceToken(tok string) bool {
	if tok == "" || len(tok) > diskDeviceTokenMaxBytes {
		return false
	}
	for i := 0; i < len(tok); i++ {
		if tok[i] < 0x21 || tok[i] > 0x7e {
			return false
		}
	}
	return true
}

func readDiskDeviceTokenFile(path string) string {
	path = strings.TrimSpace(path)
	if path == "" {
		return ""
	}
	now := time.Now()
	diskDeviceTokenMu.Lock()
	if e, ok := diskDeviceTokenFiles[path]; ok && now.Sub(e.at) < diskDeviceTokenTTL {
		tok := e.token
		diskDeviceTokenMu.Unlock()
		return tok
	}
	diskDeviceTokenMu.Unlock()

	var tok string
	// Leave 64 bytes of slack for trailing newline/whitespace before trimming.
	if info, err := os.Stat(path); err == nil && info.Mode().IsRegular() && info.Size() <= diskDeviceTokenMaxBytes+64 {
		if raw, err := os.ReadFile(path); err == nil {
			cand := strings.TrimSpace(string(raw))
			if validDiskDeviceToken(cand) {
				tok = cand
			}
		}
	}

	diskDeviceTokenMu.Lock()
	diskDeviceTokenFiles[path] = diskDeviceTokenCacheEntry{token: tok, at: now}
	diskDeviceTokenMu.Unlock()
	return tok
}

// readDiskDeviceTokenSource resolves upstream.device_token_file as either a
// single file or a per-UID directory (<dir>/<uid>.txt -> <dir>/<uid>, missing
// returns ("", true) with strict no-fallback; empty uid checks default.txt).
func readDiskDeviceTokenSource(path, uid string) (tok string, isDir bool) {
	path = strings.TrimSpace(path)
	if path == "" {
		return "", false
	}
	info, err := os.Stat(path)
	if err != nil {
		return "", false
	}
	if !info.IsDir() {
		return readDiskDeviceTokenFile(path), false
	}
	name := "default"
	if uid != "" {
		name = sanitizeDiskDeviceTokenUID(uid)
		if name == "" {
			return "", true
		}
	}
	for _, cand := range []string{filepath.Join(path, name+".txt"), filepath.Join(path, name)} {
		if fi, err := os.Stat(cand); err == nil && fi.Mode().IsRegular() {
			return readDiskDeviceTokenFile(cand), true
		}
	}
	return "", true
}

func pruneDiskPushedState(raw diskPushedState, nowUnix float64) diskPushedState {
	var out diskPushedState
	if raw.Global != nil {
		tok := strings.TrimSpace(raw.Global.Token)
		if validDiskDeviceToken(tok) && (raw.Global.ExpiresAt <= 0 || nowUnix < raw.Global.ExpiresAt) {
			g := *raw.Global
			g.Token = tok
			out.Global = &g
		}
	}
	if len(raw.Accounts) > 0 {
		for k, v := range raw.Accounts {
			clean := sanitizeDiskDeviceTokenUID(k)
			tok := strings.TrimSpace(v.Token)
			if clean == "" || !validDiskDeviceToken(tok) {
				continue
			}
			if v.ExpiresAt > 0 && nowUnix >= v.ExpiresAt {
				continue
			}
			if out.Accounts == nil {
				out.Accounts = map[string]diskPushedTokenEntry{}
			}
			v.Token = tok
			out.Accounts[clean] = v
		}
	}
	return out
}

func readDiskPushedDeviceTokens(accountsDir string) diskPushedState {
	if accountsDir == "" {
		return diskPushedState{}
	}
	now := time.Now()
	nowUnix := float64(now.UnixNano()) / 1e9
	key := filepath.Clean(accountsDir)
	diskDeviceTokenMu.Lock()
	if e, ok := diskDeviceTokenPushes[key]; ok && now.Sub(e.at) < diskDeviceTokenTTL {
		st := e.state
		diskDeviceTokenMu.Unlock()
		return pruneDiskPushedState(st, nowUnix)
	}
	diskDeviceTokenMu.Unlock()

	var rawState diskPushedState
	pushPath := filepath.Join(accountsDir, diskDeviceTokenPushFile)
	if info, err := os.Stat(pushPath); err == nil && info.Mode().IsRegular() && info.Size() <= diskDeviceTokenPushMaxBytes {
		if raw, err := os.ReadFile(pushPath); err == nil && utf8.Valid(raw) {
			_ = json.Unmarshal(raw, &rawState)
		}
	}
	pruned := pruneDiskPushedState(rawState, nowUnix)

	diskDeviceTokenMu.Lock()
	diskDeviceTokenPushes[key] = diskPushedStateCacheEntry{state: pruned, at: now}
	diskDeviceTokenMu.Unlock()
	return pruned
}

func resetDiskDeviceTokenCache() {
	diskDeviceTokenMu.Lock()
	diskDeviceTokenFiles = map[string]diskDeviceTokenCacheEntry{}
	diskDeviceTokenPushes = map[string]diskPushedStateCacheEntry{}
	diskUpstreamCfgCacheMap = map[string]diskUpstreamCfgCacheEntry{}
	diskDeviceTokenMu.Unlock()
}

// resolveDiskDeviceToken resolves X-Device-Token with 5-layer precedence:
//  1. Per-UID pushed token (.wb-device-tokens.state)
//  2. upstream.device_token_file (directory mode: strict no-fallback for known uid;
//     empty uid checks default.txt)
//  3. Global pushed token (.wb-device-tokens.state)
//  4. Account deviceToken / legacy device_token
//  5. Global literal upstream.device_token (skipped when per-UID pushes exist without global push)
//
// Returns "" for realms where device tokens are disabled (intl by default).
func resolveDiskDeviceToken(accountsDir string, cfg diskUpstreamDeviceConfig, realm, uid, accountTok, legacyTok string) string {
	if !diskDeviceTokenAllowed(cfg, realm) {
		return ""
	}
	cleanUID := sanitizeDiskDeviceTokenUID(uid)
	pushed := readDiskPushedDeviceTokens(accountsDir)
	if cleanUID != "" {
		if e, ok := pushed.Accounts[cleanUID]; ok && e.Token != "" {
			return e.Token
		}
	}
	if strings.TrimSpace(cfg.DeviceTokenFile) != "" {
		tok, isDir := readDiskDeviceTokenSource(cfg.DeviceTokenFile, cleanUID)
		if isDir {
			if uid != "" {
				return tok
			}
			if tok != "" {
				return tok
			}
		} else if tok != "" {
			return tok
		}
	}
	if pushed.Global != nil && pushed.Global.Token != "" {
		return pushed.Global.Token
	}
	if tok := strings.TrimSpace(accountTok); validDiskDeviceToken(tok) {
		return tok
	}
	if tok := strings.TrimSpace(legacyTok); validDiskDeviceToken(tok) {
		return tok
	}
	perUIDOnly := len(pushed.Accounts) > 0 && pushed.Global == nil
	if uid != "" && perUIDOnly {
		return ""
	}
	if tok := strings.TrimSpace(cfg.DeviceToken); validDiskDeviceToken(tok) {
		return tok
	}
	return ""
}

func diskDeviceTokenGateBlock(accountsDir string, cfg diskUpstreamDeviceConfig, realm, profile, uid, acctTok, enterpriseID, authHeader string) string {
	if !cfg.DeviceTokenStrict || realm != "cn" || enterpriseID != "" {
		return ""
	}
	tok := strings.TrimPrefix(strings.TrimSpace(authHeader), "Bearer ")
	if staticKey(tok) {
		return ""
	}
	if diskLinuxCNClient(cfg, realm, profile) || diskLegacy279CNClient(cfg, realm, profile) {
		return ""
	}
	const staleLimit = 300.0
	nowUnix := float64(time.Now().UnixNano()) / 1e9
	cleanUID := sanitizeDiskDeviceTokenUID(uid)
	pushed := readDiskPushedDeviceTokens(accountsDir)
	if cleanUID != "" {
		if entry, ok := pushed.Accounts[cleanUID]; ok && entry.Token != "" {
			if entry.UpdatedAt > 0 && nowUnix-entry.UpdatedAt > staleLimit {
				return "CN pushed X-Device-Token is stale (>300s, device_token_strict=true)"
			}
			return ""
		}
	}
	if path := strings.TrimSpace(cfg.DeviceTokenFile); path != "" {
		fileTok, isDir := readDiskDeviceTokenSource(path, cleanUID)
		if isDir {
			if uid != "" {
				if fileTok != "" {
					return ""
				}
				return "CN account missing X-Device-Token (device_token_strict=true)"
			}
			if fileTok != "" {
				return ""
			}
		} else if fileTok != "" {
			return ""
		}
	}
	if pushed.Global != nil && pushed.Global.Token != "" {
		if pushed.Global.UpdatedAt > 0 && nowUnix-pushed.Global.UpdatedAt > staleLimit {
			return "CN pushed X-Device-Token is stale (>300s, device_token_strict=true)"
		}
		return ""
	}
	if validDiskDeviceToken(strings.TrimSpace(acctTok)) {
		return ""
	}
	perUIDOnly := len(pushed.Accounts) > 0 && pushed.Global == nil
	if !(uid != "" && perUIDOnly) && validDiskDeviceToken(strings.TrimSpace(cfg.DeviceToken)) {
		return ""
	}
	return "CN account missing X-Device-Token (device_token_strict=true)"
}

func readDiskUpstreamDeviceConfig(dir string) diskUpstreamDeviceConfig {
	var out diskUpstreamDeviceConfig
	if dir == "" || !filepath.IsAbs(dir) {
		return out
	}
	now := time.Now()
	key := filepath.Clean(dir)
	diskDeviceTokenMu.Lock()
	if e, ok := diskUpstreamCfgCacheMap[key]; ok && now.Sub(e.at) < diskDeviceTokenTTL {
		cfg := e.cfg
		diskDeviceTokenMu.Unlock()
		return cfg
	}
	diskDeviceTokenMu.Unlock()

	raw, ok := localRead(filepath.Join(dir, "settings.json"))
	if ok {
		raw = bytes.TrimPrefix(raw, []byte{0xef, 0xbb, 0xbf})
		if utf8.Valid(raw) && unambiguousJSON(raw) {
			var doc struct {
				Upstream diskUpstreamDeviceConfig `json:"upstream"`
			}
			if json.Unmarshal(raw, &doc) == nil {
				out = doc.Upstream
			}
		}
	}
	diskDeviceTokenMu.Lock()
	diskUpstreamCfgCacheMap[key] = diskUpstreamCfgCacheEntry{cfg: out, at: now}
	diskDeviceTokenMu.Unlock()
	return out
}
