"""Cross-process concurrency tests for the shared OCI volume.

The in-process tests in ``test_release.py`` only race threads inside one
Python process.  These tests start real worker *processes* (via
``multiprocessing``) against one shared OCI layout, to reproduce the
original bug and pin down the required behaviour:

* two processes promoting different tags keep both index updates
* two processes racing the same tag: one commits, the stale one conflicts
* while one process is still verifying layers, the other can read tags and
  finish its own release
* a committer that dies mid-commit leaves a complete, usable index and no
  lingering lock
"""

import glob
import multiprocessing as mp
import os
import sys
import time

import pytest

from app.oci import OciLayout
from app.sampledata import build_sample_layout

# Worker functions live at module level so "spawn" can pickle them.


def _release_worker(queue, layout_path, tag, amd64_digest, arm64_digest,
                    expected_digest, chunk_size=1 << 20, verify_gate=None):
    """Run one full release pipeline in a separate process.

    ``verify_gate`` is a tuple ``(gate_path, go_path)``: on the first blob
    verification the worker touches ``gate_path`` and blocks until
    ``go_path`` appears, pinning the process deterministically inside the
    verification phase.
    """
    try:
        from app.releases import ReleaseManager
        layout = OciLayout(layout_path)
        manager = ReleaseManager(layout, chunk_size=chunk_size)
        if verify_gate is not None:
            gate_path, go_path = verify_gate
            original_verify = layout.verify_blob
            armed = {"on": True}

            def gated_verify(digest, expected_size=None,
                             chunk_size=1 << 20, progress=None):
                if armed["on"]:
                    armed["on"] = False
                    with open(gate_path, "w") as fh:
                        fh.write("verifying")
                    deadline = time.time() + 60
                    while not os.path.exists(go_path):
                        if time.time() > deadline:
                            raise RuntimeError("verify gate timed out")
                        time.sleep(0.05)
                return original_verify(digest, expected_size,
                                       chunk_size=chunk_size, progress=progress)

            layout.verify_blob = gated_verify
        job = manager.submit(tag, amd64_digest, arm64_digest, expected_digest)
        deadline = time.time() + 60
        while time.time() < deadline:
            if job.status in {"done", "failed", "conflict"}:
                queue.put({"status": job.status, "message": job.message,
                           "result": job.result})
                return
            time.sleep(0.02)
        queue.put({"status": "timeout", "message": "job never finished"})
    except Exception as exc:  # report back instead of dropping the failure
        queue.put({"status": "worker-error", "message": repr(exc)})


def _crashing_worker(queue, layout_path, tag, amd64_digest, arm64_digest,
                     expected_digest, chunk_size):
    """Release worker that simulates a hard process crash *inside* the
    commit, while the cross-process flock is held and the temp index has
    already been written (before the rename).
    """
    try:
        from app.oci import canonical_json
        from app.releases import ReleaseManager

        layout = OciLayout(layout_path)

        def crash_during_write_index(index):
            # update_tag() calls this while holding .index.lock; die after
            # the temp file is durable but before os.replace(), exactly
            # like kill -9 landing mid-write_index().
            tmp = os.path.join(layout_path,
                               f".index.json.tmp-{os.getpid()}-crash")
            with open(tmp, "wb") as fh:
                fh.write(canonical_json(index))
                fh.flush()
                os.fsync(fh.fileno())
            os._exit(1)

        layout.write_index = crash_during_write_index
        manager = ReleaseManager(layout, chunk_size=chunk_size)
        manager.submit(tag, amd64_digest, arm64_digest, expected_digest)
        time.sleep(30)  # the patched write kills us first
    except Exception as exc:  # pragma: no cover - diagnostic path
        queue.put({"status": "worker-error", "message": repr(exc)})


def _wait(queue, timeout=90):
    value = queue.get(timeout=timeout)
    if isinstance(value, dict) and value.get("status") == "worker-error":
        pytest.fail(f"worker failed: {value.get('message')}")
    return value


