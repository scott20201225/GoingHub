package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"slices"
	"strings"
	"time"

	"crypto/sha256"
	"encoding/hex"
	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

const (
	mcpServerName     = "workbuddy2api"
	mcpMaxBodyBytes   = 4 << 20
	mcpParseError     = -32700
	mcpInvalidRequest = -32600
	mcpMethodNotFound = -32601
	mcpInvalidParams  = -32602
)

var mcpProtocolVersions = []string{"2025-06-18", "2025-03-26", "2024-11-05"}

var mcpFinalStates = map[string]bool{
	"succeeded": true, "success": true, "done": true, "completed": true, "finished": true,
	"failed": true, "failure": true, "error": true, "canceled": true, "cancelled": true, "expired": true,
}

const mcpInstructions = `本网关把 WorkBuddy 的生图 / 改图 / 生视频与只读额度预检能力包装成 MCP 工具，鉴权与 REST 相同
（Authorization: Bearer <网关 API Key>）。

用法要点：
1. 先用 list_generation_models 看当前区有哪些模型、各自约束与实测单价。
2. 长任务开跑前可调用只读预检工具：
   - get_credit_balance：读取本地缓存的账户积分余额汇总（balance=null 表示尚无有效快照，不代表 0）；
   - get_model_remaining：读取本地 24h 滚动模型剩余额度估算与可用/冷却账号分布（model 支持小写子串匹配）。
   两个预检工具均只读本地缓存、不发上游请求、不消耗积分。
3. generate_image / edit_image 是同步调用，一次约 5.7 积分/张，返回 COS 签名 URL
   （约 24 小时失效），要长期保留请及时下载；需要二进制就传 response_format=b64_json。
4. generate_video 默认立即返回任务号（202），再用 get_video_task 轮询；传 wait=true
   才阻塞到出片（可能几十秒到几分钟，一条 5 秒视频约 57~129 积分）。
5. 模型名使用该出口的上游真实 id；出口由 API Key 绑定或面板默认出口决定。
6. strip_watermark 是**本地后处理**，不消耗上游积分，但要求画面底部本来就有一条
   纯白留白（生图常见的水印区）。没有留白会回 422 并给出实测数字，这时先用
   edit_image 把画面下方约 1/3 涂成纯白，再来裁。

工具的业务失败以 isError: true 返回（HTTP 仍是 200），只有请求信封写坏才是
JSON-RPC 错误。`

type mcpToolError string

func (e mcpToolError) Error() string { return string(e) }

type mcpRecorder struct {
	header http.Header
	body   bytes.Buffer
	code   int
}

func newMCPRecorder() *mcpRecorder {
	return &mcpRecorder{header: make(http.Header)}
}

func (r *mcpRecorder) Header() http.Header { return r.header }
func (r *mcpRecorder) WriteHeader(code int) {
	if r.code == 0 {
		r.code = code
	}
}
func (r *mcpRecorder) Write(p []byte) (int, error) {
	if r.code == 0 {
		r.code = http.StatusOK
	}
	return r.body.Write(p)
}
func (r *mcpRecorder) Flush() {}
func (r *mcpRecorder) status() int {
	if r.code == 0 {
		return http.StatusOK
	}
	return r.code
}

func mcpWriteJSON(w http.ResponseWriter, status int, payload any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(payload)
}

func mcpRPCError(id any, code int, msg string) map[string]any {
	return map[string]any{
		"jsonrpc": "2.0",
		"id":      id,
		"error":   map[string]any{"code": code, "message": msg},
	}
}

func mcpRPCResult(id any, result any) map[string]any {
	return map[string]any{
		"jsonrpc": "2.0",
		"id":      id,
		"result":  result,
	}
}

func mcpWatermarkEnabled(p *deepPolicy) bool {
	if raw := strings.TrimSpace(os.Getenv("WB_WATERMARK_ENABLED")); raw != "" {
		switch strings.ToLower(raw) {
		case "1", "true", "yes", "on":
			return true
		case "0", "false", "no", "off":
			return false
		}
	}
	if p != nil && p.Settings != "" {
		var cfg struct {
			Watermark struct {
				Enabled bool `json:"enabled"`
			} `json:"watermark"`
		}
		if raw, ok := localRead(p.Settings); ok {
			sum := sha256.Sum256(raw)
			if hex.EncodeToString(sum[:]) == p.Digest && json.Unmarshal(bytes.TrimPrefix(raw, []byte{0xef, 0xbb, 0xbf}), &cfg) == nil {
				return cfg.Watermark.Enabled
			}
		}
	}
	return false
}

