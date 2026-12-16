#define _GNU_SOURCE
#include <libei.h>
#include <errno.h>
#include <poll.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>

#define MAX_REGIONS 16

enum sky_ei_device_kind {
    SKY_EI_DEVICE_KEYBOARD = 1,
    SKY_EI_DEVICE_POINTER_ABSOLUTE = 2,
    SKY_EI_DEVICE_POINTER_BUTTON = 3,
    SKY_EI_DEVICE_POINTER_SCROLL = 4,
};

enum sky_ei_device_state {
    SKY_EI_DEVICE_STATE_INVALID = -1,
    SKY_EI_DEVICE_STATE_DISCONNECTED = 0,
    SKY_EI_DEVICE_STATE_CONNECTING = 1,
    SKY_EI_DEVICE_STATE_ABSENT = 2,
    SKY_EI_DEVICE_STATE_PAUSED = 3,
    SKY_EI_DEVICE_STATE_READY = 4,
};

typedef struct {
    uint32_t x;
    uint32_t y;
    uint32_t w;
    uint32_t h;
    double scale;
    char mapping_id[128];
} sky_region_t;

typedef struct {
    struct ei *ei;
    struct ei_seat *seat;
    struct ei_device *ptr_abs;
    struct ei_device *ptr_rel;
    struct ei_device *button_dev;
    struct ei_device *scroll_dev;
    struct ei_device *kbd_dev;

    bool ptr_abs_resumed;
    bool ptr_rel_resumed;
    bool button_resumed;
    bool scroll_resumed;
    bool kbd_resumed;

    bool connected;
    bool disconnected;
    uint32_t seq;

    int region_count;
    sky_region_t regions[MAX_REGIONS];

    char *keymap_xkb;
    size_t keymap_len;
} sky_ei_ctx;

static void capture_regions(sky_ei_ctx *ctx, struct ei_device *dev) {
    ctx->region_count = 0;
    for (size_t i = 0; i < MAX_REGIONS; i++) {
        struct ei_region *r = ei_device_get_region(dev, i);
        if (!r) break;
        sky_region_t *dst = &ctx->regions[ctx->region_count++];
        dst->x = ei_region_get_x(r);
        dst->y = ei_region_get_y(r);
        dst->w = ei_region_get_width(r);
        dst->h = ei_region_get_height(r);
        dst->scale = ei_region_get_physical_scale(r);
        const char *mid = ei_region_get_mapping_id(r);
        if (mid) {
            snprintf(dst->mapping_id, sizeof(dst->mapping_id), "%s", mid);
        } else {
            dst->mapping_id[0] = '\0';
        }
    }
}

static void capture_keymap(sky_ei_ctx *ctx, struct ei_device *dev) {
    struct ei_keymap *km = ei_device_keyboard_get_keymap(dev);
    if (!km) return;
    if (ei_keymap_get_type(km) != EI_KEYMAP_TYPE_XKB) return;
    int fd = ei_keymap_get_fd(km);
    size_t sz = ei_keymap_get_size(km);
    if (fd < 0 || sz == 0) return;
    void *mapped = mmap(NULL, sz, PROT_READ, MAP_PRIVATE, fd, 0);
    if (mapped == MAP_FAILED) return;
    free(ctx->keymap_xkb);
    ctx->keymap_xkb = (char *)malloc(sz + 1);
    if (ctx->keymap_xkb) {
        memcpy(ctx->keymap_xkb, mapped, sz);
        ctx->keymap_xkb[sz] = '\0';
        ctx->keymap_len = sz;
    }
    munmap(mapped, sz);
}

