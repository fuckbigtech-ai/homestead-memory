"""Regression & parity tests for the 5 verify/scan/lazy-qmd performance fixes:
  1. Early >2,000-note cap in `_unretired_duplicate_checks` (no disk reads past cap).
  2. Single batched `git log --diff-filter=D` pass in `_dead_link_checks` + fallbacks.
  3. Per-run `source_age_cache`, single `citations.json` load, and single `iter_notes` walk.
  4. `rg` prefilter in `_direct_scan` with exact parity and automatic Python fallback.
  5. Lazy `_get_qmd()` so importing `index` / `mcp_server` never spawns `qmd --version`.
"""
from __future__ import annotations

import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

from homestead_memory.core import index, remember, vault as vaultlib, verify


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )


# ---------------------------------------------------------------------------
# 1. Early duplicate-scan cap (zero body reads when > _DUP_SCAN_MAX_NOTES)
# ---------------------------------------------------------------------------

def test_dup_scan_cap_skips_before_reading_any_files(tmp_path):
    """Above _DUP_SCAN_MAX_NOTES, _unretired_duplicate_checks must return
    duplicate_scan_skipped immediately WITHOUT reading a single note body."""
    class _UnreadablePath:
        def read_text(self, *a, **kw):
            raise AssertionError("read_text must not be called when note count exceeds cap")

    count = verify._DUP_SCAN_MAX_NOTES + 1
    fake_notes = ((_UnreadablePath(), Path(f"note_{i}.md")) for i in range(count))
    findings = verify._unretired_duplicate_checks(tmp_path, fake_notes)
    assert len(findings) == 1
    assert findings[0].level == "warn"
    assert findings[0].check == "duplicate_scan_skipped"
    assert findings[0].note == "."
    assert str(count) in findings[0].detail


# ---------------------------------------------------------------------------
# 2. Batched _dead_link_checks (single git subprocess + exact parity + fallbacks)
# ---------------------------------------------------------------------------

def test_dead_link_checks_batches_into_single_git_call_and_handles_root_nested_unicode(
    tmp_path, monkeypatch
):
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@t.t")
    _git(tmp_path, "config", "user.name", "t")

    nested = tmp_path / "Brands" / "Sub"
    nested.mkdir(parents=True)
    (tmp_path / "root_gone.md").write_text("---\nname: root_gone\n---\n", encoding="utf-8")
    (nested / "nested_gone.md").write_text("---\nname: nested_gone\n---\n", encoding="utf-8")
    (nested / "café_gone.md").write_text("---\nname: café_gone\n---\n", encoding="utf-8")
    (tmp_path / "keeper.md").write_text(
        "---\nname: keeper\n---\n"
        "[[root_gone]] [[nested_gone]] [[café_gone]] [[never_existed]]\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "initial")

    (tmp_path / "root_gone.md").unlink()
    (nested / "nested_gone.md").unlink()
    (nested / "café_gone.md").unlink()
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "delete three notes")

    real_run = subprocess.run
    git_calls = 0

    def counting_run(cmd, *a, **kw):
        nonlocal git_calls
        if cmd and cmd[0] == "git":
            git_calls += 1
            assert kw.get("encoding") == "utf-8"
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr(subprocess, "run", counting_run)

    broken = [
        verify.Finding("warn", "broken_link", "keeper.md", "[[root_gone]] → no such note"),
        verify.Finding("warn", "broken_link", "keeper.md", "[[nested_gone]] → no such note"),
        verify.Finding("warn", "broken_link", "keeper.md", "[[café_gone]] → no such note"),
        verify.Finding("warn", "broken_link", "keeper.md", "[[never_existed]] → no such note"),
    ]
    dead = verify._dead_link_checks(tmp_path, broken)
    assert git_calls == 1, f"expected 1 batched git call, got {git_calls}"
    found = {f.detail.split("]]")[0].lstrip("[") for f in dead if f.check == "dead_link"}
    assert found == {"root_gone", "nested_gone", "café_gone"}
    assert all(f.level == "fail" for f in dead)


