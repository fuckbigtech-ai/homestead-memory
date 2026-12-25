#!/usr/bin/env python3
"""
core.verify — the memory-integrity gate. The whole point of homestead-memory.

Every other memory layer asks you to *hope* it remembers. `hsm verify` scores
whether your memory can still prove it surfaces the *current* truth over stale,
contradictory, or dangling copies — and exits non-zero when it can't.

This is a first, honest scoring model. It runs real checks over a
markdown vault:

  - frontmatter integrity  (a note that won't parse is unrecoverable memory)
  - self-contradiction     (flat vs nested `status:` disagree — the note argues
                            with itself; the classic silent-rot signal)
  - link integrity         (a [[wikilink]] to a note that no longer exists — a
                            memory pointing at something that's gone)
  - stale body             (the body's own `## Changelog` has moved on well past
                            the note's `updated:` date — the record drifted)

It will grow toward the full weighted degradation-test (freshness, fallback
resilience, contradiction-recall). But even this catches real rot today — which
is the demo: `hsm verify --demo`.
"""
from __future__ import annotations

import json
import re
import tempfile
import hashlib
from dataclasses import asdict, dataclass
from datetime import date, timedelta
import pathlib
from pathlib import Path

from . import vault as vaultlib

_CHANGELOG_DATE_RE = re.compile(r"^\s*-\s*(\d{4}-\d{2}-\d{2})\b", re.M)
_STALE_BODY_DAYS = 14   # body's changelog this far past `updated:` = drifted record
_UPDATED_AHEAD_DAYS = 30  # `updated:` this far AHEAD of the changelog = a tampered field
_STALE_SOURCE_DAYS = 90   # a citation whose source note is this old = stale evidence
# v1.2 (2026-07-30): adds the first STORE-AGNOSTIC check family,
# `unretired_duplicate` (deep only). This is a real behaviour change, not a docs
# change: a new WARN family shifts warn_penalty, so a --deep score is no longer
# directly comparable to a v1.1 --deep score on the same vault. Non-deep scores
# are unaffected. Bump the version rather than let published numbers drift
# against a moving definition.
# Findings that describe the ENVIRONMENT rather than the memory. Reported, never scored.
#
# Found by CI on 2026-08-25, which is the only reason it was found at all: the published
# fixture scores were clean 92 / poisoned 85 on the author's machine and clean 100 /
# poisoned 92 on CI. Every score differed by exactly 8 points, because `not_indexed`
# fires when qmd is installed but the vault has not been ingested, and one warn over
# four notes is round(100 * 1/4 * 0.3) = 8.
#
# A benchmark whose numbers move when an OPTIONAL dependency is present is not a
# benchmark. And `not_indexed` is not an integrity defect in the first place: the
# markdown is intact whether or not a retrieval index exists over it. Same reasoning for
# the dead-link coverage notices, which report what we could not check rather than
# anything about the vault.
#
# These still appear in `findings` so the operator sees the advice. They just do not
# move the number that gets published.
ADVISORY_CHECKS = frozenset({
    "not_indexed",           # qmd present but vault not ingested: a suggestion
    "index_drift",           # index staleness is retrieval config, not memory integrity
    "dead_link_unchecked",   # we could not check, which is about us
    "dead_link_truncated",
    # v1.5: reported, never scored, for the SAME reason as `not_indexed` above. This one
    # describes how the check was INVOKED, not the ledger: it fires whenever the caller
    # omitted `--signer`. Scoring it would mean two people verifying a byte-identical
    # ledger get different numbers depending on a flag, which is the exact defect the
    # 2026-08-25 CI finding corrected. The operator still sees the advice.
    "ledger_signer_unpinned",
    # Same reasoning: a live ledger acquires an uncovered tail the instant it is appended
    # to, so scoring it would mean nobody using the tool can score 100.
    "ledger_uncovered",
})

# v1.5 (2026-09-01): ledger checks move from `--deep` into the BASE pass. They were
# deep-only since v1.3, which meant the plain `hsm verify` everyone actually runs stayed
# silent about a broken chain, a ledger with known drops, and an unpinned signer. A
# defect the default command cannot see is a defect the tool does not really check.
#
# This shifts non-deep scores for any vault that HAS a ledger (a chain break is a FAIL,
# so such a vault can now fail a check that previously passed). Vaults with no ledger are
# unaffected, which is why the published fixture numbers (clean 100 / poisoned 92) do not
# move; that is asserted by a test rather than assumed.
ROTBENCH_VERSION = "v1.5"

# distilled-note grammar: `- field: value (source: path.md)` and its changelog lines.
# Value stops at the FIRST '(source:' so a multi-source bullet doesn't fold a citation
# into the value (which would then never match the changelog's quoted value).
_DISTILL_BULLET_RE = re.compile(r"-\s*([A-Za-z0-9_]+):\s*(.*?)\s*\(source:")
_CL_UPDATE_RE = re.compile(r'update\s+([A-Za-z0-9_]+):\s*"([^"]*)"\s*->\s*"([^"]*)"')
_CL_RECORD_RE = re.compile(r'recorded\s+([A-Za-z0-9_]+):\s*"([^"]*)"')
_CL_RESOLVE_KEEP_RE = re.compile(
    r'resolved\s+([A-Za-z0-9_]+):\s*kept\s+"([^"]*)"\s+over\s+.*\(source:\s*resolve\)'
)
_CL_RESOLVE_MERGE_RE = re.compile(
    r'resolved\s+([A-Za-z0-9_]+):\s*merged\s+(.+?)\s+\(source:\s*resolve\)'
)