static void handle_device_added(sky_ei_ctx *ctx, struct ei_device *dev) {
    if (ei_device_has_capability(dev, EI_DEVICE_CAP_POINTER_ABSOLUTE) && !ctx->ptr_abs) {
        ctx->ptr_abs = ei_device_ref(dev);
        capture_regions(ctx, dev);
    }
    if (ei_device_has_capability(dev, EI_DEVICE_CAP_POINTER) && !ctx->ptr_rel) {
        ctx->ptr_rel = ei_device_ref(dev);
    }
    if (ei_device_has_capability(dev, EI_DEVICE_CAP_BUTTON) && !ctx->button_dev) {
        ctx->button_dev = ei_device_ref(dev);
    }
    if (ei_device_has_capability(dev, EI_DEVICE_CAP_SCROLL) && !ctx->scroll_dev) {
        ctx->scroll_dev = ei_device_ref(dev);
    }
    if (ei_device_has_capability(dev, EI_DEVICE_CAP_KEYBOARD) && !ctx->kbd_dev) {
        ctx->kbd_dev = ei_device_ref(dev);
        capture_keymap(ctx, dev);
    }
}

static void handle_device_resumed(sky_ei_ctx *ctx, struct ei_device *dev) {
    bool matched = false;
    if (dev == ctx->ptr_abs) { ctx->ptr_abs_resumed = true; matched = true; }
    if (dev == ctx->ptr_rel) { ctx->ptr_rel_resumed = true; matched = true; }
    if (dev == ctx->button_dev) { ctx->button_resumed = true; matched = true; }
    if (dev == ctx->scroll_dev) { ctx->scroll_resumed = true; matched = true; }
    if (dev == ctx->kbd_dev) { ctx->kbd_resumed = true; matched = true; }
    if (matched) {
        ei_device_start_emulating(dev, ++ctx->seq);
    }
}

static void handle_device_paused(sky_ei_ctx *ctx, struct ei_device *dev) {
    if (dev == ctx->ptr_abs) ctx->ptr_abs_resumed = false;
    if (dev == ctx->ptr_rel) ctx->ptr_rel_resumed = false;
    if (dev == ctx->button_dev) ctx->button_resumed = false;
    if (dev == ctx->scroll_dev) ctx->scroll_resumed = false;
    if (dev == ctx->kbd_dev) ctx->kbd_resumed = false;
}

static void handle_device_removed(sky_ei_ctx *ctx, struct ei_device *dev) {
    if (dev == ctx->ptr_abs) { ctx->ptr_abs_resumed = false; ctx->ptr_abs = ei_device_unref(ctx->ptr_abs); }
    if (dev == ctx->ptr_rel) { ctx->ptr_rel_resumed = false; ctx->ptr_rel = ei_device_unref(ctx->ptr_rel); }
    if (dev == ctx->button_dev) { ctx->button_resumed = false; ctx->button_dev = ei_device_unref(ctx->button_dev); }
    if (dev == ctx->scroll_dev) { ctx->scroll_resumed = false; ctx->scroll_dev = ei_device_unref(ctx->scroll_dev); }
    if (dev == ctx->kbd_dev) { ctx->kbd_resumed = false; ctx->kbd_dev = ei_device_unref(ctx->kbd_dev); }
}

static void clear_devices(sky_ei_ctx *ctx) {
    if (ctx->ptr_abs) ctx->ptr_abs = ei_device_unref(ctx->ptr_abs);
    if (ctx->ptr_rel) ctx->ptr_rel = ei_device_unref(ctx->ptr_rel);
    if (ctx->button_dev) ctx->button_dev = ei_device_unref(ctx->button_dev);
    if (ctx->scroll_dev) ctx->scroll_dev = ei_device_unref(ctx->scroll_dev);
    if (ctx->kbd_dev) ctx->kbd_dev = ei_device_unref(ctx->kbd_dev);
    ctx->ptr_abs_resumed = false;
    ctx->ptr_rel_resumed = false;
    ctx->button_resumed = false;
    ctx->scroll_resumed = false;
    ctx->kbd_resumed = false;
    ctx->region_count = 0;
    free(ctx->keymap_xkb);
    ctx->keymap_xkb = NULL;
    ctx->keymap_len = 0;
}

