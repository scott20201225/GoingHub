package main

import (
	"os"
	"path/filepath"
	"testing"
)

func TestDataLayout(t *testing.T) {
	for _, folder := range []string{"data", ".", "internal/wb-proxy"} {
		t.Run(folder, func(t *testing.T) {
			root := t.TempDir()
			want := filepath.Join(root, "data")
			if got, err := dataRoot(root); err != nil || got != want {
				t.Fatal(got, err)
			}
			base := filepath.Join(root, folder)
			if err := os.MkdirAll(filepath.Join(base, "usage"), 0700); err != nil {
				t.Fatal(err)
			}
			if got, err := dataRoot(root); err != nil || got != base {
				t.Fatal(got, err)
			}
			other := root
			if base == root {
				other = want
			}
			if err := os.MkdirAll(filepath.Join(other, "accounts"), 0700); err != nil {
				t.Fatal(err)
			}
			if _, err := dataRoot(root); err == nil {
				t.Fatal("mixed data accepted")
			}
		})
	}
}
