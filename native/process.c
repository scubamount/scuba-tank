#ifdef __linux__
#define _GNU_SOURCE
#endif
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <signal.h>
#include <spawn.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>
#ifdef __APPLE__
#include <libproc.h>
#include <sys/proc.h>
#include <sys/sysctl.h>
#else
#include <sys/prctl.h>
#include <sys/syscall.h>
#endif

#define STILL_RUNS 256  // No exit code and no signal has this number.

extern char **environ;
struct buffer { unsigned char *data; size_t len, cap; };

static int put(struct buffer *b, const void *data, size_t n) {
    if (n > b->cap - b->len) {
        size_t cap = b->cap ? b->cap : 4096;
        while (cap - b->len < n) cap *= 2;
        unsigned char *grown = realloc(b->data, cap);
        if (!grown) return ENOMEM;
        b->data = grown;
        b->cap = cap;
    }
    memcpy(b->data + b->len, data, n);
    b->len += n;
    return 0;
}

static int put_text(struct buffer *b, const char *text) { return put(b, text, strlen(text) + 1); }

static int put_row(struct buffer *b, int32_t pid, int32_t parent, int32_t group) {
    int32_t row[] = {pid, parent, group};
    return put(b, row, sizeof(row));
}

static int finish(struct buffer *b, int error) {
    if (error) {
        free(b->data);
        *b = (struct buffer){0};
    }
    return error;
}

#ifdef __APPLE__

static int processes(struct kinfo_proc **list, size_t *count) {
    int name[] = {CTL_KERN, KERN_PROC, KERN_PROC_ALL};
    for (;;) {
        size_t size = 0;
        if (sysctl(name, 3, NULL, &size, NULL, 0)) return errno;
        size += 64 * sizeof(**list);  // Programs start between the two calls.
        *list = malloc(size);
        if (!*list) return ENOMEM;
        if (!sysctl(name, 3, *list, &size, NULL, 0)) {
            *count = size / sizeof(**list);
            return 0;
        }
        int error = errno;
        free(*list);
        if (error != ENOMEM) return error;
    }
}

// One path for each program: its first argument, as "ps" shows it, so that a link in a game's folder keeps its
// name. The system hides the arguments of other users' programs, but not the path of the file or the short name.
int32_t tank_programs(struct buffer *found) {
    int name[] = {CTL_KERN, KERN_ARGMAX}, limit, error;
    size_t size = sizeof(limit), count;
    if (sysctl(name, 2, &limit, &size, NULL, 0)) return errno;
    char *arguments = malloc((size_t)limit + 1);
    if (!arguments) return ENOMEM;
    struct kinfo_proc *list;
    error = processes(&list, &count);
    if (error) {
        free(arguments);
        return error;
    }
    for (size_t i = 0; i < count && !error; i++) {
        if (list[i].kp_proc.p_stat == SZOMB) continue;
        pid_t pid = list[i].kp_proc.p_pid;
        const char *path = "";
        int query[] = {CTL_KERN, KERN_PROCARGS2, pid};
        size = (size_t)limit;
        if (!sysctl(query, 3, arguments, &size, NULL, 0) && size > sizeof(int)) {
            char *end = arguments + size;
            *end = 0;
            // The number of arguments, the path that was started, zeros, then the arguments.
            const char *next = arguments + sizeof(int);
            next += strlen(next);
            while (next < end && !*next) next++;
            if (*(int *)arguments > 0 && next < end) path = next;
        }
        char file[PROC_PIDPATHINFO_MAXSIZE];
        if (!*path) path = proc_pidpath(pid, file, sizeof(file)) > 0 ? file : list[i].kp_proc.p_comm;
        error = put_text(found, path);
    }
    free(list);
    free(arguments);
    return finish(found, error);
}

int32_t tank_process_table(struct buffer *rows) {
    struct kinfo_proc *list;
    size_t count;
    int error = processes(&list, &count);
    if (error) return error;
    for (size_t i = 0; i < count && !error; i++)
        if (list[i].kp_proc.p_stat != SZOMB)
            error = put_row(rows, list[i].kp_proc.p_pid, list[i].kp_eproc.e_ppid, list[i].kp_eproc.e_pgid);
    free(list);
    return finish(rows, error);
}

#else

// Read the beginning of a file of /proc, with a zero after it.
static ssize_t head(const char *pid, const char *name, char *text, size_t room) {
    char path[64];
    snprintf(path, sizeof(path), "/proc/%.20s/%s", pid, name);
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) return -1;
    size_t used = 0;
    ssize_t n;
    while (used < room - 1 && (n = read(fd, text + used, room - 1 - used)) > 0) used += (size_t)n;
    close(fd);
    text[used] = 0;
    return (ssize_t)used;
}

