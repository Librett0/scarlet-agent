/* vblank-shim.c - lets WebKitGTK pace its frames at the monitor's real refresh rate on drivers without DRM vblank.
 *
 * WebKitGTK drives requestAnimationFrame and its animations from the display's vblank, which it waits for with
 * drmWaitVBlank(). The NVIDIA driver refuses that call to a client that is not the compositor, so WebKit falls back
 * to a fixed 60 Hz timer: on a 260 Hz monitor every animation runs at 60. Loaded with LD_PRELOAD into the Scarlet
 * window only, this wraps drmWaitVBlank: when the real call works nothing changes; when it fails, it sleeps until the
 * next tick of that CRTC's own mode (its pixel clock and totals, e.g. 260.002 Hz) and answers like a vblank did.
 * Nothing else is touched. Built by `scarlet app` with the system compiler (no headers needed: the few libdrm types
 * are declared here, they are part of libdrm's stable ABI).
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdint.h>
#include <time.h>

typedef struct { uint32_t type; uint32_t sequence; unsigned long signal; } vbl_request;
typedef struct { uint32_t type; uint32_t sequence; long tval_sec; long tval_usec; } vbl_reply;
typedef union { vbl_request request; vbl_reply reply; } vbl;

typedef struct {
    uint32_t clock;
    uint16_t hdisplay, hsync_start, hsync_end, htotal, hskew;
    uint16_t vdisplay, vsync_start, vsync_end, vtotal, vscan;
    uint32_t vrefresh, flags, type;
    char name[32];
} mode_info;
typedef struct { uint32_t crtc_id, buffer_id, x, y, width, height; int mode_valid; mode_info mode; int gamma_size; } crtc_info;
typedef struct {
    int count_fbs; uint32_t *fbs; int count_crtcs; uint32_t *crtcs; int count_connectors; uint32_t *connectors;
    int count_encoders; uint32_t *encoders; uint32_t min_width, max_width, min_height, max_height;
} resources;

#define VBLANK_SECONDARY 0x20000000
#define VBLANK_HIGH_CRTC_MASK 0x0000003e
#define VBLANK_HIGH_CRTC_SHIFT 1

static int (*real_wait)(int, vbl *);
static resources *(*get_resources)(int);
static void (*free_resources)(resources *);
static crtc_info *(*get_crtc)(int, uint32_t);
static void (*free_crtc)(crtc_info *);

static int64_t period_ns[32];   /* per CRTC index, found once */
static uint32_t counter;

static int64_t now_ns(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (int64_t)t.tv_sec * 1000000000 + t.tv_nsec;
}

static int64_t crtc_period(int fd, int index) {
    if (index < 0 || index >= 32) return 1000000000 / 60;
    if (period_ns[index]) return period_ns[index];
    int64_t period = 1000000000 / 60;
    if (!get_resources) {
        get_resources = dlsym(RTLD_DEFAULT, "drmModeGetResources");
        free_resources = dlsym(RTLD_DEFAULT, "drmModeFreeResources");
        get_crtc = dlsym(RTLD_DEFAULT, "drmModeGetCrtc");
        free_crtc = dlsym(RTLD_DEFAULT, "drmModeFreeCrtc");
    }
    if (get_resources && get_crtc) {
        resources *res = get_resources(fd);
        if (res && index < res->count_crtcs) {
            crtc_info *crtc = get_crtc(fd, res->crtcs[index]);
            if (crtc && crtc->mode_valid && crtc->mode.clock && crtc->mode.htotal && crtc->mode.vtotal)
                period = (int64_t)crtc->mode.htotal * crtc->mode.vtotal * 1000000 / crtc->mode.clock;   /* clock in kHz */
            if (crtc && free_crtc) free_crtc(crtc);
        }
        if (res && free_resources) free_resources(res);
    }
    return period_ns[index] = period;
}

int drmWaitVBlank(int fd, vbl *v) {
    if (!real_wait) real_wait = dlsym(RTLD_NEXT, "drmWaitVBlank");
    uint32_t type = v->request.type;
    if (real_wait) {
        vbl copy = *v;
        if (real_wait(fd, &copy) == 0) { *v = copy; return 0; }
    }
    int index = (type & VBLANK_HIGH_CRTC_MASK) ? (int)((type & VBLANK_HIGH_CRTC_MASK) >> VBLANK_HIGH_CRTC_SHIFT)
                                               : ((type & VBLANK_SECONDARY) ? 1 : 0);
    int64_t period = crtc_period(fd, index), now = now_ns();
    int64_t next = (now / period + 1) * period;   /* the next tick of this mode's grid */
    struct timespec until = { next / 1000000000, next % 1000000000 };
    while (clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &until, 0)) {}
    v->reply.type = type;
    v->reply.sequence = ++counter;
    v->reply.tval_sec = next / 1000000000;
    v->reply.tval_usec = (next % 1000000000) / 1000;
    return 0;
}
