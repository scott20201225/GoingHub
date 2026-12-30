package main

import (
	"bufio"
	"bytes"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"fmt"
	"mime/multipart"
	"net/http"
	"net/textproto"
	"strings"
	"time"
)

func mediaAudioError(event map[string]any) error {
	if nested, ok := event["error"].(map[string]any); ok {
		event = nested
	}
	code := fmt.Sprint(event["code"])
	msg := strings.ToLower(mediaText(event["message"]) + " " + mediaText(event["msg"]))
	if code == "15052" {
		return mediaFail(413, "audio too large")
	}
	if code == "15053" || code == "10000" || strings.Contains(msg, "invalid voice") ||
		strings.Contains(msg, "voice not found") || strings.Contains(msg, "unsupported audio") || strings.Contains(msg, "asr recognition failed") {
		return mediaFail(400, "invalid audio request")
	}
	return mediaFail(502, "audio upstream failed")
}

func (m mediaCall) speech(p map[string]any) (mediaResult, error) {
	text, voice, format := mediaText(p["input"]), mediaText(p["voice"]), strings.ToLower(mediaText(p["response_format"]))
	if voice == "" && (p["voice"] == nil || p["voice"] == "") {
		voice = "f191_female_cn_tts2.5_flash"
	}
	if format == "" && (p["response_format"] == nil || p["response_format"] == "") {
		format = "wav"
	}
	if p["stream_format"] != nil {
		sf, ok := p["stream_format"].(string)
		sf = strings.ToLower(strings.TrimSpace(sf))
		if !ok || (sf != "" && sf != "audio") {
			return mediaResult{}, mediaFail(400, "unsupported stream_format: only audio is supported")
		}
	}
	if text == "" || voice == "" || (format != "wav" && format != "pcm") {
		return mediaResult{}, mediaFail(400, "speech requires input, voice and wav or pcm format")
	}
	data, err := json.Marshal(map[string]any{"model": "hunyuan-tts-2.5", "stream": true, "speech": map[string]any{
		"input": text, "voice": voice, "sample_rate": 24000, "response_format": "pcm"}})
	if err != nil {
		return mediaResult{}, err
	}
	ctx, cancel, err := m.accountContext(120 * time.Second)
	if err != nil {
		return mediaResult{}, err
	}
	defer cancel()
	resp, err := m.send(ctx, m.g.upstreamForRealm(m.account.UID, m.account.Realm), "POST", m.origin+"/v2/audio/speech", "application/json", "text/event-stream", data, true)
	if err != nil {
		return mediaResult{}, err
	}
	defer resp.Body.Close()
	// Do not commit a WAV header or partial audio before the terminal event.
	scan := bufio.NewScanner(resp.Body)
	scan.Buffer(make([]byte, 4096), mediaBodyLimit)
	var pcm []byte
	for scan.Scan() {
		line := strings.TrimSpace(scan.Text())
		if !strings.HasPrefix(line, "data:") {
			continue
		}
		line = strings.TrimSpace(strings.TrimPrefix(line, "data:"))
		if line == "[DONE]" {
			break
		}
		var frame map[string]any
		if json.Unmarshal([]byte(line), &frame) != nil {
			continue
		}
		kind := mediaText(frame["type"])
		if kind == "error" || frame["error"] != nil {
			return mediaResult{}, mediaAudioError(frame)
		}
		if kind != "speech.audio.delta" && kind != "speech.audio.done" {
			continue
		}
		audio, _ := frame["audio"].(map[string]any)
		nested, _ := frame["data"].(map[string]any)
		encoded := mediaText(audio["data"])
		if encoded == "" {
			encoded = mediaText(nested["audio"])
		}
		if encoded == "" {
			encoded = mediaText(frame["audio"])
		}
		chunk, err := base64.StdEncoding.DecodeString(encoded)
		if err != nil || len(chunk) > mediaBodyLimit-len(pcm) {
			return mediaResult{}, mediaFail(502, "invalid speech audio")
		}
		pcm = append(pcm, chunk...)
		if kind == "speech.audio.done" && len(pcm) > 0 {
			if format == "wav" {
				pcm = mediaWAV(pcm)
			}
			return mediaResult{200, "audio/" + format, pcm, map[string]any{"credit": 0}}, nil
		}
	}
	if ctx.Err() != nil {
		return mediaResult{}, ctx.Err()
	}
	return mediaResult{}, mediaFail(502, "incomplete speech stream")
}

