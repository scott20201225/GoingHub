package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"math"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"unicode/utf8"
)

type diskMediaItem struct {
	name    string
	price   mediaPrice
	minimum float64
}

func diskMediaFile(dir, name string) ([]byte, error) {
	if _, e := os.Lstat(dir); os.IsNotExist(e) {
		return nil, nil
	}
	if !localDirectory(dir) {
		return nil, errDiskPolicy
	}
	path := filepath.Join(dir, name)
	if _, e := os.Lstat(path); os.IsNotExist(e) {
		return nil, nil
	}
	raw, ok := localRead(path)
	raw = bytes.TrimPrefix(raw, []byte{0xef, 0xbb, 0xbf})
	if !ok || !utf8.Valid(raw) || !json.Valid(raw) || !unambiguousJSON(raw) {
		return nil, errDiskPolicy
	}
	return raw, nil
}

func diskMediaDir(dir, key, name string) string {
	if v := strings.TrimSpace(os.Getenv(key)); v != "" {
		return filepath.Clean(v)
	}
	return filepath.Join(filepath.Dir(dir), name)
}

// Price keys use model|resolution|tier, with trailing separators omitted.
// Keep observed maxima separate for silent, audio and reference requests.
type diskRates struct {
	exact   map[string][4]float64
	highest [4]float64
}

func (r diskRates) row(res string) [4]float64 {
	row := r.exact[res]
	for i, v := range row {
		if v == 0 {
			row[i] = r.highest[i]
		}
		if row[i] == 0 {
			row[i] = 26
		}
	}
	return row
}

func diskPriceTable(dir, name string) (map[string]float64, error) {
	raw, err := diskMediaFile(dir, name)
	if err != nil || raw == nil {
		return nil, err
	}
	var table map[string]json.Number
	if json.Unmarshal(raw, &table) != nil || table == nil {
		return nil, errDiskPolicy
	}
	out := map[string]float64{}
	for k, n := range table {
		cost, err := n.Float64()
		if err != nil || math.IsNaN(cost) || math.IsInf(cost, 0) || cost <= 0 {
			continue
		}
		out[k] = cost
	}
	return out, nil
}

func diskVideoRates(table map[string]float64) map[string]diskRates {
	rates := map[string]diskRates{}
	for key, price := range table {
		model, suffix, _ := strings.Cut(key, "|")
		res, tier, _ := strings.Cut(suffix, "|")
		index, ok := map[string]int{"mute": 0, "": 1, "refmute": 2, "ref": 3}[tier]
		if !ok || model == "" {
			continue
		}
		r := rates[model]
		if r.exact == nil {
			r.exact = map[string][4]float64{}
		}
		row := r.exact[res]
		row[index] = max(row[index], price)
		r.exact[res] = row
		r.highest[index] = max(r.highest[index], price)
		rates[model] = r
	}
	return rates
}

