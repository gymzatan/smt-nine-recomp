static HwColor *depth_rebuild_color(uint32_t offset,uint32_t value) {
    method(NV097_SET_SURFACE_CLIP_VERTICAL,8u<<16);
    method(NV097_SET_SURFACE_FORMAT,0x28);
    method(NV097_SET_SURFACE_COLOR_OFFSET,offset);
    HwColor *color=hw_color(0);
    unsigned scale=d3d8_RenderScale();size_t count=(size_t)8*8*scale*scale;
    uint32_t *pixels=malloc(count*4);assert(pixels);
    for(size_t i=0;i<count;i++)pixels[i]=value;
    alias_dirty(color,(RECT){0,0,8,8});alias_write_render(color,pixels);free(pixels);
    return color;
}
static void verify_depth_rebuild_publication(void) {
    seed();method(NV097_SET_BEGIN_END,0);nv2a_pb_checkpoint_publish();
    struct PGRAPHState *pg=&nv2a_get_state()->pgraph;
    unsigned scale=d3d8_RenderScale();assert(scale==1 || scale==2);
    for(unsigned kind=0;kind<5;kind++) {
        nv2a_pb_checkpoint_publish();
        uint32_t offset=0x200000+kind*0x20000,far_offset=0x800000+kind*0x20000;
        unsigned old_height=kind==4?129:8,new_height=kind==3?129:8;
        const uint32_t old_value=0x6543215a,far_value=0xff225577,near_value=0xffa17329;
        HwColor *unrelated=depth_rebuild_color(far_offset,far_value),*neighbour=NULL;
        if(kind==1 || kind==3 || kind==4)
            neighbour=depth_rebuild_color(offset+(kind==1?0x800:0x1800),near_value);
        method(NV097_SET_SURFACE_COLOR_OFFSET,0x20000);
        method(NV097_SET_SURFACE_FORMAT,0x28);method(NV097_SET_SURFACE_PITCH,32u|(32u<<16));
        method(NV097_SET_SURFACE_CLIP_VERTICAL,old_height<<16);
        method(NV097_SET_SURFACE_ZETA_OFFSET,offset);
        pg->regs[NV_PGRAPH_CLEARRECTX]=7u<<16;pg->regs[NV_PGRAPH_CLEARRECTY]=(old_height-1)<<16;
        method(NV097_SET_ZSTENCIL_CLEAR_VALUE,old_value);method(NV097_CLEAR_SURFACE,3);
        HwDepth *depth=hw_depth(),*near_depth=NULL;assert(depth->dirty && depth->height==old_height);
        if(kind==2) {
            method(NV097_SET_SURFACE_ZETA_OFFSET,offset+0x800);
            method(NV097_SET_ZSTENCIL_CLEAR_VALUE,0x123456ab);method(NV097_CLEAR_SURFACE,3);
            near_depth=hw_depth();assert(near_depth!=depth && near_depth->dirty);
            method(NV097_SET_SURFACE_ZETA_OFFSET,offset);assert(hw_depth()==depth);
        }
        /* Re-establish real unrelated GPU pixels after initial surface creation. */
        uint32_t *far_pixels=malloc((size_t)64*scale*scale*4);assert(far_pixels);
        for(size_t i=0;i<(size_t)64*scale*scale;i++)far_pixels[i]=far_value;
        alias_dirty(unrelated,(RECT){0,0,8,8});alias_write_render(unrelated,far_pixels);free(far_pixels);
        if(neighbour) {
            uint32_t *pixels=malloc((size_t)64*scale*scale*4);assert(pixels);
            for(size_t i=0;i<(size_t)64*scale*scale;i++)pixels[i]=near_value;
            alias_dirty(neighbour,(RECT){0,0,8,8});alias_write_render(neighbour,pixels);free(pixels);
        }
        size_t old_bytes=(size_t)32*old_height,new_bytes=(size_t)32*new_height;
        size_t extent=old_bytes>new_bytes?old_bytes:new_bytes;
        uint8_t expected[8192];assert(extent<=sizeof expected);
        memcpy(expected,depth->memory->host_view+depth->memory_offset,extent);
        for(unsigned y=0;y<old_height;y++)for(unsigned x=0;x<8;x++)
            memcpy(expected+y*32+x*4,&old_value,4);
        assert(!hw_depth_has_private_pages(depth,depth->memory,depth->memory_offset+4,new_bytes));
        assert(hw_depth_has_private_pages(depth,depth->memory,depth->memory_offset,new_bytes)==(kind==0));
        uint32_t *out=(uint32_t *)(xbox_GetMemoryOffset()+0x80090000u);
        hw_defer_output((uint8_t *)out,0x11223344);hw_defer_output((uint8_t *)out,0x778899aa);
        assert(nv2a_pb_completion_count()==2);
        uint64_t color_reads=s_gpu.hardware_color_readbacks;
        unsigned depth_reads=depth_transfer_test_reads;
        method(NV097_SET_SURFACE_CLIP_VERTICAL,new_height<<16);
        method(NV097_SET_SURFACE_FORMAT,0x18);assert(hw_depth()==depth);
        assert(depth->height==new_height && depth->format==1 && depth->pitch==32);
        assert(!nv2a_pb_completion_count() && *out==0x778899aa);
        assert(!memcmp(depth->memory->host_view+depth->memory_offset,expected,extent));
        if(!kind) {
            assert(unrelated->dirty && s_gpu.hardware_color_readbacks==color_reads);
            assert(depth_transfer_test_reads==depth_reads+1);
            MEMORY_BASIC_INFORMATION page;
            assert(VirtualQuery((void *)(xbox_GetMemoryOffset()+unrelated->address),&page,sizeof page));
            assert((page.Protect&0xff)==PAGE_NOACCESS);
        } else {
            assert(!unrelated->dirty && (!neighbour || !neighbour->dirty) && (!near_depth || !near_depth->dirty));
            assert(s_gpu.hardware_color_readbacks>color_reads);
        }
        /* Compare every scaled native depth/stencil tuple against the original RAM reinterpretation. */
        size_t pixels=(size_t)8*new_height*scale*scale;
        uint32_t *image=malloc(pixels*8);assert(image && hw_depth_transfer(depth,image,0,1));
        for(unsigned y=0;y<new_height*scale;y++)for(unsigned x=0;x<8*scale;x++) {
            uint16_t raw;memcpy(&raw,expected+(y/scale)*32+(x/scale)*2,2);
            size_t at=((size_t)y*8*scale+x)*2;float z;memcpy(&z,image+at,4);
            assert(fabsf(z-(float)raw/65536.0f)<1e-7f && !(image[at+1]&255));
        }
        free(image);
        /* A normal guest read still publishes the deferred unrelated full image. */
        for(unsigned y=0;y<8;y++)for(unsigned x=0;x<8;x++)
            assert(BRIDGE_MEM32(unrelated->address+y*unrelated->pitch+x*4)==far_value);
        assert(!unrelated->dirty);
        if(neighbour)for(unsigned y=0;y<8;y++)for(unsigned x=0;x<8;x++)
            assert(BRIDGE_MEM32(neighbour->address+y*neighbour->pitch+x*4)==near_value);
        if(near_depth)assert(BRIDGE_MEM32(near_depth->address)==0x123456ab);
        FILE *checkpoint=tmpfile();assert(checkpoint && nv2a_gpu_save_checkpoint(checkpoint));
        rewind(checkpoint);assert(nv2a_gpu_load_checkpoint(checkpoint));fclose(checkpoint);
        depth=hw_depth();assert(depth->height==new_height && depth->format==1);
        for(unsigned y=0;y<new_height;y++)for(unsigned x=0;x<8;x++) {
            uint16_t raw;memcpy(&raw,expected+y*32+x*2,2);assert(depth_raw_for_test(depth,x,y)==raw);
        }
    }
    fprintf(stderr,"[DEPTH REBUILD] private reinterpret, ordered outputs, color/depth shared pages, old/new extent guards, full native tuples, guest reads and checkpoint passed\n");
}

