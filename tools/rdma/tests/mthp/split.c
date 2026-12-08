/* SPDX-License-Identifier: GPL-2.0 */
/* Run in a dedicated memory cgroup on an Intel PEBS host with 64 KiB mTHP.
 * The argument is that cgroup's memory.reclaim. Check before refaulting.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>
#include <emmintrin.h>

enum { GROUPS = 128, PAGES = GROUPS * 16, WORDS = 512 };
static const char stats[] = "/sys/kernel/debug/hermit/mthp_stats";

static void fail(const char *s)
{
	perror(s);
	exit(1);
}

static void control(const char *path, const char *value)
{
	int fd = open(path, O_WRONLY);

	if (fd < 0)
		fail(path);
	ssize_t len = strlen(value);
	ssize_t written = write(fd, value, len);
	const char *name = strrchr(path, '/');

	/* memory.reclaim may make partial progress and return EAGAIN. */
	if (written != len && !(written < 0 && errno == EAGAIN && name &&
				!strcmp(name + 1, "memory.reclaim")))
		fail(path);
	close(fd);
}

static unsigned long splits(void)
{
	FILE *f = fopen(stats, "r");
	char line[128];
	unsigned long sum = 0;

	if (!f)
		fail(stats);
	while (fgets(line, sizeof(line), f)) {
		unsigned int order;
		unsigned long count, merged;

		if (sscanf(line, "%u %lu %lu", &order, &count, &merged) == 3)
			sum += count;
	}
	fclose(f);
	return sum;
}

static int is_64k(volatile uint64_t *p, int pm, int flags)
{
	uint64_t head = 0;

	for (unsigned int i = 0; i < 16; i++) {
		uint64_t pte, f, pfn;
		off_t off = ((uintptr_t)p / 4096 + i) * 8;

		if (pread(pm, &pte, 8, off) != 8 || !(pte & (UINT64_C(1) << 63)))
			return 0;
		pfn = pte & ((UINT64_C(1) << 55) - 1);
		if (pread(flags, &f, 8, pfn * 8) != 8)
			fail("kpageflags");
		if (!i)
			head = pfn;
		if (pfn != head + i || !(f & (UINT64_C(1) << (i ? 16 : 15))))
			return 0;
	}
	return 1;
}

/* Verify the same selectively evicted VA range can grow again. Only 64 KiB
 * is eligible in this phase; the initial physical-layout check excludes a
 * range that the foreground fault path already restored.
 */
static int regrow(volatile uint64_t *p, unsigned int group, int pm)
{
	int flags = open("/proc/kpageflags", O_RDONLY);
	unsigned int errors = 0;
	unsigned int n = 0;

	if (flags < 0)
		fail("open kpageflags");
	p += group * 16 * WORDS;
	if (is_64k(p, pm, flags)) {
		close(flags);
		return 0;
	}
	control("/sys/kernel/debug/hermit/mthp_collapse_orders", "16");
	while (!is_64k(p, pm, flags) && n++ < 500) {
		for (unsigned int i = 0; i < 16; i++) {
			errors += p[i * WORDS] != group * 16 + i + 1;
			p[i * WORDS] = group * 16 + i + 1;
		}
		usleep(20000);
	}
	int ok = is_64k(p, pm, flags) && !errors;
	close(flags);
	control("/sys/kernel/debug/hermit/mthp_collapse_orders", "0");
	printf("same_va_64k=%d group=%u polls=%u checksum_errors=%u\n", ok, group, n, errors);
	return ok;
}

