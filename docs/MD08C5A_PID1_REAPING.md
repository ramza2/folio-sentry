# MD08C5-A — PID1 worker-group zombie reaping (offline)

Base: MD08C4-D Offline release (main 202d774). The reported MiniPC
preflight observed `ORPHAN_STATE=Z KILL_ZERO_EXISTS=True` in a no-init
test container. The full test run had 816 passed / 2 failed; both
failed cases passed with Docker init enabled. This establishes the
test-environment cause, not a real collector PID1 acceptance result.

## Scope

The existing process-group checker ignores zombies in /proc, then uses
killpg(0) conservatively. In a PID namespace with the Python supervisor
as PID1, orphan descendants can remain zombies until explicitly reaped.
For an isolated new-session worker, the supervisor now attempts
nonblocking waitpid only for an exited direct child of itself that is
in the worker group and is not the Popen leader. The ordinary group
check still runs; errors or races do not imply success. Other children
and non-PID1 callers are not reaped by this change. Existing deadline,
signal and exit-status contracts are retained.

The Linux regression uses a separate test subprocess as child subreaper
and exercises the PID1 branch through a test-only predicate override.
It checks a real TERM-ignoring adopted descendant, preservation of the
Popen leader exit code, and preservation of an unrelated zombie. This
is not actual PID-namespace-init or cgroup proof.

## Acceptance before activation

- MiniPC isolated network=none no-init image: Python PID1, real
  adopted descendant exits, exact PID gone, worker exit code preserved,
  no surviving processes/cgroup tasks, and no unexpected reaping.
- Reuse prior C4-C unchanged evidence; rerun affected containment cases
  with the new image. Retain synthetic-only/no-live boundaries.
- Escaped-session descendants, full startup-to-teardown deadline,
  snapshot generation races, immediate schedule/backup revalidation,
  egress and mount identity remain separate C5 gates. This patch does
  not relax process-group checks or prove full namespace cleanup.

Both live HTTPS and the ops launcher remain hard-blocked. No
installation, DB changes, real KIS calls, timer changes, merge or
deployment authorized by this PR.