static int get_device_state(
    sky_ei_ctx *ctx,
    struct ei_device *device,
    bool resumed
) {
    if (!ctx || !ctx->ei) return SKY_EI_DEVICE_STATE_INVALID;
    if (ctx->disconnected) return SKY_EI_DEVICE_STATE_DISCONNECTED;
    if (!ctx->connected) return SKY_EI_DEVICE_STATE_CONNECTING;
    if (!device) return SKY_EI_DEVICE_STATE_ABSENT;
    return resumed ? SKY_EI_DEVICE_STATE_READY : SKY_EI_DEVICE_STATE_PAUSED;
}

sky_ei_ctx *sky_ei_create_from_fd(int fd) {
    sky_ei_ctx *ctx = (sky_ei_ctx *)calloc(1, sizeof(sky_ei_ctx));
    if (!ctx) {
        close(fd);
        return NULL;
    }
    ctx->ei = ei_new_sender(ctx);
    if (!ctx->ei) {
        close(fd);
        free(ctx);
        return NULL;
    }
    ei_configure_name(ctx->ei, "Ubuntu-Sky");
    int rc = ei_setup_backend_fd(ctx->ei, fd);
    if (rc < 0) {
        ei_unref(ctx->ei);
        free(ctx);
        return NULL;
    }
    return ctx;
}

int sky_ei_get_fd(sky_ei_ctx *ctx) {
    if (!ctx || !ctx->ei) return -1;
    return ei_get_fd(ctx->ei);
}

int sky_ei_poll_and_dispatch(sky_ei_ctx *ctx, int timeout_ms) {
    if (!ctx || !ctx->ei) return -1;

    struct pollfd pfd = {
        .fd = ei_get_fd(ctx->ei),
        .events = POLLIN,
        .revents = 0,
    };
    int prc;
    do {
        prc = poll(&pfd, 1, timeout_ms);
    } while (prc < 0 && errno == EINTR);
    if (prc < 0) {
        ctx->connected = false;
        ctx->disconnected = true;
        return -errno;
    }
    if (prc == 0) return 0;
    if (pfd.revents & POLLNVAL) {
        ctx->connected = false;
        ctx->disconnected = true;
        return -EBADF;
    }

    ei_dispatch(ctx->ei);

    int processed = 0;
    struct ei_event *ev;
    while ((ev = ei_get_event(ctx->ei)) != NULL) {
        processed++;
        enum ei_event_type type = ei_event_get_type(ev);
        switch (type) {
            case EI_EVENT_CONNECT:
                ctx->connected = true;
                break;
            case EI_EVENT_DISCONNECT:
                ctx->connected = false;
                ctx->disconnected = true;
                break;
            case EI_EVENT_SEAT_ADDED: {
                struct ei_seat *seat = ei_event_get_seat(ev);
                if (seat && !ctx->seat) {
                    ctx->seat = ei_seat_ref(seat);
                    ei_seat_bind_capabilities(
                        seat,
                        EI_DEVICE_CAP_POINTER,
                        EI_DEVICE_CAP_POINTER_ABSOLUTE,
                        EI_DEVICE_CAP_KEYBOARD,
                        EI_DEVICE_CAP_SCROLL,
                        EI_DEVICE_CAP_BUTTON,
                        NULL
                    );
                }
                break;
            }
            case EI_EVENT_SEAT_REMOVED: {
                struct ei_seat *seat = ei_event_get_seat(ev);
                if (seat && seat == ctx->seat) {
                    ctx->seat = ei_seat_unref(ctx->seat);
                    clear_devices(ctx);
                }
                break;
            }
            case EI_EVENT_DEVICE_ADDED: {
                struct ei_device *dev = ei_event_get_device(ev);
                if (dev) handle_device_added(ctx, dev);
                break;
            }
            case EI_EVENT_DEVICE_RESUMED: {
                struct ei_device *dev = ei_event_get_device(ev);
                if (dev) handle_device_resumed(ctx, dev);
                break;
            }
            case EI_EVENT_DEVICE_PAUSED: {
                struct ei_device *dev = ei_event_get_device(ev);
                if (dev) handle_device_paused(ctx, dev);
                break;
            }
            case EI_EVENT_DEVICE_REMOVED: {
                struct ei_device *dev = ei_event_get_device(ev);
                if (dev) handle_device_removed(ctx, dev);
                break;
            }
            default:
                break;
        }
        ei_event_unref(ev);
    }
    if (pfd.revents & (POLLERR | POLLHUP)) {
        ctx->connected = false;
        ctx->disconnected = true;
    }
    return processed;
}