func mcpTools(p *deepPolicy) []map[string]any {
	tools := []map[string]any{
		{
			"name":        "list_generation_models",
			"description": "列出当前出口可用的生图 / 生视频模型，含各自约束与实测单价。",
			"inputSchema": map[string]any{
				"type": "object",
				"properties": map[string]any{
					"kind": map[string]any{
						"type":        "string",
						"enum":        []string{"image", "video"},
						"description": "image=生图/改图模型，video=生视频模型（默认 image）",
					},
					"realm": map[string]any{
						"type":        "string",
						"enum":        []string{"cn", "intl"},
						"description": "出口；不给则用面板配置的默认出口",
					},
				},
			},
		},
		{
			"name":        "generate_image",
			"description": "文生图，同步返回 COS 签名 URL（约 24 小时失效）。一次约 5.7 积分。",
			"inputSchema": map[string]any{
				"type": "object",
				"properties": map[string]any{
					"prompt":          map[string]any{"type": "string", "description": "画面描述（必填）"},
					"model":           map[string]any{"type": "string", "description": "模型 id；不给则用该区默认模型"},
					"size":            map[string]any{"type": "string", "description": "如 1024x1024"},
					"quality":         map[string]any{"type": "string", "description": "质量档位，透传上游"},
					"n":               map[string]any{"type": "integer", "description": "生成几张（默认 1）"},
					"response_format": map[string]any{"type": "string", "enum": []string{"url", "b64_json"}, "description": "url（默认）或 b64_json；后者网关自己下载再编码"},
				},
				"required": []string{"prompt"},
			},
		},
		{
			"name":        "edit_image",
			"description": "改图 / 图生图，同步返回 COS 签名 URL。",
			"inputSchema": map[string]any{
				"type": "object",
				"properties": map[string]any{
					"prompt": map[string]any{"type": "string", "description": "改动要求（必填）"},
					"image": map[string]any{
						"description": "输入图：data URL、公网 http(s) URL，或字符串数组",
						"oneOf": []map[string]any{
							{"type": "string"},
							{"type": "array", "items": map[string]any{"type": "string"}},
						},
					},
					"model":           map[string]any{"type": "string"},
					"size":            map[string]any{"type": "string"},
					"quality":         map[string]any{"type": "string"},
					"n":               map[string]any{"type": "integer"},
					"response_format": map[string]any{"type": "string", "enum": []string{"url", "b64_json"}},
				},
				"required": []string{"prompt", "image"},
			},
		},
		{
			"name":        "generate_video",
			"description": "生视频。默认立即返回任务（202 + id），wait=true 则阻塞到出片。",
			"inputSchema": map[string]any{
				"type": "object",
				"properties": map[string]any{
					"prompt":           map[string]any{"type": "string", "description": "画面描述（必填）"},
					"image":            map[string]any{"type": "string", "description": "首帧：data URL 或公网 http(s) URL"},
					"model":            map[string]any{"type": "string"},
					"seconds":          map[string]any{"type": "integer", "description": "时长（秒），受模型与面板上限约束"},
					"resolution":       map[string]any{"type": "string", "description": "如 720p"},
					"aspect_ratio":     map[string]any{"type": "string", "enum": []string{"16:9", "9:16", "1:1"}},
					"negative_prompt":  map[string]any{"type": "string"},
					"enable_audio":     map[string]any{"type": "boolean"},
					"watermark":        map[string]any{"type": "boolean"},
					"reference_images": map[string]any{"type": "array", "items": map[string]any{"type": "string"}, "description": "参考图数组（data URL 或公网 URL）"},
					"wait":             map[string]any{"type": "boolean", "description": "true = 阻塞到任务结束（默认 false，立刻返回任务）"},
					"timeout_seconds":  map[string]any{"type": "number", "description": "wait=true 时的等待上限，默认 300，最大 900"},
				},
				"required": []string{"prompt"},
			},
		},
		{
			"name":        "get_video_task",
			"description": "查生视频任务的状态与产物地址。",
			"inputSchema": map[string]any{
				"type": "object",
				"properties": map[string]any{
					"task_id": map[string]any{"type": "string", "description": "任务 id（必填）"},
				},
				"required": []string{"task_id"},
			},
		},
		{
			"name":        "get_credit_balance",
			"description": "只读查询账户积分余额汇总（仅读本地缓存快照，不发上游请求、不扣积分；balance 为 null 表示暂无有效快照而非 0）。",
			"inputSchema": map[string]any{
				"type": "object",
				"properties": map[string]any{
					"realm": map[string]any{
						"type":        "string",
						"enum":        []string{"cn", "intl", "codearts", "raccoon", "all"},
						"description": "出口：cn/intl/codearts/raccoon/all；不给则按 Key 绑定或默认出口",
					},
				},
			},
		},
		{
			"name":        "get_model_remaining",
			"description": "只读查询模型 24h 滚动剩余额度估算与账号可用分布（仅读本地缓存，不发上游请求、不扣积分）。",
			"inputSchema": map[string]any{
				"type": "object",
				"properties": map[string]any{
					"model": map[string]any{"type": "string", "description": "模型名筛选（小写子串模糊匹配，如 deepseek-v4.1-flash）；不给返回全部模型"},
					"realm": map[string]any{
						"type":        "string",
						"enum":        []string{"cn", "intl", "codearts", "raccoon", "all"},
						"description": "出口：cn/intl/codearts/raccoon/all；不给则按 Key 绑定或默认出口",
					},
				},
			},
		},
	}
	if mcpWatermarkEnabled(p) {
		tools = append(tools, map[string]any{
			"name":        "strip_watermark",
			"description": "裁掉图片底部的纯白留白（生图水印区）。本地后处理，不消耗上游积分。",
			"inputSchema": map[string]any{
				"type": "object",
				"properties": map[string]any{
					"image":        map[string]any{"type": "string", "description": "data URL、上游产物域 URL，或裸 base64"},
					"min_blank_px": map[string]any{"type": "integer", "description": "留白至少多少像素才算可裁（默认 90）"},
					"keep_blank":   map[string]any{"type": "integer", "description": "裁切后额外保留多少行留白（默认 0）"},
					"format":       map[string]any{"type": "string", "enum": []string{"png", "jpeg"}, "description": "输出格式；不给则跟随输入"},
					"quality":      map[string]any{"type": "integer", "description": "JPEG 质量 1-100（默认 92）"},
				},
				"required": []string{"image"},
			},
		})
	}
	return tools
}

