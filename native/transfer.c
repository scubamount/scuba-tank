// One HTTP request at a time to an engine on this machine. A thread runs it, so that the
// server can watch its client meanwhile. What the answer means is decided in transfer.blood.
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include <curl/curl.h>
#include <fcntl.h>
#include <limits.h>
#include <pthread.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#define MOST_WAITING (4u << 20)  // Bytes nobody has taken yet. After that the engine has to wait.
#define LONGEST_WAIT 86400000u   // ms

struct buffer { unsigned char *data; size_t len, cap; };
struct reply { uint64_t status; uint32_t done, failed; };

extern void tank_wake(void);

static pthread_once_t once = PTHREAD_ONCE_INIT;
static bool curl_ready;
static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t changed;

// The caller's thread owns these. The worker uses them only between its start and its join.
static bool active, forwarding, told;
static pthread_t worker;
static CURL *easy;
static CURLM *multi;
static struct curl_slist *headers;
static atomic_bool cancelled;

static bool headed;  // Only for the worker.

// Under the lock.
static struct buffer waiting;
static char *kind;
static long status;
static bool news, done, failed;

static void prepare(void) { curl_ready = curl_global_init(CURL_GLOBAL_DEFAULT) == CURLE_OK; }

static uint64_t milliseconds(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * 1000 + (uint64_t)t.tv_nsec / 1000000;
}

static bool make_condition(void) {
#ifdef __APPLE__
    return pthread_cond_init(&changed, NULL) == 0;
#else
    pthread_condattr_t how;
    if (pthread_condattr_init(&how) != 0) return false;
    bool ok = pthread_condattr_setclock(&how, CLOCK_MONOTONIC) == 0 && pthread_cond_init(&changed, &how) == 0;
    pthread_condattr_destroy(&how);
    return ok;
#endif
}

// Waits for a change, at most until the deadline. False when that has passed.
static bool wait_until(uint64_t deadline) {
    uint64_t now = milliseconds();
    if (now >= deadline) return false;
    struct timespec t;
#ifdef __APPLE__
    uint64_t left = deadline - now;
    t.tv_sec = (time_t)(left / 1000);
    t.tv_nsec = (long)(left % 1000) * 1000000;
    pthread_cond_timedwait_relative_np(&changed, &lock, &t);
#else
    t.tv_sec = (time_t)(deadline / 1000);
    t.tv_nsec = (long)(deadline % 1000) * 1000000;
    pthread_cond_timedwait(&changed, &lock, &t);
#endif
    return true;
}

// Call with the lock held. True when the server has to be woken, which happens without the lock.
static bool announce(void) {
    bool first = !news;
    news = true;
    pthread_cond_broadcast(&changed);
    return first && forwarding;
}

static bool append(const char *data, size_t n) {
    if (n > SIZE_MAX / 2 - waiting.len) return false;
    size_t need = waiting.len + n;
    if (need > waiting.cap) {
        size_t cap = waiting.cap ? waiting.cap : 4096;
        while (cap < need) cap *= 2;
        unsigned char *grown = realloc(waiting.data, cap);
        if (!grown) return false;
        waiting.data = grown;
        waiting.cap = cap;
    }
    memcpy(waiting.data + waiting.len, data, n);
    waiting.len = need;
    return true;
}

static size_t on_header(char *line, size_t size, size_t count, void *unused) {
    (void)unused;
    size_t n = size * count;
    bool blank = (n == 2 && line[0] == '\r' && line[1] == '\n') || (n == 1 && line[0] == '\n');
    if (!blank || headed) return n;
    long code = 0;
    char *type = NULL;
    curl_easy_getinfo(easy, CURLINFO_RESPONSE_CODE, &code);
    if (code < 200) return n;  // The real answer follows.
    curl_easy_getinfo(easy, CURLINFO_CONTENT_TYPE, &type);
    char *copy = type ? strdup(type) : NULL;
    if (type && !copy) return 0;
    headed = true;
    pthread_mutex_lock(&lock);
    status = code;
    kind = copy;
    bool wake = announce();
    pthread_mutex_unlock(&lock);
    if (wake) tank_wake();
    return n;
}