int sky_ei_is_ready(sky_ei_ctx *ctx) {
    if (!ctx) return 0;
    int mask = 0;
    if (ctx->connected) mask |= (1 << 0);
    if (ctx->ptr_abs && ctx->ptr_abs_resumed) mask |= (1 << 1);
    if (ctx->ptr_rel && ctx->ptr_rel_resumed) mask |= (1 << 2);
    if (ctx->button_dev && ctx->button_resumed) mask |= (1 << 3);
    if (ctx->scroll_dev && ctx->scroll_resumed) mask |= (1 << 4);
    if (ctx->kbd_dev && ctx->kbd_resumed) mask |= (1 << 5);
    if (ctx->disconnected) mask |= (1 << 6);
    return mask;
}

int sky_ei_get_device_state(sky_ei_ctx *ctx, int device_kind) {
    if (!ctx || !ctx->ei) return SKY_EI_DEVICE_STATE_INVALID;
    switch (device_kind) {
        case SKY_EI_DEVICE_KEYBOARD:
            return get_device_state(ctx, ctx->kbd_dev, ctx->kbd_resumed);
        case SKY_EI_DEVICE_POINTER_ABSOLUTE:
            return get_device_state(ctx, ctx->ptr_abs, ctx->ptr_abs_resumed);
        case SKY_EI_DEVICE_POINTER_BUTTON:
            return get_device_state(ctx, ctx->button_dev, ctx->button_resumed);
        case SKY_EI_DEVICE_POINTER_SCROLL:
            return get_device_state(ctx, ctx->scroll_dev, ctx->scroll_resumed);
        default:
            return SKY_EI_DEVICE_STATE_INVALID;
    }
}

int sky_ei_get_region_count(sky_ei_ctx *ctx) {
    return ctx ? ctx->region_count : 0;
}

int sky_ei_get_region(
    sky_ei_ctx *ctx, int idx,
    uint32_t *x, uint32_t *y, uint32_t *w, uint32_t *h,
    double *scale, char *mapping_id_buf, int buf_len
) {
    if (!ctx || idx < 0 || idx >= ctx->region_count) return -1;
    sky_region_t *r = &ctx->regions[idx];
    if (x) *x = r->x;
    if (y) *y = r->y;
    if (w) *w = r->w;
    if (h) *h = r->h;
    if (scale) *scale = r->scale;
    if (mapping_id_buf && buf_len > 0) {
        snprintf(mapping_id_buf, (size_t)buf_len, "%s", r->mapping_id);
    }
    return 0;
}

const char *sky_ei_get_keymap_xkb(sky_ei_ctx *ctx, size_t *out_len) {
    if (!ctx) return NULL;
    if (out_len) *out_len = ctx->keymap_len;
    return ctx->keymap_xkb;
}

int sky_ei_pointer_move_abs(sky_ei_ctx *ctx, double x, double y) {
    if (!ctx || !ctx->ptr_abs || !ctx->ptr_abs_resumed || ctx->disconnected) return -1;
    ei_device_pointer_motion_absolute(ctx->ptr_abs, x, y);
    ei_device_frame(ctx->ptr_abs, ei_now(ctx->ei));
    return 0;
}