func mcpVersion() string {
	if v := strings.TrimSpace(os.Getenv("WB_UPGRADE_VERSION")); v != "" {
		return v
	}
	return "dev"
}

func mcpTaskID(body map[string]any) string {
	for _, k := range []string{"task_id", "id", "video_id"} {
		if s, ok := body[k].(string); ok && strings.TrimSpace(s) != "" {
			return strings.TrimSpace(s)
		}
	}
	return ""
}

func mcpErrorText(status int, body any) string {
	if m, ok := body.(map[string]any); ok {
		if e, ok := m["error"].(map[string]any); ok {
			if msg, ok := e["message"].(string); ok && strings.TrimSpace(msg) != "" {
				return fmt.Sprintf("HTTP %d: %s", status, strings.TrimSpace(msg))
			}
		}
		if msg, ok := m["message"].(string); ok && strings.TrimSpace(msg) != "" {
			return fmt.Sprintf("HTTP %d: %s", status, strings.TrimSpace(msg))
		}
	}
	return fmt.Sprintf("HTTP %d", status)
}

func mcpParseBody(raw []byte) (map[string]any, error) {
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	var value any
	if err := dec.Decode(&value); err != nil {
		return nil, err
	}
	var trailing any
	if err := dec.Decode(&trailing); err != io.EOF {
		return nil, io.ErrUnexpectedEOF
	}
	obj, ok := value.(map[string]any)
	if !ok {
		return nil, mcpToolError("not_object")
	}
	return obj, nil
}

