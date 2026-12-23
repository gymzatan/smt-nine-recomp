/*
 * QEMU MCPX Audio Processing Unit implementation
 *
 * Copyright (c) 2012 espes
 * Copyright (c) 2018-2019 Jannik Vogel
 * Copyright (c) 2019-2025 Matt Borgerson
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

#include <inttypes.h>
#include "apu_state.h"
#include "fpconv.h"
#include "dsp/debug.h"


#include "apu/ownership.h"
static INIT_ONCE execution_once=INIT_ONCE_STATIC_INIT;
static CRITICAL_SECTION execution_lock;
static BOOL CALLBACK initialize_execution(PINIT_ONCE once,PVOID arg,PVOID *ctx) {
    (void)once;(void)arg;(void)ctx;InitializeCriticalSection(&execution_lock);return TRUE;
}
void apu_dsp_execution_enter(void) {
    if(!InitOnceExecuteOnce(&execution_once,initialize_execution,NULL,NULL))abort();
    EnterCriticalSection(&execution_lock);
}
void apu_dsp_execution_leave(void) {LeaveCriticalSection(&execution_lock);}
void apu_dsp_callback_enter(void *opaque) {
    DSPState *dsp=opaque;MCPXAPUState *d=dsp->dma.rw_opaque;qemu_mutex_lock(&d->lock);
}
void apu_dsp_callback_leave(void *opaque) {
    DSPState *dsp=opaque;MCPXAPUState *d=dsp->dma.rw_opaque;qemu_mutex_unlock(&d->lock);
}

void mcpx_apu_update_dsp_preference(MCPXAPUState *d)
{
    d->monitor.point=d->monitor.ac97_output_channel==7 ? MCPX_APU_DEBUG_MON_AC97 : MCPX_APU_DEBUG_MON_GP_OR_EP;
    d->gp.realtime=true;
    d->ep.realtime=true;
}

static void scatter_gather_rw(MCPXAPUState *d, hwaddr sge_base,
                              unsigned int max_sge, uint8_t *ptr, uint32_t addr,
                              size_t len, bool dir)
{
    unsigned int page_entry = addr / TARGET_PAGE_SIZE;
    unsigned int offset_in_page = addr % TARGET_PAGE_SIZE;
    unsigned int bytes_to_copy = TARGET_PAGE_SIZE - offset_in_page;

    while (len > 0) {
        assert(page_entry <= max_sge);

        uint32_t prd_address = ldl_le_phys(&address_space_memory,
                                           sge_base + page_entry * 8 + 0);
        // uint32_t prd_control = ldl_le_phys(&address_space_memory,
        //                                     sge_base + page_entry * 8 + 4);

        hwaddr paddr = prd_address + offset_in_page;

        if (bytes_to_copy > len) {
            bytes_to_copy = len;
        }

        assert(paddr <= 0x04000000u && bytes_to_copy <= 0x04000000u-paddr);

        assert(d->physical_resolve);
        uint32_t physical = (uint32_t)paddr;
        unsigned remaining = bytes_to_copy;
        do {
            unsigned chunk = TARGET_PAGE_SIZE - (physical & (TARGET_PAGE_SIZE - 1));
            if (chunk > remaining) chunk = remaining;
            uint8_t *backing = d->physical_resolve(physical, chunk);
            if (DEBUG_DSP && !dir && sge_base == d->regs[NV_PAPU_EPSADDR] &&
                addr == 0xC00 && len == 754 * 4 && remaining == bytes_to_copy) {
                fprintf(stderr, "[DSPDMA] EP source SGE table=%08X entry=%u prd=%08X physical=%08X bytes=%u backing=%p first=%08X destination=%p\n",
                        (unsigned)sge_base, page_entry, prd_address, physical,
                        chunk, backing, ldl_le_p(backing), ptr);
                fflush(stderr);
            }
            if (dir) memcpy(backing, ptr, chunk);
            else memcpy(ptr, backing, chunk);
            physical += chunk;
            ptr += chunk;
            remaining -= chunk;
        } while (remaining);

        len -= bytes_to_copy;

        /* After the first iteration, we are page aligned */
        page_entry += 1;
        bytes_to_copy = TARGET_PAGE_SIZE;
        offset_in_page = 0;
    }
}

void mcpx_apu_read_voice_buffer(MCPXAPUState *d, uint32_t addr, void *dst, size_t len)
{
    /* Voice SGEs can refer to the same CPU-backed DMA pages as GP and EP. */
    scatter_gather_rw(d, d->regs[NV_PAPU_VPSGEADDR], UINT32_MAX, dst, addr, len, false);
}

