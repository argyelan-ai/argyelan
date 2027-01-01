// docker/omp-bridge/oomscore.c — LD_PRELOAD helper: a command started by omp
// raises its own oom_score_adj, so the kernel ends the command before the
// agent or the chat daemon. Raising needs no privilege; children inherit it.
//
// Loaded into every dynamic process through the image's LD_PRELOAD. Only a
// direct child of the harness (MC_OOM_PARENT_COMM, set by the harness image)
// changes its score; the harness itself and all other helpers stay at 0.

#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static int parent_is(const char *want) {
    if (!want || !*want)
        return 0;
    char path[64];
    char comm[64];
    int n = snprintf(path, sizeof(path), "/proc/%ld/comm", (long)getppid());
    if (n <= 0 || (size_t)n >= sizeof(path))
        return 0;
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0)
        return 0;
    ssize_t got = read(fd, comm, sizeof(comm) - 1);
    close(fd);
    if (got <= 0)
        return 0;
    comm[got] = '\0';
    char *nl = strchr(comm, '\n');
    if (nl)
        *nl = '\0';
    return strcmp(comm, want) == 0;
}

__attribute__((constructor))
static void command_raises_its_score(void) {
    if (!parent_is(getenv("MC_OOM_PARENT_COMM")))
        return;
    const char *path = getenv("MC_OOM_SCORE_FILE");
    if (!path || !*path)
        path = "/proc/self/oom_score_adj";
    int fd = open(path, O_WRONLY | O_CLOEXEC);
    if (fd < 0)
        return;
    const char value[] = "1000\n";
    ssize_t ignored = write(fd, value, sizeof(value) - 1);
    (void)ignored;
    close(fd);
}
