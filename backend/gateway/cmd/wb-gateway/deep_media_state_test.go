package main

import (
	"database/sql"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// Synthetic v1 schema matching internal/ledger's takeover tests.
const mediaSchema = `
CREATE TABLE usage_checkpoint (id INTEGER PRIMARY KEY, state TEXT);
CREATE TABLE events (
 id INTEGER PRIMARY KEY, at NUMERIC, realm TEXT, account TEXT, model TEXT,
 key TEXT, outcome TEXT, n INTEGER, prompt_tokens INTEGER, completion_tokens INTEGER,
 reasoning_tokens INTEGER, cached_tokens INTEGER, total_tokens INTEGER,
 credit REAL, raw BLOB);
CREATE INDEX event_time ON events(at);
CREATE INDEX event_credit ON events(at DESC,id ASC) WHERE credit>0 AND id>0;
CREATE TABLE account_totals (
 account TEXT, model TEXT, first_id INTEGER, n INTEGER,
 prompt_tokens INTEGER, completion_tokens INTEGER, reasoning_tokens INTEGER,
 cached_tokens INTEGER, total_tokens INTEGER, PRIMARY KEY(account,model));
CREATE TABLE metadata(id INTEGER PRIMARY KEY,state TEXT NOT NULL);
CREATE TABLE extra(id INTEGER PRIMARY KEY,name TEXT,data BLOB,stamp INTEGER);
CREATE INDEX extra_name ON extra(name,id);
CREATE INDEX event_realm ON events(realm,id);
CREATE INDEX event_account ON events(account,id);
CREATE INDEX event_model ON events(model,id);
CREATE INDEX event_key ON events(key,id);
CREATE INDEX event_outcome ON events(outcome,id);
PRAGMA application_id=0x57424C31;
PRAGMA user_version=1;
INSERT INTO metadata VALUES(1,'{"offset":0,"rows":0,"requests":0,"tokens":0,"credit":0.0,"legacy":false,"skipped":0,"generation":1152921504606846975,"archived":0,"media_imported":true,"conversion":{"phase":"complete"}}');
`

func mediaDB(t *testing.T) string {
	t.Helper()
	file := filepath.Join(t.TempDir(), "ledger.sqlite3")
	db, err := sql.Open("sqlite", file)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	if _, err = db.Exec(mediaSchema); err != nil {
		t.Fatal(err)
	}
	return file
}

func mediaEngine(t *testing.T, file, epoch string) *deepEngine {
	t.Helper()
	d, err := openDeep(file, epoch)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { d.store.Close() })
	return d
}

func mediaTestPolicy(t *testing.T) *deepPolicy {
	t.Helper()
	var p deepPolicy
	err := json.Unmarshal([]byte(`{"media_budgets":{"one":{
"vid":{"available":60,"rates":{"720p":[3,10,11,15]},"generation":{"minSeconds":2,"maxSeconds":10,"defaultSeconds":4,"resolutions":["720p"],"defaultResolution":"720p","audioMode":"always-on"}},
"img":{"available":6,"image":6}
}}}`), &p)
	if err != nil {
		t.Fatal(err)
	}
	return &p
}

