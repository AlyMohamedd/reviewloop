package main

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"strings"
	"testing"
)

// sign returns the X-Hub-Signature-256 value GitHub would send for body.
func sign(secret, body string) string {
	mac := hmac.New(sha256.New, []byte(secret))
	mac.Write([]byte(body))
	return "sha256=" + hex.EncodeToString(mac.Sum(nil))
}

func TestVerifySignature(t *testing.T) {
	const secret = "test-secret"
	const body = `{"action":"opened","number":42}`
	valid := sign(secret, body)
	digest := strings.TrimPrefix(valid, "sha256=")

	tests := []struct {
		name   string
		secret string
		body   string
		header string
		want   bool
	}{
		{"valid", secret, body, valid, true},
		// The example from GitHub's webhook validation documentation.
		{"github documented vector", "It's a Secret to Everybody", "Hello, World!",
			"sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17", true},
		{"valid for empty body", secret, "", sign(secret, ""), true},
		{"signed with wrong secret", secret, body, sign("other-secret", body), false},
		{"missing header", secret, body, "", false},
		{"no prefix", secret, body, digest, false},
		{"sha1 prefix", secret, body, "sha1=" + digest, false},
		{"uppercase prefix", secret, body, "SHA256=" + digest, false},
		{"prefix only", secret, body, "sha256=", false},
		{"not hex", secret, body, "sha256=" + strings.Repeat("z", 64), false},
		{"truncated digest", secret, body, valid[:len(valid)-2], false},
		{"odd length digest", secret, body, valid[:len(valid)-1], false},
		{"extra bytes", secret, body, valid + "00", false},
		{"trailing garbage", secret, body, valid + "zz", false},
		{"body altered after signing", secret, strings.Replace(body, "42", "43", 1), valid, false},
		{"whitespace added after signing", secret, body + "\n", valid, false},
		{"empty secret", "", body, valid, false},
		{"empty secret, signed with empty key", "", body, sign("", body), false},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			if got := verifySignature([]byte(tt.secret), []byte(tt.body), tt.header); got != tt.want {
				t.Errorf("verifySignature = %v, want %v", got, tt.want)
			}
		})
	}
}