static void gp_scratch_rw(void *opaque, uint8_t *ptr, uint32_t addr, size_t len,
                          bool dir)
{
    MCPXAPUState *d = opaque;
    // fprintf(stderr, "GP %s scratch 0x%x bytes (0x%x words) at %x (0x%x words)\n", dir ? "writing to" : "reading from", len, len/4, addr, addr/4);
    scatter_gather_rw(d, d->regs[NV_PAPU_GPSADDR], d->regs[NV_PAPU_GPSMAXSGE],
                      ptr, addr, len, dir);
}

static void ep_scratch_rw(void *opaque, uint8_t *ptr, uint32_t addr, size_t len,
                          bool dir)
{
    MCPXAPUState *d = opaque;
    // fprintf(stderr, "EP %s scratch 0x%x bytes (0x%x words) at %x (0x%x words)\n", dir ? "writing to" : "reading from", len, len/4, addr, addr/4);
    scatter_gather_rw(d, d->regs[NV_PAPU_EPSADDR], d->regs[NV_PAPU_EPSMAXSGE],
                      ptr, addr, len, dir);
}

static uint32_t circular_scatter_gather_rw(MCPXAPUState *d, hwaddr sge_base,
                                           unsigned int max_sge, uint8_t *ptr,
                                           uint32_t base, uint32_t end,
                                           uint32_t cur, size_t len, bool dir)
{
    while (len > 0) {
        unsigned int bytes_to_copy = end - cur;

        if (bytes_to_copy > len) {
            bytes_to_copy = len;
        }

        DPRINTF("circular scatter gather %s in range 0x%x - 0x%x at 0x%x of "
                "length 0x%x / 0x%lx bytes\n",
                dir ? "write" : "read", base, end, cur, bytes_to_copy, len);

        assert((cur >= base) && ((cur + bytes_to_copy) <= end));
        scatter_gather_rw(d, sge_base, max_sge, ptr, cur, bytes_to_copy, dir);

        ptr += bytes_to_copy;
        len -= bytes_to_copy;

        /* After the first iteration we might have to wrap */
        cur += bytes_to_copy;
        if (cur >= end) {
            assert(cur == end);
            cur = base;
        }
    }

    return cur;
}

static void gp_fifo_rw(void *opaque, uint8_t *ptr, unsigned int index,
                       size_t len, bool dir)
{
    MCPXAPUState *d = opaque;
    uint32_t base;
    uint32_t end;
    hwaddr cur_reg;
    if (dir) {
        assert(index < GP_OUTPUT_FIFO_COUNT);
        base = GET_MASK(d->regs[NV_PAPU_GPOFBASE0 + 0x10 * index],
                        NV_PAPU_GPOFBASE0_VALUE);
        end = GET_MASK(d->regs[NV_PAPU_GPOFEND0 + 0x10 * index],
                       NV_PAPU_GPOFEND0_VALUE);
        cur_reg = NV_PAPU_GPOFCUR0 + 0x10 * index;
    } else {
        assert(index < GP_INPUT_FIFO_COUNT);
        base = GET_MASK(d->regs[NV_PAPU_GPIFBASE0 + 0x10 * index],
                        NV_PAPU_GPOFBASE0_VALUE);
        end = GET_MASK(d->regs[NV_PAPU_GPIFEND0 + 0x10 * index],
                       NV_PAPU_GPOFEND0_VALUE);
        cur_reg = NV_PAPU_GPIFCUR0 + 0x10 * index;
    }

    const uint32_t cursor = d->regs[cur_reg];
    uint32_t cur = GET_MASK(cursor, NV_PAPU_GPOFCUR0_VALUE);

    // fprintf(stderr, "GP %s fifo #%d, base = %x, end = %x, cur = %x, len = %x\n",
    //     dir ? "writing to" : "reading from", index,
    //     base, end, cur, len);

    /* DSP hangs if current >= end; but forces current >= base */
    assert(cur < end);
    if (cur < base) {
        cur = base;
    }

    cur = circular_scatter_gather_rw(d,
        d->regs[NV_PAPU_GPFADDR], d->regs[NV_PAPU_GPFMAXSGE],
        ptr, base, end, cur, len, dir);

    /* The circular transfer returns a cursor within the masked bounds. */
    d->regs[cur_reg] = (cursor & ~NV_PAPU_GPOFCUR0_VALUE) | cur;
}

