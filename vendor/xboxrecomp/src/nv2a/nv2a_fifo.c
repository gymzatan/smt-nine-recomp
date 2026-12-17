/*
 * NV2A PFIFO DMA submission, adapted from xemu user.c and pfifo.c.
 * Copyright (c) 2012 espes
 * Copyright (c) 2015 Jannik Vogel
 * Copyright (c) 2018-2025 Matt Borgerson
 *
 * This library is free software; you can redistribute it and/or modify it
 * under the terms of the GNU Lesser General Public License as published by
 * the Free Software Foundation; either version 2 of the License, or (at your
 * option) any later version. This library is distributed without any warranty;
 * see the GNU Lesser General Public License for details.
 *
 * Source: xemu 478b4f496102379c7eaa7f3ec10e714a703c4300.
 * Uses the existing NV2A DMA objects, RAMHT identities and PFIFO registers.
 * The existing guest-memory renderer consumes resolved NV097 methods.
 */
#include <stddef.h>
#include "nv2a_state.h"
#include "kernel/kernel.h"
#include "kernel/nv2a_progress.h"
#include "kernel/nv2a_vsh_interp.h"
#include "kernel/nv2a_combiner.h"
extern int nv2a_pb_exec_method(uint32_t, uint32_t, uint32_t, uint8_t *);
extern void nv2a_pb_index_words(const uint32_t *,uint32_t);
extern void nv2a_pb_exec_vertex_format(uint32_t,uint32_t,uint32_t);
extern void nv2a_pb_exec_inline_word(uint32_t,uint32_t);

extern void nv2a_pb_progress(int submit_pending);
static HANDLE s_fifo_ready, s_fifo_wake;
static volatile LONG s_fifo_waiting;

static int nv2a_fifo_publish(NV2AState *d,LONG request)
{
    return !InterlockedOr(&d->pfifo.fifo_kick, request) && ReadAcquire(&s_fifo_waiting);
}

void nv2a_fifo_wake_worker(void)
{
    SetEvent(s_fifo_wake);
}

static void nv2a_fifo_kick_worker(NV2AState *d)
{
    if (nv2a_fifo_publish(d,NV2A_FIFO_WORK_PENDING))
        nv2a_fifo_wake_worker();
}

/* The original PFIFO queue is the work queue. Submission only wakes its
 * single consumer; GET still advances inside the original parser. */
void nv2a_fifo_kick(NV2AState *d)
{
    if (!d->pfifo.thread.thread) {
        nv2a_fifo_run(d);
        return;
    }
    nv2a_fifo_kick_worker(d);
}

#if defined(_WIN32)
#if defined(_WIN64)
C_ASSERT(offsetof(NV2AState, pfifo.thread.thread) == SMT9_NV2A_FIFO_THREAD_OFFSET &&
         offsetof(NV2AState, pfifo.fifo_kick) == SMT9_NV2A_FIFO_KICK_OFFSET &&
         NV2A_FIFO_PROGRESS_PENDING == SMT9_NV2A_FIFO_PROGRESS_BIT &&
         NV2A_PROGRESS_SYNCHRONOUS == 0 && NV2A_PROGRESS_QUEUED == 1);
#endif

int nv2a_pb_publish_progress_worker(NV2AState *device)
{
    return nv2a_fifo_publish(device, NV2A_FIFO_PROGRESS_PENDING)
        ? NV2A_PROGRESS_WAKE : NV2A_PROGRESS_QUEUED;
}

int nv2a_pb_schedule_progress_worker(void)
{
    NV2AState *d = nv2a_get_state();
    if (!d || !d->pfifo.thread.thread)
        return NV2A_PROGRESS_SYNCHRONOUS;
    if (ReadAcquire(&d->pfifo.fifo_kick) & NV2A_FIFO_PROGRESS_PENDING)
        return NV2A_PROGRESS_QUEUED;
    return nv2a_pb_publish_progress_worker(d);
}
#endif

static DWORD WINAPI nv2a_fifo_worker(LPVOID opaque)
{
    NV2AState *d = opaque;
    xbox_CheckpointDeviceEnter(XBOX_CHECKPOINT_GPU);
    xbox_CheckpointDeviceLeave(XBOX_CHECKPOINT_GPU);
    SetEvent(s_fifo_ready);
    for (;;) {
        while (!ReadAcquire(&d->pfifo.fifo_kick)) {
            /* A retained event signal can wake a pass with no queued work. */
            if (ReadBooleanAcquire(&d->exiting)) return 0;
            /* Publish the wait before rechecking work. The producer publishes work
             * before checking this flag, so a racing post is seen on either side. */
            InterlockedExchange(&s_fifo_waiting, 1);
            if (!ReadAcquire(&d->pfifo.fifo_kick) &&
                WaitForSingleObject(s_fifo_wake, INFINITE) != WAIT_OBJECT_0) {
                fprintf(stderr, "[STOP] PFIFO work wait failed\n");
                exit(5);
            }
            WriteRelease(&s_fifo_waiting, 0);
        }
        if (ReadBooleanAcquire(&d->exiting)) break;

        /* Never hold the device lock while waiting for checkpoint thaw. */
        xbox_CheckpointDeviceEnter(XBOX_CHECKPOINT_GPU);
        qemu_mutex_lock(&d->pfifo.lock);
        LONG requests=InterlockedExchange(&d->pfifo.fifo_kick,NV2A_FIFO_ACTIVE);
        nv2a_fifo_run(d);
        /* A normal command wake may retire completed work. A guest or timer
         * progress request can also submit work that has not reached Vulkan. */
        nv2a_pb_progress((requests&NV2A_FIFO_PROGRESS_PENDING)!=0);
        /* Requests posted during this pass survive for the next pass. */
        LONG previous=InterlockedCompareExchange(&d->pfifo.fifo_kick,0,NV2A_FIFO_ACTIVE);
        if (previous==NV2A_FIFO_ACTIVE && d->pfifo.idle_waiters)
            qemu_cond_broadcast(&d->pfifo.fifo_idle_cond);
        qemu_mutex_unlock(&d->pfifo.lock);
        xbox_CheckpointDeviceLeave(XBOX_CHECKPOINT_GPU);
    }
    return 0;
}

