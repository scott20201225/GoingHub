package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"os"
	"path/filepath"
)

// Cache only a redacted directory index. The cache may be removed or edited
// without granting access: capture rebuilds from the published policy and
// original files, and requests never read credentials from this directory.
func (s *authoritySnapshot) cacheIndex() {
	dir := filepath.Join(s.root, ".wb-gateway-cache")
	if err := os.Mkdir(dir, 0700); err != nil && !os.IsExist(err) {
		return
	}
	if !localDirectory(dir) {
		return
	}
	type entry struct {
		Source  string `json:"source_sha256"`
		Expires int64  `json:"expires"`
	}
	entries := make(map[string]entry, len(s.files))
	for id, f := range s.files {
		name := sha256.Sum256([]byte(id.realm + "\x00" + id.uid + "\x00" + id.url))
		entries[hex.EncodeToString(name[:])] = entry{hex.EncodeToString(f.file.sum[:]), f.until}
	}
	path := filepath.Join(dir, "authority-v1.json")
	data, err := json.Marshal(entries)
	if err != nil {
		return
	}
	if old, ok := localRead(path); ok && bytes.Equal(data, old) {
		return
	}
	tmp, err := os.CreateTemp(dir, ".index-*")
	if err != nil {
		return
	}
	defer os.Remove(tmp.Name())
	_, err = tmp.Write(data)
	if closeErr := tmp.Close(); err == nil && closeErr == nil {
		_ = os.Rename(tmp.Name(), path)
	}
}
