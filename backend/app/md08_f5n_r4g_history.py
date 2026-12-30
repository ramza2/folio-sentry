"""Independent R4-F-R2 journal re-read. No refresh, approval, or publication."""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import stat

from .md08_f5d_transition import require

ROOT = Path("/home/ramza/.foliosentry-archive/evidence/f5n-r4f-r2-3fa5cccf")
PIN = "eb1d0c72d83f1c21d9e284116265f246c51d327e356dcef0c58d52b9c473c4be"
SOURCE_COMMIT = "3fa5cccf5c35899936c6e4641e4eca729cd34723"
CURRENT = {
    "md06-host-observation.json": "1bf119e6fa24d949bebc1d6d1269ca6008ea9be03bf4022d9447cc1b5c099f53",
    "md06-last-KR.json": "75bd710c9aab81e73370ab0c1c1ac85f749ddd55f41ad2fe7a6106c10990038c",
    "md06-last-US.json": "eba392503088c2d9396586b13f4813924bf0b89a211137771f25e31c2089e516",
    "md06-ops-link.json": "1678592d09d94384f7c7cba9ec8cfb68cba8878d8784f96ecc3f124afb36441d",
    "md06-ro-generation.json": "4e9ab3507edfa1e0cf976277853a88557fc8955e7ac2aba9616fe7478b2aec81",
    "md06-schedule.json": "ad89a38daa91a8ecd88d47e0343897b57650c044a52d39b65ae4c54450258cf7",
}
ARCHIVES = {
    "projection-prior": {"md06-last-KR.json", "md06-last-US.json", "md06-ro-generation.json", "md06-schedule.json"},
    "observation-prior": {"md06-host-observation.json", "md06-ops-link.json"},
}
RECORDS = {"run-start.json", "exchange-intent.json", "verification.json", "result.json"}


def signature(s):
    return (s.st_dev, s.st_ino, s.st_uid, s.st_gid, s.st_mode,
            s.st_nlink, s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def canonical(value):
    # R2 journal uses its own newline-terminated UTF-8 serialization.
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)+"\n").encode()


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _snapshot(root, uid):
    """Fixed shape, no-atime, dirfd-relative/no-follow reads; stable all metadata."""
    require(root.is_absolute() and root.resolve(strict=True) == root, "R4G_JOURNAL_PATH")
    dirs, files, raw = {}, {}, {}
    with ExitStack() as stack:
        def directory(name, parent=None):
            fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW |
                         os.O_NOATIME | os.O_CLOEXEC, dir_fd=parent)
            stack.callback(os.close, fd)
            s = os.fstat(fd)
            require(s.st_uid == uid and stat.S_IMODE(s.st_mode) == 0o700,
                    "R4G_JOURNAL_DIRECTORY")
            return fd, signature(s)

        def record(fd, prefix, name, cap):
            file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NOATIME |
                           os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
            with os.fdopen(file, "rb") as stream:
                s = os.fstat(stream.fileno())
                require(stat.S_ISREG(s.st_mode) and s.st_uid == uid and s.st_nlink == 1
                        and stat.S_IMODE(s.st_mode) == 0o600 and 0 < s.st_size <= cap,
                        "R4G_JOURNAL_FILE")
                data = stream.read(cap+1)
                sig = signature(s)
                require(len(data) == s.st_size and sig == signature(os.fstat(stream.fileno()))
                        == signature(os.stat(name, dir_fd=fd, follow_symlinks=False)),
                        "R4G_JOURNAL_RACE")
            key = prefix+name
            files[key] = (sig, sha(data))
            raw[key] = data

        fd, first = directory(root)
        require(set(os.listdir(fd)) == RECORDS | set(ARCHIVES), "R4G_JOURNAL_SET")
        children = {}
        for name, names in ARCHIVES.items():
            child, sig = directory(name, fd)
            children[name] = child
            dirs[name] = sig
            require(set(os.listdir(child)) == names, "R4G_JOURNAL_ARCHIVE_SET")
            for key in sorted(names):
                record(child, name+"/", key, 16384)
        for name in sorted(RECORDS):
            record(fd, "", name, 1048576)
        for name, child in children.items():
            require(set(os.listdir(child)) == ARCHIVES[name] and dirs[name] ==
                    signature(os.fstat(child)) == signature(os.stat(name, dir_fd=fd, follow_symlinks=False)),
                    "R4G_JOURNAL_RACE")
        for key, (sig, _) in files.items():
            parts = key.split("/")
            parent = fd if len(parts) == 1 else children[parts[0]]
            require(sig == signature(os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)),
                    "R4G_JOURNAL_RACE")
        require(first == signature(os.fstat(fd)) == signature(root.lstat())
                and set(os.listdir(fd)) == RECORDS | set(ARCHIVES)
                and root.resolve(strict=True) == root, "R4G_JOURNAL_RACE")
    return sha(canonical(dict(directory=first, dirs=dirs, files=files))), files, raw