int nv2a_fifo_start(NV2AState *d, int threaded)
{
    if (!d || d->pfifo.thread.thread) return 0;
    if (!threaded) {
        fprintf(stderr, "[PFIFO] graphics commands run on the guest execution thread\n");
        return 1;
    }
    s_fifo_wake = CreateEvent(NULL, FALSE, FALSE, NULL);
    if (!s_fifo_wake) return 0;
    s_fifo_ready = CreateEvent(NULL, FALSE, FALSE, NULL);
    if (!s_fifo_ready) { CloseHandle(s_fifo_wake);s_fifo_wake = NULL;return 0; }
    WriteBooleanRelease(&d->exiting, FALSE);
    xbox_CheckpointDeviceCreating(XBOX_CHECKPOINT_GPU);
    d->pfifo.thread.thread = CreateThread(NULL, 0, nv2a_fifo_worker, d, 0, NULL);
    if (!d->pfifo.thread.thread) {
        xbox_CheckpointDeviceCreated(XBOX_CHECKPOINT_GPU);
        CloseHandle(s_fifo_ready);s_fifo_ready = NULL;
        CloseHandle(s_fifo_wake);s_fifo_wake = NULL;
        return 0;
    }
    DWORD result = WaitForSingleObject(s_fifo_ready, INFINITE);
    CloseHandle(s_fifo_ready);s_fifo_ready = NULL;
    if (result != WAIT_OBJECT_0) {
        fprintf(stderr, "[STOP] PFIFO worker startup wait failed\n");
        exit(5);
    }
    fprintf(stderr, "[PFIFO] ordered graphics consumer running on a host thread\n");
    return 1;
}

void nv2a_fifo_wait_idle(NV2AState *d)
{
    qemu_mutex_lock(&d->pfifo.lock);
    if (ReadAcquire(&d->pfifo.fifo_kick)) {
        ++d->pfifo.idle_waiters;
        do {
            qemu_cond_wait(&d->pfifo.fifo_idle_cond, &d->pfifo.lock);
        } while (ReadAcquire(&d->pfifo.fifo_kick));
        --d->pfifo.idle_waiters;
    }
    qemu_mutex_unlock(&d->pfifo.lock);
}

void nv2a_fifo_stop(NV2AState *d)
{
    if (!d || !d->pfifo.thread.thread) return;
    qemu_mutex_lock(&d->pfifo.lock);
    WriteBooleanRelease(&d->exiting, TRUE);
    SetEvent(s_fifo_wake);
    qemu_mutex_unlock(&d->pfifo.lock);
    if (WaitForSingleObject(d->pfifo.thread.thread, INFINITE) != WAIT_OBJECT_0) {
        fprintf(stderr, "[STOP] PFIFO worker shutdown wait failed\n");
        exit(5);
    }
    CloseHandle(d->pfifo.thread.thread);d->pfifo.thread.thread = NULL;
    CloseHandle(s_fifo_wake);s_fifo_wake = NULL;
}

static void fifo_stop(NV2AState *d, const char *reason, uint32_t word)
{
    fprintf(stderr, "[STOP] PFIFO %s: word=0x%08X GET=0x%08X PUT=0x%08X state=0x%08X\n",
            reason, word, d->pfifo.regs[NV_PFIFO_CACHE1_DMA_GET],
            d->pfifo.regs[NV_PFIFO_CACHE1_DMA_PUT],
            d->pfifo.regs[NV_PFIFO_CACHE1_DMA_STATE]);
    exit(5);
}

