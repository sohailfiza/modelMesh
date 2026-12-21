# ADR-0007: API key format and HMAC-SHA256 hashing

**Status:** Accepted (2026-12-22)

## Context
API keys are checked on every request, so verification must be fast. The keys are high-entropy
random secrets, not human passwords, so slow password hashes (argon2, bcrypt) add latency without
adding security.

## Decision
- **Format:** `mm_{env}_{prefix}_{secret}`, where `prefix` is 8 random base62 characters (a
  public lookup handle) and `secret` is 32 random bytes encoded in base62, from the `secrets`
  module.
- **Storage:** `prefix` (unique index) and `HMAC-SHA256(server_pepper, full_key)`. Comparison uses
  `hmac.compare_digest`.
- **Pepper:** comes from a secret file or env var. A rotation is supported through a
  `key_hash_version` column.
- **Auth cache:** successful lookups are cached in Redis for 30 s, keyed by HMAC. Revocation
  deletes the cache entry immediately.

## Consequences
- **+** Verification takes microseconds. A database leak alone (without the pepper) doesn't allow
  offline verification of guessed keys.
- **+** The prefix lets users identify keys in the UI and allows secret-scanning patterns.
- **−** Pepper rotation requires dual verification during migration.
