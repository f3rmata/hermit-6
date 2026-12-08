// g++ -std=c++17 -O3 -I <rocksdb>/include rocksdb_phase_bench.cc librocksdb.a -lzstd -pthread
#include "tier1_bench.h"
#include <rocksdb/cache.h>
#include <rocksdb/db.h>
#include <rocksdb/statistics.h>
#include <rocksdb/table.h>
#include <algorithm>
#include <atomic>
#include <chrono>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <memory>
#include <numeric>
#include <random>
#include <sched.h>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>
#include <endian.h>

namespace fs = std::filesystem;
using Clock = std::chrono::steady_clock;
using namespace rocksdb;

static void check(Status s) {
  if (!s.ok()) throw std::runtime_error(s.ToString());
}

static size_t setting(const char *name, size_t fallback) {
  const char *v = std::getenv(name);
  if (!v) return fallback;
  std::string str(v);
  size_t end;
  auto n = std::stoull(str, &end);
  if (str.front() == '-' || end != str.size()) throw std::runtime_error(name);
  return n;
}

static void pin_thread(int cpu) {
  cpu_set_t mask;
  CPU_ZERO(&mask);
  CPU_SET(cpu, &mask);
  pthread_setaffinity_np(pthread_self(), sizeof(mask), &mask);
}

static double run_scan_phase(DB *db, const ReadOptions &read, size_t threads,
                             size_t key_begin, size_t key_end, size_t passes,
                             int cpu_base, std::atomic<size_t> &errors,
                             size_t &keys_read) {
  auto t0 = Clock::now();
  std::vector<std::thread> workers;
  std::vector<size_t> counts(threads, 0);
  size_t span = key_end - key_begin;
  for (size_t t = 0; t < threads; ++t) {
    workers.emplace_back([&, t] {
      if (cpu_base >= 0) pin_thread(cpu_base + int(t));
      size_t lo = key_begin + (span * t) / threads;
      size_t hi = key_begin + (span * (t + 1)) / threads;
      std::unique_ptr<Iterator> it(db->NewIterator(read));
      uint64_t start_key = htobe64(lo);
      size_t local_err = 0, local_cnt = 0;
      for (size_t p = 0; p < passes; ++p) {
        it->Seek(Slice(reinterpret_cast<char *>(&start_key), sizeof(start_key)));
        for (size_t k = lo; k < hi; ++k) {
          uint64_t expected = htobe64(k);
          if (!it->Valid() || it->key().size() != 8 || it->value().size() != 1024 ||
              memcmp(it->key().data(), &expected, 8) ||
              memcmp(it->value().data(), &expected, 8)) {
            ++local_err;
            break;
          }
          ++local_cnt;
          if (k + 1 < hi) it->Next();
        }
      }
      errors.fetch_add(local_err, std::memory_order_relaxed);
      counts[t] = local_cnt;
    });
  }
  for (auto &w : workers) w.join();
  keys_read = std::accumulate(counts.begin(), counts.end(), size_t(0));
  return std::chrono::duration<double>(Clock::now() - t0).count();
}

static double run_point_phase(DB *db, const ReadOptions &read, size_t threads,
                              size_t key_begin, size_t key_end, size_t ops,
                              size_t scan_keys, int cpu_base,
                              std::atomic<size_t> &errors, double &p99_us) {
  auto t0 = Clock::now();
  std::vector<double> latencies(ops);
  std::vector<std::thread> workers;
  size_t span = key_end - key_begin;
  for (size_t t = 0; t < threads; ++t) {
    workers.emplace_back([&, t] {
      if (cpu_base >= 0) pin_thread(cpu_base + int(t));
      std::mt19937_64 rng(616 + t);
      auto uniform = [&] { return std::generate_canonical<double, 53>(rng); };
      std::unique_ptr<Iterator> it(db->NewIterator(read));
      size_t local_err = 0;
      for (size_t op = t; op < ops; op += threads) {
        size_t k = key_begin + tier1::zipf_key(span, uniform);
        uint64_t key = htobe64(k);
        auto tick = Clock::now();
        it->Seek(Slice(reinterpret_cast<char *>(&key), sizeof(key)));
        for (size_t j = 0; j < scan_keys && k + j < key_end; ++j) {
          uint64_t expected = htobe64(k + j);
          if (!it->Valid() || it->key().size() != 8 || it->value().size() != 1024 ||
              memcmp(it->key().data(), &expected, 8) ||
              memcmp(it->value().data(), &expected, 8)) {
            ++local_err;
            break;
          }
          if (j + 1 < scan_keys && k + j + 1 < key_end) it->Next();
        }
        latencies[op] =
            std::chrono::duration<double, std::micro>(Clock::now() - tick).count();
      }
      errors.fetch_add(local_err, std::memory_order_relaxed);
    });
  }
  for (auto &w : workers) w.join();
  double sec = std::chrono::duration<double>(Clock::now() - t0).count();
  std::sort(latencies.begin(), latencies.end());
  p99_us = ops ? latencies[(ops - 1) * 99 / 100] : 0.0;
  return sec;
}