static uint32_t user_register(NV2AState *d, hwaddr addr, unsigned size)
{
    uint32_t channel = (uint32_t)(addr >> 16);
    uint32_t active = GET_MASK(d->pfifo.regs[NV_PFIFO_CACHE1_PUSH1],
                               NV_PFIFO_CACHE1_PUSH1_CHID);
    if (size != 4 || channel >= NV2A_NUM_CHANNELS || channel != active ||
        !(d->pfifo.regs[NV_PFIFO_MODE] & (1u << channel)))
        fifo_stop(d, "unsupported USER channel/mode/width", (uint32_t)addr);
    switch (addr & 0xFFFF) {
    case NV_USER_DMA_PUT: return NV_PFIFO_CACHE1_DMA_PUT;
    case NV_USER_DMA_GET: return NV_PFIFO_CACHE1_DMA_GET;
    case NV_USER_REF: return NV_PFIFO_CACHE1_REF;
    default: fifo_stop(d, "unsupported USER register", (uint32_t)addr); return 0;
    }
}

uint64_t user_read(void *opaque, hwaddr addr, unsigned size)
{
    NV2AState *d = opaque;
    /* Channel/mode are set by the serialized guest CPU. GET and PUT are
     * the original queue's release/acquire ownership boundary. */
    uint32_t reg = user_register(d, addr, size);
    if (reg == NV_PFIFO_CACHE1_DMA_GET || reg == NV_PFIFO_CACHE1_DMA_PUT)
        return (uint32_t)ReadAcquire((volatile LONG *)&d->pfifo.regs[reg]);
    qemu_mutex_lock(&d->pfifo.lock);
    uint32_t value = d->pfifo.regs[reg];
    qemu_mutex_unlock(&d->pfifo.lock);
    return value;
}

static void user_publish_put_worker(NV2AState *d, uint32_t value)
{
    WriteRelease((volatile LONG *)&d->pfifo.regs[NV_PFIFO_CACHE1_DMA_PUT], (LONG)value);
    nv2a_fifo_kick_worker(d);
}

/* Channel zero, width four and the register offset were checked by the
 * native caller. Keep the worker-only path separate from the synchronous
 * parser, which can use host floating point. */
int nv2a_user_put_worker(uint32_t value)
{
    NV2AState *d = g_nv2a;
    if (!d->pfifo.thread.thread)
        return 0;
    user_register(d, NV_USER_DMA_PUT, 4);
    user_publish_put_worker(d, value);
    return 1;
}

void user_write(void *opaque, hwaddr addr, uint64_t value, unsigned size)
{
    NV2AState *d = opaque;
    uint32_t reg = user_register(d, addr, size);
    if (reg == NV_PFIFO_CACHE1_DMA_PUT && d->pfifo.thread.thread) {
        user_publish_put_worker(d, (uint32_t)value);
        return;
    }
    qemu_mutex_lock(&d->pfifo.lock);
    WriteRelease((volatile LONG *)&d->pfifo.regs[reg], (LONG)value);
    nv2a_fifo_kick(d);
    qemu_mutex_unlock(&d->pfifo.lock);
}

/* RAMHT hash and identity resolution from the original xemu PFIFO. */
static uint32_t object_instance(NV2AState *d, uint32_t handle, bool graphics)
{
    uint32_t ramht = d->pfifo.regs[NV_PFIFO_RAMHT];
    uint32_t size = 1u << (GET_MASK(ramht, NV_PFIFO_RAMHT_SIZE) + 12);
    unsigned bits = ctz32(size) - 1;
    uint32_t hash = 0, remaining = handle;
    while (remaining) {
        hash ^= remaining & ((1u << bits) - 1);
        remaining >>= bits;
    }
    uint32_t channel = GET_MASK(d->pfifo.regs[NV_PFIFO_CACHE1_PUSH1],
                                NV_PFIFO_CACHE1_PUSH1_CHID);
    hash ^= channel << (bits - 4);
    hwaddr address = (GET_MASK(ramht, NV_PFIFO_RAMHT_BASE_ADDRESS) << 12) + hash * 8;
    if (hash * 8 >= size || address + 8 > memory_region_size(&d->ramin))
        fifo_stop(d, "RAMHT address outside RAMIN", handle);
    uint32_t entry_handle = ldl_le_p(d->ramin_ptr + address);
    uint32_t context = ldl_le_p(d->ramin_ptr + address + 4);
    if (entry_handle != handle || !(context & NV_RAMHT_STATUS) ||
        GET_MASK(context, NV_RAMHT_CHID) != channel ||
        (graphics && GET_MASK(context, NV_RAMHT_ENGINE) != ENGINE_GRAPHICS))
        fifo_stop(d, "unresolved RAMHT object", handle);
    return GET_MASK(context, NV_RAMHT_INSTANCE) << 4;
}

