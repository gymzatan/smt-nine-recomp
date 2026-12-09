/*
 * Helper FP conversions
 *
 * Copyright (c) 2020-2025 Matt Borgerson
 *
 * This library is free software; you can redistribute it and/or
 * modify it under the terms of the GNU Lesser General Public
 * License as published by the Free Software Foundation; either
 * version 2 of the License, or (at your option) any later version.
 *
 * This library is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
 * Lesser General Public License for more details.
 *
 * You should have received a copy of the GNU Lesser General Public
 * License along with this library; if not, see <http://www.gnu.org/licenses/>.
 */

#ifndef FLOATCONV_H
#define FLOATCONV_H

#include <stdint.h>
#include <math.h>
#if defined(_MSC_VER) && defined(_M_X64)
#include <emmintrin.h>
#include <errno.h>
#endif

static inline float int8_to_float(int8_t x)
{
    return x / 128.0f;
}

static inline float uint8_to_float(uint8_t value)
{
    return ((int)value - 0x80) / (1.0f * 0x80);
}

static inline float int16_to_float(int16_t value)
{
    return value / (1.0f * 0x8000);
}

static inline float s6p9_to_float(int16_t value)
{
    return value / 512.0f;
}

static inline float int32_to_float(int32_t value)
{
    return (float)(value / (1.0 * 0x80000000));
}

static inline float int24_to_float(int32_t value)
{
    return int32_to_float((uint32_t)value << 8);
}

static inline uint32_t float_to_24b(float value)
{
    double scaled_value = value * (8.0 * 0x100000);
    int int24;
    if (scaled_value >= (1.0 * 0x7fffff)) {
        int24 = 0x7fffff;
    } else if (scaled_value <= (-8.0 * 0x100000)) {
        int24 = -1 - 0x7fffff;
    } else {
#if defined(_MSC_VER) && defined(_M_X64)
        int24 = _mm_cvtsd_si32(_mm_set_sd(scaled_value));
        /* Only NaN can return the SSE indefinite value after clipping. */
        if (int24 == INT32_MIN) _set_errno(EDOM);
#else
        int24 = (int)lrint(scaled_value);
#endif
    }
    return int24 & 0xffffff;
}

#if defined(_MSC_VER) && defined(_M_X64)
static inline void float_quad_to_24b(uint32_t *output, const float *input)
{
    /* Both PCM endpoints are exact in float. Clip first so scaling by a
     * power of two stays exact even for the largest finite input. */
    const __m128 samples = _mm_loadu_ps(input);
    const __m128 lower = _mm_max_ps(_mm_set1_ps(-1.0f), samples);
    const __m128 clipped = _mm_min_ps(_mm_set1_ps(8388607.0f / 8388608.0f), lower);
    const __m128i packed = _mm_cvtps_epi32(_mm_mul_ps(clipped, _mm_set1_ps(8388608.0f)));
    if (_mm_movemask_epi8(_mm_cmpeq_epi32(packed, _mm_set1_epi32(INT32_MIN))))
        _set_errno(EDOM);
    _mm_storeu_si128((__m128i *)output, _mm_and_si128(packed, _mm_set1_epi32(0xffffff)));
}
#endif

#endif
