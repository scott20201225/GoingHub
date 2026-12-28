package main

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"net/http"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

// The dispatcher is the only ledger writer. Poll in the requesting goroutine
// and return usage once, on the first observed terminal result.
func mediaJobFor(d *deepEngine, r *http.Request) *mediaJob {
	path := strings.TrimPrefix(r.URL.Path, "/v1")
	if !strings.HasPrefix(path, "/videos/") {
		return nil
	}
	id, _, _ := strings.Cut(strings.TrimPrefix(path, "/videos/"), "/")
	owner := sha256.Sum256([]byte(deepSecret(r)))
	if d == nil {
		return nil
	}
	mediaJobs := &d.videos
	mediaJobs.Lock()
	defer mediaJobs.Unlock()
	job := mediaJobs.byID[id]
	if job == nil || job.Owner != owner || time.Since(job.Created) >= 24*time.Hour {
		return nil
	}
	return job
}

// Resolve before admission. The same restrictions are checked again before I/O.
func deepMediaVideoTarget(d *deepEngine, r *http.Request) (uid, model, realm string) {
	if j := mediaJobFor(d, r); j != nil {
		realm = j.Realm
		if realm == "" {
			if p := d.policy.Load(); p != nil {
				for _, a := range p.Accounts {
					if a.UID == j.UID && a.Realm != "" && a.Realm != "embeddings" {
						realm = a.Realm
						break
					}
				}
			}
		}
		return j.UID, j.Model, realm
	}
	return "", "", ""
}

func (m mediaCall) videoStatus(r *http.Request, path string) (mediaResult, error) {
	job := mediaJobFor(m.g.deep, r)
	if job == nil || job.UID != m.account.UID || job.Origin != m.origin {
		return mediaResult{}, mediaFail(404, "video task not found")
	}
	suffix := strings.TrimPrefix(path, "videos/"+job.ID)
	if suffix == "/cancel" && r.Method == "POST" || suffix == "" && r.Method == "DELETE" {
		return mediaResult{}, mediaFail(409, "submitted video cannot be cancelled")
	}
	if r.Method != "GET" || (suffix != "" && suffix != "/content") {
		return mediaResult{}, mediaFail(404, "unknown video path")
	}
	select {
	case <-m.ctx.Done():
		return mediaResult{}, m.ctx.Err()
	case <-job.gate:
	}
	defer func() { job.gate <- struct{}{} }()
	if time.Since(job.Created) >= 24*time.Hour {
		return mediaResult{}, mediaFail(404, "video task expired")
	}
	if suffix == "/content" {
		if job.Link == "" {
			return mediaResult{}, mediaFail(409, "video not available")
		}
		data, err := m.asset(job.Link, false, nil, 128<<20)
		if err != nil {
			return mediaResult{}, err
		}
		return mediaResult{200, "video/mp4", data, nil}, nil
	}
	if job.Public["status"] != "in_progress" {
		return mediaJSONResult(200, job.Public, nil)
	}
	return m.pollVideo(job, 200, false)
}

func (m mediaCall) pollVideo(job *mediaJob, status int, wait bool) (mediaResult, error) {
	ctx, cancel := context.WithTimeout(m.ctx, 600*time.Second)
	defer cancel()
	m.ctx = ctx
	for {
		data, err := m.post("/v2/videos/tasks", map[string]any{"task_id": job.Remote}, 60*time.Second)
		if err != nil {
			// Submission already succeeded. Never hide its ID on a poll failure.
			if status == 202 {
				return mediaJSONResult(status, job.Public, nil)
			}
			return mediaResult{}, err
		}
		state := strings.ToLower(mediaText(data["status"]))
		if state == "failed" {
			job.Public["status"] = "failed"
			job.Public["error"] = map[string]any{"code": "upstream_error", "message": "video generation failed"}
		} else if state == "completed" {
			for _, item := range chatList(data["data"]) {
				link := mediaText(chatMap(item)["url"])
				if _, err := mediaURL(link); err == nil && len(link) <= 16384 {
					job.Link = link
					job.Public["status"] = "completed"
					job.Public["url"] = "/v1/videos/" + job.ID + "/content"
					break
				}
			}
		}
		if job.Public["status"] != "in_progress" {
			job.Public["completed_at"] = time.Now().Unix()
			usage := chatMap(data["usage"])
			if c, ok := usage["credit"]; ok {
				job.Public["credit"] = c
			}
			// Publish usage only once its terminal marker is durable. If storage
			// failed, a fresh engine can still poll the pending task.
			if err := m.g.deep.saveVideo(job); err != nil {
				return mediaResult{}, err
			}
			// With wait=true the submission lease itself settles the debit.
			debit := 0.0
			if status != 202 {
				debit = mediaCredit(usage["credit"])
			}
			m.g.deep.pool.FinishVideo(m.account, job.ID, debit)
			m.finishBudget(job.KeyID, job.Estimate, usage, true)
			return mediaJSONResult(status, job.Public, usage)
		}
		if !wait {
			return mediaJSONResult(status, job.Public, nil)
		}
		select {
		case <-ctx.Done():
			return mediaJSONResult(status, job.Public, nil)
		case <-time.After(5 * time.Second):
		}
	}
}

type mediaUpload struct {
	data  []byte
	mime  string
	entry map[string]string
	field string
}