func (g *gateway) serveMCP(w http.ResponseWriter, r *http.Request, p *deepPolicy, key dispatch.Key, secret string, owner [32]byte) {
	raw, err := io.ReadAll(http.MaxBytesReader(w, r.Body, mcpMaxBodyBytes))
	if err != nil {
		mcpWriteJSON(w, http.StatusOK, mcpRPCError(nil, mcpParseError, fmt.Sprintf("Parse error: body too large (> %d bytes)", mcpMaxBodyBytes)))
		return
	}
	var generic any
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	if err := dec.Decode(&generic); err != nil {
		mcpWriteJSON(w, http.StatusOK, mcpRPCError(nil, mcpParseError, "Parse error"))
		return
	}
	var extra any
	if err := dec.Decode(&extra); err != io.EOF {
		mcpWriteJSON(w, http.StatusOK, mcpRPCError(nil, mcpParseError, "Parse error"))
		return
	}
	payload, ok := generic.(map[string]any)
	if !ok {
		mcpWriteJSON(w, http.StatusOK, mcpRPCError(nil, mcpInvalidRequest, "请求必须是 JSON 对象"))
		return
	}
	msgID, hasID := payload["id"]
	isNotification := !hasID || msgID == nil
	method, _ := payload["method"].(string)
	if method == "" {
		if isNotification {
			w.WriteHeader(http.StatusAccepted)
			return
		}
		mcpWriteJSON(w, http.StatusOK, mcpRPCError(msgID, mcpInvalidRequest, "缺 method"))
		return
	}
	if isNotification {
		w.WriteHeader(http.StatusAccepted)
		return
	}
	if payload["jsonrpc"] != "2.0" {
		mcpWriteJSON(w, http.StatusOK, mcpRPCError(msgID, mcpInvalidRequest, `jsonrpc 必须是 "2.0"`))
		return
	}
	switch method {
	case "initialize":
		requested := ""
		if params, ok := payload["params"].(map[string]any); ok {
			requested, _ = params["protocolVersion"].(string)
		}
		version := mcpProtocolVersions[0]
		if slices.Contains(mcpProtocolVersions, requested) {
			version = requested
		}
		mcpWriteJSON(w, http.StatusOK, mcpRPCResult(msgID, map[string]any{
			"protocolVersion": version,
			"capabilities":    map[string]any{"tools": map[string]any{"listChanged": false}},
			"serverInfo":      map[string]any{"name": mcpServerName, "version": mcpVersion()},
			"instructions":    mcpInstructions,
		}))
	case "ping":
		mcpWriteJSON(w, http.StatusOK, mcpRPCResult(msgID, map[string]any{}))
	case "resources/list":
		mcpWriteJSON(w, http.StatusOK, mcpRPCResult(msgID, map[string]any{"resources": []any{}}))
	case "resources/templates/list":
		mcpWriteJSON(w, http.StatusOK, mcpRPCResult(msgID, map[string]any{"resourceTemplates": []any{}}))
	case "prompts/list":
		mcpWriteJSON(w, http.StatusOK, mcpRPCResult(msgID, map[string]any{"prompts": []any{}}))
	case "tools/list":
		mcpWriteJSON(w, http.StatusOK, mcpRPCResult(msgID, map[string]any{"tools": mcpTools(p)}))
	case "tools/call":
		params, ok := payload["params"].(map[string]any)
		if !ok {
			mcpWriteJSON(w, http.StatusOK, mcpRPCError(msgID, mcpInvalidParams, "params 必须是对象"))
			return
		}
		name, _ := params["name"].(string)
		name = strings.TrimSpace(name)
		if name == "" {
			mcpWriteJSON(w, http.StatusOK, mcpRPCError(msgID, mcpInvalidParams, "tools/call 缺 name"))
			return
		}
		args := map[string]any{}
		if rawArgs, exists := params["arguments"]; exists && rawArgs != nil {
			var okArgs bool
			args, okArgs = rawArgs.(map[string]any)
			if !okArgs {
				mcpWriteJSON(w, http.StatusOK, mcpRPCError(msgID, mcpInvalidParams, "tools/call 的 arguments 必须是对象"))
				return
			}
		}
		// Only get_model_remaining depends on Python's rolling usage cache.
		// Forward it to the private worker with the already-verified API key.
		if name == "get_model_remaining" && g.panel != nil {
			c := r.Clone(r.Context())
			c.Header = make(http.Header)
			c.Header.Set("Authorization", "Bearer "+secret)
			c.Header.Set("Content-Type", "application/json")
			c.URL.RawQuery = ""
			c.URL.RawPath = ""
			c.URL.Path = "/mcp"
			c.RequestURI = "/mcp"
			c.Body = io.NopCloser(bytes.NewReader(raw))
			c.ContentLength = int64(len(raw))
			g.panel.serve(w, c)
			return
		}
		result, callErr := g.mcpCallTool(r, p, key, secret, owner, name, args)
		if callErr != nil {
			mcpWriteJSON(w, http.StatusOK, mcpRPCResult(msgID, map[string]any{
				"content": []map[string]any{{"type": "text", "text": callErr.Error()}},
				"isError": true,
			}))
			return
		}
		pretty, _ := json.MarshalIndent(result, "", "  ")
		mcpWriteJSON(w, http.StatusOK, mcpRPCResult(msgID, map[string]any{
			"content":           []map[string]any{{"type": "text", "text": string(pretty)}},
			"structuredContent": result,
			"isError":           false,
		}))
	default:
		mcpWriteJSON(w, http.StatusOK, mcpRPCError(msgID, mcpMethodNotFound, "Method not found: "+method))
	}
}

