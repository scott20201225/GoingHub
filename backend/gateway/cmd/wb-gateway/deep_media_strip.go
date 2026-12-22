package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"image"
	"image/png"
	"io"
	"math"
	"net/http"
	"os"
	"strings"
)

// Bound peak memory independently of inference slots.
var stripSlot = make(chan struct{}, 1)

func serveAuxPost(w http.ResponseWriter, r *http.Request, p *deepPolicy) {
	var cfg struct {
		Watermark struct {
			Enabled    bool
			White      float64 `json:"white_lum"`
			MinBlankPx int     `json:"min_blank_px"`
			MaxPixels  int     `json:"max_pixels"`
		}
		Web struct{ Endpoints map[string]bool } `json:"web_gateway"`
	}
	fail := func(status int, msg string) { nativeError(streamWriter{w}, "chat", status, false, msg) }
	if p.Settings != "" {
		raw, ok := localRead(p.Settings)
		digest := sha256.Sum256(raw)
		if !ok || hex.EncodeToString(digest[:]) != p.Digest || json.Unmarshal(bytes.TrimPrefix(raw, []byte{0xef, 0xbb, 0xbf}), &cfg) != nil {
			fail(503, "settings unavailable")
			return
		}
	}
	if kind, ok := strings.CutPrefix(r.URL.Path, "/v1/tools/"); ok {
		// The private Python worker accepts panel sessions only. Never impersonate
		// a dashboard user to run a tool under a different quota or account scope.
		if enabled, set := cfg.Web.Endpoints[kind]; set && !enabled {
			fail(404, "endpoint_disabled")
			return
		}
		fail(503, "web gateway unavailable in autonomous mode")
		return
	}
	if !cfg.Watermark.Enabled && os.Getenv("WB_WATERMARK_ENABLED") != "1" {
		fail(403, "watermark strip is disabled")
		return
	}
	white := cfg.Watermark.White
	if white < 200 || white > 255 {
		white = 248
	}
	select {
	case stripSlot <- struct{}{}:
		defer func() { <-stripSlot }()
	default:
		fail(503, "image processor busy")
		return
	}
	var input struct {
		Image   string
		Min     int `json:"min_blank_px"`
		Keep    int `json:"keep_blank"`
		Return  string
		Quality *int
	}
	raw, err := io.ReadAll(http.MaxBytesReader(w, r.Body, 46<<20))
	if err != nil {
		fail(413, "image payload too large")
		return
	}
	if json.Unmarshal(raw, &input) != nil || input.Quality != nil && (*input.Quality < 1 || *input.Quality > 100) {
		fail(400, "invalid image request")
		return
	}
	src := strings.TrimSpace(input.Image)
	if strings.HasPrefix(src, "data:") {
		head, data, ok := strings.Cut(src, ",")
		if !ok || !strings.HasSuffix(head, ";base64") {
			fail(400, "invalid data URL")
			return
		}
		src = data
	}
	data, err := base64.StdEncoding.DecodeString(src)
	if err != nil {
		fail(400, "expected base64 PNG")
		return
	}
	if len(data) > 32<<20 {
		fail(413, "image too large")
		return
	}
	header, err := png.DecodeConfig(bytes.NewReader(data))
	if err != nil {
		fail(400, "expected PNG")
		return
	}
	maxPixels := 20000000
	if cfg.Watermark.MaxPixels >= 1000 && cfg.Watermark.MaxPixels <= 100000000 {
		maxPixels = cfg.Watermark.MaxPixels
	}
	if header.Height <= 0 || header.Width > maxPixels/header.Height {
		fail(413, "too many pixels")
		return
	}
	img, err := png.Decode(bytes.NewReader(data))
	if err != nil {
		fail(400, "invalid PNG")
		return
	}
	crop, ok := img.(interface {
		SubImage(image.Rectangle) image.Image
	})
	if !ok {
		fail(400, "unsupported PNG")
		return
	}
	width, height := header.Width, header.Height
	boundary, lum := auxBottom(img)
	blank := height - boundary
	if input.Min <= 0 {
		if cfg.Watermark.MinBlankPx > 0 && cfg.Watermark.MinBlankPx <= 4096 {
			input.Min = cfg.Watermark.MinBlankPx
		} else {
			input.Min = 90
		}
	}
	input.Min = min(input.Min, 4096)
	out := map[string]any{"object": "image.strip", "width": width, "height": height, "boundary": boundary, "blank_px": blank, "blank_ratio": math.Round(float64(blank)*10000/float64(height)) / 10000, "blank_lum": math.Round(lum*10) / 10, "min_blank": input.Min, "white_lum": white, "out_width": width, "out_height": height, "bytes_in": len(data)}
	w.Header().Set("Content-Type", "application/json")
	if boundary == 0 || blank < input.Min || lum < white {
		status, code := 422, "no_blank_strip"
		if boundary == 0 {
			status, code = 400, "invalid_image"
		} else {
			out["safe"] = false
		}
		out["error"] = map[string]any{"code": code, "type": "invalid_request_error", "message": "no safe white strip detected"}
		w.WriteHeader(status)
		json.NewEncoder(w).Encode(out)
		return
	}
	h := min(height, boundary+min(max(input.Keep, 0), 4096))
	var buf bytes.Buffer
	if png.Encode(&buf, crop.SubImage(image.Rect(0, 0, width, h))) != nil {
		fail(500, "PNG encoding failed")
		return
	}
	out["safe"], out["format"], out["out_height"], out["bytes_out"] = true, "png", h, buf.Len()
	out["usage"] = map[string]int{"credit": 0}
	if input.Return != "meta" {
		out["data_url"] = "data:image/png;base64," + base64.StdEncoding.EncodeToString(buf.Bytes())
	}
	json.NewEncoder(w).Encode(out)
}

// Match the classic BT.601 row variance test. Only a contiguous white footer qualifies.
func auxBottom(img image.Image) (int, float64) {
	w, h := img.Bounds().Dx(), img.Bounds().Dy()
	boundary := h
	total := 0.0
	for y := h - 1; y >= 0; y-- {
		var sum, squares float64
		for x := 0; x < w; x++ {
			r, g, b, _ := img.At(x, y).RGBA()
			l := float64((77*(r>>8) + 150*(g>>8) + 29*(b>>8)) >> 8)
			sum += l
			squares += l * l
		}
		mean := sum / float64(w)
		if squares/float64(w)-mean*mean >= 4 {
			break
		}
		total += mean
		boundary = y
	}
	return boundary, total / float64(max(1, h-boundary))
}
