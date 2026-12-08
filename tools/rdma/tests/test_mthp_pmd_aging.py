"""Source-level regression tests for mthp-pmd-aging invariants."""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[3]
K = ROOT / "linux-stable"


def test_heat_region_u32_and_hash_bits():
    src = (K / "mm/hermit_mthp.c").read_text()
    assert "#define HASH_BITS_MTHP 17" in src
    assert "static_assert(sizeof(struct heat_region) <= 400);" in src
    assert "unsigned long pending_pfn[REGION_PAGES];" in src
    assert "u32 activity[REGION_PAGES], feedback[REGION_PAGES];" in src
    assert "u32 sample_time[REGION_PAGES];" in src
    assert "return (u32)jiffies ?: 1U;" in src
    # Verify both recent32 and hermit_mthp_dense use stamp_now() for zero-tick consistency
    assert src.count("now32 = stamp_now();") >= 2


def test_pmd_split_and_anon_vma_lock_protection():
    src = (K / "mm/hermit_mthp.c").read_text()
    assert ".anon_lock = folio_lock_anon_vma_read" in src
    assert "pmd_excl = n == HPAGE_PMD_NR && entire == 1 && maps == 1;" in src
    assert "pmd_trans_huge(pmd)" in src
    assert "split_pmd_splits" in src
    assert "split_pmd_nosample" in src
    assert '"mthp_split_min_order"' in src
    assert '"mthp_age_split_enable"' in src
    assert '"mthp_pmd_split_max_cap"' in src
    assert "split_pmd_cap_skip" in src


def test_age_split_locking_and_throttling():
    mthp = (K / "mm/hermit_mthp.c").read_text()
    vmscan = (K / "mm/vmscan.c").read_text()
    khuge = (K / "mm/khugepaged.c").read_text()

    # Producer under PTL must only trylock age_split_lock and wake outside PTL
    enq = mthp[mthp.index("static bool enqueue_age_split"):mthp.index("bool hermit_mthp_observe_pte_age")]
    assert "spin_trylock_irqsave(&age_split_lock, flags)" in enq
    assert "hermit_mthp_wake_khugepaged" not in enq

    # Consumer must drop folio_walk and mmap_lock before split_folio_to_order
    worker = mthp[mthp.index("static void hermit_mthp_age_split_folio"):mthp.index("unsigned int hermit_mthp_process_age_split")]
    assert worker.index("folio_walk_end(&fw, vma);") < worker.index("mmap_read_unlock(mm);")
    assert worker.index("mmap_read_unlock(mm);") < worker.index("folio_trylock(target)")

    # vmscan wakes khugepaged only after unlocking PTL
    assert vmscan.index("pte_unmap_unlock(pte, ptl);") < vmscan.index("hermit_mthp_wake_khugepaged();")

    # khugepaged_wait_work timeout wait must only check khugepaged_should_wakeup()
    wait_fn = khuge[khuge.index("static void khugepaged_wait_work"):khuge.index("static int khugepaged(")]
    assert re.search(r"wait_event_freezable_timeout\(\s*khugepaged_wait,\s*khugepaged_should_wakeup\(\),", wait_fn)


def test_joint_anon_cap_wiring():
    memcg = (K / "mm/memcontrol.c").read_text()
    mem = (K / "mm/memory.c").read_text()
    res = (K / "mm/hermit_residency.c").read_text()
    assert '"joint_anon_cap_enable"' in res
    assert "unsigned long joint_anon_orders(" in memcg
    assert "orders = joint_anon_orders(vma, orders);" in mem
    assert "!(joint_anon_orders(vma, BIT(PMD_ORDER)) & BIT(PMD_ORDER))" in mem
