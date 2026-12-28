// The connections of clients. Nothing here waits, except tank_net_poll and, for at most a second,
// tank_net_stop. A connection belongs to this file until tank_net_next hands it out. From then on it
// belongs to the caller, until tank_net_finish gives it back to be written out and closed.
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

#ifndef MSG_NOSIGNAL
#define MSG_NOSIGNAL 0  // A Mac has SO_NOSIGPIPE instead.
#endif

#define MOST_CLIENTS 128           // more of them wait in the queue of the system
#define MOST_HEAD 65536            // bytes in the request line and the headers
#define MOST_AT_ONCE (1u << 20)    // bytes to read before the next client has its turn
#define MOST_WAITING (64u << 20)   // bytes that a client may leave unread
#define PATIENCE 60.0              // seconds for a client that stops in the middle
#define GOODBYE 2.0                // seconds for a client to take the end of an answer
#define PAUSE 0.1                  // seconds without new clients when the system has no room for one

struct buffer { unsigned char *data; size_t len, cap; };
struct arrival { int32_t fd, kind; };

// What tank_net_next reports. src/socket.blood has the same numbers.
enum { NOTHING, HEAD, BODY, CUT, TOO_LARGE };

enum state {
    READ_HEAD, READ_BODY,
    LENT,     // the caller has it
    FLUSH,    // the answer is complete, but not yet sent
    LEAVING,  // all is sent; a close before the client has read it could destroy the end
};

struct client {
    int fd;
    enum state state;
    int news;              // for tank_net_next; nothing is read before the caller has seen it
    bool broken;           // nothing can be sent any more
    double deadline;
    struct buffer in;      // the head, later the body
    size_t scanned;        // no head ends before this
    size_t head;           // length of the head
    size_t length;         // expected length of the body
    struct buffer path;
    struct buffer out;
    size_t sent;           // bytes of out that have left
};

static struct client *clients[MOST_CLIENTS];
static size_t count;
static int listener = -1;
static double accept_again;
static int wake_reader = -1;
static atomic_int wake_writer = -1;
static volatile sig_atomic_t asked_to_close;

static double seconds(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (double)t.tv_sec + (double)t.tv_nsec / 1e9;
}

static bool prepare(int fd) {
    int flags = fcntl(fd, F_GETFL);
    return flags >= 0 && fcntl(fd, F_SETFL, flags | O_NONBLOCK) == 0 && fcntl(fd, F_SETFD, FD_CLOEXEC) == 0;
}

static bool later(int error) { return error == EAGAIN || error == EWOULDBLOCK || error == EINTR; }

static void release(struct buffer *b) {
    free(b->data);
    *b = (struct buffer){0};
}

static bool reserve(struct buffer *b, size_t extra) {
    if (extra > SIZE_MAX / 2 - b->len) return false;
    size_t need = b->len + extra;
    if (need <= b->cap) return true;
    size_t cap = b->cap ? b->cap : 4096;
    while (cap < need) cap *= 2;
    unsigned char *data = realloc(b->data, cap);
    if (!data) return false;
    b->data = data;
    b->cap = cap;
    return true;
}

static struct client *find(int fd) {
    for (size_t i = 0; i < count; i++) if (clients[i]->fd == fd) return clients[i];
    return NULL;
}

static struct client *lent(int fd) {
    struct client *c = find(fd);
    return c && c->state == LENT ? c : NULL;
}

static void drop(struct client *c) {
    size_t i = 0;
    while (clients[i] != c) i++;
    count--;
    memmove(clients + i, clients + i + 1, (count - i) * sizeof *clients);  // The order of arrival stays.
    close(c->fd);
    release(&c->in);
    release(&c->path);
    release(&c->out);
    free(c);
}

static size_t unsent(const struct client *c) { return c->out.len - c->sent; }

static void give_up(struct client *c) {
    c->broken = true;
    c->sent = 0;
    release(&c->out);
}

// Sends what the system takes now and returns how much that was.
static size_t push(struct client *c, const unsigned char *data, size_t len) {
    size_t done = 0;
    while (done < len) {
        ssize_t n = send(c->fd, data + done, len - done, MSG_NOSIGNAL);
        if (n < 0) {
            if (errno == EINTR) continue;
            if (!later(errno)) give_up(c);
            break;
        }
        done += (size_t)n;
    }
    if (done) c->deadline = seconds() + PATIENCE;
    return done;
}

static void flush(struct client *c) {
    size_t n = push(c, c->out.data + c->sent, unsent(c));
    if (c->broken) return;
    c->sent += n;
    if (!unsent(c)) {
        c->sent = 0;
        release(&c->out);
    }
}

