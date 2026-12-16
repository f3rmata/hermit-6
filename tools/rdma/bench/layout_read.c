// SPDX-License-Identifier: GPL-2.0
/* Single RC QP on the DNet IB fabric. TCP only exchanges connection data. */
#include <arpa/inet.h>
#include <errno.h>
#include <infiniband/verbs.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

enum { PAGE = 4096, WINDOW = 16 * PAGE, WINDOWS = 256, USEFUL = 8 * PAGE,
       WARM = 512, SAMPLES = 4096, PORT = 19472 };
enum mode { PAGES, RUNS, WHOLE };
static const char *names[] = { "pages", "runs", "whole" };
static unsigned char *buf;
static struct ibv_qp *qp;
static struct ibv_cq *cq;
static struct ibv_mr *mr;
static struct ibv_context *ctx;
static struct ibv_pd *pd;
static struct endpoint {
	uint64_t addr;
	uint32_t key, qpn, lid, mtu, depth, version;
} peer;
static int simulate;

#define CHECK(x) do { if (!(x)) { \
	fprintf(stderr, "failure line %d: %s errno=%d\n", __LINE__, #x, errno); \
	exit(1); } } while (0)

static uint64_t ns(void)
{
	struct timespec t;

	CHECK(clock_gettime(CLOCK_MONOTONIC_RAW, &t) == 0);
	return (uint64_t)t.tv_sec * 1000000000 + t.tv_nsec;
}

static void transfer(int fd, void *data, size_t len, int sending)
{
	char *p = data;

	while (len) {
		ssize_t n = sending ? send(fd, p, len, MSG_NOSIGNAL) : read(fd, p, len);
		if (n < 0 && errno == EINTR)
			continue;
		CHECK(n > 0);
		p += n;
		len -= n;
	}
}

static int control(int server)
{
	struct sockaddr_in sa = { .sin_family = AF_INET, .sin_port = htons(PORT) };
	int fd = socket(AF_INET, SOCK_STREAM, 0);
	int one = 1;

	CHECK(fd >= 0);
	CHECK(inet_pton(AF_INET, "172.16.0.58", &sa.sin_addr) == 1);
	if (server) {
		socklen_t len = sizeof(sa);
		CHECK(!setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one)));
		CHECK(!bind(fd, (struct sockaddr *)&sa, len));
		CHECK(!listen(fd, 1));
		fprintf(stderr, "LISTENING\n");
		int c = accept(fd, (struct sockaddr *)&sa, &len);
		CHECK(c >= 0 && sa.sin_addr.s_addr == inet_addr("172.16.0.61"));
		close(fd);
		return c;
	}
	for (int attempt = 0; connect(fd, (struct sockaddr *)&sa, sizeof(sa)); attempt++) {
		CHECK(errno == ECONNREFUSED && attempt < 100);
		close(fd);
		usleep(100000);
		fd = socket(AF_INET, SOCK_STREAM, 0);
		CHECK(fd >= 0);
	}
	return fd;
}

