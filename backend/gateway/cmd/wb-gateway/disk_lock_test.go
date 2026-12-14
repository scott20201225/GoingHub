package main

import (
	"bufio"
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"
)

func mustDiskGatewayLock(t *testing.T, dir string) func() {
	t.Helper()
	release, err := lockDiskGateway(dir)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(release)
	return release
}

func requireDiskGatewayBusy(t *testing.T, dir string) {
	t.Helper()
	release, err := lockDiskGateway(dir)
	if release != nil {
		release()
		t.Fatal("second lock acquired")
	}
	if !errors.Is(err, errDiskGatewayBusy) {
		t.Fatalf("expected lock contention, got %v", err)
	}
}

func TestDiskGatewayLockLifetime(t *testing.T) {
	dir := t.TempDir()
	first := mustDiskGatewayLock(t, dir)
	requireDiskGatewayBusy(t, dir)
	mustDiskGatewayLock(t, t.TempDir())
	first()
	mustDiskGatewayLock(t, dir)
	first() // stale release must not close a newly reused file descriptor
	requireDiskGatewayBusy(t, dir)
}

func TestDiskGatewayLockSidecar(t *testing.T) {
	dir := t.TempDir()
	release := mustDiskGatewayLock(t, dir)
	release()
	path := filepath.Join(dir, ".wb-gateway.lock")
	info, err := os.Stat(path)
	if err != nil || !info.Mode().IsRegular() {
		t.Fatal("lock file missing after release", err)
	}
	release = mustDiskGatewayLock(t, dir)
	release()
	again, err := os.Stat(path)
	if err != nil || !os.SameFile(info, again) {
		t.Fatal("lock file was replaced", err)
	}
	other := t.TempDir()
	if err = os.Mkdir(filepath.Join(other, ".wb-gateway.lock"), 0700); err != nil {
		t.Fatal(err)
	}
	if closeLock, err := lockDiskGateway(other); err == nil || closeLock != nil {
		t.Fatal("accepted directory as lock file")
	}
}

func TestDiskGatewayLockInvalidDir(t *testing.T) {
	dir := t.TempDir()
	ledger := filepath.Join(dir, "ledger.sqlite3")
	if err := os.WriteFile(ledger, []byte("fixture"), 0600); err != nil {
		t.Fatal(err)
	}
	for _, path := range []string{"", filepath.Join(dir, "missing"), ledger} {
		if release, err := lockDiskGateway(path); err == nil || release != nil || errors.Is(err, errDiskGatewayBusy) {
			t.Fatalf("invalid directory accepted or misclassified: %q", path)
		}
	}
}

func TestDiskGatewayLockProcess(t *testing.T) {
	if os.Getenv("WB_DISK_LOCK_TEST_CHILD") == "1" {
		release, err := lockDiskGateway(".")
		if err != nil {
			t.Fatal(err)
		}
		defer release()
		fmt.Println("locked")
		_, _ = io.Copy(io.Discard, os.Stdin)
		return
	}
	for _, exit := range []string{"normal", "kill"} {
		t.Run(exit, func(t *testing.T) {
			dir := t.TempDir()
			exe, err := os.Executable()
			if err != nil {
				t.Fatal(err)
			}
			ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
			defer cancel()
			child := exec.CommandContext(ctx, exe, "-test.run=^TestDiskGatewayLockProcess$")
			child.Dir = dir
			child.Env = append(os.Environ(), "WB_DISK_LOCK_TEST_CHILD=1")
			child.Stderr = os.Stderr
			in, err := child.StdinPipe()
			if err != nil {
				t.Fatal(err)
			}
			defer in.Close()
			out, err := child.StdoutPipe()
			if err != nil {
				t.Fatal(err)
			}
			if err = child.Start(); err != nil {
				t.Fatal(err)
			}
			defer func() {
				if child.ProcessState == nil {
					child.Process.Kill()
					child.Wait()
				}
			}()
			line, err := bufio.NewReader(out).ReadString('\n')
			if err != nil || line != "locked\n" {
				t.Fatalf("child lock failed: %q %v", line, err)
			}
			requireDiskGatewayBusy(t, dir)
			if exit == "kill" {
				if err = child.Process.Kill(); err != nil {
					t.Fatal(err)
				}
			} else if err = in.Close(); err != nil {
				t.Fatal(err)
			}
			err = child.Wait()
			if ctx.Err() != nil || (exit == "normal") != (err == nil) {
				t.Fatalf("unexpected child exit: %v %v", err, ctx.Err())
			}
			mustDiskGatewayLock(t, dir)
		})
	}
}