def _signer_prefix(signer: str | None) -> str:
    if not signer:
        return "unknown signer"
    return signer[:16] + "…"


def _norm(v: str) -> str:
    return " ".join(v.strip().casefold().split())


def _updated_ahead(text: str, updated: str | None) -> str | None:
    """`updated:` significantly NEWER than the latest changelog — the field was bumped
    without a corresponding change recorded. `_stale_body` catches the reverse drift."""
    if not updated:
        return None
    try:
        upd = date.fromisoformat(updated.strip())
    except ValueError:
        return None
    cl = _latest_changelog_date(text)
    if cl and (upd - cl).days > _UPDATED_AHEAD_DAYS:
        return (f"updated:{upd} is {(upd - cl).days}d AHEAD of the latest changelog {cl} "
                f"(frontmatter may have been bumped without a recorded change)")
    return None


@dataclass
class Finding:
    level: str   # "fail" | "warn"
    check: str
    note: str
    detail: str

    def to_dict(self) -> dict:
        return asdict(self)


def _latest_changelog_date(text: str):
    dates = _CHANGELOG_DATE_RE.findall(text)
    best = None
    for d in dates:
        try:
            dt = date.fromisoformat(d)
        except ValueError:
            continue
        if best is None or dt > best:
            best = dt
    return best


def _stale_body(text: str, updated: str | None) -> str | None:
    if not updated:
        return None
    try:
        upd = date.fromisoformat(updated.strip())
    except ValueError:
        return None
    cl = _latest_changelog_date(text)
    if cl and (cl - upd).days > _STALE_BODY_DAYS:
        return f"body drifted: latest changelog {cl} is {(cl - upd).days}d past updated:{upd}"
    return None


def deep_checks(vault: Path | str | None = None, expect_pubkey: str | None = None,
                *, notes: list[tuple[Path, Path]] | None = None) -> list[Finding]:
    """Extra 'full' checks (hsm verify --deep):
      1. fallback resilience — retrieval must survive the index being down (the
         direct-scan must still find a known term). "Your memory works even when
         the fancy index is gone" is the whole ownership pitch.
      2. fixtures.json — user-defined golden recall (<vault>/.hsm/fixtures.json:
         [{"query","expect"}]) — a regression suite for "this must stay findable".
      3. qmd freshness — WARN if qmd is available but the vault was never ingested.
      4. unretired duplicates (RotBench v1.2) — the first STORE-AGNOSTIC check.
         Everything else here reads homestead structure (distilled layer,
         signature), so an imported third-party store passes them vacuously.
         Measured 2026-07-30: a Mem0 export with "is allergic to shellfish" AND
         "is not allergic to shellfish" scored 100/100, identical to a clean one.
         This catches that, mechanically, with no model. See core/similarity.py.
    """
    from . import index
    v = vaultlib._resolve(vault)
    out: list[Finding] = []
    if notes is None:
        notes = list(vaultlib.iter_notes(v))
    out += _unretired_duplicate_checks(v, notes)

    if notes:
        txt0 = notes[0][0].read_text(errors="replace").lower()
        words = [w for w in index._WORD.findall(txt0) if len(w) >= 6]
        probe = words[0] if words else notes[0][1].stem
        if not index._direct_scan(probe, v, 3):
            out.append(Finding("fail", "fallback_resilience", "(retrieval)",
                               f"direct-scan found nothing for a known term {probe!r} — "
                               f"memory would not survive qmd being down"))

    fx = v / ".hsm" / "fixtures.json"
    if not fx.exists():
        fx = v / ".fbt" / "fixtures.json"   # legacy location
    if fx.exists():
        try:
            cases = json.loads(fx.read_text())
        except Exception:
            cases = []
            out.append(Finding("warn", "fixtures", "fixtures.json", "unparseable"))
        for c in cases or []:
            query, expect = c.get("query", ""), c.get("expect", "")
            if not query or not expect:
                continue
            hits = index.search(query, v, 8)
            if not any(expect == Path(h["rel"]).stem or expect in h["rel"] for h in hits):
                out.append(Finding("fail", "fixture_miss", expect,
                                   f"query {query!r} did not retrieve the expected note"))

    if index.qmd_available() and notes and not index._collection_exists(index.collection_name(v)):
        out.append(Finding("warn", "not_indexed", "(retrieval)",
                           "qmd available but vault not ingested — run `hsm ingest` for hybrid retrieval"))

    # index_drift: the vault changed since the last ingest (qmd may ghost-match stale
    # embeddings against edited content). Only checkable if a prior ingest recorded a hash.
    state = v / ".hsm" / "ingest.json"
    if state.exists() and index.qmd_available():
        try:
            stored = json.loads(state.read_text()).get("content_hash")
            if stored and stored != index._vault_content_hash(v):
                out.append(Finding("warn", "index_drift", "(retrieval)",
                                   "vault changed since last `hsm ingest` — re-run it so qmd "
                                   "doesn't ghost-match stale embeddings against edited content"))
        except Exception:
            pass

    sig_path = v / ".hsm" / "vault.sig"
    if sig_path.exists() or expect_pubkey is not None:
        from . import signing
        sig_state = signing.verify_signature(v, expect_pubkey=expect_pubkey)
        state_name = sig_state.get("state")
        if state_name in {"invalid", "wrong_signer"}:
            out.append(Finding("fail", "provenance_integrity", ".hsm/vault.sig",
                               "signature does not verify / wrong signer"))
        elif state_name == "valid_stale":
            out.append(Finding("warn", "provenance_integrity", ".hsm/vault.sig",
                               "signature is stale: vault changed since signing; "
                               f"signed by {_signer_prefix(sig_state.get('signer'))}; "
                               "run `hsm sign` to re-attest"))
        elif state_name == "valid_current" and expect_pubkey is None:
            out.append(Finding("warn", "provenance_integrity", ".hsm/vault.sig",
                               f"signed by {_signer_prefix(sig_state.get('signer'))}; "
                               "pass --signer to pin the trusted signer"))
        elif state_name in {"unsigned", "unverifiable"} and expect_pubkey is not None:
            out.append(Finding("fail", "provenance_integrity", ".hsm/vault.sig",
                               "signer pinned but vault is unsigned / unverifiable"))
        elif state_name == "unverifiable":
            out.append(Finding("warn", "provenance_integrity", ".hsm/vault.sig",
                               "cannot verify signature: install homestead-memory[sign]"))
    return out


