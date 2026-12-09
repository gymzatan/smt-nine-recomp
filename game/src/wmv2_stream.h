#ifndef WMV2_STREAM_H
#define WMV2_STREAM_H
#include <stddef.h>
#include <stdint.h>
#include <windows.h>
#ifdef __cplusplus
extern "C" {
#endif
typedef struct Wmv2Stream Wmv2Stream;
typedef struct Wmv2StreamInfo {
    uint32_t width, height, source_y_stride, source_uv_stride;
    uint32_t input_flags, output_flags, output_buffer_bytes;
    uint32_t input_buffer_allocations, output_buffer_allocations;
    int64_t last_output_pts_100ns;
} Wmv2StreamInfo;
HRESULT wmv2_stream_begin(uint32_t width, uint32_t height, const uint8_t codec[4],
                          Wmv2Stream **out);
/* Original XMV words are byte-swapped once internally. PTS is milliseconds.
 * Each output pointer addresses its logical top row; signed strides may differ.
 * S_OK means exactly one copied frame. Native MFT HRESULTs are returned unchanged.
 * NULL input with zero bytes polls output without resubmitting an input packet.
 * Never automatically resend an accepted packet after an output failure. */
HRESULT wmv2_stream_submit(Wmv2Stream *, const void *raw_xmv_words, uint32_t bytes, uint32_t pts_ms,
                           uint8_t *y, ptrdiff_t ys, uint8_t *u, ptrdiff_t us, uint8_t *v,
                           ptrdiff_t vs);
/* Advance decoder history and consume one validated output sample. */
HRESULT wmv2_stream_preroll(Wmv2Stream *, const void *raw_xmv_words, uint32_t bytes, uint32_t pts_ms);
HRESULT wmv2_stream_get_info(Wmv2Stream *, Wmv2StreamInfo *out);
/* All calls, including destroy, must use the successful begin thread.
 * Wrong-thread destroy returns RPC_E_WRONG_THREAD and retains the instance. */
HRESULT wmv2_stream_destroy(Wmv2Stream *);
#ifdef __cplusplus
}
#endif
#endif
