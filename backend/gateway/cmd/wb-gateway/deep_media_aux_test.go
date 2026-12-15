package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/base64"
	"image"
	"image/color"
	"image/png"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

func TestM29Aux(t *testing.T) {
	t.Setenv("WB_POOL_SCOPE", "all")
	t.Setenv("WB_WATERMARK_ENABLED", "0")
	g := &gateway{deep: &deepEngine{}, panel: &managedPanel{}}
	p := &deepPolicy{Default: "cn"}
	p.Keys = []dispatch.Key{{ID: "k", Secret: "fixture", Enabled: true, Accounts: []string{"a"}, Models: []string{"v"}}}
	remain := 12.34
	a := dispatch.Account{UID: "a", Realm: "cn", Enabled: true, Models: []string{"v", "hidden"}, Guard: &dispatch.CreditGuard{Remain: &remain}}
	b := a
	b.UID = "b"
	p.Accounts = []dispatch.Account{a, b}
	p.RouteModels = map[string]map[string][]string{"a": {"video": {"v", "hidden"}}}
	p.MediaBudgets = map[string]deepMediaBudget{"a": {"v": {tags: []string{"text-to-video"}}}}
	g.deep.policy.Store(p)
	call := func(method, path, secret, body string, status int) string {
		t.Helper()
		r := httptest.NewRequest(method, path, strings.NewReader(body))
		r.Header.Set("X-Panel-Token", "untrusted")
		if secret != "" {
			r.Header.Set("Authorization", "Bearer "+secret)
		}
		w := httptest.NewRecorder()
		if !g.serveAux(w, r) || w.Code != status {
			t.Fatalf("%s: %d %s", path, w.Code, w.Body)
		}
		return w.Body.String()
	}
	for _, path := range []string{"/v1/tools/search", "/v1/tools/search_fetch", "/v1/tools/fetch", "/v1/images/strip-watermark"} {
		call("POST", path, "", "", 401)
		call("POST", path, "wrong", "", 401)
		call("GET", path, "fixture", "", 405)
	}
	call("POST", "/v1/tools/search", "fixture", "{}", 503)
	call("POST", "/v1/images/strip-watermark", "fixture", "{}", 403)
	call("GET", "/v1/media/tasks?key=wrong", "fixture", "", 401)
	call("GET", "/v1/balance-summary", "", "", 401)
	if got := call("GET", "/v1/balance-summary", "fixture", "", 200); !strings.Contains(got, `"balance":12.34`) {
		t.Fatal(got)
	}
	for _, path := range []string{"/media/models", "/v1/media/models?tag=text-to-video"} {
		if got := call("GET", path, "fixture", "", 200); !strings.Contains(got, `"id":"v"`) || strings.Contains(got, "hidden") {
			t.Fatal(got)
		}
	}
	v := &g.deep.videos
	v.byID = map[string]*mediaJob{}
	for _, id := range []string{"mine", "other", "expired", "busy"} {
		j := &mediaJob{Owner: sha256.Sum256([]byte("fixture")), UID: "a", KeyID: "k", Model: "v", ID: id, Created: time.Now(), Public: map[string]any{"status": "completed", "url": "private"}, gate: make(chan struct{}, 1)}
		if id == "other" {
			j.Owner = [32]byte{}
		}
		if id == "expired" {
			j.Created = j.Created.Add(-25 * time.Hour)
		}
		if id != "busy" {
			j.gate <- struct{}{}
		}
		v.byID[id] = j
	}
	if got := call("GET", "/v1/media/tasks", "fixture", "", 200); !strings.Contains(got, "mine") || strings.Contains(got, "private") || !strings.Contains(got, `"total":1`) {
		t.Fatal(got)
	}
	t.Setenv("WB_POOL_SCOPE", "text")
	call("GET", "/v1/media/tasks", "fixture", "", 403)
	t.Setenv("WB_WATERMARK_ENABLED", "1")
	img := image.NewGray(image.Rect(0, 0, 2, 100))
	for i := range img.Pix {
		img.Pix[i] = 255
	}
	img.SetGray(0, 0, color.Gray{Y: 0})
	var buf bytes.Buffer
	if err := png.Encode(&buf, img); err != nil {
		t.Fatal(err)
	}
	body := "{\"image\":\"" + base64.StdEncoding.EncodeToString(buf.Bytes()) + "\",\"return\":\"meta\"}"
	if got := call("POST", "/v1/images/strip-watermark", "fixture", body, 200); !strings.Contains(got, `"out_height":1`) || strings.Contains(got, "data_url") {
		t.Fatal(got)
	}
	call("POST", "/v1/images/strip-watermark", "fixture", strings.Replace(body, "{", "{\"min_blank_px\":100,", 1), 422)
	p.Keys = append(p.Keys, p.Keys[0])
	call("GET", "/v1/balance-summary", "fixture", "", 401)
	g.deep.blocked.Store(true)
	call("GET", "/v1/balance-summary", "fixture", "", 503)
	if g.serveAux(httptest.NewRecorder(), httptest.NewRequest("GET", "/v1/models", nil)) {
		t.Fatal("intercepted unrelated route")
	}
}