static void ep_sink_samples(MCPXAPUState *d, uint8_t *ptr, size_t len)
{
    if (d->monitor.point == MCPX_APU_DEBUG_MON_AC97) {
        return;
    } else if ((d->monitor.point == MCPX_APU_DEBUG_MON_EP) ||
        (d->monitor.point == MCPX_APU_DEBUG_MON_GP_OR_EP)) {
        assert(len == sizeof(d->monitor.frame_buf));
        memcpy(d->monitor.frame_buf, ptr, len);
    }

}

static void ep_fifo_rw(void *opaque, uint8_t *ptr, unsigned int index,
                       size_t len, bool dir)
{
    MCPXAPUState *d = opaque;
    uint32_t base;
    uint32_t end;
    hwaddr cur_reg;
    if (dir) {
        assert(index < EP_OUTPUT_FIFO_COUNT);
        base = GET_MASK(d->regs[NV_PAPU_EPOFBASE0 + 0x10 * index],
                        NV_PAPU_GPOFBASE0_VALUE);
        end = GET_MASK(d->regs[NV_PAPU_EPOFEND0 + 0x10 * index],
                       NV_PAPU_GPOFEND0_VALUE);
        cur_reg = NV_PAPU_EPOFCUR0 + 0x10 * index;
    } else {
        assert(index < EP_INPUT_FIFO_COUNT);
        base = GET_MASK(d->regs[NV_PAPU_EPIFBASE0 + 0x10 * index],
                        NV_PAPU_GPOFBASE0_VALUE);
        end = GET_MASK(d->regs[NV_PAPU_EPIFEND0 + 0x10 * index],
                       NV_PAPU_GPOFEND0_VALUE);
        cur_reg = NV_PAPU_EPIFCUR0 + 0x10 * index;
    }

    const uint32_t cursor = d->regs[cur_reg];
    uint32_t cur = GET_MASK(cursor, NV_PAPU_GPOFCUR0_VALUE);

    if (g_dbg.trace_enabled) {
        static unsigned trace_count;
        if (trace_count++ < 16) {
            fprintf(stderr, "[EPFIFO] %s index=%u base=%08X end=%08X cur=%08X bytes=%zu monitor=%d\n",
                    dir ? "write" : "read", index, base, end, cur, len,
                    (int)d->monitor.point);
            fflush(stderr);
        }
    }

    if (dir && index == 0) {
        /* Publish the original PCM without changing the guest DMA payload. */
        ep_sink_samples(d, ptr, len);
    }

    /* DSP hangs if current >= end; but forces current >= base */
    if (cur >= end) {
        cur = cur % (end - base);
    }
    if (cur < base) {
        cur = base;
    }

    cur = circular_scatter_gather_rw(d,
        d->regs[NV_PAPU_EPFADDR], d->regs[NV_PAPU_EPFMAXSGE],
        ptr, base, end, cur, len, dir);

    /* The circular transfer returns a cursor within the masked bounds. */
    d->regs[cur_reg] = (cursor & ~NV_PAPU_GPOFCUR0_VALUE) | cur;
}

static void proc_rst_write(DSPState *dsp, uint32_t oldval, uint32_t val)
{
    if (!(val & NV_PAPU_GPRST_GPRST) || !(val & NV_PAPU_GPRST_GPDSPRST)) {
        dsp_reset(dsp);
    } else if (
        (!(oldval & NV_PAPU_GPRST_GPRST) || !(oldval & NV_PAPU_GPRST_GPDSPRST))
        && ((val & NV_PAPU_GPRST_GPRST) && (val & NV_PAPU_GPRST_GPDSPRST))) {
        dsp_bootstrap(dsp);
    }
}

