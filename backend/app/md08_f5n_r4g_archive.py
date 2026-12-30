"""Independent isolated evidence archive, no timing/refresh/approval authority.

The runner cannot attest its own archive closure. Each copy requires a separate
root-pinned review of the exact source directory snapshot, including original
terminal/monitor records. No missing records are synthesized.
"""
import json
import os
from pathlib import Path
import time

from . import md08_f5d_ops as ops, md08_f5d_site as site
from . import md08_f5n_r4g_trace as trace, md08_f5n_r4g_validation as v
from .md08_f5d_evidence import encode
from .md08_f5d_transition import require

PURPOSE="F5N_R4G_INDEPENDENT_ARCHIVE_REVIEW_V2"


def _input(run):
    require(ops.hex64(run),"R4G_ARCHIVE_RUN")
    path=v.ROOT/("reviewed-archive-input-"+run+".json")
    pin=site._root_pin(path.with_suffix(".sha256"))
    raw=v._read(path,65536)
    value=json.loads(raw)
    require(encode(value)==raw and ops.digest(raw)==pin and
            set(value)=={"purpose","run","source_sha","independent_sha","review","document","bound","production_admission"}
            and value["purpose"]==PURPOSE and value["run"]==run
            and ops.hex64(value["source_sha"]) and ops.hex64(value["independent_sha"]) and value["bound"]["review"]==run
            and value["review"]["approval"] is None and value["production_admission"]=="HOLD",
            "R4G_ARCHIVE_REVIEW_PIN")
    return value,pin


def archive_path(run):
    require(ops.hex64(run),"R4G_ARCHIVE_RUN")
    return Path(trace.VALIDATION_ARCHIVE_ROOT)/("r4g-validation-independent-"+run)


def _sources(run,reviewed):
    source=v.ROOT/("run-"+run)
    raw,pin=trace._read_complete_archive(source,0)
    require(pin==reviewed["source_sha"] and "validation-hold.json" not in raw
            and "validation-inventory.json" not in raw,"R4G_ARCHIVE_SOURCE_PIN")
    # Independent originals must be in a separate, fixed source directory.
    # The worker is not permitted to substitute any root proof/observer bytes.
    independent,independent_pin=trace._read_complete_archive(v.ROOT/("observer-"+run),0)
    require(independent_pin==reviewed["independent_sha"] and not set(raw)&set(independent),
            "R4G_ARCHIVE_INDEPENDENT_PIN")
    from .md08_f5n_r4g_machine import require_live_session_originals
    require_live_session_originals(run, independent)
    return raw,_combine(run,reviewed,raw,independent),pin