@pytest.fixture()
def layout_path(tmp_path):
    path = str(tmp_path / "layout")
    build_sample_layout(path)
    return path


def _candidate(layout_path, version, arch):
    """Descriptor of the sample per-arch manifest for version/arch."""
    layout = OciLayout(layout_path)
    ref = f"demo:{version}-{arch}"
    return layout.tags()[ref]


def _index_digest_of(layout_path, tag):
    return OciLayout(layout_path).tags()[tag]["digest"]


def _spawn(target, *args):
    ctx = mp.get_context("spawn")
    queue = ctx.Queue()
    proc = ctx.Process(target=target, args=(queue,) + args)
    proc.start()
    return proc, queue


# ---------------------------------------------------------------------
# different tags, different processes: both updates must survive
# ---------------------------------------------------------------------

def test_two_processes_different_tags_both_updates_persist(layout_path):
    layout = OciLayout(layout_path)
    latest_before = layout.tags()["demo:latest"]["digest"]
    amd64 = _candidate(layout_path, "1.1.0", "amd64")
    arm64 = _candidate(layout_path, "1.1.0", "arm64")

    proc_a, q_a = _spawn(
        _release_worker, layout_path, "demo:latest",
        amd64["digest"], arm64["digest"], latest_before, 4096,
    )
    proc_b, q_b = _spawn(
        _release_worker, layout_path, "demo:next",
        amd64["digest"], arm64["digest"], None, 4096,
    )
    res_a = _wait(q_a)
    res_b = _wait(q_b)
    proc_a.join(60)
    proc_b.join(60)
    assert not proc_a.is_alive() and not proc_b.is_alive()

    assert res_a["status"] == "done", res_a
    assert res_b["status"] == "done", res_b

    layout = OciLayout(layout_path)
    tags = layout.tags()
    # Both tags exist and point at the freshly committed indexes; this is
    # the exact lost-update scenario from the bug report.
    assert tags["demo:latest"]["digest"] == res_a["result"]["index_digest"]
    assert tags["demo:next"]["digest"] == res_b["result"]["index_digest"]
    assert tags["demo:latest"]["digest"] != latest_before
    # Unrelated pre-existing tags are untouched.
    assert tags["demo:1.0.0-amd64"]["digest"] == \
        _candidate(layout_path, "1.0.0", "amd64")["digest"]
    # Every referenced blob, including both new index blobs, is verifiable.
    for tag in ("demo:latest", "demo:next"):
        desc = tags[tag]
        layout.verify_blob(desc["digest"], desc["size"])


def test_many_cross_process_commits_keep_every_tag(layout_path):
    """Hammer the index from two processes with distinct tags; no update
    may be silently lost."""
    amd64 = _candidate(layout_path, "1.1.0", "amd64")
    arm64 = _candidate(layout_path, "1.1.0", "arm64")
    tags_a = [f"demo:tag-a-{i}" for i in range(3)]
    tags_b = [f"demo:tag-b-{i}" for i in range(3)]
    procs, queues = [], []
    for i, tag in enumerate(tags_a):
        p, q = _spawn(_release_worker, layout_path, tag,
                      amd64["digest"], arm64["digest"], None, 4096)
        procs.append(p)
        queues.append(("A", i, q))
    for i, tag in enumerate(tags_b):
        p, q = _spawn(_release_worker, layout_path, tag,
                      amd64["digest"], arm64["digest"], None, 4096)
        procs.append(p)
        queues.append(("B", i, q))

    results = {}
    for side, i, q in queues:
        results[(side, i)] = _wait(q)
    for proc in procs:
        proc.join(60)
        assert proc.exitcode == 0

    assert all(r["status"] == "done" for r in results.values()), results
    tags = OciLayout(layout_path).tags()
    for (side, i), res in results.items():
        tag = f"demo:tag-{side.lower()}-{i}"
        assert tags[tag]["digest"] == res["result"]["index_digest"]


