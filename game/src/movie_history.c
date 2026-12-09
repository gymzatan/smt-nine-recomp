#include "movie_history.h"
#include <string.h>

typedef struct {
    size_t next_packet, next_header, packet_start, packet_end, pos;
    uint32_t next_size, tracks, remaining, pts;
} MovieCursor;

typedef struct {
    const unsigned char *data;
    uint32_t bytes, pts, packet_relative, remaining;
} MovieFrame;

static uint32_t word(const unsigned char *p) {
    uint32_t result;
    memcpy(&result, p, sizeof(result));
    return result;
}

static HRESULT invalid_file(void) {
    return HRESULT_FROM_WIN32(ERROR_INVALID_DATA);
}

static HRESULT next_frame(const unsigned char *file, size_t size,
                          MovieCursor *cursor, MovieFrame *frame) {
    while (!cursor->remaining) {
        if (!cursor->next_size) return S_FALSE;
        size_t start = cursor->next_packet;
        size_t header = cursor->next_header;
        size_t prefix = 12 + (size_t)4 * cursor->tracks;
        if (start > size || cursor->next_size > size - start) return invalid_file();
        size_t end = start + cursor->next_size;
        if (header < start || header > end || prefix > end - header) return invalid_file();
        uint32_t video = word(file + header + 4);
        cursor->packet_start = start;
        cursor->packet_end = end;
        cursor->next_size = word(file + header);
        cursor->next_packet = cursor->next_header = end;
        cursor->pos = header + prefix;
        if (video >> 31) {
            if (end - cursor->pos < 4) return invalid_file();
            cursor->pos += 4;
        }
        cursor->remaining = (video >> 23) & 255;
    }
    /* GetNextFrame consumes the declared frame count. One shipped movie's last
     * frame extends four bytes beyond the auxiliary video-size field. */
    if (cursor->packet_end - cursor->pos < 4) return invalid_file();
    uint32_t header = word(file + cursor->pos);
    uint32_t n = 4 + (header & 0x1ffffu) * 4;
    cursor->pos += 4;
    if (n > cursor->packet_end - cursor->pos) return invalid_file();
    frame->data = file + cursor->pos;
    frame->packet_relative = (uint32_t)(cursor->pos - cursor->packet_start);
    frame->remaining = cursor->remaining--;
    frame->bytes = n;
    frame->pts = cursor->pts += header >> 17;
    cursor->pos += n;
    return S_OK;
}

HRESULT smt9_movie_history(const unsigned char *file, size_t size,
    uint32_t width, uint32_t height, const unsigned char *live, uint32_t live_bytes,
    uint32_t pts, uint32_t packet_relative, uint32_t remaining_frames,
    MovieHistoryFrame consume, void *user) {
    if (!file || !live || !consume || size < 36 || live_bytes < 4 ||
        memcmp(file + 12, "xobX", 4) || word(file + 20) != width ||
        word(file + 24) != height) return invalid_file();
    MovieCursor scan = {0}, key = {0}, saved_key = {0};
    scan.tracks = word(file + 32) & 65535u;
    scan.next_header = 36 + 12u * scan.tracks;
    scan.next_size = word(file + 4);
    if (scan.next_header > size || !scan.next_size) return invalid_file();
    const unsigned char *found = NULL;
    int have_key = 0;
    MovieFrame frame;
    for (;;) {
        MovieCursor before = scan;
        HRESULT hr = next_frame(file, size, &scan, &frame);
        if (FAILED(hr)) return hr;
        if (hr == S_FALSE || frame.pts > pts) break;
        if (!(frame.data[3] & 0x80)) {
            key = before;
            have_key = 1;
        }
        if (frame.pts == pts && frame.packet_relative == packet_relative &&
            frame.remaining == remaining_frames && frame.bytes == live_bytes &&
            !memcmp(frame.data, live, live_bytes)) {
            if (!have_key || found) return invalid_file();
            found = frame.data;
            saved_key = key;
        }
    }
    if (!found) return HRESULT_FROM_WIN32(ERROR_NOT_FOUND);
    for (;;) {
        HRESULT hr = next_frame(file, size, &saved_key, &frame);
        if (hr != S_OK) return FAILED(hr) ? hr : invalid_file();
        if (frame.data == found) return S_OK;
        hr = consume(user, frame.data, frame.bytes, frame.pts);
        if (hr != S_OK) return hr;
    }
}