static
#ifdef _MSC_VER
__forceinline
#else
inline __attribute__((always_inline))
#endif
void consume_method(NV2AState *d, uint32_t subchannel, uint32_t method,
                    uint32_t parameter, bool context_published)
{
    if (method == 0) {
        uint32_t instance = object_instance(d, parameter, true);
        if ((hwaddr)instance + 16 > memory_region_size(&d->ramin))
            fifo_stop(d, "graphics object outside RAMIN", parameter);
        uint8_t object_class = ldl_le_p(d->ramin_ptr + instance) &
                               NV_PGRAPH_CTX_SWITCH1_GRCLASS;
        SET_MASK(d->pfifo.regs[NV_PFIFO_CACHE1_ENGINE], 3u << (subchannel * 4), ENGINE_GRAPHICS);
        SET_MASK(d->pfifo.regs[NV_PFIFO_CACHE1_PULL1], NV_PFIFO_CACHE1_PULL1_ENGINE, ENGINE_GRAPHICS);
        fprintf(stderr, "[PFIFO] bind subchannel=%u handle=0x%08X instance=0x%X class=0x%02X\n",
                subchannel, parameter, instance, object_class);
        pgraph_method(d, subchannel, 0, instance);
        return;
    }
    if (method < 0x100)
        fifo_stop(d, "unsupported puller method", method);
    if (method >= 0x180 && method < 0x200)
        parameter = object_instance(d, parameter, false);
    if (context_published)
        pgraph_method_in_published_context(d, subchannel, method, parameter);
    else
        pgraph_method(d, subchannel, method, parameter);
}

/* The native producer publishes one immutable range in the original queue.
 * A partial operation stays pending at its tag, including across checkpoints.
 * The same storage cursor advances only after every value has been consumed. */
static
#ifdef _MSC_VER
__declspec(noinline)
#else
__attribute__((noinline))
#endif
int consume_native_constants(NV2AState *d,const uint8_t *dma,
                             hwaddr extent,uint32_t get)
{
    uint32_t *regs=d->pfifo.regs;
    uint32_t put=(uint32_t)ReadAcquire((volatile LONG *)&regs[NV_PFIFO_CACHE1_DMA_PUT]);
    if ((put&3) || (hwaddr)get+12>extent)
        fifo_stop(d,"invalid native constant header",put);
    if (put>get && (hwaddr)put<(hwaddr)get+12) return 0;
    uint32_t count=ldl_le_p(dma+get+8);
    if (count!=4 && count!=16)
        fifo_stop(d,"invalid native constant count",count);
    hwaddr end=(hwaddr)get+(count+3)*4;
    if (end>extent || end>UINT32_MAX)
        fifo_stop(d,"native constants outside DMA data",count);
    if (put>get && (hwaddr)put<end) return 0;
    if (!(regs[NV_PFIFO_CACHE1_PULL0]&NV_PFIFO_CACHE1_PULL0_ACCESS)) return 0;
    if (d->pfifo.method_consumer!=nv2a_pb_exec_method ||
        (d->pgraph.regs[NV_PGRAPH_CTX_CACHE1]&NV_PGRAPH_CTX_SWITCH1_GRCLASS)!=NV_KELVIN_PRIMITIVE)
        fifo_stop(d,"native constants require the active game renderer",count);

    regs[NV_PFIFO_CACHE1_STATUS]&=~NV_PFIFO_CACHE1_STATUS_LOW_MARK;
    pgraph_native_constant_load(d,ldl_le_p(dma+get+4));
    nv2a_vsh_constant_vectors((const uint32_t *)(dma+get+12),count/4);

    /* Retain the driver-visible completed state of the replaced operation. */
    regs[NV_PFIFO_CACHE1_DMA_RSVD_SHADOW]=(count<<18)|NV097_SET_TRANSFORM_CONSTANT;
    regs[NV_PFIFO_CACHE1_DMA_DATA_SHADOW]=ldl_le_p(dma+(uint32_t)end-4);
    uint32_t state=regs[NV_PFIFO_CACHE1_DMA_STATE];
    SET_MASK(state,NV_PFIFO_CACHE1_DMA_STATE_METHOD,(NV097_SET_TRANSFORM_CONSTANT+count*4)>>2);
    SET_MASK(state,NV_PFIFO_CACHE1_DMA_STATE_SUBCHANNEL,0);
    SET_MASK(state,NV_PFIFO_CACHE1_DMA_STATE_METHOD_COUNT,0);
    SET_MASK(state,NV_PFIFO_CACHE1_DMA_STATE_METHOD_TYPE,0);
    regs[NV_PFIFO_CACHE1_DMA_STATE]=state;
    regs[NV_PFIFO_CACHE1_DMA_DCOUNT]=count;
    regs[NV_PFIFO_CACHE1_STATUS]|=NV_PFIFO_CACHE1_STATUS_LOW_MARK;
    WriteRelease((volatile LONG *)&regs[NV_PFIFO_CACHE1_DMA_GET],(LONG)end);
    return 1;
}

/* The game resource owns the source indices; the original queue owns this
 * immutable copy. Pending publication remains at its tag until complete. */
