package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"workbuddy2api-hub/wb-gateway/internal/ledger"
)

func diskMediaFixture(t *testing.T) (string, string, string) {
	t.Helper()
	root := t.TempDir()
	dir, cat, prices := filepath.Join(root, "accounts"), filepath.Join(root, "catalog"), filepath.Join(root, "media")
	for _, name := range []string{dir, cat, prices} {
		if e := os.Mkdir(name, 0700); e != nil {
			t.Fatal(e)
		}
	}
	t.Setenv("WB_CN_CHAT_UPSTREAM", "http://127.0.0.1:1")
	t.Setenv("WB_PROXY_CATALOG_DIR", cat)
	t.Setenv("WB_MEDIA_DIR", prices)
	t.Setenv("WB_POOL_SCOPE", "")
	t.Setenv("WB_POOL_SEPARATION", "0")
	saveAuthority(t, filepath.Join(cat, "product-config-cn.json"), map[string]any{"data": map[string]any{"models": []any{
		map[string]any{"id": "img", "tags": []string{"text-to-image", "image-to-image"}},
		map[string]any{"id": "img", "tags": []string{"text-to-video"}},
		map[string]any{"id": "vid", "tags": []string{"image-to-video", "text-to-video"}, "videoGeneration": map[string]any{"resolutions": []string{"720P", "1080P"}, "defaultResolution": "720P", "minSeconds": 2, "maxSeconds": 15, "defaultSeconds": 5, "audioMode": "always-on"}},
		map[string]any{"id": "*", "tags": []string{"text-to-image"}},
		map[string]any{"id": "tts", "tags": []string{"text-to-image"}},
		map[string]any{"id": "chat", "tags": []string{"craft"}},
	}}})
	return dir, cat, prices
}
func mediaDiskLoad(t *testing.T, dir, settings string) *deepPolicy {
	t.Helper()
	var obj map[string]any
	if err := json.Unmarshal([]byte(settings), &obj); err != nil {
		t.Fatal(err)
	}
	obj["api_keys"] = []any{map[string]any{"id": "k", "key": "synthetic-client", "enabled": true, "realm": "cn"}}
	saveAuthority(t, filepath.Join(dir, "settings.json"), obj)
	p, e := readDiskPolicy(dir)
	if e != nil {
		t.Fatal(e)
	}
	return p
}

func TestDiskMediaScopeAndAuth(t *testing.T) {
	dir, _, _ := diskMediaFixture(t)
	t.Setenv("WB_POOL_SEPARATION", "1")
	diskFixtureAccount(t, dir, "text", map[string]any{"disabledModels": []string{"tts-1", "hunyuan-asr"}})
	diskFixtureAccount(t, dir, "visual", map[string]any{"poolScope": "media", "proxySlot": "s", "disabledModels": []string{"video"}})
	diskFixtureAccount(t, dir, "missing", map[string]any{"poolScope": "media", "proxySlot": "missing"})
	diskFixtureAccount(t, dir, "blocked", map[string]any{"poolScope": "media", "accountBanned": true})
	diskFixtureAccount(t, dir, "expired", map[string]any{"poolScope": "media", "expiresAt": time.Now().Unix() - 5})
	settings := `{"pool_separation_enabled":true,"tts_enabled":true,"asr_enabled":true,"proxy_slots":[{"id":"s","url":"socks5h://127.0.0.1:1080"}]}`
	p := mediaDiskLoad(t, dir, settings)
	if len(p.Accounts) != 2 || !p.Features["tts"] || p.Features["asr"] || !p.Features["image"] || !p.Features["video"] {
		t.Fatal("scope or authentication")
	}
	text, visual := p.RouteModels["text"], p.RouteModels["visual"]
	if !slices.Equal(text["tts"], []string{"hunyuan-tts-2.5", "tts"}) || len(text["chat"]) == 0 || len(text["image"]) != 0 || len(visual["chat"]) != 0 || len(visual["tts"]) != 0 {
		t.Fatal("route isolation")
	}
	if !slices.Equal(visual["image"], []string{"img", "image"}) || !slices.Equal(visual["video"], []string{"vid"}) {
		t.Fatal("catalog filtering")
	}
	h := p.Headers["visual"]
	if h["Authorization"] != "Bearer mock-at-visual" || h["X-No-Enterprise-Id"] != "1" || h["Origin"] != "" || h["Referer"] != "" || len(p.Headers["text"]) != 0 {
		t.Fatal("private media headers")
	}
	if p.Accounts[1].Proxy != "socks5h://127.0.0.1:1080" || len(p.local.filter(p, p.Config).Accounts) != 2 {
		t.Fatal("proxy or local revalidation")
	}
	t.Setenv("WB_POOL_SCOPE", "text")
	p = mediaDiskLoad(t, dir, settings)
	if p.Features["image"] || p.Features["video"] || !p.Features["tts"] || len(p.Accounts) != 1 {
		t.Fatal("text boundary")
	}
	t.Setenv("WB_POOL_SCOPE", "media")
	p = mediaDiskLoad(t, dir, settings)
	if len(p.Accounts) != 1 || p.Features["tts"] || p.Accounts[0].UID != "visual" {
		t.Fatal("media boundary")
	}
}