# ---------------------------------------------------------------------
# same tag, different processes: exactly one wins, stale one conflicts
# ---------------------------------------------------------------------

def test_same_tag_race_one_commits_one_conflicts(layout_path):
    layout = OciLayout(layout_path)
    current = layout.tags()["demo:latest"]["digest"]
    amd64 = _candidate(layout_path, "1.1.0", "amd64")
    arm64 = _candidate(layout_path, "1.1.0", "arm64")

    # Both processes captured the same (now stale) expected digest and run
    # concurrently.  Exactly one must commit; the other must see the moved
    # tag and report a conflict.
    proc_a, q_a = _spawn(
        _release_worker, layout_path, "demo:latest",
        amd64["digest"], arm64["digest"], current, 4096,
    )
    proc_b, q_b = _spawn(
        _release_worker, layout_path, "demo:latest",
        amd64["digest"], arm64["digest"], current, 4096,
    )
    res_a, res_b = _wait(q_a), _wait(q_b)
    proc_a.join(60)
    proc_b.join(60)
    statuses = sorted((res_a["status"], res_b["status"]))
    assert statuses == ["conflict", "done"], (res_a, res_b)
    winner = res_a if res_a["status"] == "done" else res_b
    loser = res_b if res_a["status"] == "done" else res_a
    assert "刷新" in loser["message"]
    # The committed index is what the tag points at; no rollback to the
    # pre-race digest.
    assert _index_digest_of(layout_path, "demo:latest") == \
        winner["result"]["index_digest"]
    assert _index_digest_of(layout_path, "demo:latest") != current


def test_stale_committer_conflicts_after_other_process_commit(layout_path):
    """Sequential cross-process version: process B commits first, then A
    tries with the old digest and must get a conflict without touching the
    index."""
    layout = OciLayout(layout_path)
    current = layout.tags()["demo:latest"]["digest"]
    amd64 = _candidate(layout_path, "1.1.0", "amd64")
    arm64 = _candidate(layout_path, "1.1.0", "arm64")

    proc_b, q_b = _spawn(
        _release_worker, layout_path, "demo:latest",
        amd64["digest"], arm64["digest"], current, 4096,
    )
    res_b = _wait(q_b)
    proc_b.join(60)
    assert res_b["status"] == "done", res_b

    proc_a, q_a = _spawn(
        _release_worker, layout_path, "demo:latest",
        amd64["digest"], arm64["digest"], current, 4096,
    )
    res_a = _wait(q_a)
    proc_a.join(60)
    assert res_a["status"] == "conflict", res_a
    assert "刷新" in res_a["message"]
    assert _index_digest_of(layout_path, "demo:latest") == \
        res_b["result"]["index_digest"]


# ---------------------------------------------------------------------
# reads stay available while another process verifies
# ---------------------------------------------------------------------

def test_reads_and_other_commit_proceed_while_process_verifies(layout_path,
                                                                tmp_path):
    layout = OciLayout(layout_path)
    current = layout.tags()["demo:latest"]["digest"]
    amd64 = _candidate(layout_path, "1.1.0", "amd64")
    arm64 = _candidate(layout_path, "1.1.0", "arm64")

    gate_path = str(tmp_path / "verifying.flag")
    go_path = str(tmp_path / "go.flag")
    proc_slow, q_slow = _spawn(
        _release_worker, layout_path, "demo:latest",
        amd64["digest"], arm64["digest"], current, 4096,
        (gate_path, go_path),
    )

    # Wait until process A is pinned inside the verification phase.
    deadline = time.time() + 30
    while not os.path.exists(gate_path) and time.time() < deadline:
        time.sleep(0.05)
    assert os.path.exists(gate_path), "slow worker never entered verification"

    # While A verifies: reads from another process always see the live tag.
    for _ in range(5):
        tags = OciLayout(layout_path).tags()
        assert tags["demo:latest"]["digest"] == current
        time.sleep(0.05)

    # Another process completes a release for a different tag meanwhile.
    proc_fast, q_fast = _spawn(
        _release_worker, layout_path, "demo:parallel",
        amd64["digest"], arm64["digest"], None, 1 << 20,
    )
    res_fast = _wait(q_fast)
    assert res_fast["status"] == "done", res_fast
    assert OciLayout(layout_path).tags()["demo:parallel"]["digest"] == \
        res_fast["result"]["index_digest"]
    # The live tag A is still working on has not moved.
    assert OciLayout(layout_path).tags()["demo:latest"]["digest"] == current

    # Let A finish; its commit then lands on top of B's without losing it.
    with open(go_path, "w") as fh:
        fh.write("go")
    res_slow = _wait(q_slow)
    proc_slow.join(60)
    proc_fast.join(60)
    assert res_slow["status"] == "done", res_slow
    tags = OciLayout(layout_path).tags()
    assert tags["demo:latest"]["digest"] == \
        res_slow["result"]["index_digest"]
    assert tags["demo:parallel"]["digest"] == \
        res_fast["result"]["index_digest"]


