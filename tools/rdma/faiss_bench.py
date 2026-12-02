"""Build a clustered IVF-Flat index once, then time individual top-10 searches."""
import argparse
import os
from pathlib import Path
import signal
import tempfile
import time

# OpenMP and BLAS workers must inherit the blocked signal at creation.
signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGUSR2})
import faiss
import numpy as np


def prepare(path, nb, d, nlist):
    rng = np.random.default_rng(614)
    centers = rng.standard_normal((nlist, d), dtype=np.float32)
    index = faiss.IndexIVFFlat(faiss.IndexFlatL2(d), d, nlist, faiss.METRIC_L2)
    # Synthetic clusters have known centroids. With one training point per
    # cluster FAISS adopts those centroids directly. add_core accepts their
    # known list assignments, avoiding an exhaustive 10M x 32768 assignment.
    index.train(centers)
    for first in range(0, nb, 65536):
        ids = np.arange(first, min(nb, first + 65536), dtype=np.int64)
        lists = ids % nlist
        vectors = centers[lists] + 0.05 * rng.standard_normal((len(ids), d), dtype=np.float32)
        # The first member of each list is its exact center and known self ID.
        sentinel = ids < nlist
        vectors[sentinel] = centers[lists[sentinel]]
        index.add_core(len(ids), faiss.swig_ptr(vectors), faiss.swig_ptr(ids), faiss.swig_ptr(lists))
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix='.index') as tmp:
        faiss.write_index(index, tmp.name)
        # Publish only the complete index. Concurrent builders cannot replace it.
        os.link(tmp.name, path)


def benchmark(path, nq, nprobe):
    index = faiss.read_index(str(path))
    if not isinstance(index, faiss.IndexIVFFlat) or index.ntotal < index.nlist or nprobe > index.nlist:
        raise ValueError('expected a populated IVF-Flat index with at least nprobe lists')
    # Buffered read_index deserializes into anonymous memory. Release this
    # dataset's file-cache pages before the cgroup's residency is measured.
    with path.open('rb') as f:
        os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
    index.nprobe = nprobe
    index.parallel_mode = 1  # OpenMP over probes for each timed query
    centers = index.quantizer.reconstruct_n(0, index.nlist)
    rng = np.random.default_rng(615)
    weights = np.arange(1, index.nlist + 1, dtype=np.float64) ** -1.05
    ranks = rng.choice(index.nlist, nq, p=weights / weights.sum())
    ids = rng.permutation(index.nlist)[ranks]
    queries = centers[ids] + 0.05 * rng.standard_normal((nq, index.d), dtype=np.float32)
    queries[::32] = centers[ids[::32]]
    latency = np.empty(nq)
    errors = 0
    print(f'READY pid={os.getpid()} nb={index.ntotal} nlist={index.nlist} nq={nq}', flush=True)
    signal.sigwait({signal.SIGUSR2})
    print('RUN', flush=True)
    start = time.perf_counter()
    for i in range(nq):
        tick = time.perf_counter_ns()
        dist, found = index.search(queries[i:i+1], 10)
        latency[i] = (time.perf_counter_ns() - tick) / 1000
        errors += int(not (np.isfinite(dist).all() and (dist >= 0).all() and (found >= 0).all()))
        if i % 32 == 0:
            errors += int(found[0, 0] != ids[i] or dist[0, 0] > 1e-5)
    sec = time.perf_counter() - start
    p95, p99 = np.percentile(latency, [95, 99])
    print(f'DONE qps={nq/sec:.4f} run_sec={sec:.6f} read_avg_us={latency.mean():.3f} '
          f'read_p95_us={p95:.3f} read_p99_us={p99:.3f} checksum_errors={errors}', flush=True)
    signal.sigwait({signal.SIGUSR2})
    return bool(errors)


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--index', type=Path, required=True)
    ap.add_argument('--prepare', action='store_true')
    ap.add_argument('--nb', type=int, default=10_000_000)
    ap.add_argument('--d', type=int, default=128)
    ap.add_argument('--nlist', type=int, default=32768)
    ap.add_argument('--nq', type=int, default=int(os.getenv('FAISS_NQ', 20000)))
    ap.add_argument('--nprobe', type=int, default=int(os.getenv('FAISS_NPROBE', 16)))
    args = ap.parse_args()
    faiss.omp_set_num_threads(int(os.getenv('FAISS_THREADS', 8)))
    if min(args.d, args.nq, args.nprobe, args.nlist) < 1 or args.nb < args.nlist:
        ap.error('invalid IVF dimensions or query counts')
    if args.prepare:
        if not args.index.exists():
            prepare(args.index, args.nb, args.d, args.nlist)
    else:
        raise SystemExit(benchmark(args.index, args.nq, args.nprobe))