static
#ifdef _MSC_VER
__declspec(noinline)
#else
__attribute__((noinline))
#endif
int consume_native_indices(NV2AState *d,const uint8_t *dma,hwaddr extent,
                           uint32_t get,uint32_t header)
{
    uint32_t *regs=d->pfifo.regs;
    uint32_t count=(header&NV2A_NATIVE_INDEX_COUNT_MASK)>>18;
    uint32_t put=(uint32_t)ReadAcquire((volatile LONG *)&regs[NV_PFIFO_CACHE1_DMA_PUT]);
    hwaddr end=(hwaddr)get+(count+1)*4;
    if ((put&3) || end>extent || end>UINT32_MAX)
        fifo_stop(d,"native index range outside DMA data",header);
    if (put>get && (hwaddr)put<end) return 0;
    if (count) {
        if (!(regs[NV_PFIFO_CACHE1_PULL0]&NV_PFIFO_CACHE1_PULL0_ACCESS)) return 0;
        if (d->pfifo.method_consumer!=nv2a_pb_exec_method ||
            (d->pgraph.regs[NV_PGRAPH_CTX_CACHE1]&NV_PGRAPH_CTX_SWITCH1_GRCLASS)!=NV_KELVIN_PRIMITIVE)
            fifo_stop(d,"native indices require the active game renderer",header);
        regs[NV_PFIFO_CACHE1_STATUS]&=~NV_PFIFO_CACHE1_STATUS_LOW_MARK;
        pgraph_method(d,0,NV097_ARRAY_ELEMENT16,ldl_le_p(dma+get+4));
        nv2a_pb_index_words((const uint32_t *)(dma+get+8),count-1);
        regs[NV_PFIFO_CACHE1_DMA_DATA_SHADOW]=ldl_le_p(dma+(uint32_t)end-4);
        regs[NV_PFIFO_CACHE1_STATUS]|=NV_PFIFO_CACHE1_STATUS_LOW_MARK;
    }
    regs[NV_PFIFO_CACHE1_DMA_RSVD_SHADOW]=(count<<18)|0x40000000u|NV097_ARRAY_ELEMENT16;
    uint32_t state=regs[NV_PFIFO_CACHE1_DMA_STATE];
    SET_MASK(state,NV_PFIFO_CACHE1_DMA_STATE_METHOD,NV097_ARRAY_ELEMENT16>>2);
    SET_MASK(state,NV_PFIFO_CACHE1_DMA_STATE_SUBCHANNEL,0);
    SET_MASK(state,NV_PFIFO_CACHE1_DMA_STATE_METHOD_COUNT,0);
    SET_MASK(state,NV_PFIFO_CACHE1_DMA_STATE_METHOD_TYPE,1);
    regs[NV_PFIFO_CACHE1_DMA_STATE]=state;
    regs[NV_PFIFO_CACHE1_DMA_DCOUNT]=count;
    WriteRelease((volatile LONG *)&regs[NV_PFIFO_CACHE1_DMA_GET],(LONG)end);
    return 1;
}

/* The game already packs its shader resource into immutable upload blocks.
 * Consume that resource through the original storage and program-word writer;
 * incomplete publication remains pending at the native operation's tag. */
static
#ifdef _MSC_VER
__declspec(noinline)
#else
__attribute__((noinline))
#endif
int consume_native_program(NV2AState *d,const uint8_t *dma,hwaddr extent,
                            uint32_t get,uint32_t header)
{
    uint32_t *regs=d->pfifo.regs;
    uint32_t words=(header&NV2A_NATIVE_PROGRAM_COUNT_MASK)>>18;
    hwaddr end=(hwaddr)get+(words+2)*4;
    uint32_t put=(uint32_t)ReadAcquire((volatile LONG *)&regs[NV_PFIFO_CACHE1_DMA_PUT]);
    if ((put&3) || end>extent || end>UINT32_MAX)
        fifo_stop(d,"native program resource outside DMA data",header);
    if (put>get && (hwaddr)put<end) return 0;
    if (!(regs[NV_PFIFO_CACHE1_PULL0]&NV_PFIFO_CACHE1_PULL0_ACCESS)) return 0;
    if (d->pfifo.method_consumer!=nv2a_pb_exec_method ||
        (d->pgraph.regs[NV_PGRAPH_CTX_CACHE1]&NV_PGRAPH_CTX_SWITCH1_GRCLASS)!=NV_KELVIN_PRIMITIVE)
        fifo_stop(d,"native program resource requires the active game renderer",header);
    regs[NV_PFIFO_CACHE1_STATUS]&=~NV_PFIFO_CACHE1_STATUS_LOW_MARK;
    uint32_t load=ldl_le_p(dma+get+4);
    pgraph_native_program_load(d,load);
    uint32_t last_header=(1u<<18)|NV097_SET_TRANSFORM_PROGRAM_LOAD;
    uint32_t last_data=load,last_count=1,last_method=NV097_SET_TRANSFORM_PROGRAM_LOAD+4;
    for (hwaddr at=(hwaddr)get+8;at<end;) {
        uint32_t block=ldl_le_p(dma+at),count=(block>>18)&0x7FFu;at+=4;
        if ((block&~0x1FFC0000u)!=NV097_SET_TRANSFORM_PROGRAM || count>32 || at+(hwaddr)count*4>end)
            fifo_stop(d,"native program resource contains an invalid upload block",block);
        nv2a_vsh_program_words((const uint32_t *)(dma+at),count);
        if (count) last_data=ldl_le_p(dma+at+(count-1)*4);
        last_header=block;last_count=count;last_method=NV097_SET_TRANSFORM_PROGRAM+count*4;
        at+=(hwaddr)count*4;
    }
    regs[NV_PFIFO_CACHE1_DMA_RSVD_SHADOW]=last_header;
    regs[NV_PFIFO_CACHE1_DMA_DATA_SHADOW]=last_data;
    uint32_t state=regs[NV_PFIFO_CACHE1_DMA_STATE];
    SET_MASK(state,NV_PFIFO_CACHE1_DMA_STATE_METHOD,last_method>>2);
    SET_MASK(state,NV_PFIFO_CACHE1_DMA_STATE_SUBCHANNEL,0);
    SET_MASK(state,NV_PFIFO_CACHE1_DMA_STATE_METHOD_COUNT,0);
    SET_MASK(state,NV_PFIFO_CACHE1_DMA_STATE_METHOD_TYPE,0);
    regs[NV_PFIFO_CACHE1_DMA_STATE]=state;
    regs[NV_PFIFO_CACHE1_DMA_DCOUNT]=last_count;
    regs[NV_PFIFO_CACHE1_STATUS]|=NV_PFIFO_CACHE1_STATUS_LOW_MARK;
    WriteRelease((volatile LONG *)&regs[NV_PFIFO_CACHE1_DMA_GET],(LONG)end);
    return 1;
}