func TestDeepMediaSQLiteRestart(t *testing.T) {
	var submits, polls atomic.Int32
	g, a := mediaFixture(t, func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/v2/videos/generations":
			submits.Add(1)
			var body map[string]any
			json.NewDecoder(r.Body).Decode(&body)
			extra := chatMap(body["extra_parameters"])
			if body["seconds"] != float64(4) || extra["resolution"] != "720p" || extra["enable_audio"] != true {
				t.Error("wrong catalogue defaults")
			}
			fmt.Fprint(w, `{"data":{"id":"original-task"}}`)
		case "/v2/videos/tasks":
			polls.Add(1)
			var body map[string]any
			json.NewDecoder(r.Body).Decode(&body)
			if body["task_id"] != "original-task" {
				t.Error("lost upstream task id")
			}
			fmt.Fprintf(w, `{"data":{"status":"completed","data":[{"url":"http://%s/movie?sig=abc"}],"usage":{"credit":35}}}`, r.Host)
		case "/movie":
			if r.URL.RawQuery != "sig=abc" || r.Header.Get("Authorization") != "" {
				t.Error("invalid signed download")
			}
			fmt.Fprint(w, "movie")
		default:
			t.Error("unexpected request")
			w.WriteHeader(404)
		}
	})
	file := mediaDB(t)
	g.deep = mediaEngine(t, file, "media-one")
	g.deep.policy.Store(mediaTestPolicy(t))
	body := []byte(`{"prompt":"private-prompt","enable_audio":false}`)
	w, _ := mediaTestCall(t, g, a, "/videos", "vid", body, "application/json", 202)
	var job map[string]any
	if err := json.Unmarshal(w.Body.Bytes(), &job); err != nil {
		t.Fatal(err)
	}
	id := mediaText(job["id"])
	path := "/videos/" + id
	states, err := g.deep.store.States("video")
	if err != nil || len(states) != 1 {
		t.Fatal(err, len(states))
	}
	for _, secret := range []string{"synthetic-client", "Bearer fixture", "private-prompt"} {
		if strings.Contains(string(states[id]), secret) {
			t.Fatal("sensitive request material in persisted metadata")
		}
	}
	req := httptest.NewRequest("GET", path, nil)
	req.Header.Set("Authorization", "Bearer synthetic-client")
	other := mediaEngine(t, mediaDB(t), "other-instance")
	if uid, _, _ := deepMediaVideoTarget(other, req); uid != "" {
		t.Fatal("task leaked between instances")
	}
	if err = g.deep.store.Close(); err != nil {
		t.Fatal(err)
	}
	g.deep = mediaEngine(t, file, "media-two")
	g.deep.policy.Store(mediaTestPolicy(t))
	if uid, model, _ := deepMediaVideoTarget(g.deep, req); uid != a.UID || model != "vid" {
		t.Fatal("target lost")
	}
	if submits.Load() != 1 || polls.Load() != 0 {
		t.Fatal("automatic replay on startup")
	}
	mediaTestCall(t, g, a, "/videos", "vid", body, "application/json", 402)
	_, u := mediaTestCall(t, g, a, path, "vid", nil, "", 200)
	if u["credit"] != float64(35) {
		t.Fatal("missing credit", u)
	}
	if err = g.deep.store.Close(); err != nil {
		t.Fatal(err)
	}
	g.deep = mediaEngine(t, file, "media-three")
	_, u = mediaTestCall(t, g, a, path, "vid", nil, "", 200)
	if u != nil || submits.Load() != 1 || polls.Load() != 1 {
		t.Fatal("terminal task repeated")
	}
	w, _ = mediaTestCall(t, g, a, path+"/content", "vid", nil, "", 200)
	if w.Body.String() != "movie" {
		t.Fatal("content lost")
	}
	expired := g.deep.videos.byID[id]
	expired.Created = time.Now().Add(-25 * time.Hour)
	if err = g.deep.saveVideo(expired); err != nil {
		t.Fatal(err)
	}
	if err = g.deep.store.Close(); err != nil {
		t.Fatal(err)
	}
	g.deep = mediaEngine(t, file, "media-four")
	states, err = g.deep.store.States("video")
	if err != nil || len(states) != 0 {
		t.Fatal("expired record not deleted", err)
	}
	mediaTestCall(t, g, a, path, "vid", nil, "", 404)
}