# ---------------------------------------------------------------------
# committer crash: index stays complete, lock gets released
# ---------------------------------------------------------------------

def test_committer_crash_leaves_complete_index_and_unlocked(layout_path):
    layout = OciLayout(layout_path)
    current = layout.tags()["demo:latest"]["digest"]
    amd64 = _candidate(layout_path, "1.1.0", "amd64")
    arm64 = _candidate(layout_path, "1.1.0", "arm64")

    proc_crash, q_crash = _spawn(
        _crashing_worker, layout_path, "demo:latest",
        amd64["digest"], arm64["digest"], current, 4096,
    )
    # The worker is expected to hard-exit inside its pre-commit hook.
    deadline = time.time() + 60
    while proc_crash.is_alive() and time.time() < deadline:
        time.sleep(0.05)
    assert not proc_crash.is_alive(), "crashing worker did not exit"
    assert proc_crash.exitcode == 1

    # 1. index.json on the volume is still a complete, parseable document.
    layout = OciLayout(layout_path)
    index = layout.read_index()
    assert index["schemaVersion"] == 2
    assert layout.tags()["demo:latest"]["digest"] == current
    # A stale temp index from the dead process is lying around...
    assert glob.glob(os.path.join(layout_path, ".index.json.tmp-*"))

    # 2. Another process takes over immediately: the flock was released by
    #    the kernel, and the successful commit sweeps the stale temp files.
    proc_next, q_next = _spawn(
        _release_worker, layout_path, "demo:latest",
        amd64["digest"], arm64["digest"], current, 4096,
    )
    res_next = _wait(q_next)
    proc_next.join(60)
    assert res_next["status"] == "done", res_next
    assert layout.tags()["demo:latest"]["digest"] == \
        res_next["result"]["index_digest"]
    assert not glob.glob(os.path.join(layout_path, ".index.json.tmp-*")), \
        "stale index temp files were not swept"
    # The lock file itself remains (that is intended), but taking it again
    # must not block.
    with layout._index_commit_lock():
        pass


def test_conflict_does_not_leave_temp_files(layout_path):
    layout = OciLayout(layout_path)
    current = layout.tags()["demo:latest"]["digest"]
    amd64 = _candidate(layout_path, "1.1.0", "amd64")
    arm64 = _candidate(layout_path, "1.1.0", "arm64")

    proc_b, q_b = _spawn(
        _release_worker, layout_path, "demo:latest",
        amd64["digest"], arm64["digest"], current, 4096,
    )
    assert _wait(q_b)["status"] == "done"
    proc_b.join(60)

    proc_a, q_a = _spawn(
        _release_worker, layout_path, "demo:latest",
        amd64["digest"], arm64["digest"], current, 4096,
    )
    res_a = _wait(q_a)
    proc_a.join(60)
    assert res_a["status"] == "conflict"
    assert not glob.glob(os.path.join(layout_path, ".index.json.tmp-*"))


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
