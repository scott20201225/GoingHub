package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"sync/atomic"
	"time"
	"unicode/utf8"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

// One immutable directory index per installed policy. Python is the sole
// refresh writer. A replacement must match BOTH the new published headers and
// the file; never splice a new bearer into an old endpoint or signing plan.
type autonomy struct {
	dir    string
	active atomic.Pointer[authoritySnapshot]
}

type authoritySnapshot struct {
	policy                 *deepPolicy
	root, settings, digest string
	files                  map[accountSource]credentialStamp
}

type accountSource struct {
	uid, realm, url, proxy string
	auth                   [32]byte
}
type credentialStamp struct {
	file   fileStamp
	state  fileStamp
	until  int64
	weight int
	denied map[string]bool
}
type fileStamp struct {
	path string
	sum  [32]byte
}

func newAutonomy(dir string) *autonomy { return &autonomy{dir: filepath.Clean(dir)} }

func localDirectory(path string) bool {
	st, err := os.Lstat(path)
	return err == nil && st.IsDir() && st.Mode()&os.ModeSymlink == 0
}

// Always read the bytes. Size and mtime alone miss edits and atomic swaps.
func localRead(path string) ([]byte, bool) {
	st, err := os.Lstat(path)
	if err != nil || !st.Mode().IsRegular() || st.Size() > 16<<20 {
		return nil, false
	}
	f, err := os.Open(path)
	if err != nil {
		return nil, false
	}
	defer f.Close()
	opened, err := f.Stat()
	if err != nil || !os.SameFile(st, opened) {
		return nil, false
	}
	raw, err := io.ReadAll(io.LimitReader(f, (16<<20)+1))
	if err != nil || int64(len(raw)) != st.Size() {
		return nil, false
	}
	after, err := os.Lstat(path)
	return raw, err == nil && os.SameFile(opened, after) && after.ModTime() == st.ModTime()
}

func (f fileStamp) current() bool {
	if f.path == "" {
		return true
	}
	if !localDirectory(filepath.Dir(f.path)) {
		return false
	}
	if f.sum == ([32]byte{}) { // provider state was absent at installation
		_, err := os.Lstat(f.path)
		return os.IsNotExist(err)
	}
	raw, ok := localRead(f.path)
	return ok && sha256.Sum256(raw) == f.sum
}

func (s *authoritySnapshot) valid(p *deepPolicy) bool {
	if s == nil || p == nil || s.policy != p || p.Settings != s.settings || p.Digest != s.digest || !localDirectory(s.root) {
		return false
	}
	raw, ok := localRead(s.settings)
	sum := sha256.Sum256(raw)
	return ok && hex.EncodeToString(sum[:]) == s.digest
}

func (a *autonomy) capture(p *deepPolicy) {
	if p == nil || !filepath.IsAbs(a.dir) || filepath.Clean(p.Settings) != filepath.Join(a.dir, "settings.json") ||
		p.AccountsDir != "" && filepath.Clean(p.AccountsDir) != a.dir || !localDirectory(a.dir) {
		a.active.Store(nil)
		return
	}
	s := &authoritySnapshot{policy: p, root: a.dir, settings: p.Settings, digest: p.Digest, files: make(map[accountSource]credentialStamp)}
	raw, ok := localRead(p.Settings)
	sum := sha256.Sum256(raw)
	raw = bytes.TrimPrefix(raw, []byte{0xef, 0xbb, 0xbf})
	if !ok || hex.EncodeToString(sum[:]) != p.Digest || !utf8.Valid(raw) || !unambiguousJSON(raw) || !localSettings(raw, p.Keys) {
		a.active.Store(nil)
		return
	}
	indexes := make(map[string]map[string]diskCredential)
	states := make(map[string]providerState)
	now := time.Now().Unix()
	for _, account := range p.Accounts {
		if !account.Enabled {
			continue
		}
		source := localSource(p, account)
		sub := ""
		switch source.realm {
		case "codearts", "raccoon":
			sub = source.realm
		case "cn", "intl":
		default:
			continue
		}
		if _, loaded := indexes[sub]; !loaded {
			dir := filepath.Join(a.dir, sub)
			indexes[sub] = readCredentials(dir, sub)
			if sub != "" {
				states[sub] = readProviderState(dir)
			}
		}
		doc, found := indexes[sub][source.uid]
		if !found {
			continue
		}
		stamp, ok := doc.bind(source, account, p, now)
		if !ok {
			continue
		}
		if sub != "" && !states[sub].apply(&stamp, source.uid, now) {
			continue
		}
		if _, duplicate := s.files[source]; duplicate {
			a.active.Store(nil)
			return
		}
		s.files[source] = stamp
	}
	s.cacheIndex()
	a.active.Store(s)
}

