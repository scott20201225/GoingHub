package main

import (
	"bytes"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"io"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

func mediaFixture(t *testing.T, handler http.HandlerFunc) (*gateway, dispatch.Account) {
	t.Helper()
	srv := httptest.NewServer(handler)
	t.Cleanup(srv.Close)
	g := &gateway{deep: &deepEngine{}, upstream: newUpstreamTransport()}
	t.Cleanup(g.upstream.CloseIdleConnections)
	return g, dispatch.Account{UID: "one", Enabled: true, URL: srv.URL + "/v2/chat/completions", Headers: map[string]string{"Authorization": "Bearer fixture"}}
}

func mediaTestCall(t *testing.T, g *gateway, a dispatch.Account, path, model string, body []byte, ct string, status int) (*httptest.ResponseRecorder, map[string]any) {
	t.Helper()
	method := "POST"
	if body == nil {
		method = "GET"
	}
	r := httptest.NewRequest(method, path, bytes.NewReader(body))
	r.Header.Set("Authorization", "Bearer synthetic-client")
	r.Header.Set("Content-Type", ct)
	w := httptest.NewRecorder()
	usage, code, err := g.deepMedia(w, r, a, model)
	if code != status || (err != nil) != (status >= 400) {
		t.Fatalf("%s: status=%d err=%v", path, code, err)
	}
	if err == nil && w.Code != code {
		t.Fatal("wrong committed status")
	}
	if err != nil && w.Body.Len() != 0 {
		t.Fatal("error written before dispatcher")
	}
	return w, usage
}

func TestDeepMediaImage(t *testing.T) {
	var calls atomic.Int32
	g, a := mediaFixture(t, func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if r.URL.Path == "/artifact" {
			if r.Header.Get("Authorization") != "" || r.URL.RawQuery != "x=%2B%2F" {
				t.Error("credential or signature mismatch")
			}
			w.Write([]byte("png"))
			return
		}
		var p map[string]any
		if json.NewDecoder(r.Body).Decode(&p) != nil || p["model"] != "hunyuan-image" || p["n"] != float64(1) || p["size"] != "1024x1024" || p["response_format"] != nil || r.Header.Get("Authorization") != "Bearer fixture" {
			t.Error("wrong image plan")
		}
		if r.URL.Path == "/v2/images/edits" && len(chatList(p["image"])) != 1 {
			t.Error("missing edit")
		}
		fmt.Fprintf(w, `{"code":0,"data":{"data":[{"url":"http://%s/artifact?x=%%2B%%2F"}],"usage":{"credit":2.25}}}`, r.Host)
	})
	w, u := mediaTestCall(t, g, a, "/v1/images/generations", "hunyuan-image", []byte(`{"prompt":"demo","response_format":"b64_json"}`), "application/json", 200)
	if u["credit"] != 2.25 || !strings.Contains(w.Body.String(), "cG5n") {
		t.Fatal(w.Body.String())
	}
	var b bytes.Buffer
	form := multipart.NewWriter(&b)
	form.WriteField("model", "hunyuan-image")
	form.WriteField("prompt", "edit")
	part, _ := form.CreateFormFile("image[]", "x.png")
	part.Write([]byte("\x89PNG\r\n\x1a\nmock"))
	form.Close()
	if name, err := deepMediaFormModel(b.Bytes(), form.FormDataContentType()); err != nil || name != "hunyuan-image" {
		t.Fatal(name, err)
	}
	mediaTestCall(t, g, a, "/images/edits", "hunyuan-image", b.Bytes(), form.FormDataContentType(), 200)
	for _, body := range []string{`{"prompt":"p","image":"http://127.0.0.1:1/test"}`, `{"prompt":"p","image":"file:///tmp/x"}`, `{"prompt":"p","n":2}`, `{"prompt":"p","size":"4096x4096"}`} {
		mediaTestCall(t, g, a, "/images/edits", "hunyuan-image", []byte(body), "application/json", 400)
	}
	mediaTestCall(t, g, a, "/images/generations", "image", []byte(`{"prompt":"test"}`), "application/json", 400)
	if calls.Load() != 3 {
		t.Fatal("unexpected image calls", calls.Load())
	}
}

