"""Envelope encryption of candidate and interview data (V2 task 12, P5-REQ-019, ARCH-INV-09).

- :mod:`envelope`: AES-256-GCM sealing and HMAC-SHA256 blind indexes (pure, no I/O);
- :mod:`keys`: the key-wrapper port (local KEK for local/test, injected KMS otherwise);
- :mod:`service`: per-tenant key provisioning, caching and rotation over ``tenant_data_keys``;
- :mod:`cipher`, :mod:`fields`, :mod:`objects`, :mod:`session`: sealing and opening the protected
  columns and objects from a tenant transaction;
- :mod:`backfill`: encrypting legacy plaintext and re-encrypting after a rotation.
"""