func TestDiskMediaRatesAndBudget(t *testing.T) {
	dir, _, prices := diskMediaFixture(t)
	diskFixtureAccount(t, dir, "a", map[string]any{"credits": map[string]any{"remain": 100, "updated_at": 3}})
	saveAuthority(t, filepath.Join(prices, "image-prices.json"), map[string]any{"img": 7.5})
	saveAuthority(t, filepath.Join(prices, "video-prices.json"), map[string]any{"vid|720P|mute": 5, "vid|720P": 6, "vid|720P|refmute": 10, "vid|720P|ref": 11, "vid|1080P": 12})
	settings := `{"limits":{"reserve_credits":{"cn":85}},"media":{"daily_credits_per_key":30,"video_concurrency":2,"video_max_seconds":7,"image_max_per_minute":4}}`
	p := mediaDiskLoad(t, dir, settings)
	m := p.MediaBudgets["a"]
	image, video := m["img"], m["vid"]
	if image.Available == nil || *image.Available != 15 || image.Image != 7.5 || image.PerMinute != 4 || image.Daily != 30 || image.Revision == "" || image.Revision != video.Revision {
		t.Fatal("budget mismatch")
	}
	if video.Rates["720P"] != [4]float64{5, 6, 10, 11} || video.Rates[""] != [4]float64{5, 12, 10, 11} || video.MaxDuration != 7 || video.Concurrency != 2 {
		t.Fatal("video tiers")
	}
	_, audio, res, cost, err := video.videoCost(map[string]any{"seconds": 2}, 2, false, "")
	if err != nil || !audio || res != "720P" || cost != 12 {
		t.Fatal("video generation")
	}
	if _, _, _, _, err = video.videoCost(map[string]any{"seconds": 8}, 8, false, ""); err == nil {
		t.Fatal("max duration")
	}
	p = mediaDiskLoad(t, dir, `{"reserve_credits":92}`)
	if !p.Features["image"] || p.Features["video"] || p.MediaBudgets["a"]["img"].Revision != image.Revision {
		t.Fatal("price floor or revision")
	}
	p = mediaDiskLoad(t, dir, `{"reserve_credits":93}`)
	if p.Features["image"] || p.Features["video"] || p.Features["asr"] || p.Features["tts"] {
		t.Fatal("overdraw or opt-in bypass")
	}
}