static int run_bench(const std::string &mode, const fs::path &path,
                     Options options, size_t n, size_t block) {
  size_t count, size;
  if (!(std::ifstream(path / "hermit-layout") >> count >> size) ||
      count != n || size != block)
    throw std::runtime_error("DB geometry mismatch");

  options.use_direct_reads = true;
  options.statistics = CreateDBStatistics();
  DB *raw;
  check(DB::OpenForReadOnly(options, path, &raw));
  std::unique_ptr<DB> db(raw);

  // Single-threaded ascending-key warmup into block cache
  {
    std::unique_ptr<Iterator> iter(db->NewIterator(ReadOptions()));
    size_t loaded = 0;
    for (iter->SeekToFirst(); iter->Valid(); iter->Next()) ++loaded;
    check(iter->status());
    if (loaded != n) throw std::runtime_error("incomplete cache warmup");
  }

  ReadOptions read;
  read.read_tier = kBlockCacheTier;
  read.adaptive_readahead = false;
  auto misses_before = options.statistics->getTickerCount(BLOCK_CACHE_DATA_MISS);
  std::atomic<size_t> errors{0};

  tier1::ready();
  auto wall_start = Clock::now();

  if (mode == "--k1") {
    size_t threads = setting("ROCKSDB_THREADS", 8);
    size_t scan1_passes = setting("ROCKSDB_SCAN1_PASSES", 4);
    size_t scan2_passes = setting("ROCKSDB_SCAN2_PASSES", 4);
    size_t point_ops = setting("ROCKSDB_POINT_OPS", 1500000);
    size_t point_scan = setting("ROCKSDB_POINT_SCAN_KEYS", 1);
    size_t o4_sync = setting("ROCKSDB_O4_SYNC", 0);
    size_t k1 = 0, k2 = 0;
    double p99_us = 0.0;

    double s1 = run_scan_phase(db.get(), read, threads, 0, n, scan1_passes, -1, errors, k1);
    std::printf("PHASE1_DONE scan1_sec=%.6f keys=%zu\n", s1, k1);
    std::fflush(stdout);
    if (o4_sync) tier1::wait_signal();

    double pt = run_point_phase(db.get(), read, threads, 0, n, point_ops, point_scan, -1, errors, p99_us);
    double p12_sec = std::chrono::duration<double>(Clock::now() - wall_start).count();
    std::printf("PHASE2_DONE point_sec=%.6f p12_sec=%.6f point_p99_us=%.3f\n", pt, p12_sec, p99_us);
    std::fflush(stdout);
    if (o4_sync) tier1::wait_signal();

    double s2 = scan2_passes
                    ? run_scan_phase(db.get(), read, threads, 0, n, scan2_passes, -1, errors, k2)
                    : 0.0;
    double total_sec = std::chrono::duration<double>(Clock::now() - wall_start).count();
    auto misses_run = options.statistics->getTickerCount(BLOCK_CACHE_DATA_MISS) - misses_before;
    std::printf("DONE total_sec=%.6f p12_sec=%.6f scan1_sec=%.6f point_sec=%.6f "
                "scan2_sec=%.6f point_p99_us=%.3f checksum_errors=%zu cache_misses=%llu\n",
                total_sec, p12_sec, s1, pt, s2, p99_us, errors.load(),
                (unsigned long long)misses_run);
    std::fflush(stdout);
    tier1::wait_signal();
    return errors.load() || misses_run;
  }

  if (mode == "--k2") {
    size_t point_threads = setting("ROCKSDB_POINT_THREADS", 4);
    size_t scan_threads = setting("ROCKSDB_SCAN_THREADS", 4);
    size_t scan_passes = setting("ROCKSDB_SCAN_PASSES", 4);
    size_t point_ops = setting("ROCKSDB_POINT_OPS", 1500000);
    size_t point_scan = setting("ROCKSDB_POINT_SCAN_KEYS", 1);
    size_t split_key = n / 4;
    double scan_sec = 0.0, point_sec = 0.0, p99_us = 0.0;
    size_t scan_keys = 0;

    std::thread t_pt([&] {
      point_sec = run_point_phase(db.get(), read, point_threads, 0, split_key,
                                  point_ops, point_scan, 0, errors, p99_us);
    });
    std::thread t_sc([&] {
      scan_sec = run_scan_phase(db.get(), read, scan_threads, split_key, n,
                                scan_passes, int(point_threads), errors, scan_keys);
    });
    t_pt.join();
    t_sc.join();
    double total_sec = std::chrono::duration<double>(Clock::now() - wall_start).count();
    double scan_gib_s = scan_sec > 0 ? (double(scan_keys) * 1032.0 / 1073741824.0) / scan_sec : 0.0;
    auto misses_run = options.statistics->getTickerCount(BLOCK_CACHE_DATA_MISS) - misses_before;
    std::printf("DONE total_sec=%.6f scan_sec=%.6f point_sec=%.6f point_p99_us=%.3f "
                "scan_gib_s=%.4f checksum_errors=%zu cache_misses=%llu\n",
                total_sec, scan_sec, point_sec, p99_us, scan_gib_s, errors.load(),
                (unsigned long long)misses_run);
    std::fflush(stdout);
    tier1::wait_signal();
    return errors.load() || misses_run;
  }

  throw std::runtime_error("unknown mode: " + mode);
}

int main(int argc, char **argv) try {
  if (argc != 3 || (std::string(argv[1]) != "--k1" && std::string(argv[1]) != "--k2"))
    throw std::runtime_error("usage: rocksdb_phase_bench --k1|--k2 DB");
  tier1::block_signal();
  Options options;
  options.compression = kNoCompression;
  BlockBasedTableOptions table;
  table.block_size = setting("ROCKSDB_BLOCK_SIZE", 32768);
  table.block_cache = NewLRUCache(setting("ROCKSDB_CACHE_MB", 8192) << 20, 4, false);
  options.table_factory.reset(NewBlockBasedTableFactory(table));
  size_t n = setting("ROCKSDB_KEYS", 6 * 1024 * 1024);
  return run_bench(argv[1], argv[2], options, n, table.block_size);
} catch (const std::exception &e) {
  std::fprintf(stderr, "%s\n", e.what());
  return 1;
}