def _review(root, pin, current, uid):
    digest, files, raw = _snapshot(root, uid)
    require(digest == pin, "R4G_R2_JOURNAL_PIN")
    documents = {name: json.loads(raw[name]) for name in RECORDS}
    require(all(canonical(value) == raw[name] for name, value in documents.items()),
            "R4G_R2_JOURNAL_CANONICAL")
    start, intent, verification, result = (documents[n] for n in
        ("run-start.json", "exchange-intent.json", "verification.json", "result.json"))
    require(start["purpose"] == "F5N_R4F_R2_MD06_PREPARATION_NOT_DB_APPROVAL"
            and start["source_commit"] == SOURCE_COMMIT and start["refresh_limit"] == 1
            and start["automatic_retry"] is False and start["production_admission"] == "HOLD",
            "R4G_R2_JOURNAL_START")
    require(result["result"] == "PASS_PREPARATION_WITH_DEFERRED_GATES"
            and result["code"] == "NONE" and result["refresh_attempts"] == 1
            and result["forward_exchange_returns"] == 6 and result["reverse_exchange_returns"] == 0
            and result["inverse_status"] == "NOT_NEEDED" and result["accepted"] is True
            and result["post_verified"] is True and result["source_verified"] is True
            and result["actual_db_transition_attempts"] == 0 and result["automatic_retry"] is False
            and result["production_admission"] == "HOLD", "R4G_R2_JOURNAL_RESULT")
    require(intent["method"] == "RENAME_EXCHANGE" and intent["no_retry"] is True
            and verification["prior_inodes_preserved"] is True and verification["baseline"] == "PASS"
            and verification["production_admission"] == "HOLD"
            and verification["acceptance"] == "PROVISIONAL_UNTIL_FENCES_AND_RESULT"
            and intent["common_clock"] == verification["common_clock"]
            and start["prior_md06"] == intent["old"]
            and start["canonical_source"] == intent["source"] == verification["canonical_source"],
            "R4G_R2_JOURNAL_LINK")
    require(set(verification["current"]) == set(verification["prior"]) == set(current)
            and set(intent["new"]) == set(intent["old"]) == set(current)
            and len(intent["order"]) == 6 and set(intent["order"]) == set(current),
            "R4G_R2_JOURNAL_SIX")
    for name, expected in current.items():
        old, new = intent["old"][name], intent["new"][name]
        prior, published = verification["prior"][name], verification["current"][name]
        folder = next(k for k, names in ARCHIVES.items() if name in names)
        sig, hash_ = files[folder+"/"+name]
        # rename exchange changes ctime; exact original inode and bytes remain.
        require(list(sig) == prior["identity"] and hash_ == prior["sha256"] == old["sha256"]
                and prior["identity"][:-1] == old["identity"][:-1]
                and published["identity"][:-1] == new["identity"][:-1]
                and published["sha256"] == new["sha256"] == expected,
                "R4G_R2_JOURNAL_ORIGINAL")
    return {"journal_sha256": digest, "source_commit": SOURCE_COMMIT,
            "current_sha256": dict(current), "production_admission": "HOLD",
            "scope": "HISTORICAL_PREPARATION_ONLY",
            "timing_evidence": False, "refresh_evidence": False}


def review_r2():
    """Only the operator-pinned original journal; no configurable live path."""
    return _review(ROOT, PIN, CURRENT, 1000)
