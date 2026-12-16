#!/usr/bin/env python3
"""Run the common sweep with ADC and per-order fault timing enabled."""
from protocol import D, order_total


def read_adc():
    out = {}
    for line in (D/'adc_stats').read_text().splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 3:
            out[parts[0]] = (int(parts[1]), int(parts[2]))
    return out


def read_swapin_cost():
    vals = {}
    for line in (D/'swapin_cost_stats').read_text().splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].startswith('order'):
            vals[parts[0]] = int(parts[1])
    out = {}
    for order in range(10):
        f = vals.get(f'order{order}_faults', 0)
        ns = vals.get(f'order{order}_ns', 0)
        out[order] = (f, ns)
    return out


def breakdown_rows(app, max_kb, policy, rep, rate, run_sec, p99, adc_before, adc_after,
                   cost_before, cost_after, delta):
    adc_rows = []
    for stage, (c1, ns1) in adc_after.items():
        c0, ns0 = adc_before.get(stage, (0, 0))
        dc, dns = c1 - c0, ns1 - ns0
        adc_rows.append(dict(
            app=app, max_kb=max_kb, policy=policy, rep=rep,
            rate=round(rate, 4), run_sec=round(run_sec, 4), p99_us=round(p99, 2),
            stage=stage, count=dc, total_ns=dns,
            avg_ns=round(dns / dc, 1) if dc > 0 else 0.0,
        ))
    cost_rows = []
    for order, (f1, ns1) in cost_after.items():
        f0, ns0 = cost_before.get(order, (0, 0))
        df, dns = f1 - f0, ns1 - ns0
        if df > 0:
            cost_rows.append(dict(
                app=app, max_kb=max_kb, policy=policy, rep=rep,
                order=order, size_kb=4 << order, faults=df,
                total_ns=dns, avg_us=round(dns / df / 1000.0, 3),
            ))
    pf_ns = next((r['total_ns'] for r in adc_rows if r['stage'] == 'do_swap_page'), 0)
    pf_cnt = next((r['count'] for r in adc_rows if r['stage'] == 'do_swap_page'), 0)
    rec_ns = next((r['total_ns'] for r in adc_rows if r['stage'] == 'reclaim_folio_list'), 0)
    rd_ns = next((r['total_ns'] for r in adc_rows if r['stage'] == 'backend_poll_load'), 0)
    wr_ns = next((r['total_ns'] for r in adc_rows if r['stage'] == 'backend_write'), 0)
    print(f'[BRK] {app:10s} {max_kb:4d}K {policy:8s} r{rep}: rate={rate:10.2f} p99={p99:7.1f} '
          f'pf={pf_cnt:7d}({pf_ns/1e6:7.1f}ms) rec={rec_ns/1e6:7.1f}ms '
          f'rd_poll={rd_ns/1e6:7.1f}ms wr={wr_ns/1e6:7.1f}ms '
          f'sp={order_total(delta, "split"):4d}(pmd={delta.get("split_pmd_splits",0):3d})',
          flush=True)
    return adc_rows, cost_rows


if __name__ == '__main__':
    from sweep_all import main
    main(breakdown=True)
