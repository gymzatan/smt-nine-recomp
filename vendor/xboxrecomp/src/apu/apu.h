/*
 * MCPX APU Audio Emulation - Public API
 *
 * Extracted from xemu (LGPL v2+), adapted for standalone use.
 */
#pragma once

#include <stdint.h>
#include <stdio.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct MCPXAPUState MCPXAPUState;

/* Initialize the APU emulation.
 * ram_ptr: pointer to the base of Xbox physical RAM (64MB).
 * Returns the APU state, or NULL on failure. */
MCPXAPUState *mcpx_apu_init_standalone(uint8_t *ram_ptr,
    void *(*physical_resolve)(uint32_t, uint32_t));

/* Shut down and free the APU state. */
void mcpx_apu_shutdown(MCPXAPUState *d);
int mcpx_apu_save_checkpoint(MCPXAPUState *, FILE *);
int mcpx_apu_load_checkpoint(MCPXAPUState *, FILE *);
int mcpx_ac97_save_checkpoint(FILE *);
void *mcpx_ac97_prepare_checkpoint(FILE *);
void mcpx_ac97_apply_checkpoint(const void *);

/* MMIO read from APU register space (addr is offset from 0xFE800000). */
uint64_t mcpx_apu_mmio_read(MCPXAPUState *d, uint64_t addr, unsigned int size);

/* MMIO write to APU register space (addr is offset from 0xFE800000). */
void mcpx_apu_mmio_write(MCPXAPUState *d, uint64_t addr, uint64_t val, unsigned int size);

/* Publish consecutive VP method writes under a single device lock. */
void mcpx_apu_mmio_write_vp_sequence(MCPXAPUState *d, const uint32_t writes[][2], unsigned count);

/* The caller has already validated every offset as an aligned VP method. */
void mcpx_apu_submit_vp_sequence(MCPXAPUState *d, const uint32_t writes[][2], unsigned count);

#ifdef _WIN32
/* Only the three volume packets checked by the native code generator. */
/* The fixed method count identifies a packet whose lock arguments are
 * implicit. Arguments are voice/bin, format/A/B/C, or voice/A/B/C. */
void mcpx_apu_submit_generated_volume_routing(MCPXAPUState *d, const uint32_t *values);
void mcpx_apu_submit_generated_volume_format(MCPXAPUState *d, const uint32_t *values);
void mcpx_apu_submit_generated_volume_select(MCPXAPUState *d, const uint32_t *values);
#endif

void mcpx_ac97_init(void);
void mcpx_ac97_frame(void);
int mcpx_ac97_irq_pending(void);
void mcpx_apu_set_irq_wake(void (*notify)(void *, int), void *opaque);
int mcpx_apu_irqs_pending(void);
void mcpx_apu_service_irqs(int (*deliver)(uint32_t));
uint64_t mcpx_ac97_read(void *device, uint32_t offset, unsigned size);
void mcpx_ac97_write(void *device, uint32_t offset, uint64_t value, unsigned size);

/* Play a 440Hz test tone through the APU pipeline to verify audio output.
 * Directly programs a voice without going through DirectSound. */
void mcpx_apu_play_test_tone(MCPXAPUState *d);

/* ============================================================
 * Explicit HLE software-mixer helpers
 *
 * These APIs retain their original HLE callers. NINE's guest DSOUND
 * follows MMIO, DSP and AC97 rather than this software-mixer interface.
 * ============================================================ */

#define APU_MIXER_MAX_VOICES 64

typedef struct APUMixerVoice {
    volatile int     active;       /* 1 = playing, 0 = stopped */
    volatile int     looping;      /* 1 = loop, 0 = one-shot */
    const int16_t   *pcm_data;     /* Pointer to 16-bit PCM samples */
    uint32_t         pcm_bytes;    /* Total buffer size in bytes */
    uint32_t         num_channels;  /* 1=mono, 2=stereo */
    uint32_t         sample_rate;   /* e.g. 22050, 44100, 48000 */
    uint64_t         play_offset; /* Source frame position, 16 fractional bits */
    float            volume;       /* 0.0 to 1.0 */
} APUMixerVoice;

/* Allocate a mixer voice slot. Returns slot index or -1 if full. */
int apu_mixer_alloc_voice(void);

/* Free a mixer voice slot. */
void apu_mixer_free_voice(int slot);

/* Get pointer to a mixer voice for configuration. */
APUMixerVoice *apu_mixer_get_voice(int slot);

/* Seek in PCM bytes (rounded down to a whole frame). Returns 0 if invalid. */
int apu_mixer_set_position(int slot, uint32_t byte_offset);

/* Snapshot playback state under the mixer lock; output pointers may be NULL. */
void apu_mixer_get_state(int slot, uint32_t *byte_offset, int *active, int *looping);

/* Start/resume or stop playback without changing the current position. */
void apu_mixer_play(int slot, int looping);
void apu_mixer_stop(int slot);

#ifdef __cplusplus
}
#endif