func (g *gateway) mcpAccounts(p *deepPolicy, key dispatch.Key, realm string, allowAll bool) []dispatch.Account {
	cfg := p.Config
	if p.local != nil {
		cfg = p.local.filter(p, cfg)
	}
	now := time.Now().Unix()
	var accounts []dispatch.Account
	for _, a := range cfg.Accounts {
		if !a.Enabled || a.Expires > 0 && a.Expires <= now || len(key.Accounts) > 0 && !slices.Contains(key.Accounts, a.UID) {
			continue
		}
		if realm != "" && a.Realm != realm && !(allowAll && realm == "all" && key.Realm == "") {
			continue
		}
		accounts = append(accounts, a)
	}
	return accounts
}

func (g *gateway) mcpCallTool(r *http.Request, p *deepPolicy, key dispatch.Key, secret string, owner [32]byte, name string, args map[string]any) (any, error) {
	switch name {
	case "list_generation_models":
		if diskMediaScope(os.Getenv("WB_POOL_SCOPE")) == "text" && os.Getenv("WB_POOL_SCOPE") != "" {
			return nil, mcpToolError("HTTP 403: media pool unavailable")
		}
		kind := "image"
		if raw, ok := args["kind"]; ok && raw != nil {
			s, isStr := raw.(string)
			if !isStr || (s != "image" && s != "video") {
				return nil, mcpToolError("kind 只能是 image 或 video")
			}
			kind = s
		}
		tag := "text-to-image"
		if kind == "video" {
			tag = "text-to-video"
		}
		realm := key.Realm
		if realm == "" {
			realm = r.Header.Get("X-Realm")
		}
		if rawRealm, exists := args["realm"]; exists && rawRealm != nil {
			s, isStr := rawRealm.(string)
			if !isStr {
				return nil, mcpToolError("realm 必须是字符串（cn/intl）")
			}
			reqRealm := strings.ToLower(strings.TrimSpace(s))
			if reqRealm != "" {
				if key.Realm != "" && reqRealm != key.Realm {
					return nil, mcpToolError(fmt.Sprintf("当前 API Key 已绑定到 %s 出口，不能查询 %s 出口", key.Realm, reqRealm))
				}
				realm = reqRealm
			}
		}
		if realm != "" && realm != "cn" && realm != "intl" {
			return nil, mcpToolError("HTTP 400: invalid media realm")
		}
		q := url.Values{"tag": {tag}}
		accounts := g.mcpAccounts(p, key, realm, false)
		return g.deep.auxMedia(p, key, accounts, realm, q, false, owner), nil

	case "get_credit_balance":
		valid := []string{"cn", "intl", "codearts", "raccoon", "all"}
		realm := ""
		if rawRealm, exists := args["realm"]; exists && rawRealm != nil {
			s, isStr := rawRealm.(string)
			if !isStr {
				return nil, mcpToolError("realm 必须是字符串（cn/intl/codearts/raccoon/all）")
			}
			reqRealm := strings.ToLower(strings.TrimSpace(s))
			if !slices.Contains(valid, reqRealm) {
				return nil, mcpToolError("realm 只能是 cn、intl、codearts、raccoon 或 all")
			}
			if key.Realm != "" && reqRealm != key.Realm {
				return nil, mcpToolError(fmt.Sprintf("当前 API Key 已绑定到 %s 出口，不能查询 %s 出口", key.Realm, reqRealm))
			}
			realm = reqRealm
		} else {
			realm = key.Realm
			if realm == "" {
				realm = r.Header.Get("X-Realm")
			}
			if realm == "" {
				realm = p.Default
			}
		}
		accounts := g.mcpAccounts(p, key, realm, true)
		return auxBalance(accounts, realm), nil

	case "get_model_remaining":
		return nil, mcpToolError("get_model_remaining requires managed panel worker")

	case "generate_image":
		if diskMediaScope(os.Getenv("WB_POOL_SCOPE")) == "text" && os.Getenv("WB_POOL_SCOPE") != "" {
			return nil, mcpToolError("HTTP 403: media pool unavailable")
		}
		realm, err := g.mcpMediaRealm(r, key, args)
		if err != nil {
			return nil, err
		}
		payload, err := mcpImagePayload(args, false)
		if err != nil {
			return nil, err
		}
		if model, _ := payload["model"].(string); strings.TrimSpace(model) == "" {
			defModel := g.mcpDefaultMediaModel(p, key, realm, "image", "text-to-image")
			if defModel == "" {
				return nil, mcpToolError("HTTP 400: media model required")
			}
			payload["model"] = defModel
		}
		return g.mcpDeepJSONWithRealm(r, p, secret, realm, http.MethodPost, "/v1/images/generations", payload)

	case "edit_image":
		if diskMediaScope(os.Getenv("WB_POOL_SCOPE")) == "text" && os.Getenv("WB_POOL_SCOPE") != "" {
			return nil, mcpToolError("HTTP 403: media pool unavailable")
		}
		realm, err := g.mcpMediaRealm(r, key, args)
		if err != nil {
			return nil, err
		}
		payload, err := mcpImagePayload(args, true)
		if err != nil {
			return nil, err
		}
		if model, _ := payload["model"].(string); strings.TrimSpace(model) == "" {
			defModel := g.mcpDefaultMediaModel(p, key, realm, "image", "image-to-image")
			if defModel == "" {
				return nil, mcpToolError("HTTP 400: media model required")
			}
			payload["model"] = defModel
		}
		return g.mcpDeepJSONWithRealm(r, p, secret, realm, http.MethodPost, "/v1/images/edits", payload)

	case "generate_video":
		if diskMediaScope(os.Getenv("WB_POOL_SCOPE")) == "text" && os.Getenv("WB_POOL_SCOPE") != "" {
			return nil, mcpToolError("HTTP 403: media pool unavailable")
		}
		realm, err := g.mcpMediaRealm(r, key, args)
		if err != nil {
			return nil, err
		}
		prompt, _ := args["prompt"].(string)
		if strings.TrimSpace(prompt) == "" {
			return nil, mcpToolError("prompt 必填，且必须是非空字符串")
		}
		payload := map[string]any{"prompt": prompt}
		for _, k := range []string{"image", "model", "seconds", "resolution", "aspect_ratio", "negative_prompt", "enable_audio", "watermark", "reference_images"} {
			if v, ok := args[k]; ok && v != nil {
				payload[k] = v
			}
		}
		if model, _ := payload["model"].(string); strings.TrimSpace(model) == "" {
			tag := "text-to-video"
			if img, ok := payload["image"].(string); ok && strings.TrimSpace(img) != "" {
				tag = "image-to-video"
			}
			defModel := g.mcpDefaultMediaModel(p, key, realm, "video", tag)
			if defModel == "" {
				return nil, mcpToolError("HTTP 400: media model required")
			}
			payload["model"] = defModel
		}
		body, err := g.mcpDeepJSONWithRealm(r, p, secret, realm, http.MethodPost, "/v1/videos", payload)
		if err != nil {
			return nil, err
		}
		waitFlag, _ := args["wait"].(bool)
		if !waitFlag {
			return body, nil
		}
		obj, ok := body.(map[string]any)
		if !ok {
			return body, nil
		}
		taskID := mcpTaskID(obj)
		if taskID == "" {
			return body, nil
		}
		timeoutSec := 300.0
		if rawTimeout, ok := args["timeout_seconds"]; ok && rawTimeout != nil {
			switch v := rawTimeout.(type) {
			case json.Number:
				if f, err := v.Float64(); err == nil {
					timeoutSec = f
				}
			case float64:
				timeoutSec = v
			}
		}
		timeoutSec = max(5.0, min(timeoutSec, 900.0))
		deadline := time.Now().Add(time.Duration(timeoutSec * float64(time.Second)))
		for time.Now().Before(deadline) {
			polled, pollErr := g.mcpDeepJSONWithRealm(r, p, secret, realm, http.MethodGet, "/v1/videos/"+url.PathEscape(taskID), nil)
			if pollErr != nil {
				msg := pollErr.Error()
				if strings.HasPrefix(msg, "HTTP 401") || strings.HasPrefix(msg, "HTTP 403") || strings.HasPrefix(msg, "HTTP 404") || strings.HasPrefix(msg, "HTTP 410") {
					return nil, pollErr
				}
			} else if pm, ok := polled.(map[string]any); ok {
				status, _ := pm["status"].(string)
				if mcpFinalStates[strings.ToLower(strings.TrimSpace(status))] {
					return pm, nil
				}
				obj = pm
			}
			select {
			case <-r.Context().Done():
				return nil, mcpToolError("HTTP 499: client canceled while waiting for video task " + taskID)
			case <-time.After(2 * time.Second):
			}
		}
		obj["hint"] = fmt.Sprintf("等待 %d 秒仍未出片，任务仍在后台跑；用 get_video_task 继续查 %s", int(timeoutSec), taskID)
		return obj, nil

	case "get_video_task":
		taskID, _ := args["task_id"].(string)
		if strings.TrimSpace(taskID) == "" {
			taskID = mcpTaskID(args)
		}
		taskID = strings.TrimSpace(taskID)
		if taskID == "" {
			return nil, mcpToolError("task_id 必填")
		}
		return g.mcpDeepJSON(r, p, secret, http.MethodGet, "/v1/videos/"+url.PathEscape(taskID), nil)

	case "strip_watermark":
		encoded, err := json.Marshal(args)
		if err != nil {
			return nil, mcpToolError("invalid strip_watermark arguments")
		}
		sub, err := http.NewRequestWithContext(r.Context(), http.MethodPost, "http://localhost/v1/images/strip-watermark", bytes.NewReader(encoded))
		if err != nil {
			return nil, mcpToolError("internal request failed")
		}
		sub.RemoteAddr = r.RemoteAddr
		sub.Header.Set("Authorization", "Bearer "+secret)
		sub.Header.Set("Content-Type", "application/json")
		rec := newMCPRecorder()
		serveAuxPost(rec, sub, p)
		return mcpDecodeSubResponse(rec)

	default:
		return nil, mcpToolError("没有这个工具：" + name)
	}
}

