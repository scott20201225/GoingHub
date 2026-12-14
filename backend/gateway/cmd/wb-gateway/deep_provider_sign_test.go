package main

import (
	"net/http"
	"net/http/httptest"
	"testing"
)

// Golden output from wb_codearts_crypto.sign_request with fixed synthetic credentials.
func TestDeepProviderSignature(t *testing.T) {
	req := httptest.NewRequest("POST", "https://example.invalid:8443/a%20b/!~?q=two+words&b=0&q=%2F&empty", nil)
	req.Header.Set("App-Id", "CodeAgent3.0")
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "text/event-stream")
	cred := map[string]string{"access_key_id": "fixture-ak", "secret_access_key": "fixture-sk", "security_token": "fixture-token"}
	err := providerSign(req, []byte(`{"model":"fixture"}`), cred, "20261214T010203Z")
	const want = "SDK-HMAC-SHA256 Access=fixture-ak, SignedHeaders=accept;app-id;content-type;host;x-auth-token;x-sdk-content-sha256;x-sdk-date;x-security-token, Signature=e5dc8f678acc3a3e4ae404ab276f4fa2df5d3a799e554a187db15252d0cbb946"
	if err != nil || req.Header.Get("Authorization") != want {
		t.Fatalf("Python signature mismatch %v %s", err, req.Header.Get("Authorization"))
	}
}

func TestDeepProviderNoSigningKey(t *testing.T) {
	g, a := providerFixture(t, "codearts", func(http.ResponseWriter, *http.Request) { t.Error("unsigned request") })
	delete(a.Signing, "secret_access_key")
	w := httptest.NewRecorder()
	_, status, err := g.deepProvider(w, httptest.NewRequest("POST", "/", nil), a, "chat", providerInput(t, providerChatFixture), "glm")
	if status != 502 || err == nil || w.Body.Len() != 0 {
		t.Fatal("missing key did not fail closed")
	}
}
