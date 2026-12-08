/* SPDX-License-Identifier: GPL-2.0 */
/* Fixed work sparse/dense/sparse. The runner adjusts memory.max at READY. */
#define _GNU_SOURCE
#include <inttypes.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

enum { PAGES = 131072, WORDS = 512, OPS = 1 << 20 };

static uint64_t stamp(void)
{
	struct timespec t;

	if (clock_gettime(CLOCK_MONOTONIC, &t))
		abort();
	return t.tv_sec * UINT64_C(1000000000) + t.tv_nsec;
}

static uint64_t value(unsigned int p)
{
	return UINT64_C(0x9e3779b97f4a7c15) * (p + 1);
}

int main(void)
{
	const size_t size = (size_t)PAGES * 4096;
	const size_t align = 65536;
	void *raw = mmap(NULL, size + align, PROT_READ | PROT_WRITE,
			 MAP_ANONYMOUS | MAP_PRIVATE, -1, 0);
	volatile uint64_t *data;
	sigset_t set;
	int sig;
	unsigned int errors = 0;
	uint64_t begin;

	if (raw == MAP_FAILED || sysconf(_SC_PAGESIZE) != 4096)
		return 1;
	data = (void *)(((uintptr_t)raw + align - 1) & ~(align - 1));
	if (madvise((void *)data, size, MADV_HUGEPAGE))
		return 1;
	sigemptyset(&set);
	sigaddset(&set, SIGUSR2);
	if (sigprocmask(SIG_BLOCK, &set, NULL))
		return 1;
	setvbuf(stdout, NULL, _IOLBF, 0);
	for (unsigned int i = 0; i < PAGES; i++)
		data[i * WORDS] = value(i);
	printf("READY pid=%d pages=%u\n", getpid(), PAGES);
	if (sigwait(&set, &sig))
		return 1;
	begin = stamp();
	for (unsigned int phase = 0; phase < 3; phase++) {
		uint64_t t = stamp();
		for (unsigned int i = 0; i < OPS; i++) {
			unsigned int p = i % PAGES;
			if (phase != 1)
				p = ((i * 4051U) % (PAGES / 16)) * 16 +
				    ((i / (PAGES / 16)) & 1);
			errors += data[p * WORDS] != value(p);
		}
		printf("PHASE index=%u ops=%u ns=%" PRIu64 " checksum_errors=%u\n",
		       phase, OPS, stamp() - t, errors);
	}
	printf("DONE ops_per_sec=%.3f ops=%u checksum_errors=%u\n",
	       3.0 * OPS * 1e9 / (stamp() - begin), 3 * OPS, errors);
	if (sigwait(&set, &sig))
		return 1;
	return !!errors;
}