func mediaWAV(pcm []byte) []byte {
	data := make([]byte, 44+len(pcm))
	copy(data, "RIFF")
	binary.LittleEndian.PutUint32(data[4:], uint32(len(pcm)+36))
	copy(data[8:], "WAVEfmt ")
	binary.LittleEndian.PutUint32(data[16:], 16)
	binary.LittleEndian.PutUint16(data[20:], 1)
	binary.LittleEndian.PutUint16(data[22:], 1)
	binary.LittleEndian.PutUint32(data[24:], 24000)
	binary.LittleEndian.PutUint32(data[28:], 48000)
	binary.LittleEndian.PutUint16(data[32:], 2)
	binary.LittleEndian.PutUint16(data[34:], 16)
	copy(data[36:], "data")
	binary.LittleEndian.PutUint32(data[40:], uint32(len(pcm)))
	copy(data[44:], pcm)
	return data
}

func (m mediaCall) asr(r *http.Request) (mediaResult, error) {
	raw, err := mediaRead(r.Body, mediaASRLimit+(64<<10), 413)
	if err != nil {
		return mediaResult{}, err
	}
	var audio []byte
	format := "json"
	err = mediaParts(raw, r.Header.Get("Content-Type"), func(part *multipart.Part, b []byte) error {
		switch part.FormName() {
		case "audio", "file":
			if audio == nil {
				audio = b
			}
		case "response_format":
			format = strings.ToLower(strings.TrimSpace(string(b)))
			if format != "" && format != "text" && format != "json" {
				return mediaFail(400, "expected text or json")
			}
		}
		return nil
	})
	if err != nil {
		return mediaResult{}, err
	}
	if len(audio) == 0 {
		return mediaResult{}, mediaFail(400, "multipart audio required")
	}
	if len(audio) > mediaASRLimit {
		return mediaResult{}, mediaFail(413, "audio exceeds 3 MiB")
	}
	var buf bytes.Buffer
	form := multipart.NewWriter(&buf)
	h := make(textproto.MIMEHeader)
	h.Set("Content-Disposition", "form-data; name=\"audio\"; filename=\"audio.wav\"")
	h.Set("Content-Type", "audio/wav")
	part, err := form.CreatePart(h)
	if err != nil {
		return mediaResult{}, err
	}
	if _, err = part.Write(audio); err != nil {
		return mediaResult{}, err
	}
	if err = form.Close(); err != nil {
		return mediaResult{}, err
	}
	ctx, cancel, err := m.accountContext(120 * time.Second)
	if err != nil {
		return mediaResult{}, err
	}
	defer cancel()
	resp, err := m.send(ctx, m.g.upstreamForRealm(m.account.UID, m.account.Realm), "POST", m.origin+"/agenttool/v1/asr", form.FormDataContentType(), "application/json", buf.Bytes(), true)
	if err != nil {
		return mediaResult{}, err
	}
	defer resp.Body.Close()
	b, err := mediaRead(resp.Body, 4<<20, 502)
	if err != nil {
		return mediaResult{}, err
	}
	var result map[string]any
	if json.Unmarshal(b, &result) != nil {
		return mediaResult{}, mediaFail(502, "invalid transcription")
	}
	text, ok := result["text"].(string)
	if !ok || (result["code"] != nil && fmt.Sprint(result["code"]) != "0") {
		return mediaResult{}, mediaAudioError(result)
	}
	usage := map[string]any{"credit": 0}
	if format == "text" {
		return mediaResult{200, "text/plain; charset=utf-8", []byte(text), usage}, nil
	}
	return mediaJSONResult(200, map[string]any{"text": text}, usage)
}