func TestDeepMediaSpeech(t *testing.T) {
	g, a := mediaFixture(t, func(w http.ResponseWriter, r *http.Request) {
		var p map[string]any
		json.NewDecoder(r.Body).Decode(&p)
		speech := chatMap(p["speech"])
		if p["model"] != "hunyuan-tts-2.5" || speech["sample_rate"] != float64(24000) || r.Header.Get("Accept") != "text/event-stream" {
			t.Error("bad speech plan")
		}
		fmt.Fprintln(w, `data: {"type":"speech.audio.delta","audio":{"data":"AAE="}}`)
		if speech["input"] != "truncated" {
			fmt.Fprintln(w, `data: {"type":"speech.audio.done","data":{"audio":"AgM="}}`)
		}
	})
	w, _ := mediaTestCall(t, g, a, "/audio/speech", "tts", []byte(`{"input":"test"}`), "application/json", 200)
	b := w.Body.Bytes()
	if len(b) != 48 || string(b[:4]) != "RIFF" || binary.LittleEndian.Uint32(b[24:]) != 24000 || !bytes.Equal(b[44:], []byte{0, 1, 2, 3}) {
		t.Fatal("invalid wav")
	}
	w, _ = mediaTestCall(t, g, a, "/v1/audio/speech", "tts", []byte(`{"input":"test","response_format":"pcm"}`), "application/json", 200)
	if !bytes.Equal(w.Body.Bytes(), b[44:]) {
		t.Fatal("wrong PCM")
	}
	mediaTestCall(t, g, a, "/audio/speech", "tts", []byte(`{"input":"truncated"}`), "application/json", 502)
	mediaTestCall(t, g, a, "/audio/speech", "tts", []byte(`{"input":"bad","response_format":"mp3"}`), "application/json", 400)
}

func TestDeepMediaASR(t *testing.T) {
	g, a := mediaFixture(t, func(w http.ResponseWriter, r *http.Request) {
		mr, err := r.MultipartReader()
		if err != nil {
			t.Error(err)
			return
		}
		p, err := mr.NextPart()
		if err != nil {
			t.Error(err)
			return
		}
		b, _ := io.ReadAll(p)
		if r.URL.Path != "/agenttool/v1/asr" || p.FormName() != "audio" || string(b) != "sample" {
			t.Error("bad asr plan")
		}
		if _, err = mr.NextPart(); err != io.EOF {
			t.Error("extra form fields")
		}
		fmt.Fprint(w, `{"text":"hello"}`)
	})
	var buf bytes.Buffer
	mw := multipart.NewWriter(&buf)
	mw.WriteField("response_format", "text")
	part, _ := mw.CreateFormFile("file", "a.wav")
	part.Write([]byte("sample"))
	mw.Close()
	w, _ := mediaTestCall(t, g, a, "/audio/transcriptions", "asr", buf.Bytes(), mw.FormDataContentType(), 200)
	if w.Body.String() != "hello" {
		t.Fatal(w.Body.String())
	}
	mediaTestCall(t, g, a, "/audio/transcriptions", "asr", make([]byte, mediaASRLimit+(64<<10)+1), mw.FormDataContentType(), 413)
}