static void verify_color_creation_publication(void)
{
    seed();
    method(NV097_SET_BEGIN_END,0);
    nv2a_pb_checkpoint_publish();
    struct PGRAPHState *pg=&nv2a_get_state()->pgraph;
    const uint32_t far_pixel=0xff225577,near_pixel=0xff131a59,depth_pixel=0x6543215a;
    for(unsigned kind=0;kind<4;kind++) {
        nv2a_pb_checkpoint_publish();
        const uint32_t base=0x100000+kind*0x40000;
        const uint32_t old_color_offset=base+0x1000,old_depth_offset=base+0x2000;
        const uint32_t new_offset=kind==1?old_color_offset+0x800:
                                  kind==2?old_depth_offset+0x800:base+0x3000;
        method(NV097_SET_SURFACE_PITCH,32u|(32u<<16));
        HwColor *old_color=depth_rebuild_color(old_color_offset,far_pixel);
        method(NV097_SET_SURFACE_ZETA_OFFSET,old_depth_offset);
        pg->regs[NV_PGRAPH_CLEARRECTX]=7u<<16;
        pg->regs[NV_PGRAPH_CLEARRECTY]=7u<<16;
        method(NV097_SET_ZSTENCIL_CLEAR_VALUE,depth_pixel);
        method(NV097_CLEAR_SURFACE,3);
        HwDepth *old_depth=hw_depth();
        assert(old_depth->dirty && old_depth->pitch==32 && old_depth->width==8 && old_depth->height==8);
        /* The original resource creation may have published the previous color. */
        assert(depth_rebuild_color(old_color_offset,far_pixel)==old_color);
        assert(old_color->dirty && old_depth->dirty && old_color->memory==old_depth->memory);
        uint32_t *output=(uint32_t *)(xbox_GetMemoryOffset()+0x80090000u);
        if(kind==3) {
            hw_defer_output((uint8_t *)output,0x778899aa);
            assert(nv2a_pb_completion_count()==1);
        }
        const uint64_t color_reads=s_gpu.hardware_color_readbacks;
        const unsigned depth_reads=depth_transfer_test_reads;
        method(NV097_SET_SURFACE_COLOR_OFFSET,new_offset);
        HwColor *new_color=hw_color(0);
        assert(new_color!=old_color && new_color->address==0x80000000u+new_offset);
        if(kind==0) {
            assert(old_color->dirty && old_depth->dirty);
            assert(s_gpu.hardware_color_readbacks==color_reads && depth_transfer_test_reads==depth_reads);
            MEMORY_BASIC_INFORMATION view;
            assert(VirtualQuery((void *)(xbox_GetMemoryOffset()+old_color->address),&view,sizeof view));
            assert((view.Protect&0xff)==PAGE_NOACCESS);
            assert(VirtualQuery((void *)(xbox_GetMemoryOffset()+old_depth->address),&view,sizeof view));
            assert((view.Protect&0xff)==PAGE_NOACCESS);
        } else {
            assert(!old_color->dirty && !old_depth->dirty);
            assert(s_gpu.hardware_color_readbacks==color_reads+1);
            if(d3d8_IsNativeVulkan())assert(depth_transfer_test_reads==depth_reads+1);
        }
        if(kind==3)assert(!nv2a_pb_completion_count() && *output==0x778899aa);
        assert(depth_rebuild_color(new_offset,near_pixel)==new_color);
        for(unsigned y=0;y<8;y++)for(unsigned x=0;x<8;x++) {
            assert(BRIDGE_MEM32(old_color->address+y*old_color->pitch+x*4)==far_pixel);
            assert(BRIDGE_MEM32(old_depth->address+y*old_depth->pitch+x*4)==depth_pixel);
            assert(BRIDGE_MEM32(new_color->address+y*new_color->pitch+x*4)==near_pixel);
        }
    }
    fprintf(stderr,"[COLOR CREATION] disjoint readbacks skipped; color and depth page overlaps and pending output preserved\n");
}