func mcpImagePayload(args map[string]any, edit bool) (map[string]any, error) {
	prompt, _ := args["prompt"].(string)
	if strings.TrimSpace(prompt) == "" {
		return nil, mcpToolError("prompt 必填，且必须是非空字符串")
	}
	payload := map[string]any{"prompt": prompt}
	for _, k := range []string{"model", "size", "quality", "response_format", "n"} {
		if v, ok := args[k]; ok && v != nil {
			payload[k] = v
		}
	}
	if edit {
		img, exists := args["image"]
		if !exists || img == nil {
			return nil, mcpToolError("image 必填（改图要带输入图）")
		}
		if s, ok := img.(string); ok && strings.TrimSpace(s) == "" {
			return nil, mcpToolError("image 必填（改图要带输入图）")
		}
		if list, ok := img.([]any); ok && len(list) == 0 {
			return nil, mcpToolError("image 必填（改图要带输入图）")
		}
		payload["image"] = img
	}
	return payload, nil
}

func (g *gateway) mcpMediaRealm(r *http.Request, key dispatch.Key, args map[string]any) (string, error) {
	realm := key.Realm
	if realm == "" {
		realm = strings.ToLower(strings.TrimSpace(r.Header.Get("X-Realm")))
	}
	if rawRealm, exists := args["realm"]; exists && rawRealm != nil {
		s, isStr := rawRealm.(string)
		if !isStr {
			return "", mcpToolError("realm 必须是字符串（cn/intl）")
		}
		reqRealm := strings.ToLower(strings.TrimSpace(s))
		if reqRealm != "" {
			if key.Realm != "" && reqRealm != key.Realm {
				return "", mcpToolError(fmt.Sprintf("当前 API Key 已绑定到 %s 出口，不能查询 %s 出口", key.Realm, reqRealm))
			}
			realm = reqRealm
		}
	}
	if realm != "" && realm != "cn" && realm != "intl" {
		return "", mcpToolError("HTTP 400: invalid media realm")
	}
	return realm, nil
}