func TestDeepMediaVideo(t *testing.T) {
	var polls atomic.Int32
	g, a := mediaFixture(t, func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/console/as/support/presigned_url":
			fmt.Fprintf(w, `{"data":{"items":[{"upload_url":"http://%s/put?x=%%2F","download_url":"http://%s/get"}]}}`, r.Host, r.Host)
		case "/put":
			data, _ := io.ReadAll(r.Body)
			if r.Method != "PUT" || r.Header.Get("Authorization") != "" || r.URL.RawQuery != "x=%2F" || string(data) != "abc" {
				t.Error("bad signed upload")
			}
			w.WriteHeader(204)
		case "/v2/videos/generations":
			var p map[string]any
			json.NewDecoder(r.Body).Decode(&p)
			if p["watermark"] != false || len(chatList(p["reference_videos"])) != 1 || p["seconds"] != float64(5) {
				t.Error("bad video plan")
			}
			fmt.Fprint(w, `{"data":{"id":"upstream-task"}}`)
		case "/v2/videos/tasks":
			polls.Add(1)
			fmt.Fprintf(w, `{"data":{"status":"completed","data":[{"url":"http://%s/clip"}],"usage":{"credit":12.25}}}`, r.Host)
		case "/clip":
			if r.Header.Get("Authorization") != "" {
				t.Error("leaked auth")
			}
			fmt.Fprint(w, "clip")
		default:
			t.Error("unknown route")
			w.WriteHeader(404)
		}
	})
	w, u := mediaTestCall(t, g, a, "/v1/videos?wait=1", "vid", []byte(`{"prompt":"clip","reference_videos":["data:video/mp4;base64,YWJj"]}`), "application/json", 202)
	var job map[string]any
	json.Unmarshal(w.Body.Bytes(), &job)
	if u["credit"] != 12.25 || job["status"] != "completed" {
		t.Fatal(w.Body.String())
	}
	path := "/v1/videos/" + mediaText(job["id"])
	_, u = mediaTestCall(t, g, a, path, "vid", nil, "", 200)
	if u != nil || polls.Load() != 1 {
		t.Fatal("duplicate video settlement")
	}
	w, _ = mediaTestCall(t, g, a, path+"/content", "vid", nil, "", 200)
	if w.Body.String() != "clip" {
		t.Fatal("wrong clip")
	}
	a.UID = "other"
	mediaTestCall(t, g, a, path, "vid", nil, "", 404)
}

func TestDeepMediaRedirectNoReplay(t *testing.T) {
	var calls atomic.Int32
	g, a := mediaFixture(t, func(w http.ResponseWriter, r *http.Request) { calls.Add(1); http.Redirect(w, r, "/elsewhere", 307) })
	mediaTestCall(t, g, a, "/images/generations", "img", []byte(`{"prompt":"demo"}`), "application/json", 502)
	if calls.Load() != 1 {
		t.Fatal("paid POST repeated")
	}
}

func TestDeepMediaAsyncOwner(t *testing.T) {
	var polls atomic.Int32
	g, a := mediaFixture(t, func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/v2/videos/generations":
			fmt.Fprint(w, `{"data":{"id":"remote"}}`)
		case "/v2/videos/tasks":
			polls.Add(1)
			fmt.Fprintf(w, `{"data":{"status":"completed","data":[{"url":"http://%s/result"}],"usage":{"credit":3}}}`, r.Host)
		default:
			t.Error("unexpected request")
			w.WriteHeader(404)
		}
	})
	w, u := mediaTestCall(t, g, a, "/videos", "vid", []byte(`{"prompt":"test"}`), "application/json", 202)
	var job map[string]any
	if json.Unmarshal(w.Body.Bytes(), &job) != nil || job["status"] != "in_progress" || u != nil || polls.Load() != 0 {
		t.Fatal(w.Body.String())
	}
	path := "/videos/" + mediaText(job["id"])
	req := httptest.NewRequest("GET", path, nil)
	req.Header.Set("Authorization", "Bearer wrong")
	if uid, _, _ := deepMediaVideoTarget(g.deep, req); uid != "" {
		t.Fatal("wrong owner")
	}
	req.Header.Set("Authorization", "Bearer synthetic-client")
	if uid, model, realm := deepMediaVideoTarget(g.deep, req); uid != a.UID || model != "vid" || realm != a.Realm {
		t.Fatal("wrong video target")
	}
	// GET without X-Realm header must still resolve the job's realm even when policy default differs.
	noRealmPol := mediaTestPolicy(t)
	noRealmPol.Default = "cn"
	g.deep.policy.Store(noRealmPol)
	mediaTestCall(t, g, a, path+"/content", "vid", nil, "", 409)
	_, u = mediaTestCall(t, g, a, path, "vid", nil, "", 200)
	if u["credit"] != float64(3) || polls.Load() != 1 {
		t.Fatal("missing settlement")
	}
}
