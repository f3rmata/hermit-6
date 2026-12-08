from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
MM = ROOT / "linux-stable" / "mm"


def test_m1_pebs_epoch_and_collision_gate():
    src = (MM / "hermit_mthp.c").read_text()
    assert "u32 sample_epoch;" in src
    assert "static_assert(sizeof(struct heat_region) <= 400);" in src
    assert "pebs_samples" in src and "pebs_hot" in src
    assert "pmd_min_samples" in src and "pmd_collision_pct" in src
    assert "split_pmd_no_collision" in src
    assert "mthp_pmd_min_samples" in src and "mthp_pmd_collision_pct" in src
    assert "pmd_local_span" in src and "mthp_pmd_local_span" in src
    # PMD split must not be gated by memcg-wide cap/switches/ticks
    assert "joint_folio_allow_pmd_split(" not in src


def test_m2_single_hot_page_floor_and_native_pmd_collapse_guard():
    mthp = (MM / "hermit_mthp.c").read_text()
    mthp_h = (MM / "hermit_mthp.h").read_text()
    khp = (MM / "khugepaged.c").read_text()
    assert "floor_ord" in mthp
    assert "order == floor_ord" in mthp
    assert "pmd_collapse_guard" in mthp
    assert "pmd_collapse_blocked" in mthp
    assert "hermit_mthp_allow_pmd_collapse" in mthp_h
    assert "hermit_mthp_pmd_collapse_strict" in mthp_h
    assert "hermit_mthp_allow_pmd_collapse(mm, start_addr)" in khp
    assert "hermit_mthp_pmd_collapse_strict()" in khp


def test_m3_per_thread_forward_stream():
    mc = (MM / "memcontrol.c").read_text()
    jctl = (MM / "joint_ctl.h").read_text()
    res = (MM / "hermit_residency.c").read_text()
    assert "joint_task_stream_runs" in jctl
    assert "joint_task_stream_runs" in res
    assert "joint_task_stream_check" in mc
    assert "task_stream_admit" in mc
