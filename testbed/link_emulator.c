/* Emulates one full-duplex point-to-point link between two Linux network
 * namespaces: transmission rate, propagation delay, a FIFO buffer, optional
 * random loss and optional priority for UDP (PRIO = 1). Each direction is an independent queue, as on a real link.
 *
 *   link_emulator NS_A IF_A NS_B IF_B RATE_MBPS DELAY_US QUEUE_PKTS LOSS_PCT PRIO
 *
 * Build: gcc -O2 -o link_emulator link_emulator.c -lpthread      (needs root)
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/if.h>
#include <linux/if_tun.h>
#include <netinet/in.h>
#include <poll.h>
#include <pthread.h>
#include <sched.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/prctl.h>
#include <time.h>
#include <unistd.h>

#define SLOTS 8192
#define MTU 2048

static double rate, loss;
static long long delay_ns;
static int limit, priority;

struct packet { long long time; int len; char data[MTU]; };
struct ring { struct packet *slot; unsigned head, tail; };
#define SIZE(r) ((r).tail - (r).head)
#define HEAD(r) (&(r).slot[(r).head % SLOTS])
#define TAIL(r) (&(r).slot[(r).tail % SLOTS])
struct direction { int in, out; unsigned seed; };

static long long now(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec * 1000000000LL + t.tv_nsec;
}

static int open_tun(const char *ns, const char *name) {
    char path[128];
    snprintf(path, sizeof path, "/var/run/netns/%s", ns);
    int nsfd = open(path, O_RDONLY);
    if (nsfd < 0 || setns(nsfd, CLONE_NEWNET)) { perror(path); exit(1); }
    close(nsfd);
    int fd = open("/dev/net/tun", O_RDWR | O_NONBLOCK);
    struct ifreq ifr;
    memset(&ifr, 0, sizeof ifr);
    ifr.ifr_flags = IFF_TUN | IFF_NO_PI;
    strncpy(ifr.ifr_name, name, IFNAMSIZ - 1);
    if (fd < 0 || ioctl(fd, TUNSETIFF, &ifr)) { perror("tun"); exit(1); }
    return fd;
}

/* The transmitter takes the next packet only when the link becomes free. With
 * priority on, waiting UDP packets (voice, video) go before TCP packets: the
 * behaviour that the MPLS traffic classes of question B3 ask the routers for. */
static void *run(void *arg) {
    struct direction *d = arg;
    prctl(PR_SET_TIMERSLACK, 1UL);
    struct ring wait[2] = { { calloc(SLOTS, sizeof(struct packet)), 0, 0 },
                            { calloc(SLOTS, sizeof(struct packet)), 0, 0 } };
    struct ring flight = { calloc(SLOTS, sizeof(struct packet)), 0, 0 };
    static __thread struct packet in;
    long long link_free = 0;
    for (;;) {
        long long t = now();
        while (SIZE(wait[0]) + SIZE(wait[1]) && link_free <= t
               && SIZE(flight) < SLOTS - 1) {
            long long start = link_free, first = 1LL << 62;
            for (int c = 0; c < 2; c++)
                if (SIZE(wait[c]) && HEAD(wait[c])->time < first)
                    first = HEAD(wait[c])->time;
            if (first > start) start = first;
            int c = SIZE(wait[0]) && HEAD(wait[0])->time <= start ? 0 : 1;
            struct packet *p = HEAD(wait[c]), *f = TAIL(flight);
            link_free = start + (long long)(p->len * 8 / rate * 1e9);
            f->time = link_free + delay_ns;
            f->len = p->len;
            memcpy(f->data, p->data, p->len);
            wait[c].head++;
            flight.tail++;
        }
        while (SIZE(flight) && HEAD(flight)->time <= now()) {
            if (write(d->out, HEAD(flight)->data, HEAD(flight)->len) < 0
                && errno != EAGAIN) {}
            flight.head++;
        }
        long long next = 1LL << 62;
        if (SIZE(flight)) next = HEAD(flight)->time;
        if (SIZE(wait[0]) + SIZE(wait[1]) && link_free < next) next = link_free;
        struct timespec pause, *w = NULL;
        if (next < 1LL << 62) {
            long long left = next - now();
            if (left < 0) left = 0;
            pause.tv_sec = left / 1000000000LL;
            pause.tv_nsec = left % 1000000000LL;
            w = &pause;
        }
        struct pollfd pfd = { d->in, POLLIN, 0 };
        if (ppoll(&pfd, 1, w, NULL) <= 0) continue;
        for (int i = 0; i < 16; i++) {
            in.len = read(d->in, in.data, MTU);
            if (in.len <= 0) break;
            in.time = now();
            int c = priority && in.data[9] == IPPROTO_UDP ? 0 : 1;
            if ((int)SIZE(wait[c]) >= limit) continue;          /* full: drop */
            if (loss > 0 && rand_r(&d->seed) < loss / 100 * RAND_MAX) continue;
            memcpy(TAIL(wait[c]), &in, sizeof in);
            wait[c].tail++;
        }
    }
    return NULL;
}

int main(int argc, char **argv) {
    if (argc != 10) { fprintf(stderr, "see the comment in the source\n"); return 1; }
    rate = atof(argv[5]) * 1e6;
    delay_ns = atoll(argv[6]) * 1000;
    limit = atoi(argv[7]);
    if (limit > SLOTS / 2) limit = SLOTS / 2;
    loss = atof(argv[8]);
    priority = atoi(argv[9]);
    int a = open_tun(argv[1], argv[2]), b = open_tun(argv[3], argv[4]);
    struct direction one = { a, b, 1 };
    struct direction two = { b, a, 2 };
    pthread_t t1, t2;
    pthread_create(&t1, NULL, run, &one);
    pthread_create(&t2, NULL, run, &two);
    pthread_join(t1, NULL);
    return 0;
}