/* Global Processor - programmable DSP */
static uint64_t gp_read(void *opaque, hwaddr addr, unsigned int size)
{
    apu_dsp_execution_enter();
    MCPXAPUState *d = opaque;

    assert(size == 4);
    assert(addr % 4 == 0);

    uint64_t r = 0;
    if (addr >= NV_PAPU_GPXMEM && addr <= NV_PAPU_GPXMEM + 0x1000 * 4 - 1) {
        uint32_t xaddr = (addr - NV_PAPU_GPXMEM) / 4;
        r = dsp_read_memory(d->gp.dsp, 'X', xaddr);
        // fprintf(stderr, "read GP NV_PAPU_GPXMEM [%x] -> %x\n", xaddr, r);
        apu_dsp_execution_leave(); return r;
    }
    if (addr >= NV_PAPU_GPMIXBUF && addr <= NV_PAPU_GPMIXBUF + 0x400 * 4 - 1) {
        uint32_t xaddr = (addr - NV_PAPU_GPMIXBUF) / 4;
        r = dsp_read_memory(d->gp.dsp, 'X', GP_DSP_MIXBUF_BASE + xaddr);
        // fprintf(stderr, "read GP NV_PAPU_GPMIXBUF [%x] -> %x\n", xaddr, r);
        apu_dsp_execution_leave(); return r;
    }
    if (addr >= NV_PAPU_GPYMEM && addr <= NV_PAPU_GPYMEM + 0x800 * 4 - 1) {
        uint32_t yaddr = (addr - NV_PAPU_GPYMEM) / 4;
        r = dsp_read_memory(d->gp.dsp, 'Y', yaddr);
        // fprintf(stderr, "read GP NV_PAPU_GPYMEM [%x] -> %x\n", yaddr, r);
        apu_dsp_execution_leave(); return r;
    }
    if (addr >= NV_PAPU_GPPMEM && addr <= NV_PAPU_GPPMEM + 0x1000 * 4 - 1) {
        uint32_t paddr = (addr - NV_PAPU_GPPMEM) / 4;
        r = dsp_read_memory(d->gp.dsp, 'P', paddr);
        // fprintf(stderr, "read GP NV_PAPU_GPPMEM [%x] -> %x\n", paddr, r);
        apu_dsp_execution_leave(); return r;
    }

    switch (addr) {




    default:
        r = d->gp.regs[addr];
        break;
    }
    DPRINTF("mcpx apu GP: read [0x%" HWADDR_PRIx "] -> 0x%lx\n", addr, r);

    apu_dsp_execution_leave(); return r;
}

static void gp_write(void *opaque, hwaddr addr, uint64_t val, unsigned int size)
{
    apu_dsp_execution_enter();
    MCPXAPUState *d = opaque;

    qemu_mutex_lock(&d->lock);

    assert(size == 4);
    assert(addr % 4 == 0);

    DPRINTF("mcpx apu GP: [0x%" HWADDR_PRIx "] = 0x%lx\n", addr, val);

    if (addr >= NV_PAPU_GPXMEM && addr <= NV_PAPU_GPXMEM + 0x1000 * 4 - 1) {
        uint32_t xaddr = (addr - NV_PAPU_GPXMEM) / 4;
        // fprintf(stderr, "gp write xmem %x = %x\n", xaddr, val);
        dsp_write_memory(d->gp.dsp, 'X', xaddr, val);
        qemu_mutex_unlock(&d->lock); apu_dsp_execution_leave(); return;
    }
    if (addr >= NV_PAPU_GPMIXBUF && addr <= NV_PAPU_GPMIXBUF + 0x400 * 4 - 1) {
        uint32_t xaddr = (addr - NV_PAPU_GPMIXBUF) / 4;
        // fprintf(stderr, "gp write xmixbuf %x = %x\n", xaddr, val);
        dsp_write_memory(d->gp.dsp, 'X', GP_DSP_MIXBUF_BASE + xaddr, val);
        qemu_mutex_unlock(&d->lock); apu_dsp_execution_leave(); return;
    }
    if (addr >= NV_PAPU_GPYMEM && addr <= NV_PAPU_GPYMEM + 0x800 * 4 - 1) {
        uint32_t yaddr = (addr - NV_PAPU_GPYMEM) / 4;
        // fprintf(stderr, "gp write ymem %x = %x\n", yaddr, val);
        dsp_write_memory(d->gp.dsp, 'Y', yaddr, val);
        qemu_mutex_unlock(&d->lock); apu_dsp_execution_leave(); return;
    }
    if (addr >= NV_PAPU_GPPMEM && addr <= NV_PAPU_GPPMEM + 0x1000 * 4 - 1) {
        uint32_t paddr = (addr - NV_PAPU_GPPMEM) / 4;
        // fprintf(stderr, "gp write pmem %x = %x\n", paddr, val);
        dsp_write_memory(d->gp.dsp, 'P', paddr, val);
        qemu_mutex_unlock(&d->lock); apu_dsp_execution_leave(); return;
    }

    switch (addr) {




    case NV_PAPU_GPRST:
        proc_rst_write(d->gp.dsp, d->gp.regs[NV_PAPU_GPRST], val);
        d->gp.regs[NV_PAPU_GPRST] = val;
        break;
    default:
        d->gp.regs[addr] = val;
        break;
    }

    qemu_mutex_unlock(&d->lock);
    apu_dsp_execution_leave();
}

