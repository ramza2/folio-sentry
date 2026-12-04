# MD08C5-B — linked snapshot consumption (offline)

Base: MD08C5-A merge `21295b1`, post-merge CI #454 SUCCESS.

## Issue

PID1 and the worker already checked a linked snapshot digest. The worker
discarded the validated data when constructing the schedule provider.
The split-root provider then peeked at the observation timestamp and
loaded timer facts separately, allowing generation mixing during refresh.

## Change

- Parse timer facts directly from the validated observation bytes in the
  same linked snapshot as schedule and both last-status payloads.
- In the worker, explicitly propagate the PID1-bound expected digest
  through the runtime builder into the real linked provider.
- Re-read a complete, linked, fresh snapshot on each provider evaluation
  and compare its digest before consuming its bytes. A changed generation
  is UNCLEAR for both markets, even if the new generation is valid.
- Recheck the full ops link before returning schedule facts. The existing
  publisher invalidates the link before replacing payloads and writes the
  new link last. Detect an invalidation or changed link during evaluation.
- Check the observation file's opened FD for type, owner, mode and link
  count, and keep the existing byte limit. Do not redirect linked reads
  through an alternate observation path.
- Preserve legacy single-root/injected test-provider behavior where no
  bound digest is present. Reject a custom provider on the bound path.

## Regression and acceptance

Synthetic scratch fixtures exercise the real linked loader and provider:
no second timer-facts read, link invalidation during evaluation, replacement
by another coherent generation, expired observations, custom timer override,
wrong digest. Hosted CI and exact-head review required.

A new generation is intentionally NOT adopted by a running bound worker.
This may reduce availability when the 30-second publisher refresh overlaps
a run. No automatic retry, new approval, coverage advance, or HTTP replay
is authorized by this patch. The existing durable intent/recovery rules
remain authoritative. C5-C must establish safe run admission, immediate
pre-outbound schedule/backup checks and deadline handling. This check is
not a transactional lock across the final read and subsequent HTTP call,
nor proof of every possible concurrent writer or mount race.

MiniPC integrated synthetic validation, including refresh interleaves and
the actual collector entrypoint, remains C5-E. Live HTTPS and the real
ops launcher stay blocked. No new dependencies, DB migration, systemd
installation, operating configuration changes or deployment.