func (g *gateway) mcpDefaultMediaModel(p *deepPolicy, key dispatch.Key, realm, kind, tag string) string {
	accounts := g.mcpAccounts(p, key, realm, false)
	q := url.Values{"tag": {tag}}
	res := g.deep.auxMedia(p, key, accounts, realm, q, false, sha256.Sum256([]byte(key.Secret)))
	if rows, ok := res["models"].([]map[string]any); ok && len(rows) > 0 {
		if id, ok := rows[0]["id"].(string); ok {
			return id
		}
	}
	// Fallback without tag filter if model lacks the specific tag metadata.
	res = g.deep.auxMedia(p, key, accounts, realm, url.Values{}, false, sha256.Sum256([]byte(key.Secret)))
	if rows, ok := res["models"].([]map[string]any); ok {
		for _, row := range rows {
			tags, _ := row["tags"].([]string)
			for _, t := range tags {
				if kind == "image" && (t == "text-to-image" || t == "image-to-image") || kind == "video" && (t == "text-to-video" || t == "image-to-video") {
					if id, ok := row["id"].(string); ok && id != "" {
						return id
					}
				}
			}
		}
	}
	return ""
}

func (g *gateway) mcpDeepJSON(r *http.Request, p *deepPolicy, secret, method, path string, payload map[string]any) (any, error) {
	return g.mcpDeepJSONWithRealm(r, p, secret, r.Header.Get("X-Realm"), method, path, payload)
}

