package main

import (
	"io"
	"net"
	"net/http/httptest"
	"testing"
	"time"
)

func TestStreamWriterSSESurvivesBackpressureOverOneSecond(t *testing.T) {
	if time.Duration(sseWriteTimeout.Load()) < 30*time.Second {
		t.Fatalf("sseWriteTimeout=%v, want >= 30s", time.Duration(sseWriteTimeout.Load()))
	}
	writer, peer := net.Pipe()
	defer writer.Close()
	defer peer.Close()

	rec := httptest.NewRecorder()
	rec.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
	sw := streamWriter{stalledWriter{rec, writer}}

	payload := []byte("data: {\"delta\":\"one\"}\n\ndata: [DONE]\n\n")
	writeErr := make(chan error, 1)
	go func() {
		_, err := sw.Write(payload)
		writeErr <- err
	}()

	// Hold the peer unread longer than the old 1s SSE write deadline.
	time.Sleep(1300 * time.Millisecond)

	buf := make([]byte, len(payload))
	if _, err := io.ReadFull(peer, buf); err != nil {
		t.Fatalf("reading blocked SSE frame failed: %v", err)
	}
	if err := <-writeErr; err != nil {
		t.Fatalf("blocked SSE write failed during 1.3s backpressure: %v", err)
	}
	if string(buf) != string(payload) {
		t.Fatalf("got %q, want %q", string(buf), string(payload))
	}
}
