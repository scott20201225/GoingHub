package main

import (
	"encoding/base64"

	"mime"
	"path"
	"strings"
	"unicode/utf8"
)

// Only inline UTF-8 text is supported. Never dereference a path, URL or file ID.
func protocolTextFile(m protocolObject) (string, error) {
	if m["file_id"] != nil || m["file_url"] != nil || m["url"] != nil {
		return "", errProtocolContent
	}
	name := chatString(m["filename"])
	data := chatString(m["file_data"])
	if data == "" {
		return "", errProtocolContent
	}
	typ, blob, ok := strings.Cut(data, ",")
	if strings.HasPrefix(data, "data:") {
		if !ok || !strings.HasSuffix(typ, ";base64") {
			return "", errProtocolContent
		}
		media, params, err := mime.ParseMediaType(strings.TrimSuffix(typ[5:], ";base64"))
		if err != nil || (!strings.HasPrefix(media, "text/") && media != "application/json" && media != "application/xml") || params["charset"] != "" && !strings.EqualFold(params["charset"], "utf-8") {
			return "", errProtocolContent
		}
	} else {
		switch strings.ToLower(path.Ext(name)) {
		case ".txt", ".md", ".csv", ".json", ".xml", ".yaml", ".yml", ".log", ".tsv":
			blob = data
		default:
			return "", errProtocolContent
		}
	}
	decoded, err := base64.StdEncoding.DecodeString(blob)
	if err != nil && len(blob)%4 != 0 {
		decoded, err = base64.RawStdEncoding.DecodeString(blob)
	}
	text := string(decoded)
	if err != nil || text == "" || !utf8.ValidString(text) || strings.ContainsRune(text, 0) {
		return "", errProtocolContent
	}
	return protocolJoin(name, text), nil
}
