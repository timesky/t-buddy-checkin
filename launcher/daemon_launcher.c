/*
 * buddy-checkin daemon 启动器（launchd 任务主进程）。
 *
 * 为什么要它：macOS TCC 把「辅助功能 / 屏幕录制」授权记在**责任进程**
 * （responsible process）上。旧 plist 是 /bin/sh run.sh daemon → exec python3.11，
 * 责任进程就变成 Homebrew 的 python 解释器：给 agent-desktop 本体授权没用
 * （子进程继承 python 的责任身份），给 python 授权又随 brew 升级换路径/换 cdhash
 * 失效且范围过宽。
 *
 * 本启动器作为 launchd 任务主进程 fork 出 run.sh daemon 子进程，自己常驻转发
 * 信号。子进程（python → agent-desktop）的责任进程是它，TCC 授权就稳定绑定在
 * 这个专门的可执行文件上（<repo>/bin/buddy-checkin-daemon）。
 *
 * 注意：重编后 cdhash 变化，系统设置里的授权条目会失效，需要重新添加。
 */
#include <errno.h>
#include <libgen.h>
#include <limits.h>
#include <mach-o/dyld.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>

static volatile sig_atomic_t g_child = -1;
static volatile sig_atomic_t g_signal = 0;

static void on_signal(int sig) {
    g_signal = sig;
    if (g_child > 0) {
        kill(g_child, sig);
    }
}

int main(int argc, char **argv) {
    char exe[PATH_MAX];
    uint32_t sz = sizeof(exe);
    if (_NSGetExecutablePath(exe, &sz) != 0) {
        fprintf(stderr, "buddy-checkin-daemon: executable path too long\n");
        return 2;
    }
    char real[PATH_MAX];
    if (!realpath(exe, real)) {
        perror("buddy-checkin-daemon: realpath");
        return 2;
    }
    /* <repo>/bin/buddy-checkin-daemon -> repo 根目录 = 上两级 */
    char *slash = strrchr(real, '/');
    if (!slash) return 2;
    *slash = '\0';
    slash = strrchr(real, '/');
    if (!slash) return 2;
    *slash = '\0';
    if (chdir(real) != 0) {
        perror("buddy-checkin-daemon: chdir");
        return 2;
    }

    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = on_signal;
    sigemptyset(&sa.sa_mask);
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGHUP, &sa, NULL);

    pid_t pid = fork();
    if (pid < 0) {
        perror("buddy-checkin-daemon: fork");
        return 2;
    }
    if (pid == 0) {
        signal(SIGTERM, SIG_DFL);
        signal(SIGINT, SIG_DFL);
        signal(SIGHUP, SIG_DFL);
        char *args[4];
        int n = 0;
        args[n++] = (char *)"/bin/sh";
        args[n++] = (char *)"run.sh";
        args[n++] = (argc > 1) ? argv[1] : (char *)"daemon";
        args[n] = NULL;
        execv("/bin/sh", args);
        perror("buddy-checkin-daemon: execv run.sh");
        _exit(127);
    }
    g_child = pid;

    int status = 0;
    for (;;) {
        pid_t done = waitpid(pid, &status, 0);
        if (done == pid) break;
        if (done < 0 && errno == EINTR) continue;  /* 信号已转发给子进程，继续等 */
        status = 1 << 8;
        break;
    }
    if (WIFEXITED(status)) return WEXITSTATUS(status);
    if (WIFSIGNALED(status)) return 128 + WTERMSIG(status);
    return 0;
}