static int setup(int server, unsigned depth)
{
	struct ibv_device **dev = ibv_get_device_list(NULL);
	struct ibv_port_attr port;
	struct ibv_qp_init_attr init = { .qp_type = IBV_QPT_RC,
		.cap = { .max_send_wr = 16, .max_recv_wr = 1,
			 .max_send_sge = 1, .max_recv_sge = 1 } };
	struct ibv_qp_attr a = { .qp_state = IBV_QPS_INIT, .port_num = 1,
		.qp_access_flags = server ? IBV_ACCESS_REMOTE_READ : 0 };

	CHECK(dev);
	for (int i = 0; dev[i]; i++)
		if (!strcmp(ibv_get_device_name(dev[i]), "mlx5_0")) {
			ctx = ibv_open_device(dev[i]);
			break;
		}
	ibv_free_device_list(dev);
	CHECK(ctx && !ibv_query_port(ctx, 1, &port));
	CHECK(port.state == IBV_PORT_ACTIVE && port.lid &&
	      port.link_layer == IBV_LINK_LAYER_INFINIBAND);
	pd = ibv_alloc_pd(ctx);
	CHECK(pd);
	mr = ibv_reg_mr(pd, buf, server ? WINDOWS * WINDOW : WINDOW + USEFUL,
			server ? IBV_ACCESS_REMOTE_READ : IBV_ACCESS_LOCAL_WRITE);
	CHECK(mr);
	cq = ibv_create_cq(ctx, 32, NULL, NULL, 0);
	CHECK(cq);
	init.send_cq = init.recv_cq = cq;
	qp = ibv_create_qp(pd, &init);
	CHECK(qp);
	CHECK(!ibv_modify_qp(qp, &a, IBV_QP_STATE | IBV_QP_PORT |
			     IBV_QP_PKEY_INDEX | IBV_QP_ACCESS_FLAGS));
	struct endpoint local = { server ? (uintptr_t)buf : 0, server ? mr->rkey : 0,
		qp->qp_num, port.lid, port.active_mtu, depth, 1 };
	int fd = control(server);
	transfer(fd, &local, sizeof(local), 1);
	transfer(fd, &peer, sizeof(peer), 0);
	CHECK(peer.version == 1 && peer.depth == depth);
	a.qp_state = IBV_QPS_RTR;
	a.path_mtu = local.mtu < peer.mtu ? local.mtu : peer.mtu;
	a.dest_qp_num = peer.qpn;
	a.ah_attr.dlid = peer.lid;
	a.ah_attr.port_num = 1;
	a.max_dest_rd_atomic = depth;
	a.min_rnr_timer = 12;
	CHECK(!ibv_modify_qp(qp, &a, IBV_QP_STATE | IBV_QP_AV | IBV_QP_PATH_MTU |
		IBV_QP_DEST_QPN | IBV_QP_RQ_PSN | IBV_QP_MAX_DEST_RD_ATOMIC |
		IBV_QP_MIN_RNR_TIMER));
	a.qp_state = IBV_QPS_RTS;
	a.timeout = 14;
	a.retry_cnt = 6;
	a.rnr_retry = 6;
	a.max_rd_atomic = depth;
	CHECK(!ibv_modify_qp(qp, &a, IBV_QP_STATE | IBV_QP_TIMEOUT | IBV_QP_RETRY_CNT |
		IBV_QP_RNR_RETRY | IBV_QP_SQ_PSN | IBV_QP_MAX_QP_RD_ATOMIC));
	CHECK(!ibv_query_qp(qp, &a, IBV_QP_STATE | IBV_QP_MAX_QP_RD_ATOMIC |
			    IBV_QP_MAX_DEST_RD_ATOMIC | IBV_QP_PATH_MTU, &init));
	CHECK(a.qp_state == IBV_QPS_RTS && a.max_rd_atomic == depth &&
	      a.max_dest_rd_atomic == depth);
	fprintf(stderr, "mlx5_0/1 lid=%u mtu=%u depth=%u responder=%u\n",
		port.lid, 128u << a.path_mtu, a.max_rd_atomic, a.max_dest_rd_atomic);
	char ready = 'R';
	transfer(fd, &ready, 1, 1);
	transfer(fd, &ready, 1, 0);
	CHECK(ready == 'R');
	return fd;
}

static void teardown(void)
{
	CHECK(!ibv_destroy_qp(qp));
	CHECK(!ibv_destroy_cq(cq));
	CHECK(!ibv_dereg_mr(mr));
	CHECK(!ibv_dealloc_pd(pd));
	CHECK(!ibv_close_device(ctx));
}

/* Each logical output is the same packed 32 KiB. Only the remote page
 * numbers vary. The other eight pages are never copied to the output. */
struct plan {
	struct ibv_send_wr wr[8];
	struct ibv_sge sg[8];
	unsigned offset[8], nr, segments;
	enum mode mode;
};

static void prepare(struct plan *p, int segments, enum mode mode)
{
	int pages = 8 / segments;

	memset(p, 0, sizeof(*p));
	p->mode = mode;
	p->segments = segments;
	p->nr = mode == WHOLE ? 1 : mode == PAGES ? 8 : segments;
	for (int i = 0; i < 8; i++)
		p->offset[i] = ((i / pages * 2 + 1) * pages + i % pages) * PAGE;
	for (unsigned i = 0; i < p->nr; i++) {
		struct ibv_send_wr *w = &p->wr[i];
		unsigned len = mode == WHOLE ? WINDOW : USEFUL / p->nr;
		p->sg[i].addr = (uintptr_t)buf + (mode == WHOLE ? USEFUL : i * len);
		p->sg[i].length = len;
		p->sg[i].lkey = simulate ? 0 : mr->lkey;
		w->wr_id = i;
		w->next = i + 1 < p->nr ? w + 1 : NULL;
		w->sg_list = &p->sg[i];
		w->num_sge = 1;
		w->opcode = IBV_WR_RDMA_READ;
		w->send_flags = IBV_SEND_SIGNALED;
		w->wr.rdma.rkey = peer.key;
	}
}

static void issue(struct plan *p)
{
	if (simulate) {
		for (struct ibv_send_wr *w = p->wr; w; w = w->next)
			memcpy((void *)(uintptr_t)w->sg_list->addr,
			       (void *)(uintptr_t)w->wr.rdma.remote_addr, w->sg_list->length);
		return;
	}
	struct ibv_send_wr *bad;
	struct ibv_wc wc[8];
	CHECK(!ibv_post_send(qp, p->wr, &bad));
	for (unsigned got = 0; got < p->nr;) {
		int n = ibv_poll_cq(cq, 8, wc);
		CHECK(n >= 0);
		for (int i = 0; i < n; i++, got++) {
			if (wc[i].status != IBV_WC_SUCCESS)
				fprintf(stderr, "CQ error %s\n", ibv_wc_status_str(wc[i].status));
			CHECK(wc[i].status == IBV_WC_SUCCESS && wc[i].opcode == IBV_WC_RDMA_READ &&
			      wc[i].wr_id == got && wc[i].byte_len == p->sg[got].length);
		}
	}
}