int sky_ei_pointer_move_rel(sky_ei_ctx *ctx, double dx, double dy) {
    if (!ctx || !ctx->ptr_rel || !ctx->ptr_rel_resumed || ctx->disconnected) return -1;
    ei_device_pointer_motion(ctx->ptr_rel, dx, dy);
    ei_device_frame(ctx->ptr_rel, ei_now(ctx->ei));
    return 0;
}

int sky_ei_pointer_button(sky_ei_ctx *ctx, uint32_t button_code, bool is_press) {
    if (!ctx || !ctx->button_dev || !ctx->button_resumed || ctx->disconnected) return -1;
    ei_device_button_button(ctx->button_dev, button_code, is_press);
    ei_device_frame(ctx->button_dev, ei_now(ctx->ei));
    return 0;
}

int sky_ei_pointer_scroll_delta(sky_ei_ctx *ctx, double dx, double dy) {
    if (!ctx || !ctx->scroll_dev || !ctx->scroll_resumed || ctx->disconnected) return -1;
    ei_device_scroll_delta(ctx->scroll_dev, dx, dy);
    ei_device_frame(ctx->scroll_dev, ei_now(ctx->ei));
    return 0;
}

int sky_ei_pointer_scroll_discrete(sky_ei_ctx *ctx, int32_t dx_120, int32_t dy_120) {
    if (!ctx || !ctx->scroll_dev || !ctx->scroll_resumed || ctx->disconnected) return -1;
    ei_device_scroll_discrete(ctx->scroll_dev, dx_120, dy_120);
    ei_device_frame(ctx->scroll_dev, ei_now(ctx->ei));
    return 0;
}

int sky_ei_pointer_scroll_stop(sky_ei_ctx *ctx, bool stop_x, bool stop_y) {
    if (!ctx || !ctx->scroll_dev || !ctx->scroll_resumed || ctx->disconnected) return -1;
    ei_device_scroll_stop(ctx->scroll_dev, stop_x, stop_y);
    ei_device_frame(ctx->scroll_dev, ei_now(ctx->ei));
    return 0;
}

int sky_ei_keyboard_key(sky_ei_ctx *ctx, uint32_t evdev_keycode, bool is_press) {
    if (!ctx || !ctx->kbd_dev || !ctx->kbd_resumed || ctx->disconnected) return -1;
    ei_device_keyboard_key(ctx->kbd_dev, evdev_keycode, is_press);
    ei_device_frame(ctx->kbd_dev, ei_now(ctx->ei));
    return 0;
}

void sky_ei_destroy(sky_ei_ctx *ctx) {
    if (!ctx) return;
    if (ctx->ptr_abs) {
        if (ctx->ptr_abs_resumed) ei_device_stop_emulating(ctx->ptr_abs);
        ei_device_unref(ctx->ptr_abs);
    }
    if (ctx->ptr_rel) {
        if (ctx->ptr_rel_resumed) ei_device_stop_emulating(ctx->ptr_rel);
        ei_device_unref(ctx->ptr_rel);
    }
    if (ctx->button_dev) {
        if (ctx->button_resumed) ei_device_stop_emulating(ctx->button_dev);
        ei_device_unref(ctx->button_dev);
    }
    if (ctx->scroll_dev) {
        if (ctx->scroll_resumed) ei_device_stop_emulating(ctx->scroll_dev);
        ei_device_unref(ctx->scroll_dev);
    }
    if (ctx->kbd_dev) {
        if (ctx->kbd_resumed) ei_device_stop_emulating(ctx->kbd_dev);
        ei_device_unref(ctx->kbd_dev);
    }
    if (ctx->seat) ei_seat_unref(ctx->seat);
    if (ctx->ei) ei_unref(ctx->ei);
    free(ctx->keymap_xkb);
    free(ctx);
}