def test_dead_link_checks_non_git_and_git_failure_fallbacks(tmp_path, monkeypatch):
    broken = [verify.Finding("warn", "broken_link", "a.md", "[[missing]] → no such note")]

    # Non-git vault -> dead_link_unchecked
    res = verify._dead_link_checks(tmp_path, broken)
    assert len(res) == 1 and res[0].check == "dead_link_unchecked"

    # Git repo where subprocess fails (OSError) -> safe dead_link_unchecked fallback
    (tmp_path / ".git").mkdir()

    def boom(*a, **kw):
        raise OSError("git binary missing")

    monkeypatch.setattr(subprocess, "run", boom)
    res_err = verify._dead_link_checks(tmp_path, broken)
    assert len(res_err) == 1 and res_err[0].check == "dead_link_unchecked"

    # Git repo where git returns non-zero corrupt error -> safe dead_link_unchecked
    monkeypatch.setattr(
        subprocess, "run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 128, "", "fatal: bad object HEAD"),
    )
    res_rc = verify._dead_link_checks(tmp_path, broken)
    assert len(res_rc) == 1 and res_rc[0].check == "dead_link_unchecked"

    # Freshly initialized git repo with no commits yet -> 0 deleted notes, no false warning
    monkeypatch.setattr(
        subprocess, "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            a[0], 128, "", "fatal: your current branch 'main' does not have any commits yet"
        ),
    )
    assert verify._dead_link_checks(tmp_path, broken) == []