func localSource(p *deepPolicy, account dispatch.Account) accountSource {
	// Rotating non-authentication headers (request IDs) must not invalidate
	// queued turns, but changed bearer or signing credentials must.
	auth := make(map[string]string)
	for name, value := range account.Headers {
		if strings.EqualFold(name, "Authorization") || strings.EqualFold(name, "X-Auth-Token") {
			auth[name] = value
		}
	}
	raw, _ := json.Marshal([]map[string]string{auth, account.Signing})
	id := accountSource{account.UID, account.Realm, account.URL, account.Proxy, sha256.Sum256(raw)}
	if id.realm == "embeddings" {
		id.realm = p.EmbeddingRealms[id.uid]
		id.uid = strings.TrimPrefix(id.uid, "embeddings:")
	}
	return id
}

func (a *autonomy) current(p *deepPolicy) bool {
	s := a.active.Load()
	if !s.valid(p) {
		return false
	}
	now := time.Now().Unix()
	for _, stamp := range s.files {
		if stamp.live(now) {
			return true
		}
	}
	// A deliberately empty policy must replace the previous policy on revoke.
	return len(p.Accounts) == 0
}

func (f credentialStamp) live(now int64) bool {
	return (f.until == 0 || f.until > now) && f.file.current() && f.state.current()
}

func (a *autonomy) filter(p *deepPolicy, cfg dispatch.Config) dispatch.Config {
	s := a.active.Load()
	if !s.valid(p) {
		return dispatch.Config{}
	}
	accounts := cfg.Accounts
	cfg.Accounts = nil
	now := time.Now().Unix()
	for _, account := range accounts {
		stamp, ok := s.files[localSource(p, account)]
		if !ok || !account.Enabled || !stamp.live(now) {
			continue
		}
		if stamp.until > 0 && (account.Expires == 0 || stamp.until < account.Expires) {
			account.Expires = stamp.until
		}
		if stamp.weight > 0 {
			account.Weight = stamp.weight
		}
		if len(stamp.denied) > 0 {
			var allowed []string
			for _, model := range account.Models {
				if !strings.ContainsAny(model, "*?[") && !stamp.denied[strings.ToLower(strings.TrimSpace(model))] {
					allowed = append(allowed, model)
				}
			}
			if len(allowed) == 0 {
				continue
			} // empty Models means unrestricted in dispatch
			account.Models = allowed
		}
		cfg.Accounts = append(cfg.Accounts, account)
	}
	cfg.Revalidate = func(account dispatch.Account) bool {
		stamp, ok := s.files[localSource(p, account)]
		return ok && s == a.active.Load() && s.valid(p) && stamp.live(time.Now().Unix())
	}
	return cfg
}

