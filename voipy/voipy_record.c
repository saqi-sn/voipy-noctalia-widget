#define _POSIX_C_SOURCE 200809L
#include <errno.h>
#include <fcntl.h>
#include <stdbool.h>
#include <string.h>
#include <pthread.h>
#include <unistd.h>

#include <re.h>
#include <rem.h>
#include <baresip.h>
#include <sndfile.h>

struct track {
    const char *name;
    SNDFILE *file;
    unsigned rate, channels;
    int format, fd;
    bool written, failed;
};

struct encoder {
    struct aufilt_enc_st base;
    const struct audio *audio;
};

struct decoder {
    struct aufilt_dec_st base;
    const struct audio *audio;
};

static pthread_mutex_t lock = PTHREAD_MUTEX_INITIALIZER;
static const struct audio *active;
static int directory = -1;
static struct track sent = {.name = "local.wav"};
static struct track received = {.name = "remote.wav"};
static const char *result = "empty";

static void finish(void)
{
    if (!active)
        return;
    active = NULL;
    struct track *tracks[] = {&sent, &received};
    for (size_t i = 0; i < RE_ARRAY_SIZE(tracks); ++i) {
        struct track *t = tracks[i];
        if (t->file && sf_close(t->file))
            t->failed = true;
        t->file = NULL;
        if (t->fd >= 0) {
            close(t->fd);
            if (!t->written)
                unlinkat(directory, t->name, 0);
        }
    }
    close(directory);
    directory = -1;
    if (sent.failed || received.failed)
        result = sent.written || received.written ? "partial" : "error";
    else if (sent.written && received.written)
        result = "saved";
    else
        result = sent.written || received.written ? "partial" : "empty";
}

static void record_frame(struct track *t, const struct audio *audio,
                         const struct auframe *frame)
{
    pthread_mutex_lock(&lock);
    if (active != audio || !frame->sampc)
        goto out;
    int format = frame->fmt == AUFMT_S16LE ? SF_FORMAT_PCM_16 :
                 frame->fmt == AUFMT_FLOAT ? SF_FORMAT_FLOAT : 0;
    if (!t->file && format) {
        SF_INFO info = {.samplerate = (int)frame->srate, .channels = frame->ch,
                        .format = SF_FORMAT_WAV | format};
        int fd = openat(directory, t->name, O_CREAT | O_EXCL | O_WRONLY | O_CLOEXEC, 0600);
        if (fd >= 0) {
            t->file = sf_open_fd(fd, SFM_WRITE, &info, SF_FALSE);
            t->fd = fd;
            if (t->file) {
                t->rate = frame->srate;
                t->channels = frame->ch;
                t->format = format;
            }
        }
    }
    if (!t->file || t->rate != frame->srate || t->channels != frame->ch || t->format != format) {
        t->failed = true;
        finish();
        goto out;
    }
    sf_count_t size = (sf_count_t)auframe_size(frame);
    sf_count_t written = sf_write_raw(t->file, frame->sampv, size);
    t->written |= written > 0;
    if (written != size) {
        t->failed = true;
        finish();
    }
out:
    pthread_mutex_unlock(&lock);
}

static void enc_destroy(void *arg)
{
    struct encoder *st = arg;
    list_unlink(&st->base.le);
}

static void dec_destroy(void *arg)
{
    struct decoder *st = arg;
    list_unlink(&st->base.le);
}

static int enc_setup(struct aufilt_enc_st **out, void **ctx, const struct aufilt *af,
                     struct aufilt_prm *params, const struct audio *audio)
{
    (void)ctx; (void)af; (void)params;
    struct encoder *st = mem_zalloc(sizeof(*st), enc_destroy);
    if (!st)
        return ENOMEM;
    st->audio = audio;
    *out = &st->base;
    return 0;
}

static int dec_setup(struct aufilt_dec_st **out, void **ctx, const struct aufilt *af,
                     struct aufilt_prm *params, const struct audio *audio)
{
    (void)ctx; (void)af; (void)params;
    struct decoder *st = mem_zalloc(sizeof(*st), dec_destroy);
    if (!st)
        return ENOMEM;
    st->audio = audio;
    *out = &st->base;
    return 0;
}

static int encode(struct aufilt_enc_st *base, struct auframe *frame)
{
    record_frame(&sent, ((struct encoder *)base)->audio, frame);
    return 0;
}

static int decode(struct aufilt_dec_st *base, struct auframe *frame)
{
    record_frame(&received, ((struct decoder *)base)->audio, frame);
    return 0;
}

static struct aufilt filter = {
    .name = "voipy_record", .encupdh = enc_setup, .ench = encode,
    .decupdh = dec_setup, .dech = decode,
};

static int start_recording(struct re_printf *pf, void *arg)
{
    const struct cmd_arg *cmd = arg;
    struct call *call = NULL;
    for (struct le *le = list_head(uag_list()); le && !call; le = le->next)
        call = ua_find_call_state(le->data, CALL_STATE_ESTABLISHED);
    const struct audio *audio = call ? call_audio(call) : NULL;
    if (!audio || !cmd->prm)
        return re_hprintf(pf, "error");
    pthread_mutex_lock(&lock);
    if (active || (directory = open(cmd->prm, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)) < 0) {
        pthread_mutex_unlock(&lock);
        return re_hprintf(pf, "error");
    }
    sent = (struct track){.name = "local.wav", .fd = -1};
    received = (struct track){.name = "remote.wav", .fd = -1};
    active = audio;
    result = "empty";
    pthread_mutex_unlock(&lock);
    return re_hprintf(pf, "recording");
}

static int stop_recording(struct re_printf *pf, void *arg)
{
    (void)arg;
    pthread_mutex_lock(&lock);
    finish();
    const char *status = result;
    pthread_mutex_unlock(&lock);
    return re_hprintf(pf, "%s", status);
}

static int recording_status(struct re_printf *pf, void *arg)
{
    (void)arg;
    pthread_mutex_lock(&lock);
    const char *status = active ? "recording" : result;
    pthread_mutex_unlock(&lock);
    return re_hprintf(pf, "%s", status);
}

static void on_event(enum bevent_ev event, struct bevent *data, void *arg)
{
    (void)arg;
    struct call *call = bevent_get_call(data);
    if (event != BEVENT_CALL_CLOSED || !call)
        return;
    pthread_mutex_lock(&lock);
    if (active == call_audio(call))
        finish();
    pthread_mutex_unlock(&lock);
}

static const struct cmd commands[] = {
    {"voipy_record_start", 0, CMD_PRM, "Record both call audio streams", start_recording},
    {"voipy_record_stop", 0, 0, "Finalize the call recording", stop_recording},
    {"voipy_record_status", 0, 0, "Get call recording status", recording_status},
};

static int module_init(void)
{
    int err = bevent_register(on_event, NULL);
    if (!err) {
        err = cmd_register(baresip_commands(), commands, RE_ARRAY_SIZE(commands));
        if (!err) {
            aufilt_register(baresip_aufiltl(), &filter);
            return 0;
        }
        bevent_unregister(on_event);
    }
    return err;
}

static int module_close(void)
{
    bevent_unregister(on_event);
    cmd_unregister(baresip_commands(), commands);
    aufilt_unregister(&filter);
    pthread_mutex_lock(&lock);
    finish();
    pthread_mutex_unlock(&lock);
    return 0;
}

EXPORT_SYM const struct mod_export DECL_EXPORTS(voipy_record) = {
    "voipy_record", "filter", module_init, module_close,
};