/* Only complete, aligned rows stay within a single register family.
 * Their Kelvin context is selected before dispatching the row. */
static inline bool constant_packet(uint32_t method, uint32_t count)
{
    if (count == 8)
        return !(method & 31) && nv2a_combiner_register(method);
    if (count == 4)
        return method == NV097_SET_VIEWPORT_OFFSET || method == NV097_SET_VIEWPORT_SCALE;
    return count == 16 && method >= NV097_SET_TEXGEN_PLANE_S &&
           method < NV097_SET_TEXGEN_PLANE_S + 256 && !(method & 63);
}

enum MethodPacketPayload {
    METHOD_PACKET_GENERAL, METHOD_PACKET_FORMAT, METHOD_PACKET_INLINE, METHOD_PACKET_CONSTANT_ROW,
    METHOD_PACKET_CURRENT_CONTEXT
};

/* The original per-word DMA cursor remains authoritative, including
 * partial publication and checkpoint continuation. */
static
#ifdef _MSC_VER
__forceinline
#else
inline __attribute__((always_inline))
#endif
bool consume_method_packet(NV2AState *d, const uint8_t *dma,
    hwaddr dma_extent, uint32_t word, uint32_t next, uint32_t count,
    uint32_t method, uint32_t subchannel, bool increment, enum MethodPacketPayload payload,
    bool context_published)
{
    uint32_t *regs = d->pfifo.regs;
    uint32_t *state = &regs[NV_PFIFO_CACHE1_DMA_STATE];
    const uint32_t first_count = count;
    /* Fixed Kelvin stores hold the device lock and cannot change pull
     * access or trap a NOP. PUT can still advance asynchronously. */
    const bool fixed = payload == METHOD_PACKET_FORMAT || payload == METHOD_PACKET_CONSTANT_ROW ||
                       payload == METHOD_PACKET_INLINE;
    do {
        if (!fixed && !(regs[NV_PFIFO_CACHE1_PULL0] & NV_PFIFO_CACHE1_PULL0_ACCESS))
            return false;
        regs[NV_PFIFO_CACHE1_DMA_DATA_SHADOW] = word;
        regs[NV_PFIFO_CACHE1_STATUS] &= ~NV_PFIFO_CACHE1_STATUS_LOW_MARK;
        if (payload == METHOD_PACKET_FORMAT)
            nv2a_pb_exec_vertex_format(subchannel, method, word);
        else if (payload == METHOD_PACKET_CONSTANT_ROW) {
            if (first_count == 8)
                nv2a_pb_exec_combiner_register(subchannel, method, word, nv2a_combiner_register(method));
            else
                nv2a_pb_exec_vertex_input(subchannel, method, word, nv2a_vertex_input_slot(method));
        } else if (payload == METHOD_PACKET_INLINE)
            nv2a_pb_exec_inline_word(subchannel, word);
        else {
            consume_method(d, subchannel, method, word, context_published);
            if (payload == METHOD_PACKET_CURRENT_CONTEXT)
                context_published = true;
        }
        if (payload == METHOD_PACKET_FORMAT || payload == METHOD_PACKET_CONSTANT_ROW) {
            /* These fixed Kelvin rows cannot cross the method field, and
             * their native stores leave the DMA cursor alone. Advance both
             * fields in place before exposing this word's GET. */
            method += 4;
            --count;
            *state += 4u - (1u << 18);
        } else {
            uint32_t next_state = *state;
            if (increment) {
                method = (method + 4) & NV_PFIFO_CACHE1_DMA_STATE_METHOD;
                SET_MASK(next_state, NV_PFIFO_CACHE1_DMA_STATE_METHOD, method >> 2);
            }
            SET_MASK(next_state, NV_PFIFO_CACHE1_DMA_STATE_METHOD_COUNT, --count);
            *state = next_state;
        }
        regs[NV_PFIFO_CACHE1_DMA_DCOUNT]++;
        regs[NV_PFIFO_CACHE1_STATUS] |= NV_PFIFO_CACHE1_STATUS_LOW_MARK;
        WriteRelease((volatile LONG *)&regs[NV_PFIFO_CACHE1_DMA_GET], (LONG)next);
        if (!fixed && d->pgraph.waiting_for_nop)
            return false;
        if (!count || next == (uint32_t)ReadAcquire((volatile LONG *)&regs[NV_PFIFO_CACHE1_DMA_PUT]))
            break;
        /* The first word was checked at entry. Adding four preserves
         * alignment, even at wrap. Check each new word against the map. */
        uint32_t get = next;
        if ((hwaddr)get > dma_extent - 4)
            fifo_stop(d, "DMA read outside mapped data", get);
        word = ldl_le_p(dma + get);
        next = get + 4;
    } while (true);
    return true;
}