def _combine(run,reviewed,raw,independent):
    """Strict source assembly, no observations invented by the publisher."""
    candidate=json.loads(raw["validation-capture.json"])["candidate"]
    phases=("forward",) if candidate["scenario"]=="forward_verified" else ("forward","inverse")
    names={"fault.json","session-ledger-bundle.json","terminal.root-receipt","terminal.witness-review.json"}
    from . import md08_f5n_r4g_fault as fault
    manifest=json.loads(raw["validation-manifest.json"]) if "validation-manifest.json" in raw else None
    if "fault-originals.json" in independent or (manifest is not None and fault.enabled(manifest)):
        require(manifest is not None and "fault-originals.json" in independent,
                "R4G_R9_FAULT_ORIGINALS_REQUIRED")
        names.add("fault-originals.json")
        evidence=fault.archive_material(manifest,candidate,
                         json.loads(independent["sql-forward.root-absence.json"]))
        require(independent["fault-originals.json"]==encode(evidence),"R4G_R9_FAULT_ORIGINALS_DRIFT")
    if candidate["scenario"]=="commit_uncertain_inverse_verified":
        names.update(("pg-commit-observation.json","pg-commit-observer-review.json"))
    for phase in phases:
        names.update(phase+x for x in (".root-proof",".root-proof-attempt",".root-witness"))
        if phase=="inverse" or len(phases)==1:
            names.update(phase+x for x in (".root-catalog",".root-catalog-attempt"))
    from . import md08_f5n_r4g_completion as completion
    # The runner may never supply the independent closure or SQL proof.
    extended={k for k in raw if k.startswith("sql-")}
    if extended or any(k.startswith("sql-") or k==completion.LIFECYCLE for k in independent):
        sql_names={name for phase in phases for name in completion.sql_names(phase)}
        independent_sql={name for name in sql_names if name.endswith(".root-absence.json")}
        require(extended==sql_names-independent_sql,"R4G_R7_SQL_SOURCE_SET")
        names.update(independent_sql|{completion.LIFECYCLE,"terminal.lifecycle-review.json"})
        lifecycle_path=v.ROOT/("lifecycle-review-"+run+".json")
        lifecycle_raw=v._read(lifecycle_path,65536)
        require(independent.get("terminal.lifecycle-review.json")==lifecycle_raw and
                site._root_pin(lifecycle_path.with_suffix(".sha256"))==ops.digest(lifecycle_raw),
                "R4G_R7_LIFECYCLE_REVIEW_PIN")
    from .md08_f5n_r4g_machine import (verify_session_originals, session_ledger,
                                       load_session_inventory, registry_active,
                                       SESSION_MANIFEST)
    final_path = session_ledger(run) / "session-final.json"
    if ("session-final.json" in independent or "session-originals.json" in independent
            or os.path.lexists(final_path)):
        session = verify_session_originals(run, independent)
        require(session is not None, "R4G_R12_SESSION_UNKNOWN")
        names.update(("session-final.json", "session-originals.json"))
    elif registry_active(run) or os.path.lexists(session_ledger(run) / SESSION_MANIFEST):
        manifest = json.loads(raw["validation-manifest.json"])
        load_session_inventory(manifest)
    require(set(independent)==names and "inventory.json" not in raw,
            "R4G_ARCHIVE_INDEPENDENT_SET")
    witness_path=v.ROOT/("witness-review-"+run+".json")
    witness_raw=v._read(witness_path,65536)
    witness_pin=site._root_pin(witness_path.with_suffix(".sha256"))
    require(witness_raw==independent["terminal.witness-review.json"]
            and ops.digest(witness_raw)==witness_pin,"R4G_ARCHIVE_WITNESS_ORIGINAL_PIN")
    combined={**raw,**independent}
    if candidate["scenario"]=="commit_uncertain_inverse_verified":
        from . import md08_f5n_r4g_observer as observer
        manifest=json.loads(raw["validation-manifest.json"])
        original,original_pin=observer._review(manifest)
        require(encode(original)==independent[observer.REVIEW_NAME]
                and ops.digest(independent[observer.REVIEW_NAME])==original_pin,
                "R4G_ARCHIVE_COMMIT_OBSERVER_PIN")
    from .md08_f5n_r4g_sessions import read_validation_bundle
    bundle=read_validation_bundle(run,candidate,
        {k:json.loads(data) for k,data in independent.items() if k.endswith(".root-proof")},
        reviewed["review"])
    require(independent["session-ledger-bundle.json"]==encode(bundle),
            "R4G_ARCHIVE_ORIGINAL_LEDGER_DRIFT")
    # Mechanical inventories only. No missing observation/receipt synthesized.
    validation_names={"validation-manifest.json","validation-reservation.json","validation-complete.json",
              "validation-capture.json","validation-refresh-proof.json","validation-refresh-source.json",
              "validation-catalog-evidence.json","validation-md06-refresh.json","validation-initial-state.json"}
    from .md08_f5n_r4g_terminal import INTENT
    core={k:data for k,data in combined.items() if k not in validation_names|{INTENT,"terminal.root-receipt","terminal.witness-review.json",completion.LIFECYCLE,"terminal.lifecycle-review.json","fault-originals.json","session-final.json","session-originals.json"}
          and not k.startswith("sql-")}
    combined["inventory.json"]=encode({"purpose":trace.ARCHIVE_PURPOSE,"run":run,
           "source_records":{k:ops.digest(data) for k,data in core.items()},
           "late_record":"ABSENT_AT_INDEPENDENT_SOURCE_SCAN","production_admission":"HOLD"})
    records={**combined,"validation-inventory.json":encode({"purpose":v.PURPOSE,"run":run,
            "source_records":{k:ops.digest(data) for k,data in combined.items()},
            "hold_and_late_records":"ABSENT_AT_INDEPENDENT_SOURCE_SCAN","production_admission":"HOLD"})}
    return records