func (g *gateway) mcpDeepJSONWithRealm(r *http.Request, p *deepPolicy, secret, realm, method, path string, payload map[string]any) (any, error) {
	if p == nil || len(p.Accounts) == 0 {
		return nil, mcpToolError("HTTP 503: no local policy or eligible account")
	}
	var bodyReader io.Reader
	if payload != nil {
		b, err := json.Marshal(payload)
		if err != nil {
			return nil, mcpToolError("invalid tool arguments")
		}
		bodyReader = bytes.NewReader(b)
	}
	sub, err := http.NewRequestWithContext(r.Context(), method, "http://localhost"+path, bodyReader)
	if err != nil {
		return nil, mcpToolError("internal request failed")
	}
	sub.RemoteAddr = r.RemoteAddr
	sub.Header.Set("Authorization", "Bearer "+secret)
	if payload != nil {
		sub.Header.Set("Content-Type", "application/json")
	}
	if realm != "" {
		sub.Header.Set("X-Realm", realm)
	}
	rec := newMCPRecorder()
	g.deepServe(rec, sub)
	return mcpDecodeSubResponse(rec)
}

func mcpDecodeSubResponse(rec *mcpRecorder) (any, error) {
	status := rec.status()
	raw := rec.body.Bytes()
	var parsed any
	if len(bytes.TrimSpace(raw)) > 0 {
		if err := json.Unmarshal(raw, &parsed); err != nil {
			parsed = map[string]any{"raw": string(raw)}
		}
	} else {
		parsed = map[string]any{}
	}
	if status >= 400 {
		return nil, mcpToolError(mcpErrorText(status, parsed))
	}
	return parsed, nil
}
