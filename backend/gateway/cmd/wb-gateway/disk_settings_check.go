package main

import (
	"encoding/json"
	"errors"
	"io"
	"path/filepath"
)

type diskReadMode uint8

const diskPreflight diskReadMode = 1

// Only the closed set of stage names is exposed to the caller. Never return
// a path, a credential, a raw parsing error or the policy in CLI diagnostics.
type diskCheckFailure string

func (e diskCheckFailure) Error() string { return errDiskPolicy.Error() }
func (e diskCheckFailure) Unwrap() error { return errDiskPolicy }

func checkDiskConfig(dir string) error {
	root, err := filepath.Abs(dir)
	if err != nil || !localDirectory(root) {
		return diskCheckFailure("accounts")
	}
	if !restoreClear(root) {
		return diskCheckFailure("restore")
	}
	before, revErr := diskRevision(root)
	if _, err = readDiskPolicy(root, diskPreflight); err != nil {
		return err
	}
	if !restoreClear(root) {
		return diskCheckFailure("restore")
	}
	after, err := diskRevision(root)
	if revErr != nil || err != nil || before != after {
		return diskCheckFailure("policy")
	}
	return nil
}

func reportDiskCheck(output io.Writer, err error) error {
	result := struct {
		OK     bool   `json:"ok"`
		Reason string `json:"reason,omitempty"`
	}{OK: err == nil}
	if err != nil {
		result.Reason = "policy"
		var stage diskCheckFailure
		if errors.As(err, &stage) {
			switch stage {
			case "settings", "auth", "accounts", "providers", "media", "policy", "restore":
				result.Reason = string(stage)
			}
		}
	}
	if json.NewEncoder(output).Encode(result) != nil || err != nil {
		return errDiskPolicy
	}
	return nil
}