static void verify_depth_full_clear_upload(void) {
    seed();method(NV097_SET_BEGIN_END,0);nv2a_pb_checkpoint_publish();
    struct PGRAPHState *pg=&nv2a_get_state()->pgraph;
    unsigned scale=d3d8_RenderScale();assert(scale>=1 && scale<=3);
    unsigned skipped=0,preserved=0;
    for(unsigned kind=0;kind<7;kind++) {
        nv2a_pb_checkpoint_publish();
        uint32_t offset=0xa00000+kind*0x20000;
        unsigned old_width=kind==6?16:8,old_height=(kind==4 || kind==6)?16:8;
        unsigned retained_height=kind==4?16:8,pitch=80;
        uint32_t initial=0x11223344,old_clear=0x6543215a,new_clear=0x2468ac7b;
        uint8_t expected[1280];size_t bytes=(size_t)pitch*old_height;
        memset(expected,0xa5,bytes);
        for(unsigned y=0;y<old_height;y++)for(unsigned x=0;x<old_width;x++)memcpy(expected+y*pitch+x*4,&initial,4);
        uint8_t *guest=(uint8_t *)(xbox_GetMemoryOffset()+0x80000000u+offset);
        int held=nv2a_pb_host_write_begin(guest,bytes);memcpy(guest,expected,bytes);nv2a_pb_host_write_end(held);
        method(NV097_SET_SURFACE_FORMAT,0x128);method(NV097_SET_SURFACE_PITCH,(old_width*4)|(pitch<<16));
        method(NV097_SET_SURFACE_CLIP_HORIZONTAL,old_width<<16);method(NV097_SET_SURFACE_CLIP_VERTICAL,old_height<<16);
        method(NV097_SET_SURFACE_COLOR_OFFSET,0x20000);method(NV097_SET_SURFACE_ZETA_OFFSET,offset);
        pg->regs[NV_PGRAPH_CLEARRECTX]=(old_width-1)<<16;pg->regs[NV_PGRAPH_CLEARRECTY]=(old_height-1)<<16;
        HwColor *alias=NULL;
        if(kind==4 || kind==6) {
            method(NV097_SET_ZSTENCIL_CLEAR_VALUE,old_clear);method(NV097_CLEAR_SURFACE,3);
            for(unsigned y=0;y<old_height;y++)for(unsigned x=0;x<old_width;x++)memcpy(expected+y*pitch+x*4,&old_clear,4);
            if(kind==4) {
                nv2a_pb_checkpoint_publish();BRIDGE_MEM32(0x80000000u+offset+12*pitch+2*4)=0x13579bad;
                uint32_t changed=0x13579bad;memcpy(expected+12*pitch+2*4,&changed,4);
            }
        }
        if(kind==5) {
            alias=depth_rebuild_color(offset,0xff225577);
            for(unsigned at=0;at<256;at+=4){uint32_t color=0xff225577;memcpy(expected+at,&color,4);}
            method(NV097_SET_SURFACE_COLOR_OFFSET,0x20000);
        }
        method(NV097_SET_SURFACE_FORMAT,0x128);method(NV097_SET_SURFACE_PITCH,32u|(pitch<<16));
        method(NV097_SET_SURFACE_CLIP_HORIZONTAL,8u<<16);method(NV097_SET_SURFACE_CLIP_VERTICAL,8u<<16);
        pg->regs[NV_PGRAPH_CLEARRECTX]=7u<<16;pg->regs[NV_PGRAPH_CLEARRECTY]=7u<<16;
        if(kind==3){pg->regs[NV_PGRAPH_CLEARRECTX]=(5u<<16)|2;pg->regs[NV_PGRAPH_CLEARRECTY]=(6u<<16)|1;}
        unsigned mask=kind==1?1:kind==2?2:3;
        unsigned uploads=depth_transfer_test_uploads,reads=depth_transfer_test_reads,stencils=depth_stencil_test_uploads;
        size_t region_bytes=depth_region_test_bytes;
        method(NV097_SET_ZSTENCIL_CLEAR_VALUE,new_clear);method(NV097_CLEAR_SURFACE,mask);
        HwDepth *depth=hw_depth();assert(depth->width==8 && depth->height==retained_height && depth->pitch==pitch && depth->dirty);
        unsigned expected_uploads=(kind==0 || kind==5 || kind==6)?0:1;
        unsigned stencil_upload=kind==1 && d3d8_IsNativeVulkan();
        assert(depth_transfer_test_uploads==uploads+expected_uploads-stencil_upload);
        assert(depth_stencil_test_uploads==stencils+stencil_upload);
        if(expected_uploads)++preserved;else ++skipped;
        if(kind==6) {
            assert(depth_transfer_test_reads==reads+1);
            assert(depth_region_test_bytes-region_bytes==(d3d8_IsNativeVulkan()?(16*16-8*8)*5*scale*scale:0));
        }
        if(alias)assert(!alias->dirty);
        for(unsigned y=0;y<8;y++)for(unsigned x=0;x<8;x++) {
            int inside=kind!=3 || (x>=2 && x<=5 && y>=1 && y<=6);
            if(inside) {
                uint32_t value;memcpy(&value,expected+y*pitch+x*4,4);
                if(mask&1)value=(new_clear&0xffffff00u)|(value&255);
                if(mask&2)value=(value&0xffffff00u)|(new_clear&255);
                memcpy(expected+y*pitch+x*4,&value,4);
            }
        }
        size_t count=(size_t)8*retained_height*scale*scale;
        uint32_t *image=malloc(count*8);assert(image && hw_depth_transfer(depth,image,0,1));
        for(unsigned y=0;y<retained_height*scale;y++)for(unsigned x=0;x<8*scale;x++) {
            uint32_t raw;memcpy(&raw,expected+(y/scale)*pitch+(x/scale)*4,4);
            size_t at=((size_t)y*8*scale+x)*2;float z;memcpy(&z,image+at,4);
            assert(fabsf(z-(float)(raw>>8)/16777216.0f)<1e-7f && (image[at+1]&255)==(raw&255));
        }
        free(image);
        /* The original dirty-page fault publishes pixels without changing padding or old tails. */
        volatile uint8_t first=*guest;(void)first;MemoryBarrier();assert(!memcmp(guest,expected,bytes));
        FILE *snapshot=tmpfile();assert(snapshot && nv2a_gpu_save_checkpoint(snapshot));rewind(snapshot);
        assert(nv2a_gpu_load_checkpoint(snapshot));fclose(snapshot);depth=hw_depth();assert(depth->width==8 && depth->height==retained_height);
        for(unsigned y=0;y<retained_height;y++)for(unsigned x=0;x<8;x++) {
            uint32_t raw;memcpy(&raw,expected+y*pitch+x*4,4);assert(depth_raw_for_test(depth,x,y)==raw);
        }
        assert(!memcmp(guest,expected,bytes));
    }
    if(d3d8_IsNativeVulkan())for(unsigned padded=0;padded<2;padded++) {
        nv2a_pb_checkpoint_publish();
        const unsigned width=640,height=480,pitch=2560+padded*64;
        const uint32_t offset=0x1200000+padded*0x200000;
        size_t bytes=(size_t)pitch*height;
        uint8_t *expected=malloc(bytes);assert(expected);memset(expected,0xa5,bytes);
        for(unsigned y=0;y<height;y++)for(unsigned x=0;x<width;x++) {
            uint32_t raw=((x*7919u+y*31u)&0xffffffu)<<8|((x*37u+y*59u)^0xa5u)&255u;
            memcpy(expected+(size_t)y*pitch+x*4,&raw,4);
        }
        uint8_t *guest=(uint8_t *)(xbox_GetMemoryOffset()+0x80000000u+offset);
        int held=nv2a_pb_host_write_begin(guest,bytes);memcpy(guest,expected,bytes);nv2a_pb_host_write_end(held);
        method(NV097_SET_SURFACE_FORMAT,0x128);method(NV097_SET_SURFACE_PITCH,2560u|(pitch<<16));
        method(NV097_SET_SURFACE_CLIP_HORIZONTAL,width<<16);method(NV097_SET_SURFACE_CLIP_VERTICAL,height<<16);
        method(NV097_SET_SURFACE_COLOR_OFFSET,0x20000);method(NV097_SET_SURFACE_ZETA_OFFSET,offset);
        pg->regs[NV_PGRAPH_CLEARRECTX]=(width-1)<<16;pg->regs[NV_PGRAPH_CLEARRECTY]=(height-1)<<16;
        unsigned uploads=depth_transfer_test_uploads,stencils=depth_stencil_test_uploads;
        method(NV097_SET_ZSTENCIL_CLEAR_VALUE,0x2468ac7b);method(NV097_CLEAR_SURFACE,1);
        HwDepth *depth=hw_depth();assert(depth->dirty && !depth->upload_needed);
        assert(depth_transfer_test_uploads==uploads && depth_stencil_test_uploads==stencils+1);
        size_t count=(size_t)width*height*scale*scale;
        uint32_t *image=malloc(count*8);assert(image && hw_depth_transfer(depth,image,0,1));
        for(unsigned y=0;y<height*scale;y++)for(unsigned x=0;x<width*scale;x++) {
            size_t at=((size_t)y*width*scale+x)*2;float z;memcpy(&z,image+at,4);
            assert(z==(float)0x2468ac/16777216.0f);
            assert((image[at+1]&255)==expected[(size_t)(y/scale)*pitch+(x/scale)*4]);
        }
        free(image);
        for(unsigned y=0;y<height;y++)for(unsigned x=0;x<width;x++) {
            uint32_t raw=0x2468ac00u|expected[(size_t)y*pitch+x*4];memcpy(expected+(size_t)y*pitch+x*4,&raw,4);
        }
        volatile uint8_t first=*guest;(void)first;MemoryBarrier();assert(!memcmp(guest,expected,bytes));
        FILE *snapshot=tmpfile();assert(snapshot && nv2a_gpu_save_checkpoint(snapshot));rewind(snapshot);
        assert(nv2a_gpu_load_checkpoint(snapshot));fclose(snapshot);depth=hw_depth();
        assert(depth_raw_for_test(depth,639,479)==(0x2468ac00u|expected[479u*pitch+639u*4]));
        assert(!memcmp(guest,expected,bytes));
        method(NV097_SET_ZSTENCIL_CLEAR_VALUE,0x65432100);method(NV097_CLEAR_SURFACE,1);
        for(unsigned y=0;y<height;y++)for(unsigned x=0;x<width;x++) {
            uint32_t raw=0x65432100u|expected[(size_t)y*pitch+x*4];memcpy(expected+(size_t)y*pitch+x*4,&raw,4);
        }
        method(NV097_SET_SURFACE_PITCH,1024u|(pitch<<16));
        method(NV097_SET_SURFACE_CLIP_HORIZONTAL,256u<<16);method(NV097_SET_SURFACE_CLIP_VERTICAL,256u<<16);
        pg->regs[NV_PGRAPH_CLEARRECTX]=255u<<16;pg->regs[NV_PGRAPH_CLEARRECTY]=255u<<16;
        unsigned reads=depth_transfer_test_reads;uploads=depth_transfer_test_uploads;stencils=depth_stencil_test_uploads;
        size_t region_bytes=depth_region_test_bytes;
        method(NV097_SET_ZSTENCIL_CLEAR_VALUE,0x12345600);method(NV097_CLEAR_SURFACE,1);
        depth=hw_depth();assert(depth->width==256 && depth->height==256);
        assert(depth_transfer_test_reads==reads+1 && depth_transfer_test_uploads==uploads && depth_stencil_test_uploads==stencils+1);
        assert(depth_region_test_bytes-region_bytes==((size_t)width*height*5-256u*256u*4)*scale*scale);
        MEMORY_BASIC_INFORMATION guard;
        assert(VirtualQuery(guest,&guard,sizeof guard) && guard.Protect==PAGE_NOACCESS);
        assert(VirtualQuery(guest+400u*pitch,&guard,sizeof guard) && guard.Protect==PAGE_READWRITE);
        assert(!memcmp(guest+400u*pitch,expected+400u*pitch,pitch));
        for(unsigned y=0;y<256;y++)for(unsigned x=0;x<256;x++) {
            uint32_t raw=0x12345600u|expected[(size_t)y*pitch+x*4];memcpy(expected+(size_t)y*pitch+x*4,&raw,4);
        }
        first=*guest;MemoryBarrier();assert(!memcmp(guest,expected,bytes));
        /* Make the small image dirty again, then perform the battle's grow:
         * only the old stencil contributes to the new full Z clear. */
        method(NV097_CLEAR_SURFACE,1);
        method(NV097_SET_SURFACE_PITCH,2560u|(pitch<<16));
        method(NV097_SET_SURFACE_CLIP_HORIZONTAL,width<<16);method(NV097_SET_SURFACE_CLIP_VERTICAL,height<<16);
        pg->regs[NV_PGRAPH_CLEARRECTX]=(width-1)<<16;pg->regs[NV_PGRAPH_CLEARRECTY]=(height-1)<<16;
        reads=depth_transfer_test_reads;region_bytes=depth_region_test_bytes;
        method(NV097_SET_ZSTENCIL_CLEAR_VALUE,0x38526500);method(NV097_CLEAR_SURFACE,1);
        depth=hw_depth();assert(depth->width==width && depth->height==height);
        assert(depth_transfer_test_reads==reads+1 && depth_region_test_bytes-region_bytes==256u*256u*scale*scale);
        for(unsigned y=0;y<height;y++)for(unsigned x=0;x<width;x++) {
            uint8_t *at=expected+(size_t)y*pitch+x*4;
            uint32_t raw=0x38526500u|at[0];memcpy(at,&raw,4);
        }
        first=*guest;MemoryBarrier();assert(!memcmp(guest,expected,bytes));
        const uint32_t small_clear=0x3579bd2a,large_clear=0x38526500;
        NvkImage *retained=depth->native;
        reads=depth_transfer_test_reads;stencils=depth_stencil_test_uploads;
        for(unsigned pass=0;pass<3;++pass) {
            method(NV097_SET_ZSTENCIL_CLEAR_VALUE,large_clear);method(NV097_CLEAR_SURFACE,1);
            method(NV097_SET_SURFACE_PITCH,1024u|(pitch<<16));
            method(NV097_SET_SURFACE_CLIP_HORIZONTAL,256u<<16);method(NV097_SET_SURFACE_CLIP_VERTICAL,256u<<16);
            pg->regs[NV_PGRAPH_CLEARRECTX]=255u<<16;pg->regs[NV_PGRAPH_CLEARRECTY]=255u<<16;
            method(NV097_SET_ZSTENCIL_CLEAR_VALUE,small_clear);method(NV097_CLEAR_SURFACE,3);
            assert(depth->native==retained && depth->clear_view_width==256 && depth->clear_view_height==256);
            for(unsigned clear=0;clear<5;++clear)method(NV097_CLEAR_SURFACE,3);
            method(NV097_SET_SURFACE_PITCH,2560u|(pitch<<16));
            method(NV097_SET_SURFACE_CLIP_HORIZONTAL,width<<16);method(NV097_SET_SURFACE_CLIP_VERTICAL,height<<16);
            pg->regs[NV_PGRAPH_CLEARRECTX]=(width-1)<<16;pg->regs[NV_PGRAPH_CLEARRECTY]=(height-1)<<16;
            method(NV097_SET_ZSTENCIL_CLEAR_VALUE,large_clear);method(NV097_CLEAR_SURFACE,1);
            assert(depth->native==retained && !depth->clear_view_width && depth->dirty);
        }
        assert(depth_transfer_test_reads==reads && depth_stencil_test_uploads==stencils);
        for(unsigned y=0;y<256;++y)for(unsigned x=0;x<256;++x)expected[(size_t)y*pitch+x*4]=(uint8_t)small_clear;
        image=malloc(count*8);assert(image && hw_depth_transfer(depth,image,0,1));
        for(unsigned y=0;y<height*scale;++y)for(unsigned x=0;x<width*scale;++x) {
            size_t at=((size_t)y*width*scale+x)*2;float z;memcpy(&z,image+at,4);
            assert(z==(float)(large_clear>>8)/16777216.0f);
            assert((image[at+1]&255)==expected[(size_t)(y/scale)*pitch+(x/scale)*4]);
        }
        free(image);

        method(NV097_SET_SURFACE_PITCH,1024u|(pitch<<16));
        method(NV097_SET_SURFACE_CLIP_HORIZONTAL,256u<<16);method(NV097_SET_SURFACE_CLIP_VERTICAL,256u<<16);
        pg->regs[NV_PGRAPH_CLEARRECTX]=255u<<16;pg->regs[NV_PGRAPH_CLEARRECTY]=255u<<16;
        reads=depth_transfer_test_reads;region_bytes=depth_region_test_bytes;
        method(NV097_SET_ZSTENCIL_CLEAR_VALUE,small_clear);method(NV097_CLEAR_SURFACE,3);
        assert(depth_transfer_test_reads==reads && depth_region_test_bytes==region_bytes);
        assert(depth->clear_view_width==256);
        for(unsigned y=0;y<256;y++)for(unsigned x=0;x<256;x++)
            memcpy(expected+(size_t)y*pitch+x*4,&small_clear,4);
        assert(VirtualQuery(guest+400u*pitch,&guard,sizeof guard) && guard.Protect==PAGE_NOACCESS);
        if(padded) {
            snapshot=tmpfile();assert(snapshot && nv2a_gpu_save_checkpoint(snapshot));rewind(snapshot);
            assert(nv2a_gpu_load_checkpoint(snapshot));fclose(snapshot);
            depth=hw_depth();assert(depth->width==256 && depth->height==256 && !depth->clear_view_width);
            assert(depth_raw_for_test(depth,255,255)==small_clear);
        } else {
            first=*((volatile uint8_t *)guest+400u*pitch);
        }
        MemoryBarrier();assert(!memcmp(guest,expected,bytes));
        assert(!depth->dirty);
        depth_guard_watch=(uintptr_t)xbox_SharedMemoryViewAddress(&depth->memory->views.cpu_views[0],depth->memory_offset);
        depth_guard_test_calls=0;
        method(NV097_CLEAR_SURFACE,3);
        depth=hw_depth();assert((depth->clear_aspects&HW_STENCIL_WRITE) && depth->clear_stencil==0x2a);
        assert(depth->dirty && depth_guard_test_calls);
        unsigned clears=depth_clear_test_calls;
        depth_guard_test_calls=0;
        for(unsigned i=0;i<5;i++)method(NV097_CLEAR_SURFACE,3);
        assert(depth_clear_test_calls==clears && !depth_guard_test_calls);
        depth_guard_watch=0;
        if(padded) {
            pg->regs[NV_PGRAPH_CLEARRECTX]=(4u<<16)|2;pg->regs[NV_PGRAPH_CLEARRECTY]=(2u<<16)|1;
            method(NV097_SET_ZSTENCIL_CLEAR_VALUE,0xce);method(NV097_CLEAR_SURFACE,2);
            assert(!(depth->clear_aspects&HW_STENCIL_WRITE) && depth_clear_test_calls==clears+1);
            for(unsigned y=1;y<=2;y++)for(unsigned x=2;x<=4;x++)
                expected[(size_t)y*pitch+x*4]=0xce;
        } else {
            hw_depth_draw_write(depth,HW_DEPTH_WRITE);
            assert(depth->clear_aspects==HW_STENCIL_WRITE && depth->clear_stencil==0x2a);
            method(NV097_CLEAR_SURFACE,3);
            assert(depth_clear_test_calls==clears+1);
        }
        method(NV097_SET_SURFACE_PITCH,2560u|(pitch<<16));
        method(NV097_SET_SURFACE_CLIP_HORIZONTAL,width<<16);method(NV097_SET_SURFACE_CLIP_VERTICAL,height<<16);
        pg->regs[NV_PGRAPH_CLEARRECTX]=(width-1)<<16;pg->regs[NV_PGRAPH_CLEARRECTY]=(height-1)<<16;
        reads=depth_transfer_test_reads;region_bytes=depth_region_test_bytes;
        method(NV097_SET_ZSTENCIL_CLEAR_VALUE,0x28563400);method(NV097_CLEAR_SURFACE,1);
        depth=hw_depth();assert(depth->clear_aspects==HW_DEPTH_WRITE && depth->width==width && depth->height==height);
        assert(depth_transfer_test_reads==reads+padded);
        assert(depth_region_test_bytes-region_bytes==(size_t)padded*256*256*scale*scale);
        image=malloc(count*8);assert(image && hw_depth_transfer(depth,image,0,1));
        for(unsigned y=0;y<height*scale;y++)for(unsigned x=0;x<width*scale;x++) {
            size_t at=((size_t)y*width*scale+x)*2;float z;memcpy(&z,image+at,4);
            assert(z==(float)0x285634/16777216.0f);
            assert((image[at+1]&255)==expected[(size_t)(y/scale)*pitch+(x/scale)*4]);
        }
        free(image);
        for(unsigned y=0;y<height;y++)for(unsigned x=0;x<width;x++) {
            uint8_t *at=expected+(size_t)y*pitch+x*4;
            uint32_t raw=0x28563400u|at[0];memcpy(at,&raw,4);
        }
        first=*guest;MemoryBarrier();assert(!memcmp(guest,expected,bytes));
        method(NV097_SET_SURFACE_PITCH,1024u|(pitch<<16));
        method(NV097_SET_SURFACE_CLIP_HORIZONTAL,256u<<16);method(NV097_SET_SURFACE_CLIP_VERTICAL,256u<<16);
        pg->regs[NV_PGRAPH_CLEARRECTX]=255u<<16;pg->regs[NV_PGRAPH_CLEARRECTY]=255u<<16;
        method(NV097_SET_ZSTENCIL_CLEAR_VALUE,small_clear);method(NV097_CLEAR_SURFACE,3);
        depth=hw_depth();assert((depth->clear_aspects&HW_STENCIL_WRITE) && depth->clear_stencil==0x2a);
        hw_depth_draw_write(depth,HW_STENCIL_WRITE);assert(depth->clear_aspects==HW_DEPTH_WRITE);
        method(NV097_SET_SURFACE_PITCH,2560u|(pitch<<16));
        method(NV097_SET_SURFACE_CLIP_HORIZONTAL,width<<16);method(NV097_SET_SURFACE_CLIP_VERTICAL,height<<16);
        pg->regs[NV_PGRAPH_CLEARRECTX]=(width-1)<<16;pg->regs[NV_PGRAPH_CLEARRECTY]=(height-1)<<16;
        reads=depth_transfer_test_reads;region_bytes=depth_region_test_bytes;
        method(NV097_CLEAR_SURFACE,3);
        assert(depth_transfer_test_reads==reads && depth_region_test_bytes==region_bytes);
        for(unsigned y=0;y<height;y++)for(unsigned x=0;x<width;x++)
            memcpy(expected+(size_t)y*pitch+x*4,&small_clear,4);
        first=*guest;MemoryBarrier();assert(!memcmp(guest,expected,bytes));
        if(scale>1) {
            /* A real stencil change below guest-pixel granularity prevents
             * reuse. The old top-left sample still reaches guest RAM. */
            method(NV097_CLEAR_SURFACE,3);
            depth=hw_depth();
            int right=(int)(256*scale);
            const int32_t subpixel[4]={right+1,0,right+2,1};
            assert(nvk_depth_clear(depth->native,VK_IMAGE_ASPECT_STENCIL_BIT,0,0xce,subpixel));
            hw_depth_draw_write(depth,HW_STENCIL_WRITE);
            method(NV097_SET_SURFACE_PITCH,1024u|(pitch<<16));
            method(NV097_SET_SURFACE_CLIP_HORIZONTAL,256u<<16);method(NV097_SET_SURFACE_CLIP_VERTICAL,256u<<16);
            pg->regs[NV_PGRAPH_CLEARRECTX]=255u<<16;pg->regs[NV_PGRAPH_CLEARRECTY]=255u<<16;
            reads=depth_transfer_test_reads;region_bytes=depth_region_test_bytes;
            method(NV097_CLEAR_SURFACE,3);
            depth=hw_depth();assert(!depth->clear_view_width && depth->width==256);
            assert(depth_transfer_test_reads==reads+1 && depth_region_test_bytes-region_bytes==
                   ((size_t)width*height-256u*256u)*5*scale*scale);
            first=*((volatile uint8_t *)guest+256u*4);MemoryBarrier();
            assert(!memcmp(guest,expected,bytes));
            method(NV097_SET_SURFACE_PITCH,2560u|(pitch<<16));
            method(NV097_SET_SURFACE_CLIP_HORIZONTAL,width<<16);method(NV097_SET_SURFACE_CLIP_VERTICAL,height<<16);
            pg->regs[NV_PGRAPH_CLEARRECTX]=(width-1)<<16;pg->regs[NV_PGRAPH_CLEARRECTY]=(height-1)<<16;
            method(NV097_CLEAR_SURFACE,3);
        }
        free(expected);
        for(unsigned format_case=0;format_case<2;format_case++) {
            uploads=depth_transfer_test_uploads;stencils=depth_stencil_test_uploads;
            method(NV097_SET_SURFACE_FORMAT,format_case?0x118:0x28);
            method(NV097_CLEAR_SURFACE,1);
            assert(depth_transfer_test_uploads==uploads+1 && depth_stencil_test_uploads==stencils);
        }
    }
    assert(skipped==3 && preserved==4);
    fprintf(stderr,"[DEPTH FULL CLEAR] uploads skipped=%u preserved=%u; full native depth/stencil, partial/single masks, retained height, shared alias, padding, old tail and checkpoint passed\n",skipped,preserved);
}

