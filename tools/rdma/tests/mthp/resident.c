/* SPDX-License-Identifier: GPL-2.0 */
/* Run in a disposable VM with only the 16/64 KiB THP orders enabled.
 * The caller sets the khugepaged scan interval and restores debugfs controls.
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
#include <sys/swap.h>
#include <sys/uio.h>
#include <sys/wait.h>
#include <unistd.h>

#define PAGE 4096
#define N 16
#define MTHP_DIR "/sys/kernel/debug/hermit/"
#define KPF_COMPOUND_HEAD 15
#define KPF_COMPOUND_TAIL 16

static void die(const char *what)
{
	perror(what);
	exit(1);
}

static void orders(const char *value)
{
	int fd = open(MTHP_DIR "mthp_collapse_orders", O_WRONLY);

	if (fd < 0 || write(fd, value, strlen(value)) != (ssize_t)strlen(value))
		die("set orders");
	close(fd);
}

static uint64_t entry(int fd, uint64_t index)
{
	uint64_t value;

	if (pread(fd, &value, sizeof(value), index * sizeof(value)) != sizeof(value))
		die("read page metadata");
	return value;
}

/* Every run starts with base pages. Check physical layout, head and tail
 * flags for every page, including the boundary after each target folio. */
static int layout(volatile uint64_t *mem, unsigned int pages)
{
	int pm = open("/proc/self/pagemap", O_RDONLY);
	int flags = open("/proc/kpageflags", O_RDONLY);
	int ok = 1;
	uint64_t base = 0;

	if (pm < 0 || flags < 0)
		die("open page metadata");
	for (unsigned int i = 0; i < N; i++) {
		uint64_t pte = entry(pm, (uintptr_t)mem / PAGE + i);
		uint64_t pfn = pte & ((1ULL << 55) - 1);
		uint64_t f = entry(flags, pfn);

		if (i % pages == 0)
			base = pfn;
		ok &= !!(pte >> 63) && pfn == base + i % pages;
		ok &= !!(f & (1ULL << KPF_COMPOUND_HEAD)) == (pages > 1 && i % pages == 0);
		ok &= !!(f & (1ULL << KPF_COMPOUND_TAIL)) == (i % pages != 0);
	}
	close(flags);
	close(pm);
	return ok;
}

static void check(volatile uint64_t *p, unsigned long round)
{
	for (unsigned int i = 0; i < N * PAGE / sizeof(*p); i++) {
		if (p[i] != i + round) {
			fprintf(stderr, "mismatch at word %u after round %lu\n", i, round);
			exit(1);
		}
	}
}

/* Exercise rollback when a pipe holds a page reference, followed by
 * address reuse, concurrent COW, pageout and swapoff on a disposable disk.
 */
static void transitions(const char *swapdev, volatile uint64_t *p, size_t size,
			unsigned long round)
{
	void *dest = mmap(NULL, 2 * size, PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
	uintptr_t addr = ((uintptr_t)dest + size - 1) & ~(size - 1);
	int pipefd[2], fd, status;
	pid_t child;
	uint64_t word;

	if (dest == MAP_FAILED || pipe(pipefd))
		die("transition setup");
	if (mremap((void *)p, size, size, MREMAP_MAYMOVE | MREMAP_FIXED,
		   (void *)addr) == MAP_FAILED)
		die("mremap");
	p = (void *)addr;
	if (madvise((void *)p, size, MADV_NOHUGEPAGE) ||
	    madvise((void *)p, size, MADV_DONTNEED))
		die("reuse");
	for (unsigned int i = 0; i < size / sizeof(*p); i++)
		p[i] = i + round;
	struct iovec iov = { .iov_base = (void *)p, .iov_len = PAGE };
	if (vmsplice(pipefd[1], &iov, 1, 0) != PAGE)
		die("vmsplice");
	if (madvise((void *)p, size, MADV_HUGEPAGE))
		die("madvise reused range");
	orders("16");
	for (unsigned int i = 0; i < 20; i++) {
		check(p, round);
		usleep(20000);
	}
	if (layout(p, N) || read(pipefd[0], &word, sizeof(word)) != sizeof(word) ||
	    word != round)
		die("pipe reference");
	close(pipefd[0]);
	close(pipefd[1]);
	child = fork();
	if (!child) {
		for (unsigned int n = 0; n < 40; n++) {
			check(p, round + n);
			for (unsigned int i = 0; i < size / sizeof(*p); i++)
				p[i]++;
			usleep(5000);
		}
		_exit(0);
	}
	if (child < 0)
		die("fork while collapsing");
	/* Break COW in the parent too, so the sources become exclusive. */
	for (unsigned int i = 0; i < size / sizeof(*p); i++)
		p[i]++;
	round++;
	for (unsigned int n = 0; n < 150 && !layout(p, N); n++) {
		check(p, round);
		usleep(20000);
	}
	if (waitpid(child, &status, 0) != child || status || !layout(p, N))
		die("collapse after pipe release");
	if (madvise((void *)p, size, MADV_PAGEOUT))
		die("pageout");
	fd = open("/proc/self/pagemap", O_RDONLY);
	if (fd < 0)
		die("open pagemap");
	unsigned int swapped = 0;
	for (unsigned int n = 0; n < 100 && !swapped; n++) {
		for (unsigned int i = 0; i < N; i++)
			swapped += !!(entry(fd, addr / PAGE + i) & (UINT64_C(1) << 62));
		usleep(20000);
	}
	close(fd);
	if (!swapped || swapoff(swapdev))
		die("swapoff with live mapping");
	check(p, round);
	if (mprotect((void *)p, PAGE, PROT_READ) || munmap((char *)p + PAGE, PAGE))
		die("partial mapping changes");
	printf("mremap, pipe pin, concurrent fork and swapoff PASS (%u swapped PTEs)\n",
	       swapped);
}

int main(int argc, char **argv)
{
	const size_t size = PAGE * N;
	void *mapping = mmap(NULL, size * 2, PROT_READ | PROT_WRITE,
			     MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
	volatile uint64_t *p;
	unsigned long round = 0;

	if (mapping == MAP_FAILED)
		die("mmap");
	p = (void *)(((uintptr_t)mapping + size - 1) & ~(size - 1));
	if (madvise(mapping, size * 2, MADV_NOHUGEPAGE))
		die("madvise nohugepage");
	for (unsigned int i = 0; i < size / sizeof(*p); i++)
		p[i] = i;
	orders("4");
	if (!layout(p, 1) || madvise((void *)p, size, MADV_HUGEPAGE))
		die("initial base pages");
	for (unsigned int pages = 4; pages <= N; pages *= 4) {
		orders(pages == 4 ? "4" : "16");
		int attempts = 0;
		while (!layout(p, pages) && attempts++ < 500) {
			check(p, round++);
			for (unsigned int i = 0; i < size / sizeof(*p); i++)
				p[i]++;
			usleep(20000);
		}
		check(p, round);
		printf("target=%u KiB attempts=%d\n", pages * 4, attempts);
		fflush(stdout);
		if (!layout(p, pages))
			return 1;
	}
	pid_t pid = fork();
	if (!pid) {
		p[PAGE / sizeof(*p)]++;
		_exit(0);
	}
	int status;
	if (pid < 0 || waitpid(pid, &status, 0) != pid || status)
		die("fork/COW");
	check(p, round);
	if (argc == 2)
		transitions(argv[1], p, size, round);
	else if (mprotect((void *)p, PAGE, PROT_READ) || munmap((char *)p + PAGE, PAGE))
		die("partial mapping changes");
	orders("0");
	puts("resident mTHP PASS");
	return 0;
}