static uint64_t word(unsigned index)
{
	return (uint64_t)(index + 1) * UINT64_C(0x9e3779b97f4a7c15);
}

static void fill(unsigned char *data)
{
	for (unsigned i = 0; i < WINDOWS * WINDOW / 8; i++)
		((uint64_t *)data)[i] = word(i);
}

static void trial(struct plan *p, unsigned win, unsigned *cq_ns, unsigned *ready_ns)
{
	unsigned run = 8 / p->segments;
	uint64_t base = peer.addr + win * WINDOW;

	for (unsigned i = 0; i < p->nr; i++)
		p->wr[i].wr.rdma.remote_addr = base +
			(p->mode == WHOLE ? 0 : p->offset[i * (8 / p->nr)]);
	uint64_t start = ns();
	issue(p);
	uint64_t end = ns();
	if (p->mode == WHOLE)
		for (unsigned i = 0; i < 8; i += run)
			memcpy(buf + i * PAGE, buf + USEFUL + p->offset[i], run * PAGE);
	uint64_t ready = p->mode == WHOLE ? ns() : end;
	CHECK(ready - start <= UINT32_MAX);
	*cq_ns = end - start;
	*ready_ns = ready - start;
	/* Validate one word in each page outside timing. */
	for (unsigned i = 0; i < 8; i++)
		CHECK(((uint64_t *)buf)[i * PAGE / 8] ==
		      word((win * WINDOW + p->offset[i]) / 8));
}

static unsigned random32(unsigned *state)
{
	*state ^= *state << 13;
	*state ^= *state >> 17;
	*state ^= *state << 5;
	return *state;
}

static void bench(unsigned depth, unsigned rep)
{
	unsigned order[9], state = 1234567 + rep;
	unsigned elapsed[SAMPLES], ready[SAMPLES];
	const int segments[] = { 1, 2, 8 };

	for (unsigned i = 0; i < 9; i++) {
		unsigned j = random32(&state) % (i + 1);
		order[i] = i;
		unsigned tmp = order[i];
		order[i] = order[j];
		order[j] = tmp;
	}
	if (!simulate)
		puts("depth,rep,position,segments,mode,wr,bytes,sample,cq_ns,ready_ns");
	for (unsigned k = 0; k < 9; k++) {
		struct plan p;
		prepare(&p, segments[order[k] / 3], order[k] % 3);
		for (unsigned i = 0; i < WARM + SAMPLES; i++) {
			unsigned win = (i * 137 + rep * 17) % WINDOWS;
			unsigned j = i < WARM ? 0 : i - WARM;
			trial(&p, win, &elapsed[j], &ready[j]);
			if (i < WINDOWS || i == WARM + SAMPLES - 1)
				for (unsigned q = 0; q < USEFUL / 8; q++) {
					unsigned page = q / (PAGE / 8);
					unsigned off = (q % (PAGE / 8)) * 8;
					CHECK(((uint64_t *)buf)[q] == word((win * WINDOW +
					      p.offset[page] + off) / 8));
				}
		}
		if (!simulate)
			for (unsigned i = 0; i < SAMPLES; i++)
				printf("%u,%u,%u,%u,%s,%u,%u,%u,%u,%u\n",
				       depth, rep, k, p.segments, names[p.mode], p.nr,
				       p.nr * p.sg[0].length, i, elapsed[i], ready[i]);
	}
	CHECK(!fflush(stdout));
}

int main(int argc, char **argv)
{
	simulate = argc == 2 && !strcmp(argv[1], "selftest");
	if (!simulate && (argc != 4 || (strcmp(argv[1], "server") &&
	    strcmp(argv[1], "client")))) {
		fprintf(stderr, "usage: layout_read selftest | server|client DEPTH REP\n");
		return 2;
	}
	unsigned depth = simulate ? 1 : atoi(argv[2]);
	unsigned rep = simulate ? 1 : atoi(argv[3]);
	int server = !strcmp(argv[1], "server");
	CHECK((depth == 1 || depth == 8) && rep && rep < 10000);
	alarm(90);
	CHECK(!posix_memalign((void **)&buf, WINDOW, server ? WINDOWS * WINDOW : WINDOW + USEFUL));
	if (server)
		fill(buf);
	else
		memset(buf, 0, WINDOW + USEFUL);
	if (simulate) {
		unsigned char *data = malloc(WINDOWS * WINDOW);
		CHECK(data);
		fill(data);
		peer.addr = (uintptr_t)data;
		bench(depth, rep);
		free(data);
	} else {
		int fd = setup(server, depth);
		char done = 'D';
		if (!server)
			bench(depth, rep);
		transfer(fd, &done, 1, !server);
		CHECK(done == 'D');
		teardown();
		close(fd);
	}
	free(buf);
	fprintf(stderr, "%s depth=%u rep=%u PASS\n", argv[1], depth, rep);
	return 0;
}