def test_dead_link_checks_preserves_200_target_truncation_notice(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(
        subprocess, "run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, "t0.md\nt205.md\n", ""),
    )
    broken = [
        verify.Finding("warn", "broken_link", "a.md", f"[[t{i}]] → no such note")
        for i in range(210)
    ]
    res = verify._dead_link_checks(tmp_path, broken)
    checks = [f.check for f in res]
    assert checks.count("dead_link") == 1       # t0 checked; t205 beyond 200 cap
    assert checks.count("dead_link_truncated") == 1


# ---------------------------------------------------------------------------
# 3. Citations cache, source_age_cache, and single iter_notes walk
# ---------------------------------------------------------------------------

def test_verify_caches_source_age_and_single_walk(tmp_path, monkeypatch):
    monkeypatch.setattr(index, "_QMD", None)
    old_date = (date.today() - timedelta(days=120)).isoformat()
    today_str = date.today().isoformat()
    src = tmp_path / "old_src.md"
    src.write_text(f"---\nname: old_src\nstatus: reference\nupdated: {old_date}\n---\nhi\n",
                   encoding="utf-8")
    d = tmp_path / "distilled"
    d.mkdir()
    for i in range(5):
        (d / f"ent_{i}.md").write_text(
            f"---\nname: ent_{i}\ntype: distilled\nupdated: {today_str}\n---\n\n"
            f"- fact: val (source: old_src.md)\n\n"
            f"## Changelog\n- {today_str}: recorded fact: \"val\" (source: old_src.md)\n",
            encoding="utf-8",
        )

    real_iter = vaultlib.iter_notes
    iter_calls = 0

    def counting_iter(*a, **kw):
        nonlocal iter_calls
        iter_calls += 1
        return real_iter(*a, **kw)

    real_parse = vaultlib.parse_frontmatter
    old_src_parses = 0

    def counting_parse(text: str):
        nonlocal old_src_parses
        if "name: old_src" in text:
            old_src_parses += 1
        return real_parse(text)

    monkeypatch.setattr(vaultlib, "iter_notes", counting_iter)
    monkeypatch.setattr(vaultlib, "parse_frontmatter", counting_parse)

    rep = verify.verify_vault(tmp_path, deep=True)
    # iter_notes called once for verify_vault (plus 0 inside valid_link_targets and deep_checks;
    # note fallback_resilience uses _direct_scan which may use rg or iter_notes if rg missing).
    # Verify non-deep call strictly walks once:
    iter_calls = 0
    old_src_parses = 0
    rep_base = verify.verify_vault(tmp_path, deep=False)
    assert iter_calls == 1, f"expected single iter_notes walk, got {iter_calls}"
    # 1 parse when verifying old_src.md itself + 1 cached parse for all 5 distilled citations = 2 (NOT 6)
    assert old_src_parses == 2, f"expected 2 parses of old_src.md, got {old_src_parses}"
    stale_warns = [f for f in rep_base["findings"] if f["check"] == "citation_source_stale"]
    assert len(stale_warns) == 5
    assert [f for f in rep["findings"] if f["check"] == "citation_source_stale"] == stale_warns


def test_verify_loads_citations_json_once_and_handles_corrupt_or_missing(tmp_path, monkeypatch):
    for i in range(6):
        remember.remember(f"Entity{i}", "crm", f"Val{i}", vault=tmp_path)

    real_load = verify._load_citations
    load_calls = 0

    def counting_load(vroot):
        nonlocal load_calls
        load_calls += 1
        return real_load(vroot)

    monkeypatch.setattr(verify, "_load_citations", counting_load)
    rep = verify.verify_vault(tmp_path, deep=False)
    assert rep["ok"] is True
    assert load_calls == 1, f"expected citations.json to load once, got {load_calls}"

    # Corrupt citations.json -> loads once, returns dangling_citation without crashing
    (tmp_path / ".hsm" / "citations.json").write_text("{not valid json", encoding="utf-8")
    load_calls = 0
    rep_corrupt = verify.verify_vault(tmp_path, deep=False)
    assert load_calls == 1
    assert sum(1 for f in rep_corrupt["findings"] if f["check"] == "dangling_citation") == 6

    # Non-dict JSON in citations.json -> loads once, fails cleanly
    (tmp_path / ".hsm" / "citations.json").write_text("[]", encoding="utf-8")
    load_calls = 0
    rep_list = verify.verify_vault(tmp_path, deep=False)
    assert load_calls == 1
    assert sum(1 for f in rep_list["findings"] if f["check"] == "dangling_citation") == 6

    # Missing citations.json -> loads once, fails cleanly
    (tmp_path / ".hsm" / "citations.json").unlink()
    load_calls = 0
    rep_missing = verify.verify_vault(tmp_path, deep=False)
    assert load_calls == 1
    assert sum(1 for f in rep_missing["findings"] if f["check"] == "dangling_citation") == 6


# ---------------------------------------------------------------------------
# 4. _direct_scan rg prefilter parity + missing/failing rg fallback
# ---------------------------------------------------------------------------

def _build_scan_vault(root: Path) -> None:
    (root / ".gitignore").write_text("ignored_by_git/\n", encoding="utf-8")
    (root / ".hsmignore").write_text("quarantine/\n*.skip.md\n", encoding="utf-8")

    # Normal notes including ties (identical score) and nested paths
    (root / "root_note.md").write_text("---\nname: root_note\n---\nalpha zebra\n", encoding="utf-8")
    (root / "aaa").mkdir()
    (root / "aaa" / "tie_a.md").write_text("---\nname: tie_a\n---\nalpha zebra\n", encoding="utf-8")
    (root / "bbb").mkdir()
    (root / "bbb" / "top_hit.md").write_text(
        "---\nname: top_hit\n---\nALPHA zebra alpha ZEBRA alpha\n", encoding="utf-8"
    )
    # Ignored by .gitignore — MUST still be included (iter_notes does not honor .gitignore)
    (root / "ignored_by_git").mkdir()
    (root / "ignored_by_git" / "visible.md").write_text(
        "---\nname: visible\n---\nalpha zebra zebra\n", encoding="utf-8"
    )
    # Excluded areas — MUST NOT appear
    for excl in ("raw", "archive", ".hidden", "quarantine"):
        d = root / excl
        d.mkdir()
        (d / "noise.md").write_text("alpha zebra " * 20, encoding="utf-8")
    (root / "Dashboard.md").write_text("alpha zebra " * 20, encoding="utf-8")
    (root / "MEMORY.md").write_text("alpha zebra " * 20, encoding="utf-8")
    (root / "dropped.skip.md").write_text("alpha zebra " * 20, encoding="utf-8")


def test_direct_scan_rg_exact_parity_with_python_fallback(tmp_path, monkeypatch):
    _build_scan_vault(tmp_path)

    # Pure-Python reference (rg disabled)
    monkeypatch.setattr(index.shutil, "which", lambda _name: None)
    py_hits = index._direct_scan("alpha zebra", tmp_path, k=10)
    py_empty = index._direct_scan("zz", tmp_path, k=5)
    py_nomatch = index._direct_scan("nonexistenttoken", tmp_path, k=5)
    monkeypatch.undo()

    # Ensure exclusions worked
    rels = [h["rel"] for h in py_hits]
    assert "ignored_by_git/visible.md" in rels
    assert all(not r.startswith(("raw/", "archive/", ".hidden/", "quarantine/")) for r in rels)
    assert "Dashboard.md" not in rels and "MEMORY.md" not in rels and "dropped.skip.md" not in rels

    # Now compare with rg prefilter (when rg is installed)
    if index.shutil.which("rg"):
        rg_hits = index._direct_scan("alpha zebra", tmp_path, k=10)
        assert rg_hits == py_hits
        assert index._direct_scan("zz", tmp_path, k=5) == py_empty == []
        assert index._direct_scan("nonexistenttoken", tmp_path, k=5) == py_nomatch == []

    # Failing rg (Popen raises OSError) -> seamless fallback to Python scan
    def failing_popen(*a, **kw):
        raise OSError("rg crashed")

    monkeypatch.setattr(index.subprocess, "Popen", failing_popen)
    assert index._direct_scan("alpha zebra", tmp_path, k=10) == py_hits

    # Non-zero error code from rg (rc=2) -> seamless fallback
    class _BadProc:
        returncode = 2
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def communicate(self, timeout=None): return (b"", b"err")

    monkeypatch.setattr(index.subprocess, "Popen", lambda *a, **kw: _BadProc())
    assert index._direct_scan("alpha zebra", tmp_path, k=10) == py_hits


# ---------------------------------------------------------------------------
# 5. Lazy _get_qmd() — zero subprocess cost at import time
# ---------------------------------------------------------------------------

def test_import_index_does_not_spawn_qmd():
    """Importing homestead_memory.core.index / api.mcp_server must NOT call _find_qmd() or spawn qmd."""
    code = (
        "import subprocess\n"
        "def guard(*a, **kw):\n"
        "    raise AssertionError(f'subprocess.run called at import time: {a}')\n"
        "subprocess.run = guard\n"
        "import homestead_memory.core.index as idx\n"
        "import homestead_memory.api.mcp_server\n"
        "import homestead_memory.cli\n"
        "import homestead_memory.sdk\n"
        "assert idx._QMD is idx._QMD_UNSET\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    assert proc.returncode == 0, proc.stderr


def test_get_qmd_is_cached_and_honors_monkeypatch(monkeypatch):
    calls = 0

    def fake_find():
        nonlocal calls
        calls += 1
        return "/fake/bin/qmd"

    monkeypatch.setattr(index, "_find_qmd", fake_find)
    monkeypatch.setattr(index, "_QMD", index._QMD_UNSET)
    index._get_qmd.cache_clear()

    try:
        assert index._get_qmd() == "/fake/bin/qmd"
        assert index._get_qmd() == "/fake/bin/qmd"
        assert calls == 1

        # Direct override via monkeypatch.setattr(index, "_QMD", ...) wins without calling _find_qmd
        monkeypatch.setattr(index, "_QMD", None)
        assert index._get_qmd() is None
        assert calls == 1

        monkeypatch.setattr(index, "_QMD", "/override/qmd")
        assert index._get_qmd() == "/override/qmd"
        assert calls == 1
    finally:
        index._get_qmd.cache_clear()
