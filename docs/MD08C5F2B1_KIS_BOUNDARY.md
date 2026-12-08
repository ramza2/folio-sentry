# MD08C5-F2-B1 — KIS address and TLS boundary (offline)

Base 44d0b6b, main CI #468 SUCCESS. First half of F2-B. The existing
F2-A synthetic relay still refuses TCP upstream. No actual DNS resolution,
TCP connection, live KIS call, token request, DB access or production
launcher wiring in this PR.

## Address contract

- The eventual resolver must query exactly openapi.koreainvestment.com,
  port 9443, AF_INET, SOCK_STREAM, IPPROTO_TCP, flags=0.
- Validate the entire returned getaddrinfo list, maximum 32 entries.
  Every tuple must be IPv4/TCP, canonical address, exact port, empty canonname.
  Reject non-global/private, loopback, link-local, multicast, reserved,
  unspecified, shared CGNAT and special-purpose 192.0.0.0/24. No partial
  success if even one answer is unsafe. Return deduplicated canonical IPs
  in original order. DNS answers do not by themselves authenticate KIS.
- For initial integration explicitly choose IPv4 only; IPv6, mapped addresses
  and transition addresses not supported. Future numeric dial must pin the
  selected address, with no re-resolution or alternate address retry.

## TLS boundary

- HTTPSConnection subclass connects only to fixed kis.sock in the supplied
  canonical owner-private directory. Reject symlink, wrong file type/mode,
  changed inode/directory or mismatched Linux peer UID before TLS.
- Fixed KIS SNI, certificate verification and hostname check required.
  Default SSL context uses default trust store; custom CA context is
  test-only and not wired into the runtime. No tunnel, arbitrary hostname
  or fallback to TCP. A single connect attempt, no reconnect.
- Use one absolute monotonic deadline (at most 5 seconds) for socket
  connect and TLS handshake, refresh timeout from remaining budget.
  Close raw/TLS socket on failure; report fixed error codes only.
  This is the connection component, not the existing HTTP allowlist or
  the full request/response timeout controller. No claims of independently
  hard-killing stalled filesystem or SSL calls.
- Test server uses generated ephemeral self-signed fixture certs only.
  The hostname test deliberately trusts the wrong-name certificate and
  verifies hostname rejection; another case verifies trust rejection.

## Validation

32 new pytest cases: address policy (23), real local Unix TLS/HTTP and SNI,
wrong hostname/untrusted certificate, disabled verification, mutated host/
tunnel, invalid socket path, permission/peer mismatch, stalled handshake.
OpenSSL executable is required by the offline test fixture; no new runtime
dependency. Hosted CI required. Actual KIS endpoint, real relay composition,
container RO socket mount and production trust-store integrity remain N/A.

## F2-B2 and activation blockers

Implement a separately supervised, bounded DNS resolver process, validated
numeric TCP dial (single attempt), and dedicated fixed-destination relay
using common pump/limits. Keep live dialing disabled until independently
reviewed activation. Test actual encrypted traffic across the relay, not
only direct fixture Unix TLS. Maintain existing KIS method/path and pilot
binding, ensure default trust store only in the production launcher,
and verify socket identity, deadline and cleanup integration. No generic
CONNECT/SOCKS or client-specified destination. F2-C DB and F2-D launcher
integration, F3 MiniPC proof and explicit activation approval still required.
