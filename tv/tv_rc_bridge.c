/*
 * tv_rc_bridge.c - Lightweight evdev splitter for Android TV (Skyworth_BT_RC86)
 *
 * Runs on Android TV via `adb shell /data/local/tmp/tv_rc_bridge`.
 * - Dynamically locates the Bluetooth remote input device by name.
 * - Controlled by the Linux host over stdin:
 *     GRAB 1            -> Grab physical remote; intercept configured keys to stdout,
 *                          passthrough all other keys (Volume, Power, Home, Source...)
 *                          to Android via /dev/uinput.
 *     GRAB 0            -> Release grab immediately (100% native TV control).
 *     INJECT <code>     -> Inject a tap (down + up) of Linux keycode into TV /dev/uinput
 *                          (e.g. long-press Menu to open TV source settings).
 *     INTERCEPT c1,c2.. -> Set comma-separated list of Linux keycodes to intercept.
 *     QUIT              -> Exit cleanly (auto-releases grab).
 * - Safety: If stdin closes (ADB disconnect / host crash), process exits immediately
 *   and the kernel automatically releases EVIOCGRAB.
 */

#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/input.h>
#include <linux/uinput.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <unistd.h>

#define MAX_KEYCODE 768
#define DEFAULT_DEVICE_NAME "Skyworth_BT_RC86"

static volatile sig_atomic_t g_running = 1;
static bool g_intercept[MAX_KEYCODE];

static void handle_signal(int sig) {
    (void)sig;
    g_running = 0;
}

static void init_default_intercepts(void) {
    memset(g_intercept, 0, sizeof(g_intercept));
    /* Default Linux navigation keys for Skyworth_BT_RC86 */
    int defaults[] = {
        KEY_UP,      /* 103 */
        KEY_DOWN,    /* 108 */
        KEY_LEFT,    /* 105 */
        KEY_RIGHT,   /* 106 */
        KEY_SELECT,  /* 353 - OK button */
        KEY_BACK,    /* 158 - Back button */
        KEY_COMPOSE, /* 127 - Menu button */
    };
    size_t n = sizeof(defaults) / sizeof(defaults[0]);
    for (size_t i = 0; i < n; i++) {
        if (defaults[i] > 0 && defaults[i] < MAX_KEYCODE) {
            g_intercept[defaults[i]] = true;
        }
    }
}

static void parse_intercept_list(const char *csv) {
    memset(g_intercept, 0, sizeof(g_intercept));
    char *copy = strdup(csv);
    if (!copy) return;
    char *saveptr = NULL;
    char *tok = strtok_r(copy, ", \t\r\n", &saveptr);
    while (tok) {
        int code = atoi(tok);
        if (code > 0 && code < MAX_KEYCODE) {
            g_intercept[code] = true;
        }
        tok = strtok_r(NULL, ", \t\r\n", &saveptr);
    }
    free(copy);
}

static int find_event_device(const char *target_name, char *out_path, size_t out_len) {
    FILE *fp = fopen("/proc/bus/input/devices", "r");
    if (!fp) return -1;

    char line[512];
    bool matched = false;
    while (fgets(line, sizeof(line), fp)) {
        if (line[0] == '\n') {
            matched = false;
            continue;
        }
        if (strncmp(line, "N: Name=", 8) == 0) {
            if (strstr(line, target_name) != NULL) {
                matched = true;
            }
        } else if (matched && strncmp(line, "H: Handlers=", 12) == 0) {
            char *p = strstr(line, "event");
            if (p) {
                int ev_num = -1;
                if (sscanf(p, "event%d", &ev_num) == 1 && ev_num >= 0) {
                    snprintf(out_path, out_len, "/dev/input/event%d", ev_num);
                    fclose(fp);
                    return 0;
                }
            }
        }
    }
    fclose(fp);
    return -1;
}

