// Shared signal gate and truncated Zipf sampler for the native Tier 1 workloads.
#pragma once
#include <algorithm>
#include <cmath>
#include <csignal>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <pthread.h>
#include <unistd.h>

namespace tier1 {
// Exact for 0..63 ns, then 32 bins per octave. Report the inclusive
// upper edge (at most 3.125% quantization); saturate only above 137 s.
struct LatencyHistogram {
  uint64_t bins[33 * 32] = {};
  uint64_t count = 0;

  void add_ns(uint64_t ns) {
    unsigned shift = ns < 64 ? 0 : 58 - __builtin_clzll(ns);
    ++bins[shift > 31 ? 33 * 32 - 1 : shift * 32 + (ns >> shift)];
    ++count;
  }

  void merge(const LatencyHistogram &other) {
    for (size_t i = 0; i < 33 * 32; ++i) bins[i] += other.bins[i];
    count += other.count;
  }

  double percentile_us(unsigned pct) const {
    if (!count) return 0;
    uint64_t rank = (count * pct + 99) / 100;
    for (unsigned i = 0; i < 33 * 32; ++i) {
      if (rank <= bins[i]) {
        unsigned shift = i < 64 ? 0 : i / 32 - 1;
        return (((uint64_t(i - shift * 32) + 1) << shift) - 1) / 1000.0;
      }
      rank -= bins[i];
    }
    std::abort();
  }
};

inline sigset_t signals() {
  sigset_t set;
  sigemptyset(&set);
  sigaddset(&set, SIGUSR2);
  return set;
}
inline void block_signal() {
  auto set = signals();
  if (pthread_sigmask(SIG_BLOCK, &set, nullptr)) std::abort();
}
inline void wait_signal() {
  auto set = signals();
  int sig;
  if (sigwait(&set, &sig)) std::abort();
}
inline void ready() {
  std::printf("READY pid=%ld\n", long(getpid()));
  std::fflush(stdout);
  wait_signal();
  std::puts("RUN");
  std::fflush(stdout);
}
// Inverse CDF of x^-alpha on [1,n+1), then rejection-correct its rounded
// ranks to the discrete Zipf law. Permute ranks to scatter popular ranges.
template<class Uniform> inline uint64_t zipf_key(uint64_t n, Uniform uniform) {
  const double exponent = 0.01;  // 1 - alpha
  const double span = std::expm1(exponent * std::log1p(double(n)));
  for (;;) {
    double x = std::exp(std::log1p(uniform() * span) / exponent);
    auto rank = std::min(n, static_cast<uint64_t>(x));
    if (uniform() <= std::pow(x / (2.0 * rank), 1.0 - exponent))
      return ((rank - 1) * 2654435761ULL) % n;
  }
}
}  // namespace tier1
