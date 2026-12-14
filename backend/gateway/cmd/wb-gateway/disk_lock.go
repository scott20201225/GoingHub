package main

import (
	"errors"
	"fmt"
	"path/filepath"
	"sync"
)

var errDiskGatewayBusy = errors.New("usage directory already locked by another autonomous gateway")

// Acquire before openDeep can take over the SQLite epoch. Defer release before
// deferring store.Close, so the lock covers all writes through shutdown.
// Never unlink the sidecar: replacing its inode would allow two owners on Unix.
// A leftover file after a crash is harmless; only the kernel lock matters.
func lockDiskGateway(dir string) (release func(), err error) {
	if dir == "" {
		return nil, errors.New("missing gateway usage directory")
	}
	name, err := filepath.Abs(filepath.Join(dir, ".wb-gateway.lock"))
	if err != nil {
		return nil, err
	}
	closeLock, err := openDiskGatewayLock(name)
	if err != nil {
		return nil, fmt.Errorf("lock autonomous gateway usage directory: %w", err)
	}
	return sync.OnceFunc(closeLock), nil
}