func (m mediaCall) videoReferences(p, body map[string]any) error {
	image := mediaText(p["image"])
	if image == "" {
		image = mediaText(p["input_reference"])
	}
	var uploads []mediaUpload
	total := 0
	for _, kind := range []string{"image", "video", "audio"} {
		key := "reference_" + kind + "s"
		values, err := mediaValues(p[key])
		if err != nil {
			return err
		}
		if len(values) == 0 {
			continue
		}
		if kind == "image" && image != "" {
			return mediaFail(400, "first frame conflicts with reference images")
		}
		entries := make([]map[string]string, 0, len(values))
		for _, v := range values {
			field := kind + "_url"
			entry := map[string]string{}
			switch {
			case kind == "image":
				value, err := m.inputImage(v)
				if err != nil {
					return err
				}
				total += len(value)
				if total > mediaBodyLimit {
					return mediaFail(413, "oversized video references")
				}
				entry[field] = value
			case strings.HasPrefix(v, "data:"):
				data, mime, err := mediaDecodeData(v, kind)
				if err != nil {
					return err
				}
				uploads = append(uploads, mediaUpload{data, mime, entry, field})
			default:
				u, err := mediaURL(v)
				if err != nil {
					return err
				}
				if _, err = mediaResolve(m.ctx, u); err != nil {
					return err
				}
				entry[field] = v
			}
			entries = append(entries, entry)
		}
		body[key] = entries
	}
	if image != "" {
		value, err := m.inputImage(image)
		if err != nil {
			return err
		}
		body["image_url"] = value
	}
	if last := mediaText(p["last_image"]); last != "" {
		if image == "" {
			return mediaFail(400, "first frame required")
		}
		value, err := m.inputImage(last)
		if err != nil {
			return err
		}
		body["last_image_url"] = value
	}
	for _, upload := range uploads {
		link, err := m.upload(upload.data, upload.mime)
		if err != nil {
			return err
		}
		upload.entry[upload.field] = link
	}
	return nil
}

func (m mediaCall) video(model string, p map[string]any, r *http.Request) (mediaResult, error) {
	prompt, negative := mediaText(p["prompt"]), mediaText(p["negative_prompt"])
	if prompt == "" || utf8.RuneCountInString(prompt) > 2500 || utf8.RuneCountInString(negative) > 2500 {
		return mediaResult{}, mediaFail(400, "invalid video prompt")
	}
	seconds := 5
	if v := p["seconds"]; v != nil {
		n, err := strconv.Atoi(fmt.Sprint(v))
		if err != nil || n < 1 {
			return mediaResult{}, mediaFail(400, "invalid video seconds")
		}
		seconds = n
	}
	audio, ok := p["enable_audio"].(bool)
	if !ok {
		audio = true
	}
	price, err := m.price(model)
	if err != nil {
		return mediaResult{}, err
	}
	seconds, audio, resolution, cost, err := price.videoCost(p, seconds, audio, mediaText(p["resolution"]))
	if err != nil {
		return mediaResult{}, err
	}
	ratio := mediaText(p["aspect_ratio"])
	if size := mediaText(p["size"]); size != "" && ratio == "" {
		w, h, err := mediaDimensions(size)
		if err != nil {
			return mediaResult{}, err
		}
		if w == h {
			ratio = "1:1"
		} else if w < h {
			ratio = "9:16"
		}
	}
	if ratio != "1:1" && ratio != "9:16" {
		ratio = "16:9"
	}
	extra := map[string]any{"resolution": nil, "enable_audio": audio}
	if resolution != "" {
		extra["resolution"] = resolution
	}
	watermark, _ := p["watermark"].(bool)
	body := map[string]any{"prompt": prompt, "model": model, "seconds": seconds, "negative_prompt": negative,
		"watermark": watermark, "extra_parameters": extra}
	key, err := m.reserveBudget(r, price, cost, true)
	if err != nil {
		return mediaResult{}, err
	}
	submitted := false
	defer func() {
		if !submitted {
			m.finishBudget(key, cost, nil, true)
		}
	}()
	if err := m.videoReferences(p, body); err != nil {
		return mediaResult{}, err
	}
	if body["image_url"] == nil && body["reference_images"] == nil {
		extra["aspect_ratio"] = ratio
	}
	var nonce [16]byte
	if _, err := rand.Read(nonce[:]); err != nil {
		return mediaResult{}, err
	}
	job := &mediaJob{KeyID: key, Estimate: cost, Owner: sha256.Sum256([]byte(deepSecret(r))), UID: m.account.UID, Model: model, Realm: m.account.Realm, Origin: m.origin,
		ID: "video_" + hex.EncodeToString(nonce[:]), Created: time.Now(), gate: make(chan struct{}, 1)}
	if price != nil {
		job.Revision = price.Revision
	}
	d := m.g.deep
	if err := d.reserveVideo(job); err != nil {
		return mediaResult{}, err
	}
	defer func() { job.gate <- struct{}{} }()
	data, err := m.post("/v2/videos/generations", body, 60*time.Second)
	job.Remote = mediaText(data["id"])
	if err != nil || job.Remote == "" {
		d.dropVideo(job)
		if err == nil {
			err = mediaFail(502, "missing video task ID")
		}
		return mediaResult{}, err
	}
	submitted = true
	job.Public = map[string]any{"id": job.ID, "object": "video", "model": model, "status": "in_progress",
		"created_at": job.Created.Unix(), "seconds": strconv.Itoa(seconds)}
	if extra["resolution"] != nil {
		job.Public["resolution"] = extra["resolution"]
	}
	if err := d.saveVideo(job); err != nil {
		return mediaResult{}, err
	}
	d.pool.TrackVideo(job.UID, job.ID, job.Estimate, job.Created.Add(24*time.Hour))
	wait := r.URL.Query().Get("wait")
	if wait == "" {
		wait = fmt.Sprint(p["wait"])
	}
	switch strings.ToLower(wait) {
	case "1", "true", "yes":
		return m.pollVideo(job, 202, true)
	}
	return mediaJSONResult(202, job.Public, nil)
}