int32_t tank_programs(struct buffer *found) {
    DIR *proc = opendir("/proc");
    if (!proc) return errno;
    int error = 0;
    for (struct dirent *entry; !error && (entry = readdir(proc));) {
        if (entry->d_name[0] < '0' || entry->d_name[0] > '9') continue;
        char path[64], file[PATH_MAX + 1], arguments[2 * PATH_MAX];
        snprintf(path, sizeof(path), "/proc/%.20s/exe", entry->d_name);
        ssize_t n = readlink(path, file, sizeof(file) - 1);
        if (n < 0) continue;  // It has ended, or it belongs to another user.
        file[n] = 0;
        error = put_text(found, file);
        const char *base = strrchr(file, '/');
        if (error || strncmp(base ? base + 1 : file, "wine", 4)) continue;
        // A Windows game under Proton: the program is Wine, the game is its argument.
        n = head(entry->d_name, "cmdline", arguments, sizeof(arguments));
        const char *next = arguments;
        for (int i = 0; i < 2 && !error && next - arguments < n; i++) {
            size_t len = strlen(next);
            if (len >= 4 && !strcasecmp(next + len - 4, ".exe")) error = put_text(found, next);
            next += len + 1;
        }
    }
    closedir(proc);
    return finish(found, error);
}

int32_t tank_process_table(struct buffer *rows) {
    DIR *proc = opendir("/proc");
    if (!proc) return errno;
    int error = 0;
    for (struct dirent *entry; !error && (entry = readdir(proc));) {
        if (entry->d_name[0] < '0' || entry->d_name[0] > '9') continue;
        char text[1024], state;
        int parent, group;
        if (head(entry->d_name, "stat", text, sizeof(text)) < 0) continue;  // It has ended since then.
        const char *rest = strrchr(text, ')');  // The name before it can hold anything.
        if (rest && sscanf(rest + 1, " %c %d %d", &state, &parent, &group) == 3 && state != 'Z')
            error = put_row(rows, atoi(entry->d_name), parent, group);
    }
    closedir(proc);
    return finish(rows, error);
}

#endif

struct launch { char **argv; int log; pid_t pid; };

#ifdef __APPLE__

static int attempt(const char *file, struct launch *l) {
    posix_spawn_file_actions_t actions;
    posix_spawnattr_t options;
    int error = posix_spawn_file_actions_init(&actions);
    if (error) return error;
    error = posix_spawnattr_init(&options);
    if (error) {
        posix_spawn_file_actions_destroy(&actions);
        return error;
    }
    sigset_t none, all;
    sigemptyset(&none);
    sigfillset(&all);
    sigdelset(&all, SIGKILL);
    sigdelset(&all, SIGSTOP);
    // The engine must not keep the port of the server or the connection of a client open.
    error = posix_spawnattr_setflags(&options, POSIX_SPAWN_SETSID | POSIX_SPAWN_CLOEXEC_DEFAULT |
                                     POSIX_SPAWN_SETSIGMASK | POSIX_SPAWN_SETSIGDEF);
    if (!error) error = posix_spawnattr_setsigmask(&options, &none);
    if (!error) error = posix_spawnattr_setsigdefault(&options, &all);
    if (!error) error = posix_spawn_file_actions_addopen(&actions, 0, "/dev/null", O_RDONLY, 0);
    if (!error) error = posix_spawn_file_actions_adddup2(&actions, l->log, 1);
    if (!error) error = posix_spawn_file_actions_adddup2(&actions, l->log, 2);
    if (!error) error = posix_spawn(&l->pid, file, &actions, &options, l->argv, environ);
    posix_spawnattr_destroy(&options);
    posix_spawn_file_actions_destroy(&actions);
    return error;
}

#else

static int attempt(const char *file, struct launch *l) {
    execve(file, l->argv, environ);
    return errno;
}

#endif

// Try the program in each folder of the PATH. Safe after fork.
static int search(const char *path, struct launch *l) {
    const char *name = l->argv[0];
    if (strchr(name, '/')) return attempt(name, l);
    size_t len = strlen(name);
    int kept = 0;
    for (;;) {
        char file[PATH_MAX];
        size_t folder = strcspn(path, ":");
        int error = ENAMETOOLONG;
        if (folder + len + 2 <= sizeof(file)) {
            char *end = file;
            memcpy(end, path, folder);
            end += folder;
            if (folder) *end++ = '/';
            memcpy(end, name, len + 1);
            error = attempt(file, l);
            if (!error) return 0;
        }
        if (!kept && error != ENOENT && error != ENOTDIR) kept = error;
        if (!path[folder]) return kept ? kept : error;
        path += folder + 1;
    }
}

