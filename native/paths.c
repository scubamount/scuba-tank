#include <limits.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>
#ifdef __APPLE__
#include <mach-o/dyld.h>
#endif

struct buffer { unsigned char *data; size_t len, cap; };

// Hands a malloc string to Blood, which frees it. NULL becomes an empty buffer.
static void give(struct buffer *b, char *s) {
    size_t len = s ? strlen(s) : 0;
    *b = (struct buffer){(unsigned char *)s, len, s ? len + 1 : 0};
}

static char *c_path(const unsigned char *path, size_t len) {
    if (!len || memchr(path, 0, len)) return NULL;
    char *s = malloc(len + 1);
    if (!s) return NULL;
    memcpy(s, path, len);
    s[len] = 0;
    return s;
}

// A program that this user may start.
int32_t tank_path_runs(const unsigned char *path, size_t len) {
    char *s = c_path(path, len);
    struct stat st;
    int yes = s && !stat(s, &st) && !S_ISDIR(st.st_mode) && !access(s, F_OK | X_OK);
    free(s);
    return yes;
}

int32_t tank_path_file(const unsigned char *path, size_t len) {
    char *s = c_path(path, len);
    struct stat st;
    int yes = s && !stat(s, &st) && S_ISREG(st.st_mode);
    free(s);
    return yes;
}

void tank_path_cwd(struct buffer *b) { give(b, getcwd(NULL, 0)); }

// The search path of the system, for a process that has no PATH.
void tank_path_standard(struct buffer *b) {
    size_t n = confstr(_CS_PATH, NULL, 0);
    char *s = n ? malloc(n) : NULL;
    if (s) confstr(_CS_PATH, s, n);
    give(b, s);
}

// The running program, with links followed.
void tank_path_program(struct buffer *b) {
#ifdef __APPLE__
    uint32_t n = 0;
    _NSGetExecutablePath(NULL, &n);
    char *s = malloc(n);
    char *real = s && !_NSGetExecutablePath(s, &n) ? realpath(s, NULL) : NULL;
    free(s);
    give(b, real);
#else
    give(b, realpath("/proc/self/exe", NULL));
#endif
}
