package main

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"log/slog"
	"os"
	"strings"
)

const signaturePrefix = "sha256="

// webhookSecret reads WEBHOOK_SECRET and warns if it is empty.
func webhookSecret() []byte {
	secret := os.Getenv("WEBHOOK_SECRET")
	if secret == "" {
		slog.Warn("WEBHOOK_SECRET is empty; every webhook will be rejected")
	}
	return []byte(secret)
}

// verifySignature reports whether header, an X-Hub-Signature-256 value, is
// "sha256=" followed by the hex HMAC-SHA256 of body keyed with secret. An empty
// secret verifies nothing.
func verifySignature(secret, body []byte, header string) bool {
	if len(secret) == 0 {
		return false
	}
	digest, found := strings.CutPrefix(header, signaturePrefix)
	if !found {
		return false
	}
	got, err := hex.DecodeString(digest)
	if err != nil {
		return false
	}
	mac := hmac.New(sha256.New, secret)
	mac.Write(body)
	// hmac.Equal compares in constant time.
	return hmac.Equal(got, mac.Sum(nil))
}