static size_t on_body(char *data, size_t size, size_t count, void *unused) {
    (void)unused;
    size_t n = size * count;
    if (n == 0) return 0;
    pthread_mutex_lock(&lock);
    while (waiting.len >= MOST_WAITING && !cancelled) pthread_cond_wait(&changed, &lock);
    bool ok = !cancelled && append(data, n);
    bool wake = ok && announce();
    pthread_mutex_unlock(&lock);
    if (wake) tank_wake();
    return ok ? n : 0;  // Anything but n ends the transfer.
}

// An engine or another program started meanwhile must not hold this connection open.
static int on_socket(void *unused, curl_socket_t fd, curlsocktype purpose) {
    (void)unused;
    (void)purpose;
    fcntl(fd, F_SETFD, FD_CLOEXEC);
    return CURL_SOCKOPT_OK;
}

static void *work(void *unused) {
    (void)unused;
    bool ok = false;
    if (curl_multi_add_handle(multi, easy) == CURLM_OK) {
        int running = 1;
        while (!cancelled) {
            if (curl_multi_perform(multi, &running) != CURLM_OK || running == 0) break;
            // curl_multi_wakeup ends this wait, also when it was called just before.
            if (curl_multi_poll(multi, NULL, 0, 60000, NULL) != CURLM_OK) break;
        }
        int left;
        for (CURLMsg *m; (m = curl_multi_info_read(multi, &left));)
            if (m->msg == CURLMSG_DONE) ok = m->data.result == CURLE_OK;
        curl_multi_remove_handle(multi, easy);
    }
    pthread_mutex_lock(&lock);
    done = true;
    failed = !ok;
    pthread_cond_broadcast(&changed);
    pthread_mutex_unlock(&lock);
    if (forwarding && !cancelled) tank_wake();
    return NULL;
}

static bool plain(const unsigned char *text, size_t n) {
    for (size_t i = 0; i < n; i++)
        if (text[i] <= ' ' || text[i] == 127) return false;
    return true;
}

static bool add_header(const char *line) {
    struct curl_slist *longer = curl_slist_append(headers, line);
    if (longer) headers = longer;
    return longer != NULL;
}

static bool add_key(const unsigned char *key, size_t n) {
    static const char before[] = "Authorization: Bearer ";
    char *line = malloc(sizeof before + n);
    if (!line) return false;
    memcpy(line, before, sizeof before - 1);
    memcpy(line + sizeof before - 1, key, n);
    line[sizeof before - 1 + n] = 0;
    bool ok = add_header(line);
    free(line);
    return ok;
}

static bool describe(uint64_t port, const unsigned char *path, size_t path_len,
                     const unsigned char *body, size_t body_len,
                     const unsigned char *key, size_t key_len, bool probe) {
    char url[64];
    snprintf(url, sizeof url, "http://127.0.0.1:%llu/", (unsigned long long)port);
    char *target = strndup((const char *)path, path_len);
    if (!target) return false;
#define SET(option, value) (curl_easy_setopt(easy, option, value) == CURLE_OK)
    // The path goes out as it came, so curl must not tidy it as a part of the URL.
    bool ok = SET(CURLOPT_URL, url) && SET(CURLOPT_REQUEST_TARGET, target)
        && SET(CURLOPT_HTTP_VERSION, (long)CURL_HTTP_VERSION_1_1)
        && SET(CURLOPT_PROXY, "") && SET(CURLOPT_FOLLOWLOCATION, 0L) && SET(CURLOPT_NOSIGNAL, 1L)
        && SET(CURLOPT_SOCKOPTFUNCTION, on_socket)
        && SET(CURLOPT_HEADERFUNCTION, on_header) && SET(CURLOPT_WRITEFUNCTION, on_body)
        && (probe ? SET(CURLOPT_TIMEOUT_MS, 500L)
                  : SET(CURLOPT_CONNECTTIMEOUT_MS, (long)INT_MAX));  // 0 would mean five minutes.
    free(target);
    // Without "Expect:" curl waits for a "100 Continue" before a large body.
    ok = ok && add_header("Accept-Encoding: identity") && add_header("Accept:") && add_header("Expect:");
    if (body_len > 0)
        ok = ok && add_header("Content-Type: application/json")
            && SET(CURLOPT_POSTFIELDSIZE_LARGE, (curl_off_t)body_len)
            && SET(CURLOPT_COPYPOSTFIELDS, (const char *)body);
    if (key_len > 0) ok = ok && add_key(key, key_len);
    return ok && SET(CURLOPT_HTTPHEADER, headers);
#undef SET
}