int main(int argc, char **argv)
{
	size_t bytes = (size_t)PAGES * 4096;
	void *raw = mmap(NULL, bytes + 65536, PROT_READ | PROT_WRITE,
			 MAP_ANONYMOUS | MAP_PRIVATE, -1, 0);
	volatile uint64_t *p;
	unsigned int errors = 0, hot = 0, cold = 0, selective = 0;
	unsigned int selected_group = GROUPS;
	unsigned char initial64[GROUPS];
	unsigned long before;
	int fd;

	const char *warm = getenv("MTHP_WARM_ROUNDS");
	unsigned long rounds = 4096;
	if (warm) {
		char *end;
		rounds = strtoul(warm, &end, 10);
		if (end == warm || *end || !rounds || rounds > 65536)
			return 2;
	}
	int reuse = argc == 3 && !strcmp(argv[2], "--reuse");
	int cycle = argc == 3 && !strcmp(argv[2], "--cycle");

	if ((argc != 2 && !reuse && !cycle) ||
	    raw == MAP_FAILED || sysconf(_SC_PAGESIZE) != 4096)
		return 2;
	p = (void *)(((uintptr_t)raw + 65535) & ~(uintptr_t)65535);
	if (madvise((void *)p, bytes, MADV_HUGEPAGE))
		fail("MADV_HUGEPAGE");
	for (unsigned int i = 0; i < PAGES; i++)
		p[i * WORDS] = i + 1;
	fd = open("/proc/self/pagemap", O_RDONLY);
	int flags = open("/proc/kpageflags", O_RDONLY);
	if (fd < 0 || flags < 0)
		fail("physical page metadata");
	for (unsigned int g = 0; g < GROUPS; g++)
		initial64[g] = is_64k(p + g * 16 * WORDS, fd, flags);
	close(flags);
	if (madvise((void *)p, bytes, MADV_COLD))
		fail("MADV_COLD");
	if (reuse)
		control("/sys/kernel/debug/hermit/mthp_split_enable", "0");
	before = splits();
	/* Force local DRAM loads into two hot lanes of each 64 KiB folio. */
	for (unsigned int r = 0; r < rounds; r++) {
		for (unsigned int g = 0; g < GROUPS; g++)
			_mm_clflush((void *)&p[(g * 16 + (r & 1)) * WORDS]);
		_mm_mfence();
		for (unsigned int g = 0; g < GROUPS; g++) {
			unsigned int i = g * 16 + (r & 1);

			errors += p[i * WORDS] != i + 1;
		}
	}
	if (reuse) {
		/* Collect no samples on the replacement mapping during its fill. */
		control("/sys/kernel/debug/hermit/mthp_pebs_enable", "0");
		if (madvise((void *)p, bytes, MADV_DONTNEED))
			fail("discard old mapping");
		for (unsigned int i = 0; i < PAGES; i++)
			p[i * WORDS] = i + 1;
		if (madvise((void *)p, bytes, MADV_COLD))
			fail("cool replacement");
		control("/sys/kernel/debug/hermit/mthp_split_enable", "1");
		control("/sys/kernel/debug/hermit/mthp_pebs_enable", "1");
	}
	control("/proc/self/clear_refs", "1");
	control(argv[1], "4096 swappiness=max");
	for (unsigned int g = 0; g < GROUPS; g++) {
		unsigned int hs = 0, cs = 0;

		for (unsigned int j = 0; j < 16; j++) {
			uint64_t pte;
			off_t off = ((uintptr_t)p / 4096 + g * 16 + j) * 8;
			if (pread(fd, &pte, 8, off) != 8)
				fail("pagemap read");
			if (pte & (UINT64_C(1) << 62)) {
				if (j < 2)
					hs++;
				else
					cs++;
			}
		}
		if (initial64[g] && !hs && cs && selected_group == GROUPS)
			selected_group = g;
		selective += !hs && cs;
		hot += hs;
		cold += cs;
	}
	unsigned long count = splits() - before;
	for (unsigned int i = 0; i < PAGES; i++)
		errors += p[i * WORDS] != i + 1;
	printf("warm_rounds=%lu splits=%lu hot_swapped=%u/%u cold_swapped=%u/%u selective_groups=%u checksum_errors=%u\n",
	       rounds, count, hot, GROUPS * 2, cold, GROUPS * 14, selective, errors);
	if (cycle && (selected_group == GROUPS || !regrow(p, selected_group, fd)))
		errors++;
	close(fd);
	return errors || (reuse ? (count || !(hot + cold)) : (!count || !selective));
}
