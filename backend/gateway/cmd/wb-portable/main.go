// Windows portable front door. Keep the original release below internal/
// so in-app updates can replace it without touching the launcher or data.
package main

import (
	"errors"
	"fmt"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
)

var locations = []struct{ key, dir string }{
	{"ACCOUNTS_DIR", "accounts"},
	{"WB_PROXY_USAGE_DIR", "usage"},
	{"WB_SUBBRIDGE_DATA_DIR", "subbridge-data"},
	{"WB_MEDIA_DIR", "media"},
	{"WB_PROXY_CATALOG_DIR", "catalog"},
}

// Select one complete layout. Never combine an old account pool with a
// different ledger or silently treat inaccessible data as a fresh install.
func dataRoot(root string) (string, error) {
	preferred := filepath.Join(root, "data")
	chosen := ""
	for _, base := range []string{preferred, root, filepath.Join(root, "internal", "wb-proxy")} {
		for _, loc := range locations {
			path := filepath.Join(base, loc.dir)
			info, err := os.Stat(path)
			if errors.Is(err, os.ErrNotExist) {
				continue
			}
			if err != nil {
				return "", err
			}
			if !info.IsDir() {
				return "", fmt.Errorf("不是数据目录 / expected directory: %s", path)
			}
			if chosen != "" && chosen != base {
				return "", fmt.Errorf("发现多套数据，请备份后仅保留一套 / conflicting data locations: %s, %s", chosen, base)
			}
			chosen = base
			break
		}
	}
	if chosen != "" {
		return chosen, nil
	}
	return preferred, nil
}

func run(args []string) error {
	exe, err := os.Executable()
	if err != nil {
		return err
	}
	root := filepath.Dir(exe)
	app := filepath.Join(root, "internal", "wb-proxy")
	python := filepath.Join(app, "python", "python.exe")
	entry := filepath.Join(app, "wb_upgrade.py")
	for _, p := range []string{python, entry} {
		if info, err := os.Stat(p); err != nil || !info.Mode().IsRegular() {
			return fmt.Errorf("请完整解压安装包 / missing program file: %s", p)
		}
	}
	base, err := dataRoot(root)
	if err != nil {
		return err
	}
	for _, loc := range locations {
		path := os.Getenv(loc.key)
		if path == "" {
			path = filepath.Join(base, loc.dir)
		}
		path, err = filepath.Abs(path)
		if err != nil {
			return err
		}
		if err = os.Setenv(loc.key, path); err != nil {
			return err
		}
	}
	cmd := exec.Command(python, append([]string{"-X", "utf8", "-u", entry}, args...)...)
	cmd.Dir = app
	cmd.Stdin, cmd.Stdout, cmd.Stderr = os.Stdin, os.Stdout, os.Stderr
	// The child shares this console and receives Ctrl+C directly.
	interrupt := make(chan os.Signal, 1)
	signal.Notify(interrupt, os.Interrupt)
	defer signal.Stop(interrupt)
	return cmd.Run()
}

func main() {
	if err := run(os.Args[1:]); err != nil {
		fmt.Fprintln(os.Stderr, err)
		if len(os.Args) == 1 {
			fmt.Fprintln(os.Stderr, "按回车退出 / Press Enter to close")
			fmt.Scanln()
		}
		if e, ok := err.(*exec.ExitError); ok {
			os.Exit(e.ExitCode())
		}
		os.Exit(1)
	}
}