static void leave(struct client *c) {
    shutdown(c->fd, SHUT_WR);
    c->state = LEAVING;
    c->deadline = seconds() + GOODBYE;
}

// Finds the empty line that ends a head.
static bool head_ends(struct client *c) {
    const unsigned char *data = c->in.data;
    size_t len = c->in.len;
    while (c->scanned < len) {
        const unsigned char *line = memchr(data + c->scanned, '\n', len - c->scanned);
        if (!line) {
            c->scanned = len;
            return false;
        }
        size_t next = (size_t)(line - data) + 1;
        c->scanned = next - 1;  // When the next bytes are not here yet, look at this line again.
        if (next == len) return false;
        if (data[next] == '\r') {
            if (next + 1 == len) return false;
            next++;
        }
        if (data[next] == '\n') {
            c->head = next + 1;
            return true;
        }
        c->scanned++;
    }
    return false;
}

// Returns false when the client is gone.
static bool read_client(struct client *c) {
    static unsigned char rest[65536];
    unsigned char *to = rest;
    size_t room = sizeof rest;
    if (c->state == READ_HEAD) {
        if (!reserve(&c->in, 4096)) return false;
        room = c->in.cap - c->in.len;
        if (room > MOST_HEAD - c->in.len) room = MOST_HEAD - c->in.len;
        to = c->in.data + c->in.len;
    } else if (c->state == READ_BODY) {
        room = c->length - c->in.len;
        if (room > MOST_AT_ONCE) room = MOST_AT_ONCE;
        to = c->in.data + c->in.len;
    }
    ssize_t n = recv(c->fd, to, room, 0);
    if (n < 0) return later(errno);
    if (n == 0) {
        if (c->state != READ_BODY) return false;
        c->news = CUT;
        return true;
    }
    if (c->state == LEAVING) return true;
    c->in.len += (size_t)n;
    if (c->state == READ_BODY) {
        c->deadline = seconds() + PATIENCE;
        if (c->in.len == c->length) c->news = BODY;
    } else if (head_ends(c)) {
        c->news = HEAD;
    } else if (c->in.len == MOST_HEAD) {
        c->news = TOO_LARGE;
    }
    return true;
}

static bool reads(const struct client *c) {
    return !c->news && (c->state == READ_HEAD || c->state == READ_BODY || c->state == LEAVING);
}

// Returns true when the caller should know: it can send more, or it has lost its client.
static bool serve(struct client *c, short ready) {
    const short trouble = POLLERR | POLLHUP | POLLNVAL;
    if (unsent(c) && ready & (POLLOUT | trouble)) {
        flush(c);
        if (c->state == LENT) return c->broken || !unsent(c);
        if (c->broken) {
            drop(c);
            return false;
        }
        if (c->state == FLUSH && !unsent(c)) leave(c);
    }
    if (reads(c) && ready & (POLLIN | trouble) && !read_client(c)) drop(c);
    return false;
}

static void welcome(void) {
    while (count < MOST_CLIENTS) {
        int fd = accept(listener, NULL, NULL);
        if (fd < 0) {
            if (errno == EINTR || errno == ECONNABORTED) continue;
            // Without a pause, a client that can not come in would keep the loop busy.
            if (!later(errno)) accept_again = seconds() + PAUSE;
            return;
        }
        struct client *c = prepare(fd) ? calloc(1, sizeof *c) : NULL;
        if (!c) {
            close(fd);
            continue;
        }
        int on = 1;
        setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &on, sizeof on);  // Send each word when it comes.
#ifdef SO_NOSIGPIPE
        setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &on, sizeof on);
#endif
        c->fd = fd;
        c->state = READ_HEAD;
        c->deadline = seconds() + PATIENCE;
        clients[count++] = c;
    }
}

// Lets a tank_net_poll that waits return. For other threads and for signals.
void tank_wake(void) {
    int before = errno, fd = atomic_load(&wake_writer);
    // A full pipe wakes as well.
    if (fd >= 0) while (write(fd, "", 1) < 0 && errno == EINTR) {}
    errno = before;
}

static void on_signal(int number) {
    (void)number;
    asked_to_close = 1;
    tank_wake();
}

static void watch_signals(void) {
    const int numbers[] = {SIGTERM, SIGINT, SIGHUP};
    struct sigaction action = {0}, now;
    action.sa_handler = on_signal;
    action.sa_flags = SA_RESTART;
    sigemptyset(&action.sa_mask);
    for (size_t i = 0; i < sizeof numbers / sizeof *numbers; i++) {
        // What the shell or nohup has switched off stays off.
        if (numbers[i] != SIGTERM && sigaction(numbers[i], NULL, &now) == 0 && now.sa_handler == SIG_IGN) continue;
        sigaction(numbers[i], &action, NULL);
    }
}

