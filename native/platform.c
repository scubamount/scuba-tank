#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <spawn.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

extern char **environ;
struct buffer { unsigned char *data; size_t len, cap; };

void tank_take(struct buffer *b, unsigned char *dst, size_t n) {
    if (n && n == b->len) memcpy(dst, b->data, n);
    free(b->data);
    *b = (struct buffer){0};
}

size_t tank_decimal(double x, unsigned char *dst, size_t n) {
    int len = snprintf((char *)dst, n, "%.1f", x);
    return len < 0 || (size_t)len >= n ? 0 : len;
}

static long elapsed_ms(void) {
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return now.tv_sec * 1000 + now.tv_nsec / 1000000;
}

size_t tank_card(char *out, size_t cap) {
    int pipes[2];
    if (pipe(pipes)) return 0;
    posix_spawn_file_actions_t actions;
    posix_spawn_file_actions_init(&actions);
    posix_spawn_file_actions_addclose(&actions, pipes[0]);
    posix_spawn_file_actions_adddup2(&actions, pipes[1], 1);
    posix_spawn_file_actions_addclose(&actions, pipes[1]);
    posix_spawn_file_actions_addopen(&actions, 2, "/dev/null", O_WRONLY, 0);
    char *args[] = {"nvidia-smi", "--query-gpu=name,memory.used,memory.total", "--format=csv,noheader,nounits", NULL};
    pid_t pid;
    int failed = posix_spawnp(&pid, args[0], &actions, NULL, args, environ);
    posix_spawn_file_actions_destroy(&actions);
    close(pipes[1]);
    size_t used = 0;
    if (!failed) {
        long deadline = elapsed_ms() + 5000;
        struct pollfd fd = {pipes[0], POLLIN, 0};
        while (used < cap) {
            long left = deadline - elapsed_ms();
            if (left <= 0 || poll(&fd, 1, (int)left) <= 0) break;
            ssize_t n = read(pipes[0], out + used, cap - used);
            if (n <= 0) break;
            used += (size_t)n;
        }
        int status;
        while (waitpid(pid, &status, WNOHANG) == 0) {
            if (elapsed_ms() >= deadline) {
                kill(pid, SIGKILL);
                waitpid(pid, &status, 0);
                used = 0;
                break;
            }
            usleep(1000);
        }
    }
    close(pipes[0]);
    return used;
}

// Neither a blocked terminal nor a slow nvidia-smi may hold the graphics card.
struct line { struct line *next; int memory; char stamp[10]; char text[]; };
static struct line *first, *last;
static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t change = PTHREAD_COND_INITIALIZER;
static int closing, ended;
static pthread_t printer;

static void *print_lines(void *unused) {
    (void)unused;
    pthread_mutex_lock(&lock);
    for (;;) {
        while (!first && !closing) pthread_cond_wait(&change, &lock);
        if (!first) break;
        struct line *p = first;
        first = p->next;
        if (!first) last = NULL;
        pthread_mutex_unlock(&lock);
        char card[4096];
        size_t n = p->memory ? tank_card(card, sizeof(card)-1) : 0;
        card[n] = 0;
        card[strcspn(card, "\r\n")] = 0;
        char *total = strrchr(card, ',');
        if (total) *total++ = 0;
        char *used = strrchr(card, ',');
        printf("%s  %s", p->stamp, p->text);
        if (used && total) printf(" Card memory in use: %ld of %ld MiB.", strtol(used+1,NULL,10), strtol(total,NULL,10));
        puts("");
        fflush(stdout);
        free(p);
        pthread_mutex_lock(&lock);
    }
    ended = 1;
    pthread_cond_signal(&change);
    pthread_mutex_unlock(&lock);
    return NULL;
}

int32_t tank_printer(void) { return pthread_create(&printer, NULL, print_lines, NULL); }

void tank_say(const char *text, size_t len, int32_t memory) {
    struct line *p = malloc(sizeof(*p) + len + 1);
    if (!p) return;
    p->next = NULL;
    p->memory = memory;
    time_t now = time(NULL);
    struct tm tm;
    localtime_r(&now, &tm);
    strftime(p->stamp, sizeof(p->stamp), "%H:%M:%S", &tm);
    memcpy(p->text, text, len);
    p->text[len] = 0;
    pthread_mutex_lock(&lock);
    if (last) last->next = p;
    else first = p;
    last = p;
    pthread_cond_signal(&change);
    pthread_mutex_unlock(&lock);
}

void tank_finish_printer(void) {
    struct timespec deadline;
    clock_gettime(CLOCK_REALTIME, &deadline);
    deadline.tv_sec += 3;
    pthread_mutex_lock(&lock);
    closing = 1;
    pthread_cond_signal(&change);
    while (!ended && pthread_cond_timedwait(&change, &lock, &deadline) == 0) {}
    int join = ended;
    pthread_mutex_unlock(&lock);
    if (join) pthread_join(printer, NULL);
}