func TestDeepMediaBudget(t *testing.T) {
	var calls atomic.Int32
	g, a := mediaFixture(t, func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if r.URL.Path != "/v2/images/generations" {
			t.Error("over-budget network call")
		}
		fmt.Fprint(w, `{"data":{"data":[{"b64_json":"YWJj"}],"usage":{"credit":6}}}`)
	})
	g.deep.policy.Store(mediaTestPolicy(t))
	for _, body := range []string{
		`{"prompt":"test","seconds":7,"enable_audio":false}`,
		`{"prompt":"test","seconds":5,"reference_videos":["data:video/mp4;base64,YWJj"]}`,
	} {
		mediaTestCall(t, g, a, "/videos", "vid", []byte(body), "application/json", 402)
	}
	for _, body := range []string{`{"prompt":"x","seconds":1}`, `{"prompt":"x","seconds":11}`, `{"prompt":"x","resolution":"4k"}`} {
		mediaTestCall(t, g, a, "/videos", "vid", []byte(body), "application/json", 400)
	}
	for _, status := range []int{200, 402} {
		mediaTestCall(t, g, a, "/images/generations", "img", []byte(`{"prompt":"x"}`), "application/json", status)
	}
	if calls.Load() != 1 {
		t.Fatal("unexpected calls", calls.Load())
	}
}

func TestDeepMediaCorruptState(t *testing.T) {
	d := mediaEngine(t, mediaDB(t), "corrupt")
	if err := d.store.PutState("video", "invalid", []byte("{")); err != nil {
		t.Fatal(err)
	}
	if err := restoreDeepVideo(d); err == nil {
		t.Fatal("accepted invalid video")
	}
}

func TestDeepMediaLimits(t *testing.T) {
	var calls atomic.Int32
	g, a := mediaFixture(t, func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		switch r.URL.Path {
		case "/v2/images/generations":
			fmt.Fprint(w, `{"data":{"data":[{"b64_json":"YWJj"}],"usage":{"credit":6}}}`)
		case "/v2/videos/generations":
			fmt.Fprint(w, `{"data":{"id":"upstream"}}`)
		case "/v2/videos/tasks":
			fmt.Fprint(w, `{"data":{"status":"failed"}}`)
		default:
			t.Error("unexpected call")
		}
	})
	g.deep = mediaEngine(t, mediaDB(t), "limits")
	policy := mediaTestPolicy(t)
	if err := json.Unmarshal([]byte(`{"keys":[{"id":"key-one","enabled":true,"secret":"synthetic-client","daily_credit":5}]}`), policy); err != nil {
		t.Fatal(err)
	}
	prices := policy.MediaBudgets[a.UID]
	img := prices["img"]
	img.Available = nil
	img.PerMinute = 1
	prices["img"] = img
	vid := prices["vid"]
	vid.Available = nil
	vid.MaxDuration = 6
	vid.Concurrency = 1
	vid.Daily = 45
	prices["vid"] = vid
	g.deep.policy.Store(policy)
	body := []byte(`{"prompt":"test"}`)
	mediaTestCall(t, g, a, "/images/generations", "img", body, "application/json", 402)
	policy.Keys[0].DailyCredit = 100
	mediaTestCall(t, g, a, "/images/generations", "img", body, "application/json", 200)
	mediaTestCall(t, g, a, "/images/generations", "img", body, "application/json", 429)
	mediaTestCall(t, g, a, "/videos", "vid", []byte(`{"prompt":"test","seconds":7}`), "application/json", 400)
	mediaTestCall(t, g, a, "/videos", "vid", body, "application/json", 402)
	vid.Daily = 100
	prices["vid"] = vid
	w, _ := mediaTestCall(t, g, a, "/videos", "vid", body, "application/json", 202)
	mediaTestCall(t, g, a, "/videos", "vid", body, "application/json", 429)
	var job map[string]any
	json.Unmarshal(w.Body.Bytes(), &job)
	path := "/videos/" + mediaText(job["id"])
	w, _ = mediaTestCall(t, g, a, path, "vid", nil, "", 200)
	if !strings.Contains(w.Body.String(), "failed") {
		t.Fatal("missing failure")
	}
	mediaTestCall(t, g, a, "/videos", "vid", body, "application/json", 202)
	if calls.Load() != 4 {
		t.Fatal("limits allowed extra calls", calls.Load())
	}
}