static int local_socket(uint64_t port, bool reuse) {
    struct sockaddr_in address = {0};
    address.sin_family = AF_INET;
    address.sin_port = htons((uint16_t)port);
    address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    int fd = socket(AF_INET, SOCK_STREAM, 0), on = 1;
    if (fd < 0) return -1;
    if ((!reuse || setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &on, sizeof on) == 0)
        && bind(fd, (struct sockaddr *)&address, sizeof address) == 0) return fd;
    int why = errno;
    close(fd);
    errno = why;
    return -1;
}

static bool open_pipe(void) {
    if (wake_reader >= 0) return true;
    int ends[2];
    if (pipe(ends) != 0) return false;
    if (!prepare(ends[0]) || !prepare(ends[1])) {
        int why = errno;
        close(ends[0]);
        close(ends[1]);
        errno = why;
        return false;
    }
    wake_reader = ends[0];
    atomic_store(&wake_writer, ends[1]);
    return true;
}

// Returns 0, or the length of the reason in `why`.
size_t tank_net_listen(uint64_t port, char *why, size_t cap) {
    int fd = -1;
    if (listener >= 0) errno = EADDRINUSE;
    else if (open_pipe() && (fd = local_socket(port, true)) >= 0 && prepare(fd) && listen(fd, SOMAXCONN) == 0) {
        listener = fd;
        accept_again = 0;
        watch_signals();
        return 0;
    }
    int n = snprintf(why, cap, "%s", strerror(errno));
    if (fd >= 0) close(fd);
    return n < 0 ? 0 : (size_t)n < cap ? (size_t)n : cap - 1;
}

// A port that is free now, or 0.
uint64_t tank_net_free_port(void) {
    struct sockaddr_in address = {0};
    socklen_t size = sizeof address;
    int fd = local_socket(0, false);
    if (fd < 0) return 0;
    uint64_t port = getsockname(fd, (struct sockaddr *)&address, &size) == 0 ? ntohs(address.sin_port) : 0;
    close(fd);
    return port;
}

int32_t tank_net_closing(void) { return asked_to_close != 0; }

// Moves bytes for at most `wait_ms`. Returns 1 when the caller should look at its other work, 0 when
// only this file had something to do or the time is over.
int32_t tank_net_poll(uint64_t wait_ms) {
    struct pollfd set[MOST_CLIENTS + 2];
    struct client *who[MOST_CLIENTS + 2];
    nfds_t used = 0, first;
    double now = seconds(), wait = (double)wait_ms / 1000;
    set[used++] = (struct pollfd){.fd = wake_reader, .events = POLLIN};
    bool open = listener >= 0 && count < MOST_CLIENTS;
    if (open && now < accept_again) {
        open = false;
        if (accept_again - now < wait) wait = accept_again - now;
    }
    if (open) set[used++] = (struct pollfd){.fd = listener, .events = POLLIN};
    first = used;
    for (size_t i = 0; i < count; i++) {
        struct client *c = clients[i];
        short events = (short)((reads(c) ? POLLIN : 0) | (unsent(c) ? POLLOUT : 0));
        if (!events) continue;
        if (c->deadline - now < wait) wait = c->deadline - now;
        who[used] = c;
        set[used++] = (struct pollfd){.fd = c->fd, .events = events};
    }
    if (wait < 0) wait = 0;
    int ms = wait > 86400 ? 86400000 : (int)(wait * 1000 + 0.999);
    int ready = poll(set, used, ms);
    if (ready < 0) return asked_to_close != 0;
    bool wake = false;
    if (set[0].revents) {
        unsigned char bytes[256];
        while (read(wake_reader, bytes, sizeof bytes) > 0) {}
        wake = true;
    }
    now = seconds();
    for (nfds_t i = first; i < used; i++) {
        struct client *c = who[i];
        if (set[i].revents) {
            if (serve(c, set[i].revents)) wake = true;
        } else if (now >= c->deadline) {
            if (c->state == LENT) {
                give_up(c);
                wake = true;
            } else {
                drop(c);
            }
        }
    }
    if (open && set[first - 1].revents) welcome();
    return wake;
}