static int create_passthrough_uinput(int ev_fd) {
    int ufd = open("/dev/uinput", O_WRONLY | O_NONBLOCK);
    if (ufd < 0) {
        fprintf(stderr, "WARN: open(/dev/uinput) failed: %s\n", strerror(errno));
        return -1;
    }

    if (ioctl(ufd, UI_SET_EVBIT, EV_KEY) < 0 ||
        ioctl(ufd, UI_SET_EVBIT, EV_SYN) < 0) {
        fprintf(stderr, "WARN: UI_SET_EVBIT failed: %s\n", strerror(errno));
        close(ufd);
        return -1;
    }

    /*
     * Mirror the exact EV_KEY capability bitmap from the physical remote,
     * excluding stylus/digitizer/touch button ranges (0x140..0x14f) so Android
     * EventHub classifies this device as a Keyboard/Remote (0x00000021) with
     * Generic.kl rather than an External Stylus (0x00000800).
     */
    unsigned char keybit[(KEY_MAX + 7) / 8];
    memset(keybit, 0, sizeof(keybit));
    bool mirrored = (ioctl(ev_fd, EVIOCGBIT(EV_KEY, sizeof(keybit)), keybit) >= 0);

    for (int code = 1; code < MAX_KEYCODE; code++) {
        /* Never set BTN_DIGI / BTN_TOOL_PEN / BTN_STYLUS range */
        if (code >= 0x140 && code <= 0x14f) continue;
        if (mirrored) {
            if ((keybit[code / 8] & (1 << (code % 8))) != 0) {
                ioctl(ufd, UI_SET_KEYBIT, code);
            }
        } else {
            /* Fallback: standard keyboard (1..255) + remote keys (352..767) */
            if (code <= 255 || code >= 352) {
                ioctl(ufd, UI_SET_KEYBIT, code);
            }
        }
    }

    struct uinput_user_dev uud;
    memset(&uud, 0, sizeof(uud));
    snprintf(uud.name, UINPUT_MAX_NAME_SIZE, "Skyworth_RC_Passthrough");
    uud.id.bustype = BUS_BLUETOOTH;
    uud.id.vendor = 0x0094;
    uud.id.product = 0x0013;
    uud.id.version = 0x0111;

    if (write(ufd, &uud, sizeof(uud)) < 0) {
        fprintf(stderr, "WARN: write(uinput_user_dev) failed: %s\n", strerror(errno));
        close(ufd);
        return -1;
    }
    if (ioctl(ufd, UI_DEV_CREATE) < 0) {
        fprintf(stderr, "WARN: UI_DEV_CREATE failed: %s\n", strerror(errno));
        close(ufd);
        return -1;
    }
    return ufd;
}

static void emit_uinput(int ufd, uint16_t type, uint16_t code, int32_t value) {
    if (ufd < 0) return;
    struct input_event ev;
    memset(&ev, 0, sizeof(ev));
    ev.type = type;
    ev.code = code;
    ev.value = value;
    ssize_t unused = write(ufd, &ev, sizeof(ev));
    (void)unused;
}

static void passthrough_key(int ufd, uint16_t code, int32_t value) {
    emit_uinput(ufd, EV_KEY, code, value);
    emit_uinput(ufd, EV_SYN, SYN_REPORT, 0);
}

static void inject_tap(int ufd, int code) {
    if (ufd < 0 || code <= 0 || code >= MAX_KEYCODE) return;
    passthrough_key(ufd, (uint16_t)code, 1);
    usleep(40000);
    passthrough_key(ufd, (uint16_t)code, 0);
}