static unsigned stencil_writer_calls;
static void stencil_writer_for_test(void *destination,size_t pitch,const void *source)
{
    ++stencil_writer_calls;unsigned seed=*(const unsigned *)source;
    for(unsigned y=0;y<5;y++)for(unsigned x=0;x<7;x++)((uint8_t *)destination)[y*pitch+x]=(uint8_t)(seed+x*37+y*59);
}
typedef struct DepthPublishedTuples { uint32_t *pixels;unsigned width,height,calls; } DepthPublishedTuples;
static void depth_tuple_publisher_for_test(void *destination,const void *depth,const void *stencil,size_t physical_width,unsigned step)
{
    DepthPublishedTuples *out=destination;assert(out->width==physical_width/step);++out->calls;
    for(unsigned y=0;y<out->height;y++)for(unsigned x=0;x<out->width;x++) {
        size_t source=(size_t)y*step*physical_width+x*step,at=((size_t)y*out->width+x)*2;
        memcpy(out->pixels+at,(const uint8_t *)depth+source*4,4);
        out->pixels[at+1]=((const uint8_t *)stencil)[source];
    }
}
static void verify_pending_depth_replacement(void)
{
    const VkImageAspectFlags both=VK_IMAGE_ASPECT_DEPTH_BIT|VK_IMAGE_ASPECT_STENCIL_BIT;
    NvkImage *first=nvk_depth_image_replace(NULL,16,16);assert(first);
    assert(nvk_depth_clear(first,both,0.25f,0x2e,NULL));
    uint64_t pending=nvk_fence();
    NvkImage *second=nvk_depth_image_replace(first,8,8);assert(second);
    assert(nvk_fence()==pending && !nvk_completed(pending,0));
    assert(nvk_depth_clear(second,both,0.5f,0xb5,NULL));
    NvkImage *reused=nvk_depth_image_replace(second,16,16);assert(reused==first);
    assert(nvk_fence()==pending && !nvk_completed(pending,0));
    assert(nvk_depth_clear(reused,VK_IMAGE_ASPECT_DEPTH_BIT,0.75f,0,NULL));
    uint32_t pixels[16*16*2];
    assert(nvk_depth_transfer(reused,pixels,0,1));
    for(unsigned i=0;i<16*16;i++) {
        float z;memcpy(&z,&pixels[i*2],4);
        assert(z==0.75f && pixels[i*2+1]==0x2e);
    }

    assert(nvk_depth_clear(reused,both,0.875f,0x15,NULL));
    pending=nvk_fence();
    NvkImage *different=nvk_depth_image_replace(NULL,10,10);assert(different);
    assert(nvk_fence()==pending && !nvk_completed(pending,0));
    NvkImage *smaller=nvk_depth_image_replace(reused,6,6);assert(smaller);
    assert(nvk_fence()==pending && !nvk_completed(pending,0));
    NvkImage *evicted=nvk_depth_image_replace(NULL,11,11);assert(evicted);
    assert(nvk_completed(pending,0)==1);
    nvk_image_destroy(evicted);nvk_image_destroy(smaller);nvk_image_destroy(different);
    fprintf(stderr,"[DEPTH RETIREMENT] reused pending depth in queue order and waited only for an in-flight eviction\n");
}

