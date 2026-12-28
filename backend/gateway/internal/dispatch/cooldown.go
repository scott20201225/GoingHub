package dispatch

import (
	"bytes"
	"encoding/json"
	"errors"
	"sort"
	"strings"
	"time"
	"unicode/utf8"
)

type cooldownFile struct {
	Version int             `json:"version"`
	Entries []cooldownEntry `json:"entries"`
}
type cooldownEntry struct {
	UID     string `json:"uid"`
	Model   string `json:"model"`
	UntilMS int64  `json:"until_ms"`
}

// AccountCooling reports whether the account (globally or for model) is held
// in cooldown at now. Read-only snapshot for /v1/models discovery filtering.
func (p *Pool) AccountCooling(uid, model string, now time.Time) bool {
	if p == nil {
		return false
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.holdUntil(uid, strings.ToLower(strings.TrimSpace(model))).After(now)
}

// SnapshotCooldown returns only live holds. Absolute UTC deadlines prevent a
// restart from extending a hold. No key, header, proxy or session is included.
func (p *Pool) SnapshotCooldown() []byte {
	p.mu.Lock()
	now := p.now()
	snapshot := cooldownFile{Version: 1, Entries: make([]cooldownEntry, 0, len(p.cooldown))}
	for target, until := range p.cooldown {
		if until.After(now) {
			// Round up only sub-millisecond deadlines so a restored hold
			// never releases early and repeated restores cannot extend it.
			ms := until.UnixMilli()
			if until.After(time.UnixMilli(ms)) {
				ms++
			}
			snapshot.Entries = append(snapshot.Entries, cooldownEntry{target.uid, target.model, ms})
		}
	}
	p.mu.Unlock()
	sort.Slice(snapshot.Entries, func(i, j int) bool {
		a, b := snapshot.Entries[i], snapshot.Entries[j]
		if a.UID != b.UID {
			return a.UID < b.UID
		}
		return a.Model < b.Model
	})
	data, _ := json.Marshal(snapshot)
	return data
}

// RestoreCooldown is transactional. An older snapshot must never erase or
// shorten a hold already imposed by a live upstream response.
func (p *Pool) RestoreCooldown(data []byte) error {
	invalid := errors.New("invalid dispatch cooldown snapshot")
	if !utf8.Valid(data) || !json.Valid(data) {
		return invalid
	}
	var snapshot cooldownFile
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.DisallowUnknownFields()
	if dec.Decode(&snapshot) != nil || snapshot.Version != 1 || snapshot.Entries == nil {
		return invalid
	}
	holds := make(map[scope]time.Time, len(snapshot.Entries))
	for _, item := range snapshot.Entries {
		target := scope{item.UID, item.Model}
		if strings.TrimSpace(item.UID) == "" || item.Model != strings.ToLower(strings.TrimSpace(item.Model)) ||
			item.UntilMS <= 0 || item.UntilMS > 253402300799999 {
			return invalid
		}
		if _, exists := holds[target]; exists {
			return invalid
		}
		holds[target] = time.UnixMilli(item.UntilMS)
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	now := p.now()
	for target, until := range holds {
		if until.After(now) && until.After(p.cooldown[target]) {
			p.cooldown[target] = until
		}
	}
	return nil
}
