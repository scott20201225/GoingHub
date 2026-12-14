//go:build linux || darwin

package main

import (
	"os"
	"syscall"
)

func execLauncher(args []string) error { return syscall.Exec(args[0], args, os.Environ()) }