func TestDiskMediaAudioAndAllowlist(t *testing.T) {
	dir, cat, _ := diskMediaFixture(t)
	diskFixtureAccount(t, dir, "speech", map[string]any{"models": []string{"hunyuan-tts-2.5", "tts-1", "hunyuan-asr", "whisper-1"}})
	diskFixtureAccount(t, dir, "image", map[string]any{"models": []string{"img"}})
	p := mediaDiskLoad(t, dir, `{"tts_enabled":true,"asr_enabled":true}`)
	if len(p.Accounts) != 2 || len(p.RouteModels["speech"]["chat"]) != 0 || len(p.RouteModels["image"]["chat"]) != 0 || !slices.Equal(p.RouteModels["speech"]["asr"], []string{"hunyuan-asr", "whisper-1"}) || !slices.Equal(p.RouteModels["image"]["image"], []string{"img"}) {
		t.Fatal("media-only allowlists")
	}
	if p.MediaBudgets["image"]["img"].Image != 6 {
		t.Fatal("image fallback")
	}
	if err := os.Remove(filepath.Join(cat, "product-config-cn.json")); err != nil {
		t.Fatal(err)
	}
	p = mediaDiskLoad(t, dir, `{"asr_enabled":true}`)
	if p.Features["image"] || p.Features["video"] || p.Features["tts"] || !p.Features["asr"] || len(p.Accounts) != 1 {
		t.Fatal("missing catalog grants visual access")
	}
}

func TestDiskMediaLoopback(t *testing.T) {
	dir, _, _ := diskMediaFixture(t)
	g, srv := mediaFixture(t, func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v2/images/generations" || r.Header.Get("Authorization") != "Bearer mock-at-one" || r.Header.Get("Origin") != "" || r.Header.Get("X-No-Enterprise-Id") != "1" {
			t.Error("wrong request")
		}
		fmt.Fprint(w, `{"data":{"data":[{"b64_json":"YWJj"}],"usage":{"credit":6}}}`)
	})
	t.Setenv("WB_CN_CHAT_UPSTREAM", strings.TrimSuffix(srv.URL, "/v2/chat/completions"))
	diskFixtureAccount(t, dir, "one", map[string]any{"credits": map[string]any{"remain": 10}})
	p := mediaDiskLoad(t, dir, `{}`)
	g.deep.policy.Store(p)
	a := p.Accounts[0]
	a.Headers = p.Headers[a.UID]
	for _, want := range []int{200, 402} {
		mediaTestCall(t, g, a, "/images/generations", "img", []byte(`{"prompt":"fixture","response_format":"b64_json"}`), "application/json", want)
	}
}

func TestDiskMediaDaily(t *testing.T) {
	dir, _, _ := diskMediaFixture(t)
	diskFixtureAccount(t, dir, "a", nil)
	p := mediaDiskLoad(t, dir, `{"daily_credit_limit":10}`)
	usage := t.TempDir()
	if e := ledger.InitializeEmpty(usage); e != nil {
		t.Fatal(e)
	}
	d, e := openDeep(filepath.Join(usage, "ledger.sqlite3"), "test-media")
	if e != nil {
		t.Fatal(e)
	}
	defer d.store.Close()
	if e = d.store.Begin("row"); e != nil {
		t.Fatal(e)
	}
	if e = d.store.Commit("row", map[string]any{"at": time.Now().Unix(), "account": "a", "realm": "cn", "model": "img", "outcome": "completed", "status": 200, "key": "k", "credit": 4.0}); e != nil {
		t.Fatal(e)
	}
	call := mediaCall{g: &gateway{deep: d}, account: p.Accounts[0]}
	if call.diskMediaDaily(p, 6) != nil || call.diskMediaDaily(p, 6.1) == nil {
		t.Fatal("daily ledger and pending costs")
	}
}

