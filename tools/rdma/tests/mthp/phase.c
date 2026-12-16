/* SPDX-License-Identifier: GPL-2.0 */
/* No arguments preserves the original matrix.py protocol. */
#define _GNU_SOURCE
#include <inttypes.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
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

static unsigned int option(const char *name, unsigned int max)
{
	const char *arg = getenv(name);
	char *end;
	unsigned long n;

	if (!arg)
		return 0;
	n = strtoul(arg, &end, 10);
	if (end == arg || *end || n > max)
		exit(2);
	return n;
}

int main(int argc, char **argv)
{
	const size_t size = (size_t)PAGES * 4096;
	const int staged = argc == 3;
	const size_t align = staged ? 2097152 : 65536;
	const char *trace = staged ? argv[1] : "sds";
	const unsigned int pages = staged ? PAGES / 2 : PAGES;
	unsigned long ops = staged ? strtoul(argv[2], NULL, 10) : OPS;
	const unsigned int pct = option("PHASE_WRITE_PCT", 100);
	const unsigned int sparse = option("PHASE_SPARSE_OFFSET", 14);
	static uint32_t version[PAGES];
	uint32_t rng = 42;
	uint64_t measured = 0, writes = 0;
	void *raw = mmap(NULL, size + align, PROT_READ | PROT_WRITE,
			 MAP_ANONYMOUS | MAP_PRIVATE, -1, 0);
	volatile uint64_t *data;
	sigset_t set;
	int sig;
	unsigned int errors = 0;
	uint64_t begin;

	if ((argc != 1 && !staged) || ops < pages || ops > (1UL << 31) ||
	    (strcmp(trace, "dsd") && strcmp(trace, "sds") &&
	     strcmp(trace, "ddd") && strcmp(trace, "sss") &&
	     strcmp(trace, "dsd-new")))
		return 2;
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
	if (staged)
		printf("READY pid=%d pages=%u base=%p sparse_offset=%u write_pct=%u\n",
		       getpid(), PAGES, (void *)data, sparse, pct);
	else
		printf("READY pid=%d pages=%u base=%p\n", getpid(), PAGES, (void *)data);
	if (sigwait(&set, &sig))
		return 1;
	begin = stamp();
	for (unsigned int phase = 0; phase < 3; phase++) {
		unsigned int offset = phase && !strcmp(trace, "dsd-new") ? pages : 0;
		uint64_t t = stamp(), elapsed;

		for (unsigned int i = 0; i < ops; i++) {
			unsigned int p = i % pages;

			if (trace[phase] == 's')
				p = ((i * 4051U) % (pages / 16)) * 16 + sparse +
				    ((i / (pages / 16)) & 1);
			p += offset;
			if (!pct) {
				errors += data[p * WORDS] != value(p);
				continue;
			}
			errors += data[p * WORDS] != (value(p) ^ version[p]);
			rng = rng * 1664525U + 1013904223U;
			if (((uint64_t)rng * 100 >> 32) < pct) {
				data[p * WORDS] = value(p) ^ ++version[p];
				writes++;
			}
		}
		elapsed = stamp() - t;
		if (pct)
			printf("WRITES index=%u count=%" PRIu64 "\n", phase, writes);
		writes = 0;
		if (staged) {
			/* Stage zero builds the common history before assignment. */
			if (phase)
				measured += elapsed;
			printf("STAGE%u mode=%c bank=%u ops=%lu ns=%" PRIu64
			       " checksum_errors=%u\n", phase, trace[phase],
			       offset / pages, ops, elapsed, errors);
			if (phase < 2 && sigwait(&set, &sig))
				return 1;
		} else {
			printf("PHASE index=%u ops=%lu ns=%" PRIu64 " checksum_errors=%u\n",
			       phase, ops, elapsed, errors);
		}
	}
	if (!staged)
		measured = stamp() - begin;
	printf("DONE ops_per_sec=%.3f run_sec=%.9f ops=%lu checksum_errors=%u\n",
	       (staged ? 2.0 : 3.0) * ops * 1e9 / measured, measured / 1e9,
	       (staged ? 2UL : 3UL) * ops, errors);
	if (sigwait(&set, &sig))
		return 1;
	return !!errors;
}