const MemoryRegionOps gp_ops = {
    .read = gp_read,
    .write = gp_write,
};

/* Encode Processor - encoding DSP */
static uint64_t ep_read(void *opaque, hwaddr addr, unsigned int size)
{
    apu_dsp_execution_enter();
    MCPXAPUState *d = opaque;

    assert(size == 4);
    assert(addr % 4 == 0);

    uint64_t r = 0;
    if (addr >= NV_PAPU_EPXMEM && addr <= NV_PAPU_EPXMEM + 0xC00 * 4 - 1) {
        uint32_t xaddr = (addr - NV_PAPU_EPXMEM) / 4;
        r = dsp_read_memory(d->ep.dsp, 'X', xaddr);
        // fprintf(stderr, "read EP  NV_PAPU_EPXMEM [%x] -> %x\n", xaddr, r);
        apu_dsp_execution_leave(); return r;
    }
    if (addr >= NV_PAPU_EPYMEM && addr <= NV_PAPU_EPYMEM + 0x100 * 4 - 1) {
        uint32_t yaddr = (addr - NV_PAPU_EPYMEM) / 4;
        r = dsp_read_memory(d->ep.dsp, 'Y', yaddr);
        // fprintf(stderr, "read EP  NV_PAPU_EPYMEM [%x] -> %x\n", yaddr, r);
        apu_dsp_execution_leave(); return r;
    }
    if (addr >= NV_PAPU_EPPMEM && addr <= NV_PAPU_EPPMEM + 0x1000 * 4 - 1) {
        uint32_t paddr = (addr - NV_PAPU_EPPMEM) / 4;
        r = dsp_read_memory(d->ep.dsp, 'P', paddr);
        // fprintf(stderr, "read EP  NV_PAPU_EPPMEM [%x] -> %x\n", paddr, r);
        apu_dsp_execution_leave(); return r;
    }

    switch (addr) {



    default:
        r = d->ep.regs[addr];
        break;
    }
    DPRINTF("mcpx apu EP: read [0x%" HWADDR_PRIx "] -> 0x%lx\n", addr, r);

    apu_dsp_execution_leave(); return r;
}

static void ep_write(void *opaque, hwaddr addr, uint64_t val, unsigned int size)
{
    apu_dsp_execution_enter();
    MCPXAPUState *d = opaque;

    qemu_mutex_lock(&d->lock);

    assert(size == 4);
    assert(addr % 4 == 0);

    DPRINTF("mcpx apu EP: [0x%" HWADDR_PRIx "] = 0x%lx\n", addr, val);

    if (addr >= NV_PAPU_EPXMEM && addr <= NV_PAPU_EPXMEM + 0xC00 * 4 - 1) {
        uint32_t xaddr = (addr - NV_PAPU_EPXMEM) / 4;
        dsp_write_memory(d->ep.dsp, 'X', xaddr, val);
        // fprintf(stderr, "ep write xmem %x = %x\n", xaddr, val);
        qemu_mutex_unlock(&d->lock); apu_dsp_execution_leave(); return;
    }
    if (addr >= NV_PAPU_EPYMEM && addr <= NV_PAPU_EPYMEM + 0x100 * 4 - 1) {
        uint32_t yaddr = (addr - NV_PAPU_EPYMEM) / 4;
        dsp_write_memory(d->ep.dsp, 'Y', yaddr, val);
        // fprintf(stderr, "ep write ymem %x = %x\n", yaddr, val);
        qemu_mutex_unlock(&d->lock); apu_dsp_execution_leave(); return;
    }
    if (addr >= NV_PAPU_EPPMEM && addr <= NV_PAPU_EPPMEM + 0x1000 * 4 - 1) {
        uint32_t paddr = (addr - NV_PAPU_EPPMEM) / 4;
        // fprintf(stderr, "ep write pmem %x = %x\n", paddr, val);
        dsp_write_memory(d->ep.dsp, 'P', paddr, val);
        qemu_mutex_unlock(&d->lock); apu_dsp_execution_leave(); return;
    }

    switch (addr) {



    case NV_PAPU_EPRST:
        proc_rst_write(d->ep.dsp, d->ep.regs[NV_PAPU_EPRST], val);
        d->ep.regs[NV_PAPU_EPRST] = val;
        d->ep_frame_div = 0; /* FIXME: Still unsure about frame sync */
        break;
    default:
        d->ep.regs[addr] = val;
        break;
    }

    qemu_mutex_unlock(&d->lock);
    apu_dsp_execution_leave();
}