static void release(void) {
    if (easy) curl_easy_cleanup(easy);
    if (multi) curl_multi_cleanup(multi);
    curl_slist_free_all(headers);
    free(waiting.data);
    free(kind);
    easy = NULL;
    multi = NULL;
    headers = NULL;
    waiting = (struct buffer){0};
    kind = NULL;
}

// Signals are for the server's own thread.
static bool start(void) {
    sigset_t all, before;
    sigfillset(&all);
    if (pthread_sigmask(SIG_SETMASK, &all, &before) != 0) return false;
    bool ok = pthread_create(&worker, NULL, work, NULL) == 0;
    pthread_sigmask(SIG_SETMASK, &before, NULL);
    return ok;
}

// 0: started. 1: the last request is not finished. 2: a path or key that HTTP cannot carry. 3: no resources.
int32_t tank_transfer_begin(uint64_t port, const unsigned char *path, size_t path_len,
                            const unsigned char *body, size_t body_len,
                            const unsigned char *key, size_t key_len, uint32_t probe) {
    if (active) return 1;
    if (path_len == 0 || !plain(path, path_len) || !plain(key, key_len)) return 2;
    pthread_once(&once, prepare);
    if (!curl_ready || !make_condition()) return 3;
    forwarding = key_len > 0 && !probe;
    told = headed = news = done = failed = false;
    cancelled = false;
    status = 0;
    easy = curl_easy_init();
    multi = curl_multi_init();
    if (!easy || !multi || !describe(port, path, path_len, body, body_len, key, key_len, probe != 0) || !start()) {
        release();
        pthread_cond_destroy(&changed);
        return 3;
    }
    active = true;
    return 0;
}

// 1 with what is new, 0 when nothing came in time or the end was already reported.
// The caller frees both buffers.
int32_t tank_transfer_next(uint64_t wait_ms, struct reply *reply, struct buffer *type, struct buffer *bytes) {
    if (!active || told) return 0;
    uint64_t deadline = milliseconds() + (wait_ms < LONGEST_WAIT ? wait_ms : LONGEST_WAIT);
    pthread_mutex_lock(&lock);
    while (!news && !done && wait_until(deadline)) {}
    if (!news && !done) {
        pthread_mutex_unlock(&lock);
        return 0;
    }
    // What came before a failure is reported first, so that a client still gets it.
    told = done && !(failed && waiting.len > 0);
    reply->status = (uint64_t)status;
    reply->done = told;
    reply->failed = told && failed;
    if (kind && (type->data = (unsigned char *)strdup(kind))) type->len = type->cap = strlen(kind);
    *bytes = waiting;
    waiting = (struct buffer){0};
    news = false;
    pthread_cond_broadcast(&changed);  // There is room again.
    pthread_mutex_unlock(&lock);
    return 1;
}

void tank_transfer_finish(void) {
    if (!active) return;
    cancelled = true;
    pthread_mutex_lock(&lock);
    pthread_cond_broadcast(&changed);
    pthread_mutex_unlock(&lock);
    curl_multi_wakeup(multi);
    pthread_join(worker, NULL);
    release();
    pthread_cond_destroy(&changed);
    active = false;
}
