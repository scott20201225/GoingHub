package main

import (
	"bufio"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"time"
)

// A private, single JSON line on stdin. No control socket, delegate or
// on-disk credential export. Closing stdin drains active connections.
func standalone(ctx context.Context, input io.Reader) error {
	var b struct {
		Listen string     `json:"listen_addr"`
		Ledger string     `json:"ledger_path"`
		Policy deepPolicy `json:"policy"`
	}
	reader := bufio.NewReaderSize(input, maxFrame)
	line, err := reader.ReadSlice('\n')
	if err != nil || json.Unmarshal(line, &b) != nil || len(b.Policy.Keys) == 0 || len(b.Policy.Accounts) == 0 {
		return errors.New("invalid private bootstrap")
	}
	host, _, err := net.SplitHostPort(b.Listen)
	if err != nil || !net.ParseIP(host).IsLoopback() {
		return errors.New("standalone requires loopback")
	}
	listener, err := net.Listen("tcp", b.Listen)
	if err != nil {
		return errors.New("standalone bind failed")
	}
	defer listener.Close()
	var id [24]byte
	if _, err = rand.Read(id[:]); err != nil {
		return errors.New("random source unavailable")
	}
	epoch := hex.EncodeToString(id[:])
	g := newGateway(bootstrap{Epoch: epoch, Internal: "http://127.0.0.1:1", NativeRoutes: []string{"chat", "responses", "messages"}})
	defer g.transport.CloseIdleConnections()
	defer g.upstream.CloseIdleConnections()
	g.deep, err = openDeep(b.Ledger, epoch)
	if err != nil {
		return err
	}
	defer g.deep.store.Close()
	g.deep.standalone = true
	if !g.deep.install(&b.Policy) {
		return errors.New("invalid standalone policy")
	}
	srv := http.Server{Handler: g, ErrorLog: log.New(io.Discard, "", 0), ReadHeaderTimeout: 10 * time.Second, ReadTimeout: 2 * time.Minute, IdleTimeout: 90 * time.Second, DisableGeneralOptionsHandler: true}
	defer srv.Close()
	closed := make(chan struct{})
	go func() { reader.ReadByte(); close(closed) }()
	done := make(chan error, 1)
	go func() { done <- srv.Serve(listener) }()
	json.NewEncoder(os.Stdout).Encode(map[string]any{"ready": true, "listen_addr": listener.Addr().String()})
	select {
	case <-ctx.Done():
	case <-closed:
	case <-done:
		return errors.New("standalone listener stopped")
	}
	g.beginDrain(0)
	drain, cancel := context.WithTimeout(context.Background(), g.grace)
	defer cancel()
	return srv.Shutdown(drain)
}