const MemoryRegionOps ep_ops = {
    .read = ep_read,
    .write = ep_write,
};

/* The caller owns DSP execution throughout. Only hardware callbacks need
 * the device mutex while the DSP is running. */
static void run_dsp_frame(MCPXAPUState *d, DSPState *dsp, bool realtime)
{
    dsp_start_frame(dsp);
    dsp_set_halt_requested(dsp, false);
    dsp_set_cycle_count(dsp, 0);

    qemu_mutex_unlock(&d->lock);
    do {
        dsp_run(dsp, 1000);
    } while (!dsp_get_halt_requested(dsp) && realtime);
    qemu_mutex_lock(&d->lock);
}

void mcpx_apu_dsp_frame(MCPXAPUState *d, float mixbins[NUM_MIXBINS][NUM_SAMPLES_PER_FRAME])
{
    /* The DSP execution lock owns MIXBUF. Let VP methods use the device mutex
     * while this frame converts its private mix bins. */
    _Static_assert(NUM_MIXBINS * NUM_SAMPLES_PER_FRAME == DSP_MIXBUFFER_SIZE,
                   "VP mixbins must cover GP MIXBUF");
    uint32_t *const mixbuffer = dsp_jit_gp_mixbuffer(d->gp.dsp);
    uint32_t *output = mixbuffer;
    for (int mixbin = 0; mixbin < NUM_MIXBINS; mixbin++) {
#if defined(_MSC_VER) && defined(_M_X64)
        _Static_assert(NUM_SAMPLES_PER_FRAME % 4 == 0, "GP mixbin uses complete sample groups");
        for (int sample = 0; sample < NUM_SAMPLES_PER_FRAME; sample += 4) {
            float_quad_to_24b(output, &mixbins[mixbin][sample]);
            output += 4;
        }
#else
        for (int sample = 0; sample < NUM_SAMPLES_PER_FRAME; sample++) {
            *output++ = float_to_24b(mixbins[mixbin][sample]);
        }
#endif
    }

    qemu_mutex_lock(&d->lock);
    bool ep_enabled = (d->ep.regs[NV_PAPU_EPRST] & NV_PAPU_GPRST_GPRST) &&
                      (d->ep.regs[NV_PAPU_EPRST] & NV_PAPU_GPRST_GPDSPRST);

    /* Run GP */
    if ((d->gp.regs[NV_PAPU_GPRST] & NV_PAPU_GPRST_GPRST) &&
        (d->gp.regs[NV_PAPU_GPRST] & NV_PAPU_GPRST_GPDSPRST)) {
        run_dsp_frame(d, d->gp.dsp, d->gp.realtime);
        g_dbg.gp.cycles = dsp_get_cycle_count(d->gp.dsp);

        if ((d->monitor.point == MCPX_APU_DEBUG_MON_GP) ||
            (d->monitor.point == MCPX_APU_DEBUG_MON_GP_OR_EP && !ep_enabled)) {
            int off = (d->ep_frame_div % 8) * NUM_SAMPLES_PER_FRAME;
            for (int i = 0; i < NUM_SAMPLES_PER_FRAME; i++) {
                /* GP execution has updated the same 24-bit MIXBUF backing. */
                d->monitor.frame_buf[off + i][0] = (mixbuffer[i] & 0x00FFFFFFu) >> 8;
                d->monitor.frame_buf[off + i][1] = (mixbuffer[0x20 + i] & 0x00FFFFFFu) >> 8;
            }
        }
    }

    /* Run EP */
    if (ep_enabled) {
        if (d->ep_frame_div % 8 == 0) {
            run_dsp_frame(d, d->ep.dsp, d->ep.realtime);
            g_dbg.ep.cycles = dsp_get_cycle_count(d->ep.dsp);
        }
    }
}

void mcpx_apu_dsp_init(MCPXAPUState *d)
{
    d->gp.dsp = dsp_init(d, gp_scratch_rw, gp_fifo_rw, true);
    dsp_set_halt_requested(d->gp.dsp, false);
    dsp_set_cycle_count(d->gp.dsp, 0);

    d->ep.dsp = dsp_init(d, ep_scratch_rw, ep_fifo_rw, false);
    dsp_set_halt_requested(d->ep.dsp, false);
    dsp_set_cycle_count(d->ep.dsp, 0);

    /* Until DSP is more performant, a switch to decide whether or not we should
     * use the full audio pipeline or not.
     */
    mcpx_apu_update_dsp_preference(d);
}
