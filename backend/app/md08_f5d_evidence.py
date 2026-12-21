"""Independent host readback. Persist counters, digests and dates, never tokens or prices."""

from decimal import Decimal
import json
import math
import os

from . import md08_f5d_ops as ops
from .md08_f5d_transition import require


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def fingerprint(value):
    return ops.digest(encode(value))


def prices(values):
    numbers = [Decimal(str(v)) for v in values]
    require(len(numbers) == 5 and all(v.is_finite() for v in numbers), "PRICE")
    fixed = [format(v, "f") for v in numbers]
    return fingerprint([s.rstrip("0").rstrip(".") if "." in s else s for s in fixed])


def database_rows(db, run):
    rows = db.execute("""SELECT session_date,open,high,low,close,volume,
            quality_status='PARTIAL' AND NOT is_final AND source_observed_at IS NULL
        FROM public.price_bar WHERE instrument_id=%s AND timeframe='1d'
        AND price_basis='RAW' AND source='KIS' AND session_date BETWEEN %s AND %s
        ORDER BY session_date LIMIT 101""", (run.instrument, *run.scope()[7:9])).fetchall()
    result = {}
    for day, *values, partial in rows:
        require(partial is True and day.isoformat() not in result, "DB_ROW")
        result[day.isoformat()] = prices(values)
    return result


def ledger(path):
    state = json.loads(ops.read(path, limit=65536))
    times = state["requests"]
    require(type(times) is list and len(times) <= 40 and
            all(type(t) in (float, int) and math.isfinite(t) and t > 0 for t in times)
            and times == sorted(times), "LEDGER")
    return dict(times=times, last=state["last_quote_attempt"],
                token_epoch=state["last_token_attempt"])


def progress(state, run, offset=0):
    p = state.instruments[run.key]
    job = state.job
    index = p.windows.index((run.start, run.end))
    require(job.job_id == run.job and job.approval_id == run.approval and
            job.target_depth == "1Y" and job.approval_scope == "PILOT_1Y_005930_AAPL"
            and p.job_id == run.job and p.instrument_key == run.key
            and (p.target_start, p.target_end) == (run.first, run.last)
            and tuple(p.windows[index]) == (run.start, run.end)
            and p.next_window_index == p.windows_done == index + offset
            and p.http_intent_phase == "NONE" and not p.coverage_verified and not p.history_end_proven,
            "PROGRESS")
    if not offset:
        require(job.state == "RUNNING" and p.state == "RUNNING"
                and p.current_attempt_id == run.attempt, "ATTEMPT")
    else:
        done = index+1 == len(p.windows)
        require(job.state in ("RUNNING", "PROCESSING_COMPLETE") and
                p.processing_complete is done and p.unverified_coverage is True
                and p.state == ("PROCESSING_COMPLETE" if done else "RUNNING")
                and (done or p.current_attempt_id != run.attempt), "ADVANCE")
    return [p.inserted_count, p.unchanged_count, p.conflict_count]


def commit_window(directory, store, run, bars, write):
    """Called under the existing progress lock. No nested lock or post-crash repair."""
    require(ops.ENABLED, "F5D_OFF")
    p = store.load_progress(run.key)
    require(p.job_id == run.job and p.http_intent_phase == "REQUEST_ATTEMPTED"
            and p.current_attempt_id == p.http_intent_attempt_id == run.attempt
            and p.http_intent_window_index == p.windows_done
            and tuple(p.windows[p.windows_done]) == (run.start, run.end), "INTENT")
    delta = {}
    for bar in bars:
        day = bar.session_date.isoformat()
        require(run.start <= day <= run.end and day not in delta, "BAR_DAY")
        delta[day] = prices((bar.open, bar.high, bar.low, bar.close, bar.volume))
    payload = encode(dict(binding=run.uid, rows=delta))
    prefix = directory / ("f5d-" + run.uid)
    ops.once(prefix.with_suffix(".intent"), payload)
    counts = write()
    ops.once(prefix.with_suffix(".commit"), encode([ops.digest(payload), *counts]))
    return counts


def result(run, baseline, current, directory, exit_proven):
    prefix = directory / ("f5d-" + run.uid)
    intent = prefix.with_suffix(".intent")
    commit = prefix.with_suffix(".commit")
    require(baseline["binding"] == current["binding"] == run.uid, "BINDING")
    if not exit_proven:
        require(not any(os.path.lexists(p) for p in (intent, commit)) and
                encode(baseline) == encode(dict(current, observed=baseline["observed"])), "START_UNKNOWN")
        rows = fingerprint(current["rows"])
        return ops.Observation(run.uid, "NONE", 0, rows, rows, "NONE", "UNCHANGED", "NEVER_STARTED")
    payload = ops.read(intent, limit=16384)
    data = json.loads(payload)
    require(data["binding"] == run.uid and encode(data) == payload, "INTENT")
    delta = data["rows"]
    expected = dict(baseline["rows"])
    inserted = len(delta.keys()-expected.keys())
    same = len(delta)-inserted
    require(ops.read(commit) == encode([ops.digest(payload), inserted, same]), "COMMIT")
    for day, value in delta.items():
        require(run.start <= day <= run.end and ops.hex64(value)
                and expected.get(day, value) == value, "CONFLICT")
        expected[day] = value
    a, b, conflicts = baseline["counts"]
    require(current["counts"] == [a+inserted, b+same, conflicts]
            and baseline["other"] == current["other"], "COUNTERS")
    before, after = baseline["ledger"], current["ledger"]
    debit = after["last"]
    require(type(debit) in (int, float) and baseline["observed"] <= debit < run.expiry
            and debit <= current["observed"] and after["token_epoch"] == before["token_epoch"]
            and after["times"] == [t for t in before["times"] if t > debit-86400] + [debit]
            and len(after["times"]) <= 40, "DEBIT")
    return ops.Observation(run.uid, "REQUEST_ATTEMPTED", 1, fingerprint(expected),
                           fingerprint(current["rows"]), "CONFIRMED", "ADVANCED_ONCE", "EXIT_0")