#ifdef __APPLE__

static int launch(const char *path, struct launch *l) { return search(path, l); }

#else

static void child(const char *path, struct launch *l, int result, pid_t parent) {
    struct sigaction normal;
    memset(&normal, 0, sizeof(normal));
    normal.sa_handler = SIG_DFL;
    for (int sign = 1; sign < NSIG; sign++) sigaction(sign, &normal, NULL);
    sigset_t none;
    sigemptyset(&none);
    sigprocmask(SIG_SETMASK, &none, NULL);
    int error = 0, empty = open("/dev/null", O_RDONLY);
    if (empty < 0 || setsid() < 0 || dup2(empty, 0) < 0 || dup2(l->log, 1) < 0 || dup2(l->log, 2) < 0) error = errno;
    // The kernel stops the engine when the thread that started it ends.
    prctl(PR_SET_PDEATHSIG, SIGTERM);
    if (getppid() != parent) _exit(127);
    // The engine must not keep the port of the server or the connection of a client open.
#ifdef SYS_close_range
    if (syscall(SYS_close_range, 3u, ~0u, 4u))  // CLOSE_RANGE_CLOEXEC, since Linux 5.11.
#endif
        for (int fd = 3, end = (int)sysconf(_SC_OPEN_MAX); fd < end; fd++) fcntl(fd, F_SETFD, FD_CLOEXEC);
    if (!error) error = search(path, l);
    ssize_t n;
    do n = write(result, &error, sizeof(error)); while (n < 0 && errno == EINTR);
    _exit(127);
}

static int launch(const char *path, struct launch *l) {
    int result[2], error = 0;
    if (pipe2(result, O_CLOEXEC)) return errno;
    sigset_t all, before;
    sigfillset(&all);
    // No handler of the server may run in the child.
    pthread_sigmask(SIG_SETMASK, &all, &before);
    pid_t parent = getpid();
    l->pid = fork();
    if (l->pid < 0) error = errno;
    if (!l->pid) {
        int high = fcntl(result[1], F_DUPFD_CLOEXEC, 3);
        child(path, l, high < 0 ? result[1] : high, parent);
    }
    pthread_sigmask(SIG_SETMASK, &before, NULL);
    close(result[1]);
    if (!error) {
        ssize_t n;
        do n = read(result[0], &error, sizeof(error)); while (n < 0 && errno == EINTR);
        if (n != sizeof(error)) error = 0;  // The pipe closed because the program runs.
        else while (waitpid(l->pid, NULL, 0) < 0 && errno == EINTR) {}
    }
    close(result[0]);
    return error;
}

#endif

// The words are the path of the log, then the command, each with a zero after it. Returns the number of the
// process, or minus the error.
int32_t tank_engine_start(const char *words, size_t size) {
    size_t count = 0;
    for (size_t i = 0; i < size; i++) count += !words[i];
    if (count < 2) return -EINVAL;
    struct launch l = {calloc(count, sizeof(char *)), -1, 0};
    if (!l.argv) return -ENOMEM;
    const char *next = words + strlen(words) + 1;
    for (size_t i = 0; i + 1 < count; i++) {
        l.argv[i] = (char *)next;
        next += strlen(next) + 1;
    }
    int error = 0, log = open(words, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0666);
    if (log >= 0) l.log = fcntl(log, F_DUPFD_CLOEXEC, 3);  // Not one of the three that the engine gets.
    if (l.log < 0) error = errno;
    if (log >= 0) close(log);
    if (!error) {
        const char *path = getenv("PATH");
        error = launch(path ? path : "/bin:/usr/bin", &l);
        close(l.log);
    }
    free(l.argv);
    return error ? -error : l.pid;
}

// Leaves the result in place: until it is read, no other process or group gets this number.
int32_t tank_engine_poll(int32_t pid) {
    siginfo_t info;
    memset(&info, 0, sizeof(info));
    while (waitid(P_PID, (id_t)pid, &info, WEXITED | WNOHANG | WNOWAIT))
        if (errno != EINTR) return 0;  // Whoever started the server lets the system drop all results.
    if (!info.si_pid) return STILL_RUNS;
    return info.si_code == CLD_EXITED ? info.si_status & 0xff : -info.si_status;
}

void tank_group_signal(int32_t group, int32_t sign) { killpg(group, sign); }  // It can have ended since then.

void tank_engine_reap(int32_t pid) {
    while (waitpid(pid, NULL, 0) < 0 && errno == EINTR) {}
}