def verify_precompletion(run,root,complete,review,document,bound,guard):
    """Validate the exact future completion bytes before publishing them.
    This is candidate-only, NOT a separately reviewed root archive pin.
    All other bytes must already exist as original runner/observer records.
    """
    require(root==v.ROOT/("run-"+run) and review["approval"] is None,"R4G_R7_PRECOMPLETE_SCOPE")
    guard()
    raw,pin=trace._read_complete_archive(root,0)
    independent,independent_pin=trace._read_complete_archive(v.ROOT/("observer-"+run),0)
    require(not set(raw)&set(independent) and "validation-complete.json" not in raw
            and "validation-hold.json" not in raw and "validation-inventory.json" not in raw
            and any(name.startswith("sql-") for name in raw),"R4G_R7_PRECOMPLETE_SET")
    from .md08_f5n_r4g_machine import (require_live_session_originals, session_ledger,
                                       load_session_inventory, registry_active, SESSION_MANIFEST)
    final_missing = (not os.path.lexists(session_ledger(run) / "session-final.json")
                     and "session-final.json" not in independent)
    if (final_missing and "validation-manifest.json" in raw
            and (registry_active(run) or os.path.lexists(session_ledger(run) / SESSION_MANIFEST))):
        load_session_inventory(json.loads(raw["validation-manifest.json"]))
    else:
        require_live_session_originals(run, independent)
    reviewed={"review":review,"document":document,"bound":bound}
    records=_combine(run,reviewed,{**raw,"validation-complete.json":complete},independent)
    guard()
    result=trace._audit_validation_records(records,pin,review=review,document=document,bound=bound)
    guard()
    require(result["run"]==run and trace._read_complete_archive(root,0)==(raw,pin)
            and trace._read_complete_archive(v.ROOT/("observer-"+run),0)==(independent,independent_pin),
            "R4G_R7_PRECOMPLETE_DRIFT")
    guard()
    return result


def publish_verified_completion(run,root,complete,review,document,bound,guard):
    """Re-read both source trees after exclusive completion publication.

    On post-publication drift the outer reservation writes HOLD; the retained
    completion filename alone cannot authorize reuse or closure.
    """
    guard()
    raw,pin=trace._read_complete_archive(root,0)
    observer=v.ROOT/("observer-"+run)
    independent,independent_pin=trace._read_complete_archive(observer,0)
    from .md08_f5n_ownership import read_record
    originals={name:read_record(root,name) for name in raw}
    require(all(originals[name][0]==data for name,data in raw.items()),"R4G_R8_COMPLETION_DRIFT")
    from .md08_f5n_r4g_machine import require_live_session_originals
    require_live_session_originals(run, independent)
    before=verify_precompletion(run,root,complete,review,document,bound,guard)
    require(trace._read_complete_archive(root,0)==(raw,pin) and
            trace._read_complete_archive(observer,0)==(independent,independent_pin),
            "R4G_R8_COMPLETION_DRIFT")
    guard();ops.once(root/"validation-complete.json",complete)
    after,after_pin=trace._read_complete_archive(root,0)
    require(after=={**raw,"validation-complete.json":complete} and
            all(read_record(root,name)==record for name,record in originals.items()) and
            trace._read_complete_archive(observer,0)==(independent,independent_pin),
            "R4G_R8_COMPLETION_DRIFT")
    # Revalidate independent pins and ledger originals, not just file names.
    records=_combine(run,{"review":review,"document":document,"bound":bound},after,independent)
    result=trace._audit_validation_records(records,after_pin,review=review,document=document,bound=bound)
    require(result["run"]==before["run"]==run and
            trace._read_complete_archive(root,0)==(after,after_pin) and
            trace._read_complete_archive(observer,0)==(independent,independent_pin),
            "R4G_R8_COMPLETION_DRIFT")
    guard()
    return result


def require_r7_records(records):
    """Historical consistency alone cannot qualify a NEW measurement or close
    a prior execution slot. The full audit verifies the contents separately."""
    from . import md08_f5n_r4g_completion as completion
    require(completion.LIFECYCLE in records and "terminal.lifecycle-review.json" in records
            and set(completion.sql_names("forward"))<=set(records),
            "R4G_R7_INDEPENDENT_CLOSURE_REQUIRED")