func diskMediaCatalogs(dir, boundary string) (map[string][]diskMediaItem, error) {
	out := map[string][]diskMediaItem{}
	if boundary == "text" {
		return out, nil
	}
	catalog := diskMediaDir(dir, "WB_PROXY_CATALOG_DIR", "catalog")
	prices := diskMediaDir(dir, "WB_MEDIA_DIR", "media")
	var images map[string]float64
	var rates map[string]diskRates
	for _, realm := range []string{"cn", "intl"} {
		raw, err := diskMediaFile(catalog, "product-config-"+realm+".json")
		if err != nil {
			return nil, err
		}
		if raw == nil {
			continue
		}
		var dump struct {
			Data   struct{ Models []json.RawMessage }
			Models []json.RawMessage
		}
		if json.Unmarshal(raw, &dump) != nil {
			continue
		}
		models := dump.Data.Models
		if models == nil {
			models = dump.Models
		}
		if rates == nil && len(models) > 0 {
			images, err = diskPriceTable(prices, "image-prices.json")
			if err != nil {
				return nil, err
			}
			videos, e := diskPriceTable(prices, "video-prices.json")
			if e != nil {
				return nil, e
			}
			rates = diskVideoRates(videos)
		}
		seen := map[string]bool{}
		for _, entry := range models {
			var item struct {
				ID              string
				Tags            []string
				VideoGeneration json.RawMessage
			}
			if json.Unmarshal(entry, &item) != nil {
				continue
			}
			name := item.ID
			key := strings.ToLower(name)
			if name == "" || name != strings.TrimSpace(name) || strings.ContainsAny(name, "*?[]\\\x00\r\n|") || seen[key] {
				continue
			}
			switch key {
			case "image", "video", "tts", "asr":
				continue
			}
			var image, video bool
			for _, tag := range item.Tags {
				switch tag {
				case "text-to-image", "image-to-image":
					image = true
				case "text-to-video", "image-to-video":
					video = true
				}
			}
			if !image && !video {
				continue
			}
			seen[key] = true
			result := diskMediaItem{name: name}
			result.price.tags = item.Tags
			if image {
				result.price.Image = images[name]
				result.price.imageMeasured = result.price.Image > 0
				if result.price.Image == 0 {
					result.price.Image = 6
				}
			}
			if video {
				g := &result.price.Generation
				if len(item.VideoGeneration) > 0 && json.Unmarshal(item.VideoGeneration, g) != nil {
					continue
				}
				if g.MinSeconds < 0 || g.MaxSeconds < 0 || g.DefaultSeconds < 0 || g.MaxSeconds > 0 && g.MaxSeconds < g.MinSeconds {
					continue
				}
				result.price.Rates = map[string][4]float64{}
				floor := math.Inf(1)
				for _, res := range append([]string{"", g.DefaultResolution}, g.Resolutions...) {
					row := rates[name].row(res)
					result.price.Rates[res] = row
					for _, v := range row {
						floor = min(floor, v)
					}
				}
				result.minimum = math.RoundToEven(floor*float64(max(1, g.MinSeconds))*100) / 100
			}
			out[realm] = append(out[realm], result)
		}
	}
	return out, nil
}

func diskMediaNumber(raw json.RawMessage) *float64 {
	if len(raw) == 0 {
		return nil
	}
	n, e := strconv.ParseFloat(strings.Trim(string(raw), "\""), 64)
	if e != nil || math.IsInf(n, 0) || math.IsNaN(n) {
		return nil
	}
	return &n
}

func (c *diskMediaConfig) balance(info diskAccountDetails, realm string, used *float64) (*float64, string) {
	var credits struct {
		Remain  json.RawMessage
		Updated json.RawMessage `json:"updated_at"`
	}
	remain := diskMediaNumber(info.Credits)
	if json.Unmarshal(info.Credits, &credits) == nil {
		remain = diskMediaNumber(credits.Remain)
	}
	reserve := c.Reserve
	if global := c.Limits["reserve_credits"]["global"]; global != nil {
		reserve = *global
	}
	if local := c.Limits["reserve_credits"][realm]; local != nil {
		reserve = *local
	}
	if info.ReserveCreditsOverride != nil {
		reserve = *info.ReserveCreditsOverride
	}
	// One revision for the whole account, independent of model, price, clock
	// and settings reload. An unrelated edit must never reset in-memory spend.
	data, _ := json.Marshal([]*float64{diskMediaNumber(credits.Updated), remain, used})
	sum := sha256.Sum256(data)
	revision := hex.EncodeToString(sum[:])
	var available *float64
	if remain != nil {
		n := max(0, *remain-reserve)
		available = &n
	}
	// An account export may carry a known daily spend. With no such snapshot,
	// leave this cap to the current SQLite day instead of assuming zero spend.
	daily := c.DailyCredit
	if global := c.Limits["daily_credit_limit"]["global"]; global != nil {
		daily = *global
	}
	if local := c.Limits["daily_credit_limit"][realm]; local != nil {
		daily = *local
	}
	if daily > 0 && used != nil {
		n := max(0, daily-max(0, *used))
		if available == nil || n < *available {
			available = &n
		}
	}
	return available, revision
}