// Validate enabled secrets against settings too: a stale Python cache must
// not revive a key removed from the very file whose digest was published.
func localSettings(raw []byte, keys []dispatch.Key) bool {
	var data map[string]json.RawMessage
	if json.Unmarshal(raw, &data) != nil || data == nil {
		return false
	}
	type row struct {
		ID, Key, Realm   string
		Enabled          *bool
		Deleted          string `json:"deleted_at"`
		Models, Accounts json.RawMessage
		Limit            json.Number `json:"concurrency_limit"`
		Max              json.Number `json:"max_concurrency"`
		Tokens           json.Number `json:"daily_token_limit"`
		Credit           json.Number `json:"credit_limit"`
	}
	var rows []row
	if value, ok := data["api_keys"]; ok {
		if json.Unmarshal(value, &rows) != nil || rows == nil {
			return false
		}
	} else if string(data["api_key_set"]) == "true" {
		var key string
		if json.Unmarshal(data["api_key"], &key) != nil {
			return false
		}
		rows = []row{{ID: "legacy", Key: key}}
	}
	for _, k := range keys {
		if !k.Enabled {
			continue
		}
		if k.ID == "launcher" && len(rows) == 0 {
			continue
		}
		found := false
		for _, r := range rows {
			if strings.TrimSpace(r.Key) != k.Secret {
				continue
			}
			if found || r.Deleted != "" || r.Enabled != nil && !*r.Enabled || r.ID != "" && r.ID != k.ID || strings.ToLower(strings.TrimSpace(r.Realm)) != k.Realm {
				return false
			}
			limit := r.Limit
			if limit == "" || limit == "0" {
				limit = r.Max
			}
			if !sameRestrictions(r.Models, k.Models, true) || !sameRestrictions(r.Accounts, k.Accounts, false) ||
				!sameLimit(limit, int64(k.Limit), 1) || !sameLimit(r.Tokens, k.DailyTokens, 1000000) {
				return false
			}
			if r.Credit != "" {
				credit, err := r.Credit.Float64()
				normalized, _ := strconv.ParseFloat(strconv.FormatFloat(credit, 'f', 2, 64), 64)
				if err != nil || credit < 0 || normalized != k.DailyCredit {
					return false
				}
			}
			found = true
		}
		if !found {
			return false
		}
	}
	return true
}

// Reject duplicate field names, including aliases that encoding/json would
// fold together when decoding into a struct. Never accept a null enabled flag.
func unambiguousJSON(data []byte) bool {
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.UseNumber()
	var value func(int, bool) bool
	value = func(depth int, flag bool) bool {
		if depth > 128 {
			return false
		}
		token, err := dec.Token()
		if err != nil {
			return false
		}
		if flag {
			_, ok := token.(bool)
			return ok
		}
		switch token {
		case json.Delim('{'):
			seen := make(map[string]bool)
			for dec.More() {
				key, err := dec.Token()
				name, ok := key.(string)
				name = strings.ToLower(name)
				if err != nil || !ok || seen[name] {
					return false
				}
				seen[name] = true
				if !value(depth+1, name == "enabled") {
					return false
				}
			}
			_, err = dec.Token()
		case json.Delim('['):
			for dec.More() {
				if !value(depth+1, false) {
					return false
				}
			}
			_, err = dec.Token()
		}
		return err == nil
	}
	return value(0, false)
}

// Compare normalized Python allow-lists even when a stale publisher has a
// matching settings digest. Empty published lists would otherwise grant all.
func sameRestrictions(raw json.RawMessage, published []string, fold bool) bool {
	if len(raw) == 0 {
		return true
	}
	var values []string
	if raw[0] == '"' {
		var text string
		if json.Unmarshal(raw, &text) != nil {
			return false
		}
		values = strings.FieldsFunc(text, func(r rune) bool { return r == ',' || r == ';' || r == '\n' })
	} else if json.Unmarshal(raw, &values) != nil || values == nil {
		return false
	}
	seen := map[string]bool{}
	var normalized []string
	for _, v := range values {
		v = strings.TrimSpace(v)
		if fold {
			v = strings.ToLower(v)
		}
		if v != "" && !seen[v] {
			seen[v] = true
			normalized = append(normalized, v)
		}
	}
	return slices.Equal(normalized, published)
}

func sameLimit(value json.Number, published, scale int64) bool {
	if value == "" {
		return true
	}
	n, err := value.Int64()
	return err == nil && n >= 0 && published%scale == 0 && published/scale == n
}
