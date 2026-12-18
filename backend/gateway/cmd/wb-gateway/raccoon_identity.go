package main

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"runtime"
	"strings"
	"sync"
	"time"
)

// The Raccoon gateway fingerprints each chat call against the official
// desktop client's full request shape (reverse engineered by aimod-cc/Agent2API
// providers/raccoon/client_identity.rs + conversation.rs, SDK 2.8.0 / Python
// 3.12.13). Three groups must agree on every completion:
//   - the Python SDK (X-Stainless-*) identity, not a browser UA;
//   - the @raccoon/office-desktop identity headers;
//   - per-conversation X-RACCOON-Session-ID / per-request X-RACCOON-Turn-ID.
//
// A Chrome/Electron UA plus only the four x-client-* headers is a half
// fingerprint the official client cannot produce, and the gateway answers
// 429/200109 ("非官方客户端"). The chat path deliberately omits the
// control-plane X-Client-Device-ID (it only belongs to device bind/sign-in).
const (
	raccoonSDKVersion     = "2.8.0"
	raccoonPythonVersion  = "3.12.13"
	raccoonSessionTTL     = 2 * time.Hour
	raccoonSessionCap     = 256
	raccoonDefaultOSName  = "Windows"
	raccoonDefaultOSArch  = "x64"
	raccoonDefaultOSBuild = "10.0.26100"
)

type raccoonSessionEntry struct {
	id  string
	at  time.Time
	key string
}

// Conversation ids are process-local, like the official client: one id per
// conversation (stable while the conversation is active) and a fresh turn id
// for every request. Account selection stays evenly spread across accounts;
// only the header derivation is sticky.
type raccoonSessionBook struct {
	mu      sync.Mutex
	entries map[string]raccoonSessionEntry
}

var raccoonSessions = &raccoonSessionBook{entries: map[string]raccoonSessionEntry{}}

func raccoonSessionKey(uid string, payload, body providerObject) string {
	if explicit := strings.TrimSpace(chatString(body["conversation_id"])); explicit != "" {
		return uid + "|" + explicit
	}
	// The first user message is stable across turns even after trimming and
	// protocol conversion, so the id survives gateway-side context guard.
	var first any
	for _, raw := range chatList(payload["messages"]) {
		m := chatMap(raw)
		if chatString(m["role"]) == "user" {
			first = m
			break
		}
	}
	if first == nil {
		return uid + "|default"
	}
	raw, err := json.Marshal(first)
	if err != nil {
		return uid + "|default"
	}
	return uid + "|" + string(raw)
}

func raccoonConversationID(uid string, payload, body providerObject) string {
	key := raccoonSessionKey(uid, payload, body)
	now := time.Now()
	b := raccoonSessions
	b.mu.Lock()
	defer b.mu.Unlock()
	if e, ok := b.entries[key]; ok && now.Sub(e.at) < raccoonSessionTTL {
		e.at = now
		b.entries[key] = e
		return e.id
	}
	if len(b.entries) >= raccoonSessionCap {
		var oldestKey string
		var oldest time.Time
		for k, e := range b.entries {
			if oldestKey == "" || e.at.Before(oldest) {
				oldestKey, oldest = k, e.at
			}
		}
		delete(b.entries, oldestKey)
	}
	var raw [4]byte
	rand.Read(raw[:])
	id := "sess-0-" + hex.EncodeToString(raw[:])
	b.entries[key] = raccoonSessionEntry{id: id, at: now, key: key}
	return id
}

func raccoonTurnID() string {
	var raw [16]byte
	rand.Read(raw[:])
	raw[6] = (raw[6] & 0x0f) | 0x40
	raw[8] = (raw[8] & 0x3f) | 0x80
	h := hex.EncodeToString(raw[:])
	return h[:8] + "-" + h[8:12] + "-" + h[12:16] + "-" + h[16:20] + "-" + h[20:]
}

func raccoonClientOS() (osName, arch, osVersion string) {
	osName, arch, osVersion = raccoonDefaultOSName, raccoonDefaultOSArch, raccoonDefaultOSBuild
	switch runtime.GOOS {
	case "darwin":
		osName = "MacOS"
	case "linux":
		osName = "Linux"
	}
	if runtime.GOARCH == "arm64" {
		arch = "arm64"
	}
	if runtime.GOOS == "windows" && runtime.GOARCH == "amd64" {
		// Python's platform.machine() reports AMD64 on Windows x64, and the
		// SDK encodes that as "other:amd64".
		arch = "other:amd64"
	}
	return osName, arch, osVersion
}

// raccoonRequestHeaders applies the complete desktop identity to one chat
// request. accountHeaders() supplies the static part (Authorization, client
// name/platform/version/channel); this adds the SDK and conversation groups.
func raccoonRequestHeaders(h http.Header, uid string, payload, body providerObject) {
	osName, arch, osVersion := raccoonClientOS()
	h.Set("User-Agent", "AsyncOpenAI/Python "+raccoonSDKVersion)
	h.Set("X-Stainless-Lang", "python")
	h.Set("X-Stainless-Package-Version", raccoonSDKVersion)
	h.Set("X-Stainless-OS", osName)
	h.Set("X-Stainless-Arch", arch)
	h.Set("X-Stainless-Runtime", "CPython")
	h.Set("X-Stainless-Runtime-Version", raccoonPythonVersion)
	h.Set("X-Stainless-Async", "async:asyncio")
	h.Set("X-Stainless-Retry-Count", "0")
	h.Set("X-Stainless-Read-Timeout", "600.0")
	h.Set("X-Client-OS-Version", osVersion)
	h.Set("X-RACCOON-Session-ID", raccoonConversationID(uid, payload, body))
	h.Set("X-RACCOON-Turn-ID", raccoonTurnID())
	h.Set("X-RACCOON-Call-Kind", "main")
	// The official chat path never mixes the control-plane device id into the
	// Python-agent fingerprint.
	h.Del("X-Client-Device-ID")
}
