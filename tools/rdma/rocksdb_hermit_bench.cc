// g++ -std=c++17 -O3 -I <rocksdb>/include rocksdb_hermit_bench.cc librocksdb.a -lzstd -pthread
#include "tier1_bench.h"
#include <rocksdb/cache.h>
#include <rocksdb/db.h>
#include <rocksdb/statistics.h>
#include <rocksdb/table.h>
#include <rocksdb/write_batch.h>
#include <chrono>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <memory>
#include <numeric>
#include <random>
#include <stdexcept>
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
  if (str.front() == '-' || end != str.size() || !n) throw std::runtime_error(name);
  return n;
}

static void prepare(const fs::path &path, Options options, size_t n, size_t block) {
  if (fs::exists(path)) {
    size_t count, size;
    if (!(std::ifstream(path/"hermit-layout") >> count >> size) || count != n || size != block)
      throw std::runtime_error("existing DB geometry mismatch");
    return;
  }
  fs::create_directories(path.parent_path());
  auto tmp = path.string() + ".build-" + std::to_string(getpid());
  options.create_if_missing = true;
  options.error_if_exists = true;
  options.IncreaseParallelism(6);
  options.PrepareForBulkLoad();
  options.compression = kNoCompression;
  DB *raw;
  check(DB::Open(options, tmp, &raw));
  std::unique_ptr<DB> db(raw);
  WriteOptions write;
  write.disableWAL = true;
  WriteBatch batch;
  std::string value(1024, 'x');
  for (uint64_t i = 0; i < n; ++i) {
    uint64_t key = htobe64(i);
    std::memcpy(&value[0], &key, sizeof(key));
    check(batch.Put(Slice(reinterpret_cast<char*>(&key), sizeof(key)), value));
    if (batch.Count() == 4096 || i + 1 == n) {
      check(db->Write(write, &batch));
      batch.Clear();
    }
  }
  check(db->Flush(FlushOptions()));
  check(db->CompactRange(CompactRangeOptions(), nullptr, nullptr));
  check(db->Close());
  std::ofstream(tmp + "/hermit-layout") << n << ' ' << block << '\n';
  fs::rename(tmp, path);
}

static int run(const fs::path &path, Options options, size_t n, size_t block) {
  size_t count, size;
  if (!(std::ifstream(path/"hermit-layout") >> count >> size) || count != n || size != block)
    throw std::runtime_error("prepare a DB with the requested geometry first");
  size_t threads = setting("ROCKSDB_THREADS", 8), ops = setting("ROCKSDB_OPS", 400000);
  size_t scan = setting("ROCKSDB_SCAN_KEYS", 32);
  options.use_direct_reads = true;
  options.statistics = CreateDBStatistics();
  DB *raw;
  check(DB::OpenForReadOnly(options, path, &raw));
  std::unique_ptr<DB> db(raw);
  {
    std::unique_ptr<Iterator> iter(db->NewIterator(ReadOptions()));
    size_t loaded = 0;
    for (iter->SeekToFirst(); iter->Valid(); iter->Next()) ++loaded;
    check(iter->status());
    if (loaded != n) throw std::runtime_error("incomplete cache warmup");
  }
  ReadOptions read;
  read.read_tier = kBlockCacheTier;  // a cache miss fails, never reads an SST
  read.adaptive_readahead = false;
  std::vector<double> latencies(ops);
  std::vector<size_t> errors(threads);
  auto misses = options.statistics->getTickerCount(BLOCK_CACHE_DATA_MISS);
  tier1::ready();
  auto start = Clock::now();
  std::vector<std::thread> workers;
  for (size_t t = 0; t < threads; ++t) {
    workers.emplace_back([&, t] {
      std::mt19937_64 rng(616 + t);
      auto uniform = [&] { return std::generate_canonical<double, 53>(rng); };
      std::unique_ptr<Iterator> it(db->NewIterator(read));
      for (size_t op = t; op < ops; op += threads) {
        auto k = tier1::zipf_key(n, uniform);
        uint64_t key = htobe64(k);
        auto tick = Clock::now();
        it->Seek(Slice(reinterpret_cast<char*>(&key), sizeof(key)));
        for (size_t j = 0; j < scan && k + j < n; ++j) {
          uint64_t expected = htobe64(k + j);
          if (!it->Valid() || it->key().size() != 8 || it->value().size() != 1024 ||
              memcmp(it->key().data(), &expected, 8) || memcmp(it->value().data(), &expected, 8)) {
            ++errors[t];
            break;
          }
          if (j + 1 < scan && k + j + 1 < n) it->Next();
        }
        latencies[op] = std::chrono::duration<double, std::micro>(Clock::now()-tick).count();
      }
    });
  }
  for (auto &w : workers) w.join();
  double sec = std::chrono::duration<double>(Clock::now()-start).count();
  size_t bad = std::accumulate(errors.begin(), errors.end(), size_t(0));
  auto misses_run = options.statistics->getTickerCount(BLOCK_CACHE_DATA_MISS) - misses;
  double mean = std::accumulate(latencies.begin(), latencies.end(), 0.) / ops;
  std::sort(latencies.begin(), latencies.end());
  printf("DONE ops_per_sec=%.4f run_sec=%.6f read_avg_us=%.3f read_p95_us=%.3f "
         "read_p99_us=%.3f checksum_errors=%zu cache_misses=%llu\n", ops/sec, sec, mean,
         latencies[(ops-1)*95/100], latencies[(ops-1)*99/100], bad, (unsigned long long)misses_run);
  fflush(stdout);
  tier1::wait_signal();
  return bad || misses_run;
}

int main(int argc, char **argv) try {
  if (argc != 3 || (std::string(argv[1]) != "--prepare" && std::string(argv[1]) != "--run"))
    throw std::runtime_error("usage: rocksdb_hermit_bench --prepare|--run DB");
  tier1::block_signal();
  Options options;
  options.compression = kNoCompression;
  BlockBasedTableOptions table;
  table.block_size = setting("ROCKSDB_BLOCK_SIZE", 32768);
  table.block_cache = NewLRUCache(setting("ROCKSDB_CACHE_MB", 8192) << 20, 4, false);
  options.table_factory.reset(NewBlockBasedTableFactory(table));
  size_t n = setting("ROCKSDB_KEYS", 6 * 1024 * 1024);
  if (std::string(argv[1]) == "--prepare") {
    prepare(argv[2], options, n, table.block_size);
    return 0;
  }
  return run(argv[2], options, n, table.block_size);
} catch (const std::exception &e) {
  fprintf(stderr, "%s\n", e.what());
  return 1;
}