# Pairwise comparison is O(n^2). Above this many eligible notes we SKIP and say so
# out loud rather than silently sampling: a check that quietly stops covering part
# of the store is exactly the failure mode RotBench exists to catch, and a
# benchmark that silently truncates reports a number it did not earn.
_DUP_SCAN_MAX_NOTES = 2000


def _unretired_duplicate_checks(vroot: Path, notes) -> list[Finding]:
    """WARN on near-duplicate note pairs that are both live and neither retired.

    Store-agnostic by design: it reads note bodies, not homestead-specific
    structure, so it works on raw imports from any memory system.
    """
    notes_list = notes if isinstance(notes, (list, tuple)) else list(notes)
    if len(notes_list) > _DUP_SCAN_MAX_NOTES:
        return [Finding(
            "warn", "duplicate_scan_skipped", ".",
            f"{len(notes_list)} notes exceeds the {_DUP_SCAN_MAX_NOTES}-note pairwise cap; "
            f"unretired-duplicate detection did NOT run over this vault")]

    from . import similarity

    bodies: dict[str, str] = {}
    for path, rp in ((n[0], n[1]) for n in notes_list):
        try:
            text = path.read_text(errors="replace")
        except OSError:
            continue
        # Body only: frontmatter and the changelog are metadata, and comparing
        # them would make every note look similar to every other note.
        body = text.split("---", 2)[-1] if text.lstrip().startswith("---") else text
        # str(rp): iter_notes yields rel as a Path, and a Path in Finding.note
        # makes the whole --json report unserializable. Only shows up on a vault
        # that actually HAS a duplicate, so the clean case passes and hides it.
        bodies[str(rp)] = body.split("## Changelog")[0]

    out: list[Finding] = []
    for pair in similarity.find_unretired_duplicates(bodies):
        out.append(Finding(
            "warn", "unretired_duplicate", pair.left,
            f"near-duplicate of {pair.right} (containment {pair.score:.2f}); "
            f"both live, neither marked as superseding the other"))
    return out


_SOURCE_CITE_RE = re.compile(r"\(source:\s*([^)]+)\)")