func TestDeepMediaWriteFailure(t *testing.T) {
	var submits atomic.Int32
	g, a := mediaFixture(t, func(w http.ResponseWriter, r *http.Request) {
		submits.Add(1)
		fmt.Fprint(w, `{"data":{"id":"task"}}`)
	})
	g.deep = mediaEngine(t, mediaDB(t), "failure")
	if err := g.deep.store.Close(); err != nil {
		t.Fatal(err)
	}
	mediaTestCall(t, g, a, "/videos", "vid", []byte(`{"prompt":"test"}`), "application/json", 503)
	if !g.deep.blocked.Load() || submits.Load() != 1 {
		t.Fatal("must fail closed without replay")
	}
}

func TestDeepMediaDispatcherRestart(t *testing.T) {
	var submits, polls atomic.Int32
	g, a := mediaFixture(t, func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer media-only" {
			t.Error("incorrect media identity")
		}
		switch r.URL.Path {
		case "/v2/videos/generations":
			submits.Add(1)
			fmt.Fprint(w, `{"data":{"id":"upstream-task"}}`)
		case "/v2/videos/tasks":
			polls.Add(1)
			fmt.Fprintf(w, `{"data":{"status":"completed","data":[{"url":"http://%s/asset"}],"usage":{"credit":30}}}`, r.Host)
		default:
			t.Error("unexpected call")
			w.WriteHeader(404)
		}
	})
	g.hits = map[string]map[string]uint64{"native": {}, "rejected": {}}
	file := mediaDB(t)
	install := func(epoch string) {
		g.deep = mediaEngine(t, file, epoch)
		p := mediaTestPolicy(t)
		if err := json.Unmarshal([]byte(`{"features":{"video":true},"keys":[{"id":"key-one","enabled":true,"secret":"synthetic-client","models":["vid"]}],"route_models":{"one":{"video":["vid"]}},"media_headers":{"one":{"Authorization":"Bearer media-only"}}}`), p); err != nil {
			t.Fatal(err)
		}
		a.Realm = "cn"
		p.Accounts = append(p.Accounts, a)
		g.deep.policy.Store(p)
	}
	call := func(method, path, body string, expected int) map[string]any {
		t.Helper()
		req := httptest.NewRequest(method, path, strings.NewReader(body))
		req.RemoteAddr = "127.0.0.1:1234"
		req.Header.Set("Authorization", "Bearer synthetic-client")
		w := httptest.NewRecorder()
		g.deepRequest(w, req, "video")
		if w.Code != expected || g.deep.blocked.Load() {
			t.Fatalf("%s %d %s blocked=%t", method, w.Code, w.Body.String(), g.deep.blocked.Load())
		}
		var out map[string]any
		if err := json.Unmarshal(w.Body.Bytes(), &out); err != nil {
			t.Fatal(err)
		}
		return out
	}
	install("dispatch-one")
	body := `{"model":"vid","prompt":"test"}`
	job := call("POST", "/v1/videos", body, 202)
	path := "/v1/videos/" + mediaText(job["id"])
	if err := g.deep.store.Close(); err != nil {
		t.Fatal(err)
	}
	install("dispatch-two")
	call("GET", path, "", 200)
	if err := g.deep.store.Close(); err != nil {
		t.Fatal(err)
	}
	install("dispatch-three")
	call("GET", path, "", 200)
	call("POST", "/v1/videos", body, 402)
	_, credit, err := g.deep.store.Quota("key-one", 0)
	if err != nil || credit != 30 || submits.Load() != 1 || polls.Load() != 1 {
		t.Fatal("unexpected settlement", credit, err, submits.Load(), polls.Load())
	}
}
