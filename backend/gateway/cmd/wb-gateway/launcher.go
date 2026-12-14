package main

import "os"

type pythonSwitch struct{ args []string }

func (*pythonSwitch) Error() string { return "restarting through upgrade launcher" }

func replaceLauncher(args []string) error {
	// The persisted engine choice is read by the launcher, not inherited from Go.
	os.Unsetenv("WB_GATEWAY_ENGINE")
	return execLauncher(args)
}