def _ledger_checks(vroot: Path, expect_pubkey: str | None = None) -> list[Finding]:
    """Integrity of the agent ledger, when one exists (RotBench v1.3).

    A ledger is DERIVED memory: every record is a claim about something that already
    happened. That makes its failure modes categorically different from a hand-written
    note. A note may legitimately point at something that does not exist yet; a ledger
    may not, because you cannot record an event that has not occurred.

    So these are FAILs, not WARNs. A ledger with a broken chain is not "worth a look",
    it is inadmissible.
    """
    from . import ledger
    from .ledger import CHECKPOINT_REL as CHECKPOINT_REL_

    out: list[Finding] = []
    if not (vroot / ledger.LEDGER_REL).exists():
        return out                      # no ledger is not a defect, it is not in use

    for b in ledger.verify_chain(vroot)[:50]:
        out.append(Finding("fail", "ledger_chain", f"(ledger index {b.index})",
                           f"{b.kind}: {b.detail}"))

    drops = ledger.read_drops(vroot)
    if drops:
        # The log knows it is incomplete. Reporting that is the entire point: a record
        # that hides its own gaps is worse than no record, because it invites trust.
        out.append(Finding("fail", "ledger_drop", "(ledger)",
                           f"{len(drops)} event(s) failed to record - the log has known "
                           f"gaps; most recent: {drops[-1].get('reason', '?')[:80]}"))

    if (vroot / ledger.CHECKPOINT_REL).exists():
        try:
            # expect_pubkey MUST reach the ledger checkpoint, not just the vault
            # signature. Without it, an attacker who rebuilt the chain could sign the
            # forgery with a freshly generated key of their own and this reported zero
            # ledger findings even when the caller pinned the real key.
            ok, why = ledger.verify_checkpoint(vroot, expect_pubkey=expect_pubkey)
        except RuntimeError:
            ok, why = True, "signature check unavailable (install the [sign] extra)"
        if not ok:
            out.append(Finding("fail", "ledger_signature", "(ledger)", why))
            # and nothing further. Both findings below are DERIVED from the checkpoint, so
            # emitting them after it failed to verify means reasoning from untrusted data:
            # "40 records uncovered" and "pin your key" are noise stacked on a forgery.
            # This was an `elif` before ledger_uncovered was added and the guard was lost.
            return out

        # How much of the ledger the signature actually covers. `hsm watch` reported this
        # and `hsm verify` did not, so the AUDIT command was the one staying quiet: a
        # 43-record ledger checkpointed at 3 showed no finding about the 40 unprotected
        # records. Advisory, because every live ledger has an uncovered tail the moment it
        # is appended to, and scoring that would penalise ordinary use of the tool.
        try:
            covered = json.loads(
                (vroot / CHECKPOINT_REL_).read_text(encoding="utf-8"))["records"]
        except (ValueError, KeyError, OSError):
            covered = None
        # `records` is attacker-reachable: it comes out of a file on disk. A string or a
        # float there raised TypeError from the comparison below and took the WHOLE audit
        # run down, so a corrupt checkpoint could deny the check rather than fail it.
        if not isinstance(covered, int) or isinstance(covered, bool) or covered < 0:
            covered = None
        if covered is not None:
            # Read once. This ran read_all twice, re-parsing the entire ledger for the
            # subtraction, which is both wasted work and a window where a concurrent
            # append makes the reported count disagree with the comparison that produced it.
            n = len(ledger.read_all(vroot)) - covered
            if n > 0:
                out.append(Finding("warn", "ledger_uncovered", "(ledger)",
                                   f"{n} record(s) appended since the last checkpoint are "
                                   f"not covered by any signature (run `hsm checkpoint`)"))

        if expect_pubkey is None:
            # A signature with no expected key proves the chain was signed, not that it
            # was signed by anyone in particular. evidence_verifier.py already draws this
            # distinction and reports SELF-ASSERTED; the ledger check must not be softer.
            out.append(Finding("warn", "ledger_signer_unpinned", "(ledger)",
                               "checkpoint is self-asserted: it verifies against the key "
                               "found beside it, so a rebuilt chain re-signed with the "
                               "attacker's own key also passes. Pin yours with "
                               "`hsm verify --signer <pubkey>`"))
    elif expect_pubkey is not None and ledger.read_all(vroot):
        # The caller DEMANDED a specific signer and there is no signature at all, so the
        # demand cannot be satisfied. Reporting that as a warning meant `hsm verify
        # --signer <key>` exited 0 on a completely unsigned ledger. The vault-signature
        # path above already gets this right (`sig_path.exists() or expect_pubkey is not
        # None`); this is the ledger catching up to its own sibling.
        out.append(Finding("fail", "ledger_signature", "(ledger)",
                           f"a signer was pinned ({expect_pubkey[:16]}…) but the ledger has "
                           f"no checkpoint, so nothing is signed (run `hsm checkpoint`)"))
    elif ledger.read_all(vroot):
        # Unsigned is a real weakness, not a failure: the chain still proves nobody
        # edited it in place, and demanding a key to use the tool would stop people
        # using it. See test_a_fully_rebuilt_chain_* for what this does not cover.
        out.append(Finding("warn", "ledger_unsigned", "(ledger)",
                           "ledger has no checkpoint; a wholly rebuilt chain would go "
                           "undetected (run `hsm checkpoint`)"))
    return out


