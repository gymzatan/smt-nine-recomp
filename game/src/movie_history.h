#pragma once
#include <windows.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif
typedef HRESULT (*MovieHistoryFrame)(void *user, const unsigned char *payload,
                                     uint32_t bytes, uint32_t pts);

/* Replay only dependencies before the identified frame in the restored file. */
HRESULT smt9_movie_history(const unsigned char *file, size_t file_bytes,
    uint32_t width, uint32_t height, const unsigned char *live, uint32_t live_bytes,
    uint32_t pts, uint32_t packet_relative, uint32_t remaining_frames,
    MovieHistoryFrame consume, void *user);
#ifdef __cplusplus
}
#endif