func TestDiskMediaDispatcher(t *testing.T) {
	dir, _, _ := diskMediaFixture(t)
	g, srv := mediaFixture(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer mock-at-one" {
			t.Error("wrong bearer")
		}
		switch r.URL.Path {
		case "/v2/images/generations":
			if r.Header.Get("X-No-Enterprise-Id") != "1" {
				t.Error("missing media identity")
			}
			fmt.Fprint(w, `{"data":{"data":[{"b64_json":"YWJj"}],"usage":{"credit":6}}}`)
		case "/v2/videos/generations":
			fmt.Fprint(w, `{"data":{"id":"local-task"}}`)
		case "/v2/audio/speech":
			fmt.Fprintln(w, `data: {"type":"speech.audio.done","data":{"audio":"AgM="}}`)
		case "/agenttool/v1/asr":
			fmt.Fprint(w, `{"text":"ok"}`)
		default:
			t.Error("wrong target")
			w.WriteHeader(404)
		}
	})
	g.deep = mediaEngine(t, mediaDB(t), "disk-media")
	g.deep.standalone, g.deep.resident = true, true
	g.hits = map[string]map[string]uint64{"native": {}, "rejected": {}}
	t.Setenv("WB_CN_CHAT_UPSTREAM", strings.TrimSuffix(srv.URL, "/v2/chat/completions"))
	diskFixtureAccount(t, dir, "one", nil)
	p := mediaDiskLoad(t, dir, `{"tts_enabled":true,"asr_enabled":true}`)
	if !g.deep.install(p) {
		t.Fatal("install failed")
	}
	call := func(kind, path, content, body string, want int) {
		t.Helper()
		req := httptest.NewRequest("POST", "/v1/"+path, strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer synthetic-client")
		req.Header.Set("Content-Type", content)
		w := httptest.NewRecorder()
		g.deepRequest(w, req, kind)
		if w.Code != want {
			t.Fatalf("%s status %d %s", kind, w.Code, w.Body.String())
		}
	}
	call("image", "images/generations", "application/json", `{"model":"img","prompt":"test","response_format":"b64_json"}`, 200)
	call("tts", "audio/speech", "application/json", `{"model":"tts-1","input":"fixture"}`, 200)
	var buf bytes.Buffer
	form := multipart.NewWriter(&buf)
	form.WriteField("model", "whisper-1")
	part, _ := form.CreateFormFile("file", "sample.wav")
	part.Write([]byte("fixture"))
	form.Close()
	call("asr", "audio/transcriptions", form.FormDataContentType(), buf.String(), 200)
	call("video", "videos", "application/json", `{"model":"vid","prompt":"test"}`, 202)
}

func TestDiskMediaIntlDefaults(t *testing.T) {
	dir, cat, _ := diskMediaFixture(t)
	saveAuthority(t, filepath.Join(cat, "product-config-intl.json"), map[string]any{"models": []any{map[string]any{"id": "intl-image", "tags": []string{"text-to-image"}}, map[string]any{"id": "intl-video", "tags": []string{"text-to-video"}}}})
	diskFixtureAccount(t, dir, "intl", map[string]any{"realm": "intl", "enterpriseId": "team", "deviceToken": "not-intl", "credits": nil})
	p := mediaDiskLoad(t, dir, `{}`)
	h := p.Headers["intl"]
	v := p.MediaBudgets["intl"]["intl-video"]
	if v.Available != nil || v.Rates[""] != [4]float64{26, 26, 26, 26} || v.Concurrency != 3 || v.PerMinute != 6 || v.MaxDuration != 15 || h["X-Tenant-Id"] != "team" || h["X-Device-Token"] != "" || h["X-No-Enterprise-Id"] != "" || slices.Contains(p.Accounts[0].Models, "img") {
		t.Fatal("realm mix or wrong default budget")
	}
	diskFixtureAccount(t, dir, "intl", map[string]any{"realm": "intl", "dailyCreditsToday": 45})
	p = mediaDiskLoad(t, dir, `{"limits":{"daily_credit_limit":{"global":100,"intl":51}}}`)
	val := p.MediaBudgets["intl"]["intl-image"].Available
	if val == nil || *val != 6 || p.Features["video"] {
		t.Fatal("daily remaining credit")
	}
}
