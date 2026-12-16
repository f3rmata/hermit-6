// SPDX-License-Identifier: GPL-2.0
/* Time one 64 KiB demand window including all faults needed by its scan. */
#define _GNU_SOURCE
#include <assert.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

enum { PAGE = 4096, PAGES = 16, WINDOW = PAGES * PAGE, N = 512, SIZE = N * WINDOW };
static uint64_t timings[N];
static uint64_t ptes[N * PAGES];

static uint64_t stamp(void)
{
	struct timespec t;

	assert(clock_gettime(CLOCK_MONOTONIC_RAW, &t) == 0);
	return (uint64_t)t.tv_sec * 1000000000 + t.tv_nsec;
}

static uint64_t pattern(size_t i)
{
	return (i + 1) * UINT64_C(0x9e3779b97f4a7c15);
}

static void barrier(const char *name)
{
	puts(name);
	assert(getchar() == '\n');
}

static void check_swapped(const void *base)
{
	int fd = open("/proc/self/pagemap", O_RDONLY);
	unsigned int swapped = 0;

	assert(fd >= 0);
	assert(pread(fd, ptes, sizeof(ptes), (uintptr_t)base / PAGE * 8) ==
	       (ssize_t)sizeof(ptes));
	close(fd);
	for (int i = 0; i < N * PAGES; i++)
		swapped += (ptes[i] >> 62) & 1;
	fprintf(stderr, "swapped=%u/%u\n", swapped, N * PAGES);
	assert(swapped == N * PAGES);
}

int main(int argc, char **argv)
{
	int simulate = argc == 2 && !strcmp(argv[1], "selftest");
	int stripes = argc == 2 && !strcmp(argv[1], "stripes");
	uint64_t start, elapsed, sum = 0;
	void *mem;
	unsigned char *base;
	volatile uint64_t *p;

	if (argc != 2 || (!simulate && !stripes && strcmp(argv[1], "extent")))
		return 2;
	assert(sysconf(_SC_PAGESIZE) == PAGE);
	setbuf(stdout, NULL);
	mem = mmap(NULL, SIZE + WINDOW, PROT_READ | PROT_WRITE,
		   MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
	assert(mem != MAP_FAILED);
	base = (void *)(((uintptr_t)mem + WINDOW - 1) & ~(uintptr_t)(WINDOW - 1));
	p = (volatile uint64_t *)base;
	assert(!madvise(base, SIZE, stripes ? MADV_NOHUGEPAGE : MADV_HUGEPAGE));
	for (size_t i = 0; i < SIZE / 8; i++)
		p[i] = pattern(i);
	if (!simulate) {
		if (stripes) {
			/* Limit outstanding VA reservations even on a 1 GiB pool. */
			for (int block = 0; block < N; block += 64)
				for (int i = 0; i < PAGES; i++)
					for (int j = block; j < block + 64; j++)
						assert(!madvise(base + j * WINDOW + i * PAGE,
								PAGE, MADV_PAGEOUT));
			assert(!madvise(base, SIZE, MADV_HUGEPAGE));
		} else {
			assert(!madvise(base, SIZE, MADV_PAGEOUT));
		}
		check_swapped(base);
		barrier("SWAPPED");
	}
	start = stamp();
	for (unsigned int w = 0; w < N; w++) {
		uint64_t t = stamp();

		for (unsigned int j = 0; j < PAGES; j++)
			sum += p[(w * PAGES + j) * (PAGE / 8)];
		timings[w] = stamp() - t;
	}
	elapsed = stamp() - start;
	if (!simulate)
		barrier("SCANNED");
	for (size_t i = 0; i < SIZE / 8; i++)
		assert(p[i] == pattern(i));
	printf("{\"elapsed_ns\":%llu,\"checksum\":%llu,\"window_ns\":[",
	       (unsigned long long)elapsed, (unsigned long long)sum);
	for (int i = 0; i < N; i++)
		printf("%s%llu", i ? "," : "", (unsigned long long)timings[i]);
	puts("]}");
	assert(!munmap(mem, SIZE + WINDOW));
	return 0;
}