/* Original PFIFO header/control-flow and persistent partial-method state.
 * GET advances after each legacy word or fully consumed native range; no
 * inferred ring bounds or GET=PUT acknowledgement. Disabled and suspended
 * states retain pending work. */
void nv2a_fifo_run(NV2AState *d)
{
    uint32_t *regs = d->pfifo.regs;
    if (d->pgraph.waiting_for_nop || d->irq_in_service)
        return;
    if (!(regs[NV_PFIFO_CACHE1_PUSH0] & NV_PFIFO_CACHE1_PUSH0_ACCESS) ||
        !(regs[NV_PFIFO_CACHE1_DMA_PUSH] & NV_PFIFO_CACHE1_DMA_PUSH_ACCESS) ||
        (regs[NV_PFIFO_CACHE1_DMA_PUSH] & NV_PFIFO_CACHE1_DMA_PUSH_STATUS) ||
        !(d->pgraph.regs[NV_PGRAPH_FIFO] & NV_PGRAPH_FIFO_ACCESS))
        return;
    uint32_t channel = GET_MASK(regs[NV_PFIFO_CACHE1_PUSH1], NV_PFIFO_CACHE1_PUSH1_CHID);
    if (!(regs[NV_PFIFO_MODE] & (1u << channel)) ||
        !GET_MASK(regs[NV_PFIFO_CACHE1_PUSH1], NV_PFIFO_CACHE1_PUSH1_MODE))
        fifo_stop(d, "active pusher is not in DMA mode", channel);
    if (regs[NV_PFIFO_CACHE1_DMA_GET] == (uint32_t)ReadAcquire((volatile LONG *)&regs[NV_PFIFO_CACHE1_DMA_PUT]))
        return;
    hwaddr instance = GET_MASK(regs[NV_PFIFO_CACHE1_DMA_INSTANCE], NV_PFIFO_CACHE1_DMA_INSTANCE_ADDRESS) << 4;
    if (instance + 12 > memory_region_size(&d->ramin))
        fifo_stop(d, "DMA object outside RAMIN", (uint32_t)instance);
    hwaddr dma_length;
    uint8_t *dma = nv_dma_map(d, instance, &dma_length);
    if (!dma)
        fifo_stop(d, "DMA object is not mapped", (uint32_t)instance);
    hwaddr dma_extent = memory_region_size(d->vram) - (hwaddr)(dma - d->vram_ptr);
    if (dma_length < dma_extent)
        dma_extent = dma_length + 1;
    /* The worker and synchronous MMIO entry both hold the device lock.
     * An external consumer may rewrite graphics registers. Never reuse
     * its publication, even if the callback later installs the renderer. */
    const uint32_t external_context = d->pfifo.method_consumer == nv2a_pb_exec_method ? 0 : 8;
    uint32_t published_subchannel = 8;
    while (regs[NV_PFIFO_CACHE1_DMA_GET] != (uint32_t)ReadAcquire((volatile LONG *)&regs[NV_PFIFO_CACHE1_DMA_PUT])) {
        uint32_t get = regs[NV_PFIFO_CACHE1_DMA_GET];
        if ((get & 3) || (hwaddr)get + 4 > dma_extent)
            fifo_stop(d, "DMA read outside mapped data", get);
        uint32_t word = ldl_le_p(dma + get);
        uint32_t next = get + 4;
        uint32_t *state = &regs[NV_PFIFO_CACHE1_DMA_STATE];
        uint32_t count = GET_MASK(*state, NV_PFIFO_CACHE1_DMA_STATE_METHOD_COUNT);
        if (count) {
            uint32_t method = GET_MASK(*state, NV_PFIFO_CACHE1_DMA_STATE_METHOD) << 2;
            uint32_t subchannel = GET_MASK(*state, NV_PFIFO_CACHE1_DMA_STATE_SUBCHANNEL);
            bool increment = !GET_MASK(*state, NV_PFIFO_CACHE1_DMA_STATE_METHOD_TYPE);
            bool context_published = published_subchannel == subchannel;
            if (count == 1) {
                if (!consume_method_packet(d, dma, dma_extent, word, next, 1, method,
                        subchannel, increment, METHOD_PACKET_GENERAL, context_published)) return;
            } else if (((count == 16 && increment && method == NV097_SET_VERTEX_DATA_ARRAY_FORMAT) ||
                        (increment && constant_packet(method, count)) ||
                        (!increment && method == NV097_INLINE_ARRAY)) &&
                d->pfifo.method_consumer == nv2a_pb_exec_method &&
                !d->pgraph.memory_to_memory.notify_pending &&
                (d->pgraph.regs[NV_PGRAPH_CTX_CACHE1 + subchannel * 4] &
                 NV_PGRAPH_CTX_SWITCH1_GRCLASS) == NV_KELVIN_PRIMITIVE) {
                /* These built-in stores need only the bound channel.
                 * Select it once under the device lock, never on a
                 * blocked pull or across FIFO runs. */
                if (!(regs[NV_PFIFO_CACHE1_PULL0] & NV_PFIFO_CACHE1_PULL0_ACCESS))
                    return;
                if (!context_published)
                    pgraph_publish_context(d, subchannel);
                if (increment && method != NV097_SET_VERTEX_DATA_ARRAY_FORMAT) {
                    if (!consume_method_packet(d, dma, dma_extent, word, next,
                            count, method, subchannel, true, METHOD_PACKET_CONSTANT_ROW, context_published)) return;
                } else if (increment) {
                    if (!consume_method_packet(d, dma, dma_extent, word, next,
                            count, method, subchannel, true, METHOD_PACKET_FORMAT, context_published)) return;
                } else if (!consume_method_packet(d, dma, dma_extent, word, next,
                               count, method, subchannel, false, METHOD_PACKET_INLINE, context_published)) return;
            } else if (d->pfifo.method_consumer == nv2a_pb_exec_method) {
                if (!consume_method_packet(d, dma, dma_extent, word, next,
                        count, method, subchannel, increment, METHOD_PACKET_CURRENT_CONTEXT, context_published)) return;
            } else if (!consume_method_packet(d, dma, dma_extent, word, next,
                           count, method, subchannel, increment, METHOD_PACKET_GENERAL, false)) return;
            published_subchannel = subchannel | external_context;
            continue;
        } else if ((word & 0xA0030003u) == 0) {
            /* Both ordinary method headers share these zero bits. */
            regs[NV_PFIFO_CACHE1_DMA_RSVD_SHADOW] = word;
            SET_MASK(*state, NV_PFIFO_CACHE1_DMA_STATE_METHOD, (word & 0x1FFF) >> 2);
            SET_MASK(*state, NV_PFIFO_CACHE1_DMA_STATE_SUBCHANNEL, (word >> 13) & 7);
            SET_MASK(*state, NV_PFIFO_CACHE1_DMA_STATE_METHOD_COUNT, (word >> 18) & 0x7FF);
            SET_MASK(*state, NV_PFIFO_CACHE1_DMA_STATE_METHOD_TYPE, word >> 30);
            regs[NV_PFIFO_CACHE1_DMA_DCOUNT] = 0;
        } else {
            /* Native descriptors can publish the fixed subchannel zero. */
            published_subchannel = 8;
            if (word == NV2A_NATIVE_CONSTANT_RANGE) {
                if (!consume_native_constants(d,dma,dma_extent,get)) return;
                continue;
            }
            if ((word&~NV2A_NATIVE_INDEX_COUNT_MASK)==NV2A_NATIVE_INDEX_RANGE) {
                if (!consume_native_indices(d,dma,dma_extent,get,word)) return;
                continue;
            }
            if ((word&~NV2A_NATIVE_PROGRAM_COUNT_MASK)==NV2A_NATIVE_PROGRAM_RESOURCE) {
                if (!consume_native_program(d,dma,dma_extent,get,word)) return;
                continue;
            }
            regs[NV_PFIFO_CACHE1_DMA_RSVD_SHADOW] = word;
            uint32_t *subroutine = &regs[NV_PFIFO_CACHE1_DMA_SUBROUTINE];
            if ((word & 0xE0000003u) == 0x20000000u) {
                regs[NV_PFIFO_CACHE1_DMA_GET_JMP_SHADOW] = next;
                next = word & 0x1FFFFFFF;
            } else if ((word & 3) == 1) {
                regs[NV_PFIFO_CACHE1_DMA_GET_JMP_SHADOW] = next;
                next = word & 0xFFFFFFFC;
            } else if ((word & 3) == 2) {
                if (*subroutine & NV_PFIFO_CACHE1_DMA_SUBROUTINE_STATE)
                    fifo_stop(d, "nested DMA CALL", word);
                *subroutine = next | NV_PFIFO_CACHE1_DMA_SUBROUTINE_STATE;
                next = word & 0xFFFFFFFC;
            } else if (word == 0x00020000) {
                if (!(*subroutine & NV_PFIFO_CACHE1_DMA_SUBROUTINE_STATE))
                    fifo_stop(d, "DMA RETURN without CALL", word);
                next = *subroutine & 0xFFFFFFFC;
                *subroutine &= ~NV_PFIFO_CACHE1_DMA_SUBROUTINE_STATE;
            } else {
                fifo_stop(d, "reserved DMA command", word);
            }
        }
        WriteRelease((volatile LONG *)&regs[NV_PFIFO_CACHE1_DMA_GET], (LONG)next);
        if (d->pgraph.waiting_for_nop)
            return;
    }
}
