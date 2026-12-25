package main

import (
	"encoding/hex"
	"encoding/json"
	"errors"
	"strings"
	"sync"
	"time"
	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

// Only task metadata is durable. Never serialize the request, bearer, account
// headers, proxy or upload contents. Link can contain a private signed URL.
type mediaJob struct {
	Owner                          [32]byte
	KeyID                          string
	UID, Model, Realm, Origin, ID, Remote string
	Created                        time.Time
	Public                         map[string]any
	Link                           string
	Estimate                       float64
	Revision                       string
	gate                           chan struct{}
}

type deepVideoStore struct {
	sync.Mutex
	byID                   map[string]*mediaJob
	holds, keyHolds, spent map[string]float64
	revision               map[string]string
	day                    int64
	daily                  map[string]float64
	images                 map[string][]time.Time
	activeVideos           int
	restored               []*mediaJob
}

const mediaTaskLimit = 4096

// openDeep calls this before publishing the engine. Restoration performs no
// network calls. Only an authenticated GET may resume a previously paid task.
func restoreDeepVideo(d *deepEngine) error {
	rows, err := d.store.States("video")
	if err != nil {
		return err
	}
	jobs := make(map[string]*mediaJob)
	holds := make(map[string]float64)
	keyHolds := make(map[string]float64)
	active := 0
	var restored []*mediaJob
	for id, raw := range rows {
		var j mediaJob
		if json.Unmarshal(raw, &j) != nil || !j.valid(id) {
			return errors.New("invalid persisted video task")
		}
		if time.Since(j.Created) >= 24*time.Hour {
			if err := d.store.DeleteState("video", id); err != nil {
				return err
			}
			continue
		}
		if len(jobs) >= mediaTaskLimit {
			return errors.New("too many persisted videos")
		}
		j.gate = make(chan struct{}, 1)
		j.gate <- struct{}{}
		jobs[id] = &j
		if j.Public["status"] == "in_progress" {
			active++
			d.pool.TrackVideo(j.UID, j.ID, j.Estimate, j.Created.Add(24*time.Hour))
			holds[j.UID] += j.Estimate
			keyHolds[j.KeyID] += j.Estimate
		} else {
			restored = append(restored, &j)
		}
	}
	d.videos.restored = restored
	d.videos.activeVideos = active
	d.videos.byID = jobs
	d.videos.holds = holds
	d.videos.keyHolds = keyHolds
	return nil
}

func (j *mediaJob) valid(id string) bool {
	suffix, ok := strings.CutPrefix(id, "video_")
	if !ok || len(suffix) != 32 {
		return false
	}
	if _, err := hex.DecodeString(suffix); err != nil {
		return false
	}
	if j.ID != id || j.UID == "" || j.Remote == "" || j.Model == "" || j.Owner == ([32]byte{}) || j.Created.IsZero() || j.Estimate < 0 || j.Public["id"] != id || j.Public["model"] != j.Model {
		return false
	}
	if u, err := mediaURL(j.Origin); err != nil || j.Origin != u.Scheme+"://"+u.Host {
		return false
	}
	switch j.Public["status"] {
	case "completed":
		_, err := mediaURL(j.Link)
		return err == nil && len(j.Link) <= 16384
	case "failed", "in_progress":
		return j.Link == ""
	}
	return false
}

func (d *deepEngine) reserveVideo(j *mediaJob) error {
	if d == nil {
		return mediaLocalFail(503, "video store unavailable")
	}
	v := &d.videos
	v.Lock()
	defer v.Unlock()
	if v.byID == nil {
		v.byID = make(map[string]*mediaJob)
	}
	if err := d.expireVideos(); err != nil {
		return err
	}
	if len(v.byID) >= mediaTaskLimit {
		return mediaLocalFail(503, "video task capacity exhausted")
	}
	v.byID[j.ID] = j
	return nil
}

func (d *deepEngine) dropVideo(j *mediaJob) {
	d.videos.Lock()
	delete(d.videos.byID, j.ID)
	d.videos.Unlock()
}

func (d *deepEngine) saveVideo(j *mediaJob) error {
	// Isolated in-memory fixtures have no ledger. openDeep always has one.
	if d.store == nil {
		return nil
	}
	data, err := json.Marshal(j)
	if err != nil || d.store.PutState("video", j.ID, data) != nil {
		d.blocked.Store(true)
		return mediaLocalFail(503, "video persistence failed after submission")
	}
	return nil
}

// Caller holds d.videos. Reap before admission so expired reservations cannot
// permanently prevent new submissions.
func (d *deepEngine) expireVideos() error {
	v := &d.videos
	for k, old := range v.byID {
		if time.Since(old.Created) < 24*time.Hour {
			continue
		}
		// A poll may be updating a task as it expires. Never race that write.
		select {
		case <-old.gate:
			if d.store != nil && d.store.DeleteState("video", k) != nil {
				old.gate <- struct{}{}
				return mediaLocalFail(503, "video cleanup failed")
			}
			if old.Public["status"] == "in_progress" {
				v.release(old.UID, old.KeyID, old.Estimate, true)
				d.pool.FinishVideo(dispatch.Account{UID: old.UID}, old.ID, 0)
			}
			delete(v.byID, k)
			old.gate <- struct{}{}
		default:
		}
	}
	return nil
}
