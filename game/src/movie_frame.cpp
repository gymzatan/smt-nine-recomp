#include "movie_history.h"
#include "wmv2_stream.h"
#include <stdint.h>
#include <string.h>

/* The kernel owns this handle and rebinds it when restoring a file object. */
extern "C" HANDLE xbox_BorrowGuestFile(uint32_t token);
extern "C" void xbox_SetGuestDiscardCallback(void (*callback)(void));

namespace {
uint32_t word(const unsigned char *p) {
    uint32_t v;
    memcpy(&v, p, sizeof(v));
    return v;
}
bool plane_fits(uint32_t address, uint32_t pitch, uint32_t rows, uint32_t width) {
    return address && (uint64_t)address + (uint64_t)(rows - 1) * pitch + width <= UINT64_C(0x100000000);
}
struct MovieSession {
    Wmv2Stream *stream = nullptr;
    uint32_t object = 0, token = 0, last_pts = 0, width = 0, height = 0;
    uint8_t sequence[4] = {};
    void reset() {
        if (stream) {
            xbox_SetGuestDiscardCallback(nullptr);
            wmv2_stream_destroy(stream);
        }
        stream = nullptr;
    }
};
thread_local MovieSession movie;
void discard_movie() { movie.reset(); }

HRESULT decode_prior(void *user, const unsigned char *p, uint32_t bytes, uint32_t pts) {
    return wmv2_stream_preroll(static_cast<Wmv2Stream *>(user), p, bytes, pts);
}
HRESULT restore_history(const unsigned char *live, uint32_t n, uint32_t pts,
                        uint32_t packet_relative, uint32_t remaining) {
    HANDLE original = xbox_BorrowGuestFile(movie.token);
    if (!original || original == INVALID_HANDLE_VALUE) return E_HANDLE;
    LARGE_INTEGER length;
    if (!GetFileSizeEx(original, &length)) return HRESULT_FROM_WIN32(GetLastError());
    if (length.QuadPart < 36 || (uint64_t)length.QuadPart > SIZE_MAX) return E_INVALIDARG;
    HANDLE mapping = CreateFileMappingW(original, nullptr, PAGE_READONLY, 0, 0, nullptr);
    if (!mapping) return HRESULT_FROM_WIN32(GetLastError());
    const auto file = static_cast<const unsigned char *>(MapViewOfFile(mapping, FILE_MAP_READ, 0, 0, 0));
    HRESULT hr = file ? S_OK : HRESULT_FROM_WIN32(GetLastError());
    if (file) {
        hr = smt9_movie_history(file, (size_t)length.QuadPart, movie.width, movie.height,
                                live, n, pts, packet_relative, remaining, decode_prior, movie.stream);
        UnmapViewOfFile(file);
    }
    CloseHandle(mapping);
    return hr;
}
}

extern "C" void smt9_movie_close(uint32_t object) {
    if (movie.object == object) movie.reset();
}

extern "C" HRESULT smt9_movie_decode_frame(unsigned char *base, uint32_t object) {
    if (!object || object > UINT32_MAX - 0x110) return E_INVALIDARG;
    unsigned char *ctx = base + object;
    uint32_t width = word(ctx + 0x3c), height = word(ctx + 0x40);
    uint32_t mb_width = word(ctx + 0xe0), mb_height = word(ctx + 0xe4);
    if (!width || !height || ((width | height) & 1) ||
        width > INT32_MAX || height > INT32_MAX ||
        mb_width > INT32_MAX / 16 || mb_height > INT32_MAX / 16 ||
        width > mb_width * 16 || height > mb_height * 16 ||
        (uint64_t)mb_width * mb_height * 256 > UINT32_MAX) return E_INVALIDARG;
    uint32_t y = word(ctx+0xf4), u = word(ctx+0xf8), v = word(ctx+0xfc);
    uint32_t pitch = mb_width * 16;
    if (!plane_fits(y, pitch, height, width) ||
        !plane_fits(u, pitch/2, height/2, width/2) ||
        !plane_fits(v, pitch/2, height/2, width/2)) return E_INVALIDARG;
    uint32_t payload = word(ctx + 8);
    if (payload < 4) return E_INVALIDARG;
    const uint8_t *live = base + payload;
    uint32_t header = word(live - 4);
    uint32_t n = 4 + 4 * (header & 0x1ffff), pts = word(ctx+0xc8);
    if ((uint64_t)payload + n > UINT64_C(0x100000000)) return E_INVALIDARG;
    /* The original packet reader has already unpacked the sequence bits. */
    uint16_t flags = (uint16_t)((word(ctx + 0xa4) & 7) << 7);
    for (unsigned bit = 0; bit < 6; ++bit) flags |= (ctx[0x9c + bit] & 1) << (15 - bit);
    uint8_t sequence[4] = {0, 0, (uint8_t)(flags >> 8), (uint8_t)flags};
    uint32_t token = word(ctx + 0x74);
    bool predicted = (live[3] & 0x80) != 0;
    HRESULT hr = S_OK;
    if (!movie.stream || movie.object != object || movie.token != token ||
        movie.last_pts != pts - (header >> 17) ||
        movie.width != width || movie.height != height || memcmp(movie.sequence, sequence, 4)) {
        movie.reset();
        movie.width = width;
        movie.height = height;
        movie.object = object;
        movie.token = token;
        memcpy(movie.sequence, sequence, 4);
        hr = wmv2_stream_begin(width, height, sequence, &movie.stream);
        if (hr == S_OK) xbox_SetGuestDiscardCallback(discard_movie);
        if (hr == S_OK && predicted) {
            uint32_t buffer = word(ctx + 0x5c);
            hr = !buffer || payload < buffer ? E_INVALIDARG :
                 restore_history(live, n, pts, payload-buffer, word(ctx + 0x38));
        }
    }
    if (hr == S_OK) {
        hr = wmv2_stream_submit(movie.stream, live, n, pts, base+y, pitch,
                                base+u, pitch/2, base+v, pitch/2);
    }
    if (hr != S_OK) {
        movie.reset();
        return FAILED(hr) ? hr : E_UNEXPECTED;
    }
    movie.last_pts = pts;
    uint32_t phase = predicted && !word(ctx+0x10c);
    memcpy(ctx + 0x10c, &phase, sizeof(phase));
    return S_OK;
}
