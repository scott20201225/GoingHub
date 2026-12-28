package main

import (
	"encoding/base64"
	"fmt"
	"mime"
	"mime/multipart"
	"net/http"
	"strings"
	"time"
)

// The dispatcher must resolve multipart model aliases before acquiring a lease.
func deepMediaFormModel(raw []byte, contentType string) (string, error) {
	var model string
	err := mediaParts(raw, contentType, func(p *multipart.Part, data []byte) error {
		if p.FormName() == "model" {
			if model != "" || len(data) > 1024 {
				return mediaFail(400, "invalid multipart model")
			}
			model = strings.TrimSpace(string(data))
		}
		return nil
	})
	return model, err
}

func mediaEditForm(raw []byte, ct string) (map[string]any, error) {
	p := map[string]any{}
	var images []any
	err := mediaParts(raw, ct, func(part *multipart.Part, b []byte) error {
		name := part.FormName()
		switch name {
		case "image", "image[]":
			typ, _, _ := mime.ParseMediaType(part.Header.Get("Content-Type"))
			if part.FileName() == "" && (typ == "" || typ == "text/plain") && !strings.HasPrefix(http.DetectContentType(b), "image/") {
				images = append(images, strings.TrimSpace(string(b)))
			} else {
				value, err := mediaImageData(b, typ)
				if err != nil {
					return err
				}
				images = append(images, value)
			}
		case "prompt", "model", "size", "n", "response_format":
			p[name] = strings.TrimSpace(string(b))
		}
		return nil
	})
	p["image"] = images
	return p, err
}

func mediaValues(value any) ([]string, error) {
	if value == nil {
		return nil, nil
	}
	if text, ok := value.(string); ok {
		return []string{strings.TrimSpace(text)}, nil
	}
	list, ok := value.([]any)
	if !ok {
		return nil, mediaFail(400, "expected media references")
	}
	values := make([]string, 0, len(list))
	for _, item := range list {
		s := mediaText(item)
		if s == "" {
			return nil, mediaFail(400, "empty media reference")
		}
		values = append(values, s)
	}
	return values, nil
}

func (m mediaCall) image(path, model string, p map[string]any) (mediaResult, error) {
	prompt := mediaText(p["prompt"])
	format := mediaText(p["response_format"])
	if prompt == "" || (format != "" && format != "url" && format != "b64_json") {
		return mediaResult{}, mediaFail(400, "invalid image prompt or format")
	}
	if n := p["n"]; n != nil && fmt.Sprint(n) != "1" {
		return mediaResult{}, mediaFail(400, "only one image per request")
	}
	width, height, err := mediaDimensions(mediaText(p["size"]))
	if err != nil || width > (4<<20)/height {
		return mediaResult{}, mediaFail(400, "invalid or oversized image size")
	}
	body := map[string]any{"model": model, "prompt": prompt, "size": fmt.Sprintf("%dx%d", width, height)}
	if quality := mediaText(p["quality"]); quality != "" {
		body["quality"] = quality
	}
	switch {
	case strings.HasPrefix(model, "hunyuan-"):
		body["n"] = 1
	case !strings.HasPrefix(model, "gemini-"):
		body["response_format"] = "b64_json"
	}
	mode := "generate"
	if path == "images/edits" {
		mode = "edit"
		images, err := mediaValues(p["image"])
		if err != nil || len(images) == 0 {
			return mediaResult{}, mediaFail(400, "image required")
		}
		total := 0
		for i, value := range images {
			images[i], err = m.inputImage(value)
			if err != nil {
				return mediaResult{}, err
			}
			total += len(images[i])
			if total > mediaBodyLimit {
				return mediaResult{}, mediaFail(413, "image inputs too large")
			}
		}
		body["image"] = images
	}
	data, err := m.post("/v2/"+path, body, 180*time.Second)
	if err != nil {
		return mediaResult{}, err
	}
	usage := chatMap(data["usage"])
	items := chatList(data["data"])
	if len(items) == 0 {
		return mediaResult{usage: usage}, mediaFail(502, "no generated image")
	}
	first := chatMap(items[0])
	link, b64 := mediaText(first["url"]), mediaText(first["b64_json"])
	if link == "" && b64 == "" {
		return mediaResult{usage: usage}, mediaFail(502, "empty generated image")
	}
	item := map[string]any{}
	created := data["created"]
	if created == nil {
		created = time.Now().Unix()
	}
	out := map[string]any{"created": created, "model": model, "mode": mode, "data": []any{item}}
	if link != "" {
		if _, err := mediaURL(link); err != nil {
			return mediaResult{usage: usage}, mediaFail(502, "invalid image URL")
		}
		item["url"] = link
		if format == "b64_json" {
			// A conversion failure must not discard an already paid result.
			raw, err := m.asset(link, false, nil, mediaBodyLimit)
			if err == nil {
				b64 = base64.StdEncoding.EncodeToString(raw)
				delete(item, "url")
			} else {
				if m.ctx.Err() != nil {
					return mediaResult{usage: usage}, m.ctx.Err()
				}
				out["hint"] = "Image download failed; use the signed URL."
			}
		}
	}
	if b64 != "" {
		item["b64_json"] = b64
	}
	if text := mediaText(first["revised_prompt"]); text != "" {
		item["revised_prompt"] = text
	}
	if c, ok := usage["credit"]; ok {
		out["credit"] = c
	}
	return mediaJSONResult(200, out, usage)
}