int main(int argc, char **argv) {
    const char *device_name = (argc >= 2 && argv[1][0] != '\0') ? argv[1] : DEFAULT_DEVICE_NAME;

    signal(SIGINT, handle_signal);
    signal(SIGTERM, handle_signal);
    signal(SIGPIPE, handle_signal);

    /* Line-buffered stdout for instant event delivery over ADB */
    setvbuf(stdout, NULL, _IOLBF, 0);
    init_default_intercepts();

    char dev_path[128];
    if (find_event_device(device_name, dev_path, sizeof(dev_path)) != 0) {
        fprintf(stderr, "ERR: device '%s' not found\n", device_name);
        return 2;
    }

    int ev_fd = open(dev_path, O_RDONLY | O_NONBLOCK);
    if (ev_fd < 0) {
        fprintf(stderr, "ERR: open(%s) failed: %s\n", dev_path, strerror(errno));
        return 3;
    }

    int uinput_fd = create_passthrough_uinput(ev_fd);
    bool grabbed = false;

    printf("READY %s uinput=%d\n", dev_path, uinput_fd >= 0 ? 1 : 0);

    int stdin_flags = fcntl(STDIN_FILENO, F_GETFL, 0);
    if (stdin_flags >= 0) {
        fcntl(STDIN_FILENO, F_SETFL, stdin_flags | O_NONBLOCK);
    }

    char cmd_buf[512];
    size_t cmd_len = 0;

    while (g_running) {
        struct pollfd fds[2];
        fds[0].fd = ev_fd;
        fds[0].events = POLLIN;
        fds[1].fd = STDIN_FILENO;
        fds[1].events = POLLIN;

        int ret = poll(fds, 2, 500);
        if (ret < 0) {
            if (errno == EINTR) continue;
            break;
        }
        if (ret == 0) continue;

        /* Handle physical remote events */
        if (fds[0].revents & (POLLERR | POLLHUP | POLLNVAL)) {
            printf("DEV_DISCONNECTED\n");
            break;
        }
        if (fds[0].revents & POLLIN) {
            struct input_event ev;
            while (read(ev_fd, &ev, sizeof(ev)) == (ssize_t)sizeof(ev)) {
                if (ev.type != EV_KEY) continue;

                if (grabbed) {
                    if (ev.code < MAX_KEYCODE && g_intercept[ev.code]) {
                        printf("KEY %u %d\n", (unsigned)ev.code, (int)ev.value);
                    } else {
                        /* Passthrough TV keys (Volume, Power, Home, Source, etc.) */
                        passthrough_key(uinput_fd, ev.code, ev.value);
                    }
                } else {
                    /* Not grabbed: passive observation only */
                    printf("PASSIVE_KEY %u %d\n", (unsigned)ev.code, (int)ev.value);
                }
            }
        }

        /* Handle host control commands over stdin */
        if (fds[1].revents & (POLLHUP | POLLERR | POLLNVAL)) {
            break;
        }
        if (fds[1].revents & POLLIN) {
            char tmp[256];
            ssize_t n = read(STDIN_FILENO, tmp, sizeof(tmp));
            if (n <= 0) {
                if (n == 0 || (errno != EAGAIN && errno != EWOULDBLOCK)) {
                    break;
                }
            } else {
                for (ssize_t i = 0; i < n; i++) {
                    char c = tmp[i];
                    if (c == '\n') {
                        cmd_buf[cmd_len] = '\0';
                        if (strncmp(cmd_buf, "GRAB 1", 6) == 0) {
                            if (!grabbed) {
                                if (ioctl(ev_fd, EVIOCGRAB, 1) == 0) {
                                    grabbed = true;
                                    printf("GRABBED 1\n");
                                } else {
                                    printf("GRAB_ERR %d\n", errno);
                                }
                            }
                        } else if (strncmp(cmd_buf, "GRAB 0", 6) == 0) {
                            if (grabbed) {
                                ioctl(ev_fd, EVIOCGRAB, 0);
                                grabbed = false;
                                printf("GRABBED 0\n");
                            }
                        } else if (strncmp(cmd_buf, "INJECT ", 7) == 0) {
                            int code = atoi(cmd_buf + 7);
                            inject_tap(uinput_fd, code);
                            printf("INJECTED %d\n", code);
                        } else if (strncmp(cmd_buf, "INTERCEPT ", 10) == 0) {
                            parse_intercept_list(cmd_buf + 10);
                            printf("INTERCEPT_OK\n");
                        } else if (strncmp(cmd_buf, "QUIT", 4) == 0) {
                            g_running = 0;
                            break;
                        }
                        cmd_len = 0;
                    } else if (c != '\r' && cmd_len + 1 < sizeof(cmd_buf)) {
                        cmd_buf[cmd_len++] = c;
                    }
                }
            }
        }
    }

    if (grabbed) {
        ioctl(ev_fd, EVIOCGRAB, 0);
    }
    close(ev_fd);
    if (uinput_fd >= 0) {
        ioctl(uinput_fd, UI_DEV_DESTROY);
        close(uinput_fd);
    }
    return 0;
}