static void verify_stencil_first_upload(void)
{
    wchar_t compiler[MAX_PATH];assert(GetModuleFileNameW(NULL,compiler,MAX_PATH));
    wchar_t *slash=wcsrchr(compiler,L'\\');assert(slash);wcscpy(slash+1,L"backends\\vulkan\\dxcompiler.dll");
    assert(nvk_initialize(compiler));assert(nvk_fence()==0);
    NvkImage *image=nvk_image_create(7,5,1,VK_FORMAT_D32_SFLOAT_S8_UINT,0);
    NvkImage *color=nvk_image_create(7,5,1,VK_FORMAT_R8G8B8A8_UNORM,0);assert(image && color);
    unsigned seed=91;uint32_t output[70];
    assert(!nvk_depth_stencil_upload_written(NULL,stencil_writer_for_test,&seed));
    assert(!nvk_depth_stencil_upload_written(color,stencil_writer_for_test,&seed));
    assert(!nvk_depth_stencil_upload_written(image,NULL,&seed));
    assert(!nvk_depth_stencil_upload_written(image,stencil_writer_for_test,NULL));
    assert(!stencil_writer_calls && !nvk_fence());
    assert(nvk_depth_stencil_upload_written(image,stencil_writer_for_test,&seed));
    assert(stencil_writer_calls==1 && nvk_fence()==1);
    assert(nvk_depth_clear(image,VK_IMAGE_ASPECT_DEPTH_BIT,0.375f,0,NULL));
    assert(nvk_depth_transfer(image,output,0,1));
    for(unsigned y=0;y<5;y++)for(unsigned x=0;x<7;x++) {
        float z;memcpy(&z,&output[(y*7+x)*2],4);assert(z==0.375f);
        assert(output[(y*7+x)*2+1]==(uint8_t)(seed+x*37+y*59));
    }
    seed=173;assert(nvk_depth_stencil_upload_written(image,stencil_writer_for_test,&seed));seed=0;
    assert(nvk_depth_transfer(image,output,0,1));
    for(unsigned y=0;y<5;y++)for(unsigned x=0;x<7;x++) {
        float z;memcpy(&z,&output[(y*7+x)*2],4);assert(z==0.375f);
        assert(output[(y*7+x)*2+1]==(uint8_t)(173+x*37+y*59));
    }
    DepthPublishedTuples invalid={output,7,5,0};
    assert(!nvk_depth_read_published(NULL,&invalid,1,depth_tuple_publisher_for_test));
    assert(!nvk_depth_read_published(color,&invalid,1,depth_tuple_publisher_for_test));
    assert(!nvk_depth_read_published(image,NULL,1,depth_tuple_publisher_for_test));
    assert(!nvk_depth_read_published(image,&invalid,1,NULL));
    assert(!nvk_depth_read_published(image,&invalid,0,depth_tuple_publisher_for_test));
    assert(!nvk_depth_read_published(image,&invalid,2,depth_tuple_publisher_for_test));
    assert(invalid.calls==0);
    NvkImage *sample=nvk_image_create(8,6,1,VK_FORMAT_D32_SFLOAT_S8_UINT,0);assert(sample);
    uint32_t values[96],legacy[96],published[96];
    for(unsigned y=0;y<6;y++)for(unsigned x=0;x<8;x++) {
        float z=(float)(y*8+x)/64.0f;size_t at=(y*8+x)*2;memcpy(values+at,&z,4);values[at+1]=(x*37+y*59)&255;
    }
    assert(nvk_depth_transfer(sample,values,1,1));
    for(unsigned step=1;step<=2;step++) {
        memset(legacy,0xcc,sizeof legacy);memset(published,0xcc,sizeof published);
        DepthPublishedTuples view={published,8/step,6/step,0};
        assert(nvk_depth_transfer(sample,legacy,0,step));
        assert(nvk_depth_read_published(sample,&view,step,depth_tuple_publisher_for_test));
        assert(view.calls==1 && !memcmp(legacy,published,sizeof legacy));
    }
    nvk_image_destroy(sample);nvk_image_destroy(color);nvk_image_destroy(image);
    verify_pending_depth_replacement();
    nvk_shutdown();
    fprintf(stderr,"[DEPTH PUBLISH] original tuple API matches all pixels and guards at step1/2, six invalid requests publish nothing\n");
    fprintf(stderr,"[STENCIL UPLOAD] first GPU command, immediate source capture, stencil-only aspect, Z preservation and four rejected inputs passed\n");
}