def _publish(run,guard):
    from .md08_f5n_independent import root_parents
    from . import md08_f5n_deadline as d
    require(os.geteuid()==0 and not d.LIVE_ENABLED and not ops.ENABLED,"R4G_ARCHIVE_SCOPE")
    # This entry is for independent post-run evidence handling ONLY. Never
    # invoke an isolated worker or authorize anything.
    reviewed,input_pin=_input(run)
    raw,records,source_pin=_sources(run,reviewed)
    require_r7_records(records)
    # Validate every original before reserving an output directory.
    trace._audit_validation_records(records,source_pin,review=reviewed["review"],
                                     document=reviewed["document"],bound=reviewed["bound"])
    guard()
    path=archive_path(run)
    root_parents(path.parent)
    require(_input(run)==(reviewed,input_pin) and _sources(run,reviewed)==(raw,records,source_pin),
            "R4G_ARCHIVE_SOURCE_DRIFT")
    path.mkdir(mode=0o700)  # explicit exclusive slot; partial publication remains HOLD
    ops.sync(path.parent)
    for name,data in sorted(records.items()):
        guard()
        require(Path(name).name==name and name not in (".",".."),"R4G_ARCHIVE_NAME")
        ops.once(path/name,data)
    guard()
    copied,pin=trace._read_complete_archive(path,0)
    require(copied==records and _input(run)==(reviewed,input_pin)
            and _sources(run,reviewed)==(raw,records,source_pin),"R4G_ARCHIVE_SOURCE_DRIFT")
    checked=trace.audit_validation_archive(path,expected_pin=pin,review=reviewed["review"],
                                          document=reviewed["document"],bound=reviewed["bound"])
    guard()
    # No root-pin or closure issuance by this publisher.
    return {"scope":"INDEPENDENT_ARCHIVE_CANDIDATE_ONLY","run":run,"archive_sha":pin,
            "source_sha":source_pin,"review_pin":input_pin,"candidate_sha":checked["candidate_sha256"],
            "production_admission":"HOLD"}


def publish_validation_archive(run):
    """Explicit root-only offline entry; no arbitrary paths or auto retry."""
    from .md08_f5n_independent import _bounded_work
    from .md08_f5n_r4g_checker import _remaining
    wall,mono=time.time()+10,time.monotonic()+10
    return _bounded_work(lambda:_publish(run,lambda:_remaining(mono-.2,wall-.2)),
                          wall-.2,mono-.2,hard_end=(wall,mono),return_value=True)


def reviewed_originals(run,archive_sha):
    """A caller-supplied archive digest cannot establish independent closure.
    Require the immutable root review AND the original sources again.
    """
    reviewed,_=_input(run)
    raw,records,_=_sources(run,reviewed)
    complete=raw["validation-complete.json"]
    closure=v.ROOT/("reviewed-closure-"+run+".json")
    data=v._read(closure,65536)
    pin=site._root_pin(closure.with_suffix(".sha256"))
    require(encode(json.loads(data))==data and ops.digest(data)==pin and json.loads(data)=={
        "purpose":"F5N_R4G_INDEPENDENT_CLOSURE_V1","run":run,
        "complete_sha":ops.digest(complete),"archive_sha":archive_sha,
        "worker_reaped":True,"owned_sessions_absent":True,"production_admission":"HOLD"},
        "R4G_ARCHIVE_CLOSURE_PIN")
    checked=verify_prior_archive(run,archive_sha,complete,raw["validation-capture.json"],
                                 raw["validation-reservation.json"])
    require(_sources(run,reviewed)==(raw,records,reviewed["source_sha"])
            and v._read(closure,65536)==data and site._root_pin(closure.with_suffix(".sha256"))==pin,
            "R4G_ARCHIVE_CLOSURE_DRIFT")
    return checked,reviewed


def verify_prior_archive(run,archive_sha,complete,capture,reservation):
    reviewed,_=_input(run)
    raw,records,_=_sources(run,reviewed)
    path=archive_path(run)
    copied,pin=trace._read_complete_archive(path,0)
    require(pin==archive_sha and copied==records and
            raw["validation-complete.json"]==complete and raw["validation-capture.json"]==capture
            and raw["validation-reservation.json"]==reservation,"R4G_PRIOR_ARCHIVE_DRIFT")
    require_r7_records(records)
    checked=trace.audit_validation_archive(path,expected_pin=archive_sha,
        review=reviewed["review"],document=reviewed["document"],bound=reviewed["bound"])
    require(checked["run"]==run and checked["bundle_sha256"]==archive_sha,
            "R4G_PRIOR_ARCHIVE_DRIFT")
    return checked