// Hands out the next head, body or fault. The buffers then belong to the caller:
// for a head `text` is the head, for a body `text` is the path from tank_net_expect.
int32_t tank_net_next(struct arrival *arrival, struct buffer *text, struct buffer *body) {
    for (size_t i = 0; i < count; i++) {
        struct client *c = clients[i];
        if (!c->news) continue;
        if (c->news == HEAD) {
            struct buffer rest = {0};
            size_t more = c->in.len - c->head;
            if (more) {
                if (!reserve(&rest, more)) {
                    drop(c);
                    i--;
                    continue;
                }
                memcpy(rest.data, c->in.data + c->head, more);
                rest.len = more;
            }
            *text = c->in;
            text->len = c->head;
            c->in = rest;
        } else if (c->news == BODY) {
            *text = c->path;
            *body = c->in;
            c->path = c->in = (struct buffer){0};
        } else {
            release(&c->in);
            release(&c->path);
        }
        *arrival = (struct arrival){.fd = c->fd, .kind = c->news};
        c->news = NOTHING;
        c->state = LENT;
        return 1;
    }
    return 0;
}

// Takes a client back to read its body. tank_net_next reports the body with this path.
void tank_net_expect(int32_t fd, uint64_t length, const unsigned char *path, size_t path_len) {
    struct client *c = lent(fd);
    if (!c) return;
    struct buffer body = {0};
    if (c->broken || !reserve(&c->path, path_len) || !(body.data = malloc(length ? length : 1))) {
        drop(c);
        return;
    }
    memcpy(c->path.data, path, path_len);
    c->path.len = path_len;
    body.cap = length ? length : 1;
    body.len = c->in.len < length ? c->in.len : length;  // What comes after the body does not count.
    if (body.len) memcpy(body.data, c->in.data, body.len);
    release(&c->in);
    c->in = body;
    c->length = length;
    c->state = READ_BODY;
    c->deadline = seconds() + PATIENCE;
    if (body.len == length) c->news = BODY;
}

// Returns 0 when the client is gone. What it does not take now, tank_net_poll sends later.
int32_t tank_net_send(int32_t fd, const unsigned char *data, size_t len) {
    struct client *c = lent(fd);
    if (!c || c->broken) return 0;
    if (unsent(c) > MOST_WAITING) {
        give_up(c);
        return 0;
    }
    size_t done = unsent(c) ? 0 : push(c, data, len);
    if (c->broken) return 0;
    if (done == len) return 1;
    if (!unsent(c)) c->deadline = seconds() + PATIENCE;
    if (c->sent > c->out.len / 2) {
        c->out.len -= c->sent;
        memmove(c->out.data, c->out.data + c->sent, c->out.len);
        c->sent = 0;
    }
    if (!reserve(&c->out, len - done)) {
        give_up(c);
        return 0;
    }
    memcpy(c->out.data + c->out.len, data + done, len - done);
    c->out.len += len - done;
    return 1;
}

uint64_t tank_net_backlog(int32_t fd) {
    struct client *c = lent(fd);
    return c ? unsent(c) : 0;
}

int32_t tank_net_disconnected(int32_t fd) {
    struct client *c = lent(fd);
    char byte;
    if (!c || c->broken) return 1;
    ssize_t n = recv(fd, &byte, 1, MSG_PEEK);  // A client that has sent more than it should is still there.
    return n == 0 || (n < 0 && !later(errno));
}

// Takes a client back, to close it when it has everything.
void tank_net_finish(int32_t fd) {
    struct client *c = lent(fd);
    if (!c) return;
    release(&c->in);
    if (c->broken) drop(c);
    else if (unsent(c)) c->state = FLUSH;
    else leave(c);
}

// The caller can still answer the clients that it has.
void tank_net_stop(void) {
    if (listener >= 0) close(listener);
    listener = -1;
    double end = seconds() + 1;
    for (;;) {
        bool waits = false;
        for (size_t i = count; i-- > 0;) {
            if (clients[i]->state == FLUSH) waits = true;
            else if (clients[i]->state != LENT) drop(clients[i]);
        }
        double left = end - seconds();
        if (!waits || left <= 0) break;
        tank_net_poll((uint64_t)(left * 1000) + 1);
    }
    for (size_t i = count; i-- > 0;) if (clients[i]->state == FLUSH) drop(clients[i]);
}

// The date for a header, without the locale: "Mon, 28 Dec 2026 08:49:37 GMT".
size_t tank_net_date(char *to, size_t cap) {
    static const char days[][4] = {"Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"};
    static const char months[][4] = {"Jan", "Feb", "Mar", "Apr", "May", "Jun",
                                     "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"};
    time_t now = time(NULL);
    struct tm t;
    if (!gmtime_r(&now, &t)) return 0;
    int n = snprintf(to, cap, "%s, %02d %s %04d %02d:%02d:%02d GMT", days[t.tm_wday], t.tm_mday,
                     months[t.tm_mon], t.tm_year + 1900, t.tm_hour, t.tm_min, t.tm_sec);
    return n > 0 && (size_t)n < cap ? (size_t)n : 0;
}