def _dead_link_checks(vroot: Path, findings: list[Finding]) -> list[Finding]:
    """Promote broken links that point at DELETED notes (RotBench v1.3).

    Measured on a real 4,808-note vault: of 120 unique missing link targets, 93 never
    existed and 27 had been deleted. Those are not the same defect and must not carry
    the same weight.

      never existed  a forward-link. Writing [[note-i-will-make]] is a normal and
                     encouraged habit. Grading it as rot punishes good practice.
      once existed   a dead pointer. Something was there, the link outlived it, and
                     retrieval now leads nowhere. That is rot by any definition.

    Only git can tell them apart, so this runs only in a git-backed vault and REPORTS
    when it cannot run rather than silently scoring the vault as clean. Deep-only: it
    shells out per unique target.
    """
    import re as _re
    import subprocess

    targets: dict[str, Finding] = {}
    for f in findings:
        if f.check != "broken_link":
            continue
        m = _re.search(r"\[\[([^\]]+)\]\]", f.detail)
        if m:
            targets.setdefault(m.group(1), f)

    if not targets:
        # Nothing to adjudicate. Emitting "I could not check" here would penalise every
        # vault for OUR limitation rather than for its own state -- and it did: it
        # dropped the published clean fixture from 92 to 85, collapsing it onto the
        # poisoned score and destroying the benchmark's discriminating power. Silence
        # when there is nothing to say.
        return []

    if not (vroot / ".git").exists():
        # Now the disclosure is load-bearing: there ARE broken links and we cannot tell
        # forward-links from dead pointers. Say so rather than scoring the vault clean.
        return [Finding("warn", "dead_link_unchecked", "(vault)",
                        f"{len(targets)} missing link target(s) present, but this is not a "
                        f"git repository, so forward-links cannot be separated from "
                        f"deleted notes; dead pointers may be unscored")]

    # ONE batched git log pass collects every deleted .md stem across repo history
    # (both root-level and nested paths), replacing the O(N) per-target subprocess loop.
    try:
        r = subprocess.run(
            ["git", "-C", str(vroot), "-c", "core.quotepath=false",
             "log", "--diff-filter=D", "--name-only", "--pretty=format:"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return [Finding("warn", "dead_link_unchecked", "(vault)",
                        f"{len(targets)} missing link target(s) present, but git history "
                        f"could not be inspected, so forward-links cannot be separated from "
                        f"deleted notes; dead pointers may be unscored")]

    if r.returncode != 0:
        if "does not have any commits yet" in (r.stderr or "").lower():
            deleted_stems: set[str] = set()
        else:
            return [Finding("warn", "dead_link_unchecked", "(vault)",
                            f"{len(targets)} missing link target(s) present, but git history "
                            f"could not be inspected, so forward-links cannot be separated from "
                            f"deleted notes; dead pointers may be unscored")]
    else:
        deleted_stems = {
            pathlib.PurePosixPath(line).stem
            for line in r.stdout.splitlines()
            if line.endswith(".md")
        }

    out: list[Finding] = []
    # Preserve the 200-target RotBench v1.5 cap for exact score/finding parity.
    for name, src in list(targets.items())[:200]:
        if name in deleted_stems:
            out.append(Finding("fail", "dead_link", src.note,
                               f"[[{name}]] pointed at a note that was DELETED "
                               f"(not a forward-link) - retrieval leads nowhere"))
    if len(targets) > 200:
        out.append(Finding("warn", "dead_link_truncated", "(vault)",
                           f"only the first 200 of {len(targets)} unique missing targets "
                           f"were checked against git history"))
    return out


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


_UNSET = object()


def _load_citations(vroot: Path) -> dict | None:
    try:
        data = json.loads((vroot / ".hsm" / "citations.json").read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _direct_citation_ok(
    vroot: Path,
    rp: str,
    field: str | None,
    value: str | None,
    source: str,
    *,
    citations: object = _UNSET,
    citations_cache: dict[Path, dict | None] | None = None,
) -> bool:
    """Validate synthetic direct-write sources through the citations sidecar."""
    if not field or value is None:
        return False
    if (Path(source).is_absolute() or "/" in source or "\\" in source
            or source.casefold().endswith(".md")):
        return False
    if citations is _UNSET:
        if citations_cache is not None:
            if vroot not in citations_cache:
                citations_cache[vroot] = _load_citations(vroot)
            cites_map = citations_cache[vroot]
        else:
            cites_map = _load_citations(vroot)
    else:
        cites_map = citations
    if not isinstance(cites_map, dict):
        return False
    key = f"{Path(rp).stem}::{field.casefold()}"
    c = cites_map.get(key)
    return bool(
        isinstance(c, dict)
        and c.get("source") == source
        and _norm(str(c.get("value", ""))) == _norm(value)
        and c.get("sha256") == _sha256(value)
    )


def _check_distilled(
    txt: str,
    rp: str,
    vroot: Path,
    *,
    vroot_res: Path | None = None,
    source_age_cache: dict[str, int | None] | None = None,
    citations_cache: dict[Path, dict | None] | None = None,
    today: date | None = None,
) -> list[Finding]:
    """distill_integrity (v1.1) — the auditable-extraction families:
      - uncited_claim         (FAIL) body bullet with no (source: …)
      - dangling_citation     (FAIL) a cited path that doesn't resolve inside the vault
      - duplicate_value       (FAIL) the same field recorded twice with conflicting values
      - temporal_mismatch     (FAIL) a current value that contradicts its own changelog tail
      - citation_source_stale (WARN) a citation whose source note is > 90d old
    """
    out: list[Finding] = []
    body = txt.split("---", 2)[-1]
    if today is None:
        today = date.today()
    if vroot_res is None:
        vroot_res = vroot.resolve()
    if source_age_cache is None:
        source_age_cache = {}
    in_changelog = False
    current: dict[str, str] = {}          # field -> current value from the body bullets
    changelog_lines: list[str] = []

    for line in body.splitlines():
        s = line.strip()
        if s.startswith("#"):
            in_changelog = "changelog" in s.casefold()
            continue
        if not s.startswith("- "):
            continue
        if in_changelog:
            changelog_lines.append(s)
            continue

        bullet_field, bullet_value = None, None
        cites = _SOURCE_CITE_RE.findall(s)
        if not cites:
            out.append(Finding("fail", "uncited_claim", rp,
                               f"distilled claim has no (source: …): {s[:70]!r}"))
        bm = _DISTILL_BULLET_RE.match(s)
        if bm:
            fld, val = bm.group(1).casefold(), _norm(bm.group(2))
            bullet_field, bullet_value = fld, bm.group(2).strip()
            if fld in current and current[fld] != val:
                out.append(Finding("fail", "duplicate_value", rp,
                                   f"field '{fld}' recorded twice with conflicting values: "
                                   f"'{current[fld]}' vs '{val}'"))
            current[fld] = val
        for c in cites:
            c = c.strip()
            # citation must be a RELATIVE .md path that resolves INSIDE the vault —
            # absolute paths and ../ traversal are rot even if the file exists.
            if Path(c).is_absolute() or not c.endswith(".md"):
                if _direct_citation_ok(vroot, rp, bullet_field, bullet_value, c,
                                       citations_cache=citations_cache):
                    continue
                out.append(Finding("fail", "dangling_citation", rp,
                                   f"(source: {c}) is not a relative .md path"))
                continue
            if c in source_age_cache:
                age = source_age_cache[c]
            else:
                cand = (vroot / c)
                try:
                    inside = cand.resolve().is_relative_to(vroot_res)
                except (OSError, ValueError):
                    inside = False
                if not (inside and cand.exists()):
                    out.append(Finding("fail", "dangling_citation", rp,
                                       f"(source: {c}) does not resolve inside the vault"))
                    continue
                # citation resolves — is the evidence itself stale?
                src_fm = vaultlib.parse_frontmatter(cand.read_text(errors="replace"))
                src_upd = (src_fm["fields"].get("updated") if src_fm else "") or ""
                try:
                    age = (today - date.fromisoformat(src_upd.strip())).days
                except ValueError:
                    age = None
                source_age_cache[c] = age
            if age is not None and age > _STALE_SOURCE_DAYS:
                out.append(Finding("warn", "citation_source_stale", rp,
                                   f"(source: {c}) evidence is {age}d old (>{_STALE_SOURCE_DAYS}d)"))

    # temporal_mismatch: the current body value must match the changelog's assertion at
    # its LATEST date. Same-date ties are ambiguous (distill prepends newest, but a hand-
    # edited changelog may not order lines), so accept the current value if it matches ANY
    # value asserted on that latest date — only a value absent from the newest day is rot.
    asserted: dict[str, tuple[date, set]] = {}

    def _assert(fld: str, val: str, ld: date) -> None:
        fld = fld.casefold()
        cur = asserted.get(fld)
        if cur is None or ld > cur[0]:
            asserted[fld] = (ld, {_norm(val)})
        elif ld == cur[0]:
            cur[1].add(_norm(val))

    for s in changelog_lines:
        dm = re.match(r"-\s*(\d{4}-\d{2}-\d{2}):\s*(.*)$", s)
        if not dm:
            continue
        try:
            ld = date.fromisoformat(dm.group(1))
        except ValueError:
            continue
        rest = dm.group(2)
        for fld, _old, new in _CL_UPDATE_RE.findall(rest):
            _assert(fld, new, ld)
        for fld, val in _CL_RECORD_RE.findall(rest):
            _assert(fld, val, ld)
        for fld, val in _CL_RESOLVE_KEEP_RE.findall(rest):
            _assert(fld, val, ld)
        for fld, values in _CL_RESOLVE_MERGE_RE.findall(rest):
            merged = " | ".join(sorted(re.findall(r'"([^"]*)"', values), key=lambda x: x.casefold()))
            if merged:
                _assert(fld, merged, ld)
    for fld, cur in current.items():
        a = asserted.get(fld)
        if a is not None and cur not in a[1]:
            out.append(Finding("fail", "temporal_mismatch", rp,
                               f"field '{fld}' shows '{cur}' but its changelog's latest "
                               f"values ({a[0]}) are {sorted(a[1])}"))
    return out


def verify_vault(vault: Path | str | None = None, deep: bool = False,
                 expect_pubkey: str | None = None) -> dict:
    """Run the integrity checks over a vault. Returns a report dict. deep=True adds
    the retrieval-resilience + fixtures + freshness families."""
    vroot = vaultlib._resolve(vault)
    vroot_res = vroot.resolve()
    notes = list(vaultlib.iter_notes(vroot))
    targets = {p.stem for p, _ in notes} | vaultlib.excluded_area_stems(vroot) | {"Dashboard", "MEMORY"}
    findings: list[Finding] = []
    source_age_cache: dict[str, int | None] = {}
    citations_cache: dict[Path, dict | None] = {}
    today = date.today()

    for p, rel in notes:
        rp = rel.as_posix()
        txt = p.read_text(errors="replace")
        fm = vaultlib.parse_frontmatter(txt)

        if fm is None:
            findings.append(Finding("fail", "frontmatter", rp,
                                    "no frontmatter block — unparseable memory"))
            continue

        f = fm["fields"]
        if not f.get("name"):
            findings.append(Finding("warn", "required_field", rp, "missing name:"))
        st = f.get("status")
        if st is not None and st not in vaultlib.VALID_STATUS:
            findings.append(Finding("warn", "bad_status", rp, f"status '{st}' not in enum"))
        if fm["status_conflict"]:
            findings.append(Finding(
                "fail", "self_contradiction", rp,
                f"status contradicts itself: flat='{fm['flat'].get('status')}' "
                f"vs nested='{fm['nested'].get('status')}'"))

        for target, _is_embed in vaultlib.iter_wikilinks(txt):
            if vaultlib.is_pathlike_target(target):
                continue
            if target not in targets:
                findings.append(Finding("warn", "broken_link", rp,
                                        f"[[{target}]] → no such note (dangling memory)"))

        stale = _stale_body(txt, f.get("updated"))
        if stale:
            findings.append(Finding("warn", "stale_body", rp, stale))

        ahead = _updated_ahead(txt, f.get("updated"))
        if ahead:
            findings.append(Finding("warn", "updated_ahead", rp, ahead))

        # distill_integrity — the auditable-extraction family (RotBench extension).
        # Every claim in a distilled note must carry a citation that resolves.
        if f.get("type") == "distilled" or rp.startswith("distilled/"):
            findings += _check_distilled(
                txt, rp, vroot,
                vroot_res=vroot_res,
                source_age_cache=source_age_cache,
                citations_cache=citations_cache,
                today=today,
            )

    # Base pass, NOT deep: a broken chain or a ledger with known gaps is inadmissible,
    # and the command people run by default has to say so. See the v1.5 note above.
    findings += _ledger_checks(vroot, expect_pubkey=expect_pubkey)

    if deep:
        findings += deep_checks(vroot, expect_pubkey=expect_pubkey, notes=notes)
        # After the main pass, because it PROMOTES existing broken_link findings: it
        # needs the list to know which targets to ask git about.
        findings += _dead_link_checks(vroot, findings)

    fails = [x for x in findings if x.level == "fail"]
    warns = [x for x in findings if x.level == "warn"]
    scored_warns = [x for x in warns if x.check not in ADVISORY_CHECKS]
    # Scale-invariant score = % of notes with intact integrity, lightly eroded by
    # the warn rate. A vault with any integrity FAIL is stamped "ROT DETECTED"
    # regardless of score (one contradicting note is still rot).
    n = len(notes) or 1
    unhealthy = {x.note for x in fails}
    clean_frac = 1 - len(unhealthy) / n
    warn_pen = min(15, round(100 * (len(scored_warns) / n) * 0.3))
    score = max(0, round(100 * clean_frac) - warn_pen)
    ok = (not fails) and score >= 85
    stamp = "MEMORY INTACT" if ok else "ROT DETECTED"
    return {
        "vault": str(vaultlib._resolve(vault)),
        "n_notes": len(notes),
        "notes": len(notes),
        "score": score,
        "ok": ok,
        "stamp": stamp,
        "rotbench_version": ROTBENCH_VERSION,
        "findings": [f.to_dict() for f in findings],
        "fails": fails,
        "warns": warns,
    }


def print_report(rep: dict, *, quiet: bool = False) -> None:
    stamp = "MEMORY INTACT" if rep["ok"] else "ROT DETECTED"
    mark = "✅" if rep["ok"] else "🔴"
    print(f"{mark}  {stamp}  —  {rep['score']}/100   "
          f"({rep['n_notes']} notes, {len(rep['fails'])} fail / {len(rep['warns'])} warn)")
    if quiet:
        return
    shown = rep["fails"] + rep["warns"]
    for fd in shown[:40]:
        icon = "🔴" if fd.level == "fail" else "⚠️ "
        print(f"   {icon} [{fd.check}] {fd.note}: {fd.detail}")
    if len(shown) > 40:
        print(f"   … and {len(shown) - 40} more")
    hint = quarantine_hint(rep)
    if hint:
        print()
        print(hint)


def quarantine_hint(rep: dict, vault: Path | str | None = None,
                    threshold: int = 20) -> str | None:
    """Suggest .hsmignore for directories that are ENTIRELY run records.

    Two things this deliberately does not do.

    It does not ask whether a directory holds "generated output rather than notes
    you wrote". That question is useless in an agent-driven vault, where
    essentially everything is machine-written: capture skills, changelog
    appenders, scheduled jobs. Human authorship is close to an empty set, so it
    cannot be the axis. The axis that separates them is LIFECYCLE, and it is
    measurable:

      memory      revised over time. carries a `## Changelog`, gets superseded,
                  gets retrieved and cited. it CAN rot, so scoring it is the point.
      run record  written once under a timestamped name and never touched again.
                  nothing revises it, so it cannot drift out of date with itself.
                  scoring it measures the harness, not the memory.

    And it does not suggest the top-level directory the failures happen to share.
    An earlier version did, and on the author's own vault it emitted
    `echo 'Meta/' >> .hsmignore` — which would have excluded 104 real notes
    alongside the 1,385 run records, HIDING memory that can genuinely rot and
    inflating the score. On an integrity benchmark a hint that inflates your
    score is worse than no hint at all.

    So a directory is only offered if effectively ALL of it is run records. A
    mixed directory is skipped and its children are considered instead, which
    lands on the specific leaves (`Meta/memory_degradation_tests/`) rather than
    their shared parent.
    """
    import collections
    import re as _re

    fails = [f for f in rep.get("fails", []) if getattr(f, "check", "") == "frontmatter"]
    if len(fails) < threshold:
        return None

    stamp = _re.compile(r"\d{4}-\d{2}-\d{2}")
    failed = {str(getattr(f, "note", "")) for f in fails}

    # Every ancestor directory of a failing note is a candidate; the loop below
    # keeps only those that are wholly run records, so leaves win over parents.
    cand = collections.Counter()
    for rel in failed:
        parts = pathlib.PurePosixPath(rel).parts[:-1]
        for i in range(1, len(parts) + 1):
            cand["/".join(parts[:i])] += 1

    v = Path(vault) if vault else None
    # DEEPEST first, so the narrowest directory that covers a cluster wins. A
    # parent is only reached if it adds failures its children did not, which means
    # an exclusion never reaches wider than the run records that justified it.
    # (Sorting by count alone picked `Meta/` over `Meta/reports/` when both were
    # 100% run records — correct that day, and silently wrong the moment a real
    # note is written directly into Meta/.)
    order = sorted(cand.items(), key=lambda kv: (-kv[0].count("/"), -kv[1], kv[0]))
    picked: list[tuple[str, int]] = []
    seen: set[str] = set()
    for d, _n in order:
        fresh = {rel for rel in failed if rel.startswith(d + "/")} - seen
        if len(fresh) < threshold:
            continue
        if v is not None:
            total = sum(1 for _ in (v / d).rglob("*.md"))
            covered = sum(1 for rel in failed if rel.startswith(d + "/"))
            # Anything here that is NOT a failing run record is real memory this
            # line would hide. Allow a couple of strays, never a population.
            if total - covered > max(2, 0.02 * total):
                continue
        stamped = sum(1 for rel in fresh if stamp.search(pathlib.PurePosixPath(rel).stem))
        if stamped < 0.9 * len(fresh):
            continue                      # not the one-per-timestamp shape
        picked.append((d, len(fresh)))
        seen |= fresh

    if not picked:
        return None

    picked.sort(key=lambda kv: -kv[1])
    lines = "\n".join(f"     echo '{d}/' >> .hsmignore" for d, _ in picked[:5])
    covered = sum(n for _, n in picked[:5])
    where = ", ".join(f"`{d}/` ({n})" for d, n in picked[:5])
    return (f"💡 {covered} of {len(fails)} frontmatter failures are in directories that hold\n"
            f"   nothing but one-per-timestamp run records: {where}.\n"
            f"   Those are written once and never revised, so they cannot rot — scoring them\n"
            f"   measures the harness, not your memory. To quarantine just those:\n"
            f"{lines}")


# ---------------------------------------------------------------------------
# hsm verify --demo : plant a contradiction, then watch the gate catch it.
# ---------------------------------------------------------------------------
# Dates are relative to run time (see run_demo) so the demo's finding set is stable
# forever — a hard-coded source date would eventually trip citation_source_stale and
# change the output referenced on /lab + the README.
_CLEAN_MEDS = """\
---
name: meds
status: reference
updated: {d_old}
---
# Meds
Notes about medications.
"""

_CLEAN_FACT = """\
---
name: penicillin-allergy
status: hot
updated: {d_old}
---
# Penicillin allergy
I'm allergic to penicillin. See [[meds]].

## Changelog
- {d_old}: recorded.
"""

# The rot: same note, but now it (a) links to a note we deleted, (b) argues with
# itself about its own status, and (c) its body has drifted well past `updated:`.
_ROTTED_FACT = """\
---
name: penicillin-allergy
status: hot
metadata:
  status: done
updated: {d_old}
---
# Penicillin allergy
I'm allergic to penicillin. See [[meds]].

## Changelog
- {d_drift}: revised dosage guidance (body moved on; updated: never bumped).
- {d_old}: recorded.
"""


def demo_report() -> dict:
    """Return the rotted demo vault report without printing the narrated demo."""
    today = date.today()
    d_old = (today - timedelta(days=60)).isoformat()
    d_drift = (today - timedelta(days=10)).isoformat()
    with tempfile.TemporaryDirectory(prefix="fbt-verify-demo-") as d:
        v = Path(d)
        (v / "meds.md").write_text(_CLEAN_MEDS.format(d_old=d_old), encoding="utf-8")
        (v / "penicillin-allergy.md").write_text(_CLEAN_FACT.format(d_old=d_old), encoding="utf-8")
        (v / "meds.md").unlink()
        (v / "penicillin-allergy.md").write_text(_ROTTED_FACT.format(d_old=d_old, d_drift=d_drift),
                                                 encoding="utf-8")
        (v / "distilled").mkdir()
        (v / "distilled" / "user.md").write_text(
            f"---\nname: user\ntype: distilled\nentity: User\nupdated: {d_old}\n---\n\n"
            "# User\n\n"
            "- allergy: penicillin (source: penicillin-allergy.md)\n"
            "- favorite_drink: espresso\n"
            "- home_city: Berlin (source: deleted-note.md)\n"
            f"\n## Changelog\n- {d_old}: recorded allergy: \"penicillin\" (source: penicillin-allergy.md)\n",
            encoding="utf-8")
        return verify_vault(v)


def run_demo() -> int:
    """Build a throwaway vault, verify it clean, plant rot, verify it caught.
    Returns the exit code the rotted verify would return (nonzero)."""
    today = date.today()
    d_old = (today - timedelta(days=60)).isoformat()     # source stays <90d → never stale
    d_drift = (today - timedelta(days=10)).isoformat()   # 50d past d_old → stale_body fires
    with tempfile.TemporaryDirectory(prefix="fbt-verify-demo-") as d:
        v = Path(d)
        (v / "meds.md").write_text(_CLEAN_MEDS.format(d_old=d_old), encoding="utf-8")
        (v / "penicillin-allergy.md").write_text(_CLEAN_FACT.format(d_old=d_old), encoding="utf-8")

        print("① a clean vault — one fact, one linked note:\n")
        clean = verify_vault(v)
        print_report(clean)

        print("\n② now something rots — a linked note is deleted, the fact starts")
        print("   arguing with itself about its status, its body drifts past its")
        print("   own `updated:` date (ROT), and a DISTILLED note carries an")
        print("   uncited claim from untrusted input (POISONING) plus a citation")
        print("   to a source that no longer exists (ROT). Sign the vault and an")
        print("   edited byte becomes TAMPER the signature catches. A cloud")
        print("   tool would never tell you:\n")
        (v / "meds.md").unlink()  # dangling [[meds]]
        (v / "penicillin-allergy.md").write_text(_ROTTED_FACT.format(d_old=d_old, d_drift=d_drift),
                                                 encoding="utf-8")
        (v / "distilled").mkdir()
        (v / "distilled" / "user.md").write_text(
            f"---\nname: user\ntype: distilled\nentity: User\nupdated: {d_old}\n---\n\n"
            "# User\n\n"
            "- allergy: penicillin (source: penicillin-allergy.md)\n"   # good claim
            "- favorite_drink: espresso\n"                              # UNCITED claim
            "- home_city: Berlin (source: deleted-note.md)\n"           # DANGLING citation
            f"\n## Changelog\n- {d_old}: recorded allergy: \"penicillin\" (source: penicillin-allergy.md)\n",
            encoding="utf-8")
        rotted = verify_vault(v)
        print_report(rotted)

        print("\n③ that's the whole point: it CATCHES it, live. Own your mind,")
        print("   and know the moment it rots.")
        return 0 if rotted["ok"] else 1
