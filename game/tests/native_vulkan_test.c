#include "../../vendor/xboxrecomp/src/d3d/d3d8_internal.h"
#include "../../vendor/xboxrecomp/src/d3d/d3d8_combiners.h"
#include "../../vendor/xboxrecomp/src/d3d/d3d8_vsh.h"
#include "../../vendor/xboxrecomp/src/d3d/nv2a_vulkan.h"
#include <assert.h>
#include <stdio.h>
extern uint64_t g_nvk_timings[8];
void (*xbox_GraphicsCacheSave)(void);

static void ok(int value) {
    if(!value){fprintf(stderr,"%s\n",nvk_error());abort();}
}
static void *resource(void *p) {ok(p!=NULL);return p;}
static void check_original_shaders(void) {
    char *fixed=resource(d3d8_vsh_fixed_source(0));
    const char *sources[]={d3d8_vsh_geometry_source(0),d3d8_vsh_geometry_source(0),
        d3d8_vsh_geometry_source(0),fixed};
    const char *entries[]={"main","main_line","main_point","main_fixed"};
    for(unsigned i=0;i<4;i++) {
        NvkShader *shader=resource(nvk_shader_create(sources[i],entries[i],i==3?VK_SHADER_STAGE_VERTEX_BIT:VK_SHADER_STAGE_GEOMETRY_BIT));
        nvk_shader_destroy(shader);
    }
    free(fixed);
    /* This is the original parsed-program representation, including sparse
     * input identities; generation still uses the existing implementation. */
    NV2AVshProgram program={0};program.inputs_read=(1u<<0)|(1u<<3)|(1u<<10);
    char hlsl[65536];assert(d3d8_vsh_generate_hlsl(&program,hlsl,sizeof hlsl)>0);
    NvkShader *shader=resource(nvk_shader_create(hlsl,"main",VK_SHADER_STAGE_VERTEX_BIT));
    nvk_shader_destroy(shader);
}
/* Both reads complete into caller-owned storage before the next API call. */
static void check_readback_storage(void) {
    const unsigned widths[]={8,40,80,8},heights[]={8,32,48,8};
    for(unsigned pass=0;pass<4;pass++) {
        unsigned w=widths[pass],h=heights[pass];size_t n=(size_t)w*h;
        NvkImage *color=resource(nvk_image_create(w,h,1,VK_FORMAT_B8G8R8A8_UNORM,0));
        NvkImage *depth=resource(nvk_image_create(w,h,1,VK_FORMAT_D32_SFLOAT_S8_UINT,0));
        unsigned char *z=resource(malloc(n*8+32));
        uint32_t *pixels=resource(malloc((w+1)*h*4+32));
        const float rgba[4]={1,0,0,1};
        float expected=(pass+1)*0.125f;unsigned stencil=17+pass;
        ok(nvk_image_clear(color,rgba));
        ok(nvk_depth_clear(depth,VK_IMAGE_ASPECT_DEPTH_BIT|VK_IMAGE_ASPECT_STENCIL_BIT,expected,stencil,NULL));
        memset(pixels,0xcc,(w+1)*h*4+32);
        ok(nvk_image_read(color,pixels,(w+1)*4));
        for(unsigned y=0;y<h;y++)for(unsigned x=0;x<=w;x++)
            assert(pixels[y*(w+1)+x]==(x<w?0xffff0000u:0xccccccccu));
        memset(z,0xcc,n*8+32);ok(nvk_depth_transfer(depth,z,0,1));
        for(size_t i=0;i<n;i++) {
            float actual;memcpy(&actual,z+i*8,4);assert(actual==expected);
            assert(z[i*8+4]==stencil && z[i*8+5]==0 && z[i*8+6]==0 && z[i*8+7]==0);
        }
        for(unsigned i=0;i<32;i++)assert(z[n*8+i]==0xcc);
        /* Preserve the original fresh upload path and verify subsequent reuse. */
        for(size_t i=0;i<n;i++){float value=0.75f;memcpy(z+i*8,&value,4);z[i*8+4]=93;}
        ok(nvk_depth_transfer(depth,z,1,1));memset(z,0xcc,n*8);
        ok(nvk_depth_transfer(depth,z,0,1));
        for(size_t i=0;i<n;i++){float value;memcpy(&value,z+i*8,4);assert(value==0.75f && z[i*8+4]==93);}
        ok(nvk_image_read(color,pixels,(w+1)*4));
        for(unsigned i=0;i<32;i++)assert(((unsigned char*)pixels)[(w+1)*h*4+i]==0xcc && z[n*8+i]==0xcc);
        free(z);free(pixels);nvk_image_destroy(depth);nvk_image_destroy(color);
    }
    fprintf(stderr,"[READBACK STORAGE] alternating color/depth-stencil growth, reuse, upload and caller guards passed\n");
}
/* Upload owns its CPU source immediately; GPU copies share the original ring. */
static void check_queued_image_upload(int tight) {
    NvkImage *images[4]={resource(nvk_image_create(3,2,1,VK_FORMAT_B8G8R8A8_UNORM,0)),
        resource(nvk_image_create(2,2,6,VK_FORMAT_B8G8R8A8_UNORM,1)),
        resource(nvk_image_create_volume(3,2,3,VK_FORMAT_B8G8R8A8_UNORM)),
        resource(nvk_image_create(3,2,1,VK_FORMAT_R32_SFLOAT,0))};
    const unsigned widths[4]={3,2,3,3},rows[4]={2,12,6,2};
    ok(nvk_wait(nvk_fence()));
    uint64_t submitted=g_nvk_timings[4],waited=g_nvk_timings[5];
    for(unsigned pass=0;pass<2;pass++)for(unsigned image=0;image<4;image++) {
        unsigned w=widths[image],h=rows[image],stride=tight?w:w+1;
        uint32_t *source=resource(malloc(stride*h*4));
        for(unsigned y=0;y<h;y++)for(unsigned x=0;x<stride;x++)
            source[y*stride+x]=0xff000000u|(pass<<20)|(image<<16)|(y<<8)|x;
        ok(nvk_image_upload(images[image],source,stride*4));
        memset(source,0xee,stride*h*4);free(source);
    }
    if(g_nvk_timings[4]!=submitted || g_nvk_timings[5]!=waited) {
        fprintf(stderr,"[QUEUED IMAGE UPLOAD] unexpected submit/wait: %llu/%llu -> %llu/%llu\n",
            (unsigned long long)submitted,(unsigned long long)waited,
            (unsigned long long)g_nvk_timings[4],(unsigned long long)g_nvk_timings[5]);exit(5);
    }
    assert(g_nvk_timings[4]==submitted && g_nvk_timings[5]==waited);
    /* Exercise original four-chunk rollover while the small copies are queued. */
    NvkImage *large=resource(nvk_image_create(2048,2048,1,VK_FORMAT_B8G8R8A8_UNORM,0));
    const size_t count=2048u*2048u;uint32_t *large_source=resource(malloc(count*4));
    for(unsigned pass=0;pass<5;pass++) {
        for(size_t i=0;i<count;i++)large_source[i]=0xff000000u|(pass<<20)|(i&0xfffff);
        ok(nvk_image_upload(large,large_source,2048*4));
        memset(large_source,0xee,count*4);
    }
    free(large_source);
    for(unsigned image=0;image<4;image++) {
        unsigned w=widths[image],h=rows[image];uint32_t *output=resource(malloc((w+1)*h*4));
        memset(output,0xcc,(w+1)*h*4);ok(nvk_image_read(images[image],output,(w+1)*4));
        for(unsigned y=0;y<h;y++)for(unsigned x=0;x<=w;x++)
            assert(output[y*(w+1)+x]==(x<w?(0xff100000u|(image<<16)|(y<<8)|x):0xccccccccu));
        memset(output,0xcc,(w+1)*h*4);ok(nvk_image_read(images[image],output,w*4));
        for(unsigned y=0;y<h;y++)for(unsigned x=0;x<w;x++)
            assert(output[y*w+x]==(0xff100000u|(image<<16)|(y<<8)|x));
        for(size_t i=(size_t)w*h*4;i<(size_t)(w+1)*h*4;i++)assert(((unsigned char *)output)[i]==0xcc);
        free(output);nvk_image_destroy(images[image]);
    }
    uint32_t *large_output=resource(malloc(count*4));ok(nvk_image_read(large,large_output,2048*4));
    for(size_t i=0;i<count;i++)assert(large_output[i]==(0xff400000u|(i&0xfffff)));
    free(large_output);nvk_image_destroy(large);
    fprintf(stderr,"[QUEUED IMAGE UPLOAD] pitched/cube/volume/R32 repeated writes and temporary sources passed without per-image submit/wait\n");
}
static void check_image_lifetimes(void) {
    enum { count=35, width=64, pixels=width*width };
    NvkImage *images[count];
    uint32_t values[pixels],expected[count];
    for(unsigned i=0;i<count;++i)images[i]=0;
    for(unsigned pass=0;pass<2;++pass) {
        if(pass) {
            for(unsigned i=0;i<count;i+=3) {
                nvk_image_destroy(images[i]);
                images[i]=0;
            }
        }
        for(unsigned i=0;i<count;++i)if(!images[i]) {
            images[i]=resource(nvk_image_create(width,width,1,VK_FORMAT_B8G8R8A8_UNORM,0));
            expected[i]=0xff000000u|(pass<<20)|(i<<12);
            for(unsigned j=0;j<pixels;++j)values[j]=expected[i]|j;
            ok(nvk_image_upload(images[i],values,width*4));
        }
    }
    for(unsigned i=count;i-- > 0;) {
        ok(nvk_image_read(images[i],values,width*4));
        for(unsigned j=0;j<pixels;++j)assert(values[j]==(expected[i]|j));
        nvk_image_destroy(images[i]);
    }
    fprintf(stderr,"[IMAGE LIFETIMES] 35 independent images passed after interleaved destruction and replacement\n");
}
static void check_images(void) {
    check_image_lifetimes();
    check_queued_image_upload(0);
    check_queued_image_upload(1);
    check_readback_storage();
    NvkImage *image=resource(nvk_image_create(32,24,1,VK_FORMAT_B8G8R8A8_UNORM,0));
    uint32_t input[24][35],output[24][35];
    for(unsigned y=0;y<24;y++)for(unsigned x=0;x<35;x++)input[y][x]=0xff000000|(x<<16)|(y<<8)|0x6a;
    memset(output,0xcc,sizeof output);
    ok(nvk_image_upload(image,input,sizeof input[0]));
    ok(nvk_image_read(image,output,sizeof output[0]));
    for(unsigned y=0;y<24;y++)for(unsigned x=0;x<35;x++)
        assert(output[y][x]==(x<32?input[y][x]:0xcccccccc));
    NvkImage *copy=resource(nvk_image_create(40,32,1,VK_FORMAT_B8G8R8A8_UNORM,0));
    const float black[4]={0,0,0,1};ok(nvk_image_clear(copy,black));
    const int32_t bounds[4]={4,4,36,28};ok(nvk_image_copy(image,copy,bounds,0));
    uint32_t actual[32][40];ok(nvk_image_read(copy,actual,sizeof actual[0]));
    for(unsigned y=0;y<32;y++)for(unsigned x=0;x<40;x++)
        assert(actual[y][x]==(x>=4 && x<36 && y>=4 && y<28?input[y-4][x-4]:0xff000000));
    /* Alternate dimensions and new GPU contents: retained transfer storage
     * must not retain pixels or overwrite the caller's row padding. */
    for(unsigned pass=0;pass<3;pass++) {
        for(unsigned y=0;y<24;y++)for(unsigned x=0;x<32;x++)input[y][x]^=0x00010305;
        ok(nvk_image_upload(image,input,sizeof input[0]));
        memset(output,0xcc,sizeof output);ok(nvk_image_read(image,output,sizeof output[0]));
        for(unsigned y=0;y<24;y++)for(unsigned x=0;x<35;x++)
            assert(output[y][x]==(x<32?input[y][x]:0xcccccccc));
        const float color[4]={pass==0?1.0f:0,pass==1?1.0f:0,pass==2?1.0f:0,1};
        ok(nvk_image_clear(copy,color));ok(nvk_image_read(copy,actual,sizeof actual[0]));
        uint32_t expected=0xff000000u|(pass==0?0x00ff0000u:pass==1?0x0000ff00u:0x000000ffu);
        for(unsigned y=0;y<32;y++)for(unsigned x=0;x<40;x++)assert(actual[y][x]==expected);
    }
    nvk_image_destroy(copy);nvk_image_destroy(image);
}
/* Exercise the original backend/key through real draws and image/depth reads.
 * No cache observer or alternate pipeline constructor is needed. */
static void check_effective_pipeline_state(const NvkDraw *original) {
    NvkDraw draw=*original;draw.query=NULL;
    draw.stencil=draw.depth_test=draw.depth_write=draw.blend=draw.logic=0;
    const float black[4]={0,0,0,1};uint32_t pixels[24][32];
    const uint32_t source=0xff4099bf;
    ok(nvk_image_clear(draw.color,black));
    /* Stable modules plus 8193 genuinely effective stencil keys cross the
     * original capacity without relying on incidental shader-cache eviction.
     * The first query remains owned by its original submission across recycle. */
    draw.stencil=1;
    for(unsigned i=0;i<8193;i++) {
        draw.stencil_state=(VkStencilOpState){VK_STENCIL_OP_KEEP,VK_STENCIL_OP_KEEP,
            VK_STENCIL_OP_KEEP,VK_COMPARE_OP_EQUAL,(i>>8)&255,0,i&255};
        draw.query=i==0?original->query:NULL;
        if(!nvk_draw(&draw)){fprintf(stderr,"[PIPELINE CAPACITY] enabled draw %u: %s\n",i,nvk_error());exit(5);}
    }
    draw.query=NULL;
    ok(nvk_image_read(draw.color,pixels,sizeof pixels[0]));
    for(unsigned y=0;y<24;y++)for(unsigned x=0;x<32;x++)
        assert(pixels[y][x]==(x>=4 && x<28 && y>=4 && y<20?source:0xff000000));
    uint64_t first_samples=0;
    ok(nvk_query_result(original->query,&first_samples,1)==1);assert(first_samples==24*16);
    draw.stencil=0;
    fprintf(stderr,"[PIPELINE CAPACITY] 8193 enabled keys, original query and attachment pixels passed\n");
    /* Each original disabled stencil reference/mask pair is unique, including
     * all values within the actual eight-bit stencil range. The old key must
     * exhaust its existing 8192 capacity before completing these 8193 draws. */
    for(unsigned i=0;i<8193;i++) {
        draw.stencil_state=(VkStencilOpState){VK_STENCIL_OP_KEEP,VK_STENCIL_OP_KEEP,
            VK_STENCIL_OP_KEEP,VK_COMPARE_OP_ALWAYS,(i>>8)&255,(i*17)&255,i&255};
        draw.depth_write=i&1;draw.depth_compare=(VkCompareOp)(i%8);
        draw.source_blend=(i&1)?VK_BLEND_FACTOR_ONE:VK_BLEND_FACTOR_ZERO;
        draw.destination_blend=(i&2)?VK_BLEND_FACTOR_ONE:VK_BLEND_FACTOR_ZERO;
        draw.blend_op=(VkBlendOp)(i%5);draw.logic_op=(VkLogicOp)(i%16);
        if(!nvk_draw(&draw)){fprintf(stderr,"[PIPELINE EFFECTIVE] draw %u: %s\n",i,nvk_error());exit(5);}
    }
    ok(nvk_image_read(draw.color,pixels,sizeof pixels[0]));
    for(unsigned y=0;y<24;y++)for(unsigned x=0;x<32;x++)
        assert(pixels[y][x]==(x>=4 && x<28 && y>=4 && y<20?source:0xff000000));
    draw.depth_write=0;draw.depth_compare=VK_COMPARE_OP_ALWAYS;
    draw.source_blend=VK_BLEND_FACTOR_ONE;draw.destination_blend=VK_BLEND_FACTOR_ZERO;
    draw.blend_op=VK_BLEND_OP_ADD;draw.logic_op=VK_LOGIC_OP_COPY;
    /* Enabled stencil must distinguish reference, compare mask and write mask. */
    draw.stencil=1;draw.stencil_state=(VkStencilOpState){VK_STENCIL_OP_KEEP,
        VK_STENCIL_OP_KEEP,VK_STENCIL_OP_KEEP,VK_COMPARE_OP_EQUAL,255,0,7};
    ok(nvk_depth_clear(draw.depth,VK_IMAGE_ASPECT_DEPTH_BIT|VK_IMAGE_ASPECT_STENCIL_BIT,1,7,NULL));
    ok(nvk_image_clear(draw.color,black));ok(nvk_draw(&draw));
    ok(nvk_image_read(draw.color,pixels,sizeof pixels[0]));assert(pixels[10][10]==source);
    draw.stencil_state.reference=6;
    ok(nvk_image_clear(draw.color,black));ok(nvk_draw(&draw));
    ok(nvk_image_read(draw.color,pixels,sizeof pixels[0]));assert(pixels[10][10]==0xff000000);
    draw.stencil_state.compareMask=0;
    ok(nvk_draw(&draw));ok(nvk_image_read(draw.color,pixels,sizeof pixels[0]));assert(pixels[10][10]==source);
    unsigned char depth[24][32][8];
    draw.stencil_state.compareOp=VK_COMPARE_OP_ALWAYS;
    draw.stencil_state.passOp=VK_STENCIL_OP_REPLACE;draw.stencil_state.reference=9;
    draw.stencil_state.writeMask=0;
    ok(nvk_draw(&draw));ok(nvk_depth_transfer(draw.depth,depth,0,1));assert(depth[10][10][4]==7);
    draw.stencil_state.writeMask=255;
    ok(nvk_draw(&draw));ok(nvk_depth_transfer(draw.depth,depth,0,1));assert(depth[10][10][4]==9);
    /* Enabled depth compare/write must remain distinct. The original shader's
     * depth is in [0,1), independent of its raw-to-window encoding. */
    draw.stencil=0;draw.depth_test=1;draw.depth_write=0;draw.depth_compare=VK_COMPARE_OP_LESS;
    ok(nvk_depth_clear(draw.depth,VK_IMAGE_ASPECT_DEPTH_BIT,1,0,NULL));
    ok(nvk_image_clear(draw.color,black));ok(nvk_draw(&draw));
    ok(nvk_image_read(draw.color,pixels,sizeof pixels[0]));assert(pixels[10][10]==source);
    ok(nvk_depth_transfer(draw.depth,depth,0,1));float z;memcpy(&z,depth[10][10],4);assert(z==1);
    draw.depth_compare=VK_COMPARE_OP_GREATER;
    ok(nvk_image_clear(draw.color,black));ok(nvk_draw(&draw));
    ok(nvk_image_read(draw.color,pixels,sizeof pixels[0]));assert(pixels[10][10]==0xff000000);
    draw.depth_compare=VK_COMPARE_OP_LESS;draw.depth_write=1;
    ok(nvk_draw(&draw));ok(nvk_depth_transfer(draw.depth,depth,0,1));memcpy(&z,depth[10][10],4);assert(z>=0 && z<1);
    draw.depth_test=draw.depth_write=0;
    /* Enabled blend factors and operations still select different pixels. */
    draw.blend=1;draw.source_blend=VK_BLEND_FACTOR_ZERO;draw.destination_blend=VK_BLEND_FACTOR_ONE;
    ok(nvk_image_clear(draw.color,black));ok(nvk_draw(&draw));
    ok(nvk_image_read(draw.color,pixels,sizeof pixels[0]));assert(pixels[10][10]==0xff000000);
    draw.source_blend=VK_BLEND_FACTOR_ONE;draw.destination_blend=VK_BLEND_FACTOR_ZERO;
    ok(nvk_draw(&draw));ok(nvk_image_read(draw.color,pixels,sizeof pixels[0]));assert(pixels[10][10]==source);
    draw.blend_op=VK_BLEND_OP_MIN;
    ok(nvk_image_clear(draw.color,black));ok(nvk_draw(&draw));
    ok(nvk_image_read(draw.color,pixels,sizeof pixels[0]));assert(pixels[10][10]==0xff000000);
    draw.blend_op=VK_BLEND_OP_MAX;
    ok(nvk_draw(&draw));ok(nvk_image_read(draw.color,pixels,sizeof pixels[0]));assert(pixels[10][10]==source);
    /* Disabled blend cannot suppress enabled logical operation identity. */
    draw.blend=0;draw.logic=1;draw.logic_op=VK_LOGIC_OP_CLEAR;
    ok(nvk_draw(&draw));ok(nvk_image_read(draw.color,pixels,sizeof pixels[0]));assert(pixels[10][10]==0);
    draw.logic_op=VK_LOGIC_OP_COPY;
    ok(nvk_draw(&draw));ok(nvk_image_read(draw.color,pixels,sizeof pixels[0]));assert(pixels[10][10]==source);
    draw.logic_op=VK_LOGIC_OP_XOR;
    ok(nvk_draw(&draw));ok(nvk_image_read(draw.color,pixels,sizeof pixels[0]));assert(pixels[10][10]==0);
    /* Return original attachments to their initial fixture contents. */
    ok(nvk_image_clear(draw.color,black));
    ok(nvk_depth_clear(draw.depth,VK_IMAGE_ASPECT_DEPTH_BIT|VK_IMAGE_ASPECT_STENCIL_BIT,1,0,NULL));
    fprintf(stderr,"[PIPELINE EFFECTIVE] 8193 disabled-state combinations and enabled stencil/depth/blend/logic pixels passed\n");
}
static void check_draw_ranges(const NvkDraw *original,int indexed) {
    /* The two ranges draw opposite halves. Reading the wrong uploaded range
     * or losing the nonzero first index leaves one triangle missing. */
    float ranges[2][6][32]={0};
    assert(original->stride==sizeof ranges[0][0] && original->vertex_bytes==sizeof ranges[0]);
    for(unsigned i=0;i<2;i++) {
        const size_t part=3*original->stride;
        memcpy(ranges[i][3*i],(const unsigned char *)original->vertices+part*i,part);
    }
    const uint32_t indices[2][6]={{0,1,2,0,0,0},{0,0,0,3,4,5}};
    const float black[4]={0,0,0,1};
    uint32_t pixels[24][32],offset[2]={0};
    uint64_t generation[2]={0};
    NvkDraw draw=*original;
    draw.depth_test=draw.depth_write=0;
    draw.query=0;
    draw.draw_count=3;
    for(unsigned pass=0;pass<2;pass++) {
        ok(nvk_image_clear(draw.color,black));
        for(unsigned i=0;i<3;i++) {
            unsigned part=(i+pass)&1;
            draw.vertices=ranges[part];
            draw.indices=indexed?indices[part]:0;
            draw.draw_first=part*3;
            draw.upload_generation=&generation[part];
            draw.upload_offset=&offset[part];
            ok(nvk_draw(&draw));
            assert(!!draw.uploaded==(pass==0 && i<2));
        }
        assert(generation[0]==generation[1] && offset[0]!=offset[1]);
        ok(nvk_image_read(draw.color,pixels,sizeof pixels[0]));
        for(unsigned y=0;y<24;y++)for(unsigned x=0;x<32;x++)
            assert(pixels[y][x]==(x>=4 && x<28 && y>=4 && y<20?0xff4099bf:0xff000000));
    }
    ok(nvk_image_clear(draw.color,black));
}
static void check_constant_vertex_bindings(const NvkDraw *original,
                                           const float original_vertices[6][32]) {
    NvkDraw draw = *original;
    NvkImage *color = draw.color;
    const float black[4] = {0, 0, 0, 1};
    float vertices[6][32];
    memcpy(vertices, original_vertices, sizeof vertices);
    const unsigned locations[] = {2, 0, 1, 7, 3, 4, 5, 6};
    uint64_t generation=0;
    uint32_t offset=0;
    draw.depth_test=draw.depth_write=0;
    draw.query=NULL;
    draw.upload_generation=&generation;
    draw.upload_offset=&offset;
    /* Actual ring allocation preceding the draw makes offset handling observable. */
    NvkImage *prefix=resource(nvk_image_create(7,3,1,VK_FORMAT_B8G8R8A8_UNORM,0));
    uint32_t prefix_pixels[21]={0};
    ok(nvk_image_upload(prefix,prefix_pixels,7*4));
    uint32_t expected[24][32],actual[24][32];
    const uint32_t indices[6]={0,1,2,3,4,5};
    unsigned cases=0,nonzero_offsets=0;
    for(unsigned indexed=0;indexed<2;indexed++) {
        for(unsigned pass=0;pass<4;pass++) {
            /* Two different constant colours, followed by the original colour. */
            for(unsigned i=0;i<6;i++) {
                vertices[i][4]=pass&1 ? .8f : .25f;
                vertices[i][5]=pass&1 ? .2f : .6f;
                vertices[i][6]=.75f;
            }
            draw.vertices=vertices;
            draw.vertex_bytes=sizeof vertices;
            draw.current_bytes=0;
            draw.stride=sizeof vertices[0];
            draw.indices=indexed?indices:NULL;
            for(unsigned i=0;i<8;i++)
                draw.attributes[i]=(VkVertexInputAttributeDescription){locations[i],0,VK_FORMAT_R32G32B32A32_SFLOAT,i*16};
            generation=0;
            ok(nvk_image_clear(color,black));
            ok(nvk_draw(&draw));
            ok(nvk_image_read(color,expected,sizeof expected[0]));
            assert(expected[10][10]!=0xff000000u);
            /* Identical attribute values: position varies; all other float4s
             * reside once immediately after the varying-vertex bytes. */
            unsigned char packed[6*16+7*16];
            for(unsigned i=0;i<6;i++)memcpy(packed+i*16,vertices[i],16);
            memcpy(packed+6*16,&vertices[0][4],7*16);
            draw.vertices=packed;
            draw.vertex_bytes=sizeof packed;
            draw.current_bytes=7*16;
            draw.stride=16;
            for(unsigned i=1;i<8;i++) {
                draw.attributes[i].binding=1;
                draw.attributes[i].offset=(i-1)*16;
            }
            generation=0;
            ok(nvk_image_clear(color,black));
            ok(nvk_draw(&draw));
            uint64_t upload_generation=generation;
            uint32_t upload_offset=offset;
            nonzero_offsets+=offset!=0;
            unsigned char uploaded[sizeof packed+sizeof indices];
            size_t uploaded_bytes=sizeof packed+(indexed?sizeof indices:0);
            ok(nvk_read_upload(upload_generation,upload_offset,uploaded,uploaded_bytes));
            assert(!memcmp(uploaded,packed,sizeof packed));
            /* A matching slot alone cannot validate a stale generation or range. */
            assert(!nvk_read_upload(upload_generation^(UINT64_C(1)<<63),upload_offset,uploaded,uploaded_bytes));
            assert(!nvk_read_upload(upload_generation,UINT32_MAX,uploaded,uploaded_bytes));
            if(indexed)assert(!memcmp(uploaded+sizeof packed,indices,sizeof indices));
            ok(nvk_image_read(color,actual,sizeof actual[0]));
            assert(!memcmp(expected,actual,sizeof actual));
            /* Reuse the exact range after a readback, without a new upload. */
            ok(nvk_image_clear(color,black));
            ok(nvk_draw(&draw));
            assert(!draw.uploaded && generation==upload_generation && offset==upload_offset);
            ok(nvk_image_read(color,actual,sizeof actual[0]));
            assert(!memcmp(expected,actual,sizeof actual));
            cases++;
        }
    }
    assert(nonzero_offsets);
    fprintf(stderr,"[CONSTANT BINDING] cases=%u nonzero_offsets=%u ordinary/constant interleave, changed constants, indexed/nonindexed, immutable bytes/indices, reused ranges and exact pixels PASS\n",cases,nonzero_offsets);
    nvk_image_destroy(prefix);
    ok(nvk_image_clear(color,black));
}

static void check_original_draw(void) {
    NvkImage *color=resource(nvk_image_create(32,24,1,VK_FORMAT_B8G8R8A8_UNORM,0));
    NvkImage *depth=resource(nvk_image_create(32,24,1,VK_FORMAT_D32_SFLOAT_S8_UINT,0));
    const float black[4]={0,0,0,1};ok(nvk_image_clear(color,black));
    ok(nvk_depth_clear(depth,VK_IMAGE_ASPECT_DEPTH_BIT|VK_IMAGE_ASPECT_STENCIL_BIT,1,0,NULL));
    NvkShader *vs=resource(nvk_shader_create(d3d8_shaders_nv2a_output_source(),"main",VK_SHADER_STAGE_VERTEX_BIT));
    NV2ACombinerState state={0};state.native_coordinates=1;state.final_enabled=1;
    for(unsigned i=0;i<4;i++)state.tex_mode[i]=NV2A_TEXMODE_NONE;
    state.final_input[3].reg=state.final_input[6].reg=NV2A_REG_V0;
    state.final_input[6].alpha_rep=1;
    char hlsl[16384];assert(d3d8_combiners_generate_hlsl(&state,hlsl,sizeof hlsl)>0);
    NvkShader *ps=resource(nvk_shader_create(hlsl,"main",VK_SHADER_STAGE_FRAGMENT_BIT));
    float vertices[6][32]={0};
    const float xy[6][2]={{4,4},{28,4},{4,20},{4,20},{28,4},{28,20}};
    for(unsigned i=0;i<6;i++) {
        vertices[i][0]=xy[i][0];vertices[i][1]=xy[i][1];vertices[i][2]=32768.f;vertices[i][3]=1;
        /* Avoid an exact half-UNORM rounding boundary in pixel equality. */
        vertices[i][4]=.25f;vertices[i][5]=.6f;vertices[i][6]=.75f;vertices[i][7]=1;
    }
    float screen[4]={32,24,0,1};NV2APSConstants constants={0};
    struct {uint32_t cx[8],cy[8];float depth[4];uint32_t flags[4],bounds[4];float depth_offset[4];uint32_t stipple_flags[4],stipple_pattern[32];} pixel={0};
    pixel.cx[0]=31u<<16;pixel.cy[0]=23u<<16;pixel.depth[1]=65535;pixel.depth[2]=1.f/65536.f;
    pixel.flags[3]=1;pixel.bounds[2]=32;pixel.bounds[3]=24;
    NvkDraw draw={0};draw.color=color;draw.depth=depth;draw.vertex=vs;draw.pixel=ps;
    draw.vertices=vertices;draw.vertex_bytes=sizeof vertices;draw.stride=sizeof vertices[0];draw.count=6;draw.draw_count=draw.count;
    draw.topology=VK_PRIMITIVE_TOPOLOGY_TRIANGLE_LIST;draw.attribute_count=8;
    unsigned locations[]={2,0,1,7,3,4,5,6};
    for(unsigned i=0;i<8;i++)draw.attributes[i]=(VkVertexInputAttributeDescription){locations[i],0,VK_FORMAT_R32G32B32A32_SFLOAT,i*16};
    draw.uniform_count=3;
    draw.uniforms[0]=(NvkUniform){screen,sizeof screen,0};
    draw.uniforms[1]=(NvkUniform){&constants,sizeof constants,16};
    draw.uniforms[2]=(NvkUniform){&pixel,sizeof pixel,17};
    draw.depth_test=draw.depth_write=1;draw.depth_compare=VK_COMPARE_OP_LESS;
    draw.color_mask=15;draw.query=resource(nvk_query_create());
    uint64_t generation=0;uint32_t upload_offset=0;
    draw.upload_generation=&generation;draw.upload_offset=&upload_offset;
    check_draw_ranges(&draw,1);
    check_draw_ranges(&draw,0);
    check_constant_vertex_bindings(&draw,vertices);
    check_effective_pipeline_state(&draw);
    ok(nvk_draw(&draw));uint64_t samples=0;ok(nvk_query_result(draw.query,&samples,1)==1);assert(samples==24*16);
    uint32_t actual[24][32];ok(nvk_image_read(color,actual,sizeof actual[0]));
    for(unsigned y=0;y<24;y++)for(unsigned x=0;x<32;x++) {
        uint32_t expected=x>=4 && x<28 && y>=4 && y<20?0xff4099bf:0xff000000;
        if(actual[y][x]!=expected){fprintf(stderr,"pixel %u,%u: %08x expected %08x\n",x,y,actual[y][x],expected);abort();}
    }
    /* A second equal-depth draw reuses the live range in a previous submission. */
    ok(nvk_draw(&draw));assert(draw.uploaded==0);
    ok(nvk_query_result(draw.query,&samples,1)==1);assert(samples==0);
    /* Changing only stencil in a rectangle must retain depth. */
    const int32_t rect[4]={8,8,24,16};
    ok(nvk_depth_clear(depth,VK_IMAGE_ASPECT_STENCIL_BIT,.1f,7,rect));
    ok(nvk_draw(&draw));ok(nvk_query_result(draw.query,&samples,1)==1);assert(samples==0);
    /* Consecutive draws share one rendering instance. Depth still orders their
     * fragments, and later transfers must finish that instance before reading. */
    NvkQuery *query=draw.query;draw.query=NULL;
    ok(nvk_draw(&draw));
    uint64_t uploaded=g_nvk_timings[7];
    for(unsigned i=0;i<5;i++)ok(nvk_draw(&draw));
    assert(g_nvk_timings[7]==uploaded);
    uint32_t repeated[24][32];ok(nvk_image_read(color,repeated,sizeof repeated[0]));
    assert(!memcmp(actual,repeated,sizeof actual));draw.query=query;
    /* Checkpoint transfer retains the original interleaved float/stencil payload. */
    unsigned char checkpoint[24][32][8],restored[24][32][8];
    ok(nvk_depth_transfer(depth,checkpoint,0,1));
    for(unsigned y=0;y<24;y++)for(unsigned x=0;x<32;x++) {
        float z;memcpy(&z,checkpoint[y][x],4);
        assert(z==(x>=4 && x<28 && y>=4 && y<20?.5f:1.f));
        assert(checkpoint[y][x][4]==(x>=8 && x<24 && y>=8 && y<16?7:0));
    }
    ok(nvk_depth_clear(depth,VK_IMAGE_ASPECT_DEPTH_BIT|VK_IMAGE_ASPECT_STENCIL_BIT,.2f,9,NULL));
    ok(nvk_depth_transfer(depth,checkpoint,1,1));ok(nvk_depth_transfer(depth,restored,0,1));
    assert(!memcmp(checkpoint,restored,sizeof checkpoint));
    /* Submitting commands must not discard live uploaded geometry. */
    for(unsigned i=0;i<5;i++){ok(nvk_image_clear(color,black));assert(nvk_submit());}
    ok(nvk_draw(&draw));assert(draw.uploaded==0);
    ok(nvk_query_result(draw.query,&samples,1)==1);assert(samples==0);

    /* Captured street draw with little vertex upload space remaining.
     * Its resident vertices and new constants use independent storage. */
    {
        NvkDraw stable=draw;stable.query=NULL;stable.depth_test=stable.depth_write=stable.stencil=0;
        uint32_t extra_constants[240]={0},extra_geometry[56]={0};
        stable.uniforms[3]=(NvkUniform){extra_constants,sizeof extra_constants,1};
        stable.uniforms[4]=(NvkUniform){extra_constants,sizeof extra_constants,9};
        stable.uniforms[5]=(NvkUniform){extra_geometry,sizeof extra_geometry,10};
        stable.uniform_count=6;
        assert(sizeof constants==496 && sizeof pixel==272);
        for(unsigned changed=0;changed<4;changed++) {
            if(changed==3)extra_geometry[0]=3;
            const size_t capacity=16*1024*1024,remaining=changed?1024:2048;
            uint64_t stable_generation=0;uint32_t stable_offset=0;
            stable.upload_generation=&stable_generation;stable.upload_offset=&stable_offset;
            ok(nvk_image_clear(color,black));ok(nvk_draw(&stable));
            assert(stable.uploaded);
            size_t used=stable_offset+stable.vertex_bytes;
            assert(used%4==0 && used<=capacity);
            size_t fill=used<capacity-remaining?capacity-remaining-used:0;
            size_t big_rows=fill/4096,tail=fill%4096;
            unsigned char *payload=fill?resource(calloc(1,fill)):NULL;
            NvkImage *big=NULL,*last=NULL;
            if(big_rows){big=resource(nvk_image_create(1024,(unsigned)big_rows,1,VK_FORMAT_B8G8R8A8_UNORM,0));ok(nvk_image_upload(big,payload,4096));}
            if(tail){last=resource(nvk_image_create((unsigned)(tail/4),1,1,VK_FORMAT_B8G8R8A8_UNORM,0));ok(nvk_image_upload(last,payload,tail));}
            free(payload);
            uint64_t submitted=g_nvk_timings[4];
            for(unsigned i=0;i<8;i++)ok(nvk_draw(&stable));
            uint64_t stable_submits=g_nvk_timings[4]-submitted;
            assert(stable_submits==0);
            if(changed==1) {
                const uint64_t uploaded=g_nvk_timings[7];
                extra_geometry[0]=1;
                ok(nvk_draw(&stable));
                assert(g_nvk_timings[7]-uploaded==sizeof extra_geometry);
            } else if(changed==2) {
                /* These fields are not sampled by this original V0 shader. */
                constants.c0[0][0]=.25f;pixel.stipple_pattern[31]=1;
                extra_constants[0]=1;extra_geometry[0]=1;
                ok(nvk_draw(&stable));
            } else if(changed==3) {
                /* A return to the earlier exact value reuses its offset.
                 * Only the intervening value needs a new upload. */
                const uint64_t uploaded=g_nvk_timings[7];
                uint32_t intermediate[56]={2};
                NvkDraw repeated_binding=stable;
                repeated_binding.uniforms[6]=stable.uniforms[5];
                repeated_binding.uniforms[5]=(NvkUniform){intermediate,sizeof intermediate,10};
                repeated_binding.uniform_count=7;
                ok(nvk_draw(&repeated_binding));
                assert(g_nvk_timings[7]-uploaded==sizeof extra_geometry);
            }
            assert(g_nvk_timings[4]-submitted==0);
            uint64_t serial=nvk_submit();ok(nvk_wait(serial));
            assert(g_nvk_timings[4]-submitted==1);
            ok(nvk_image_read(color,repeated,sizeof repeated[0]));assert(!memcmp(actual,repeated,sizeof actual));
            fprintf(stderr,"[UNIFORM CAPACITY] changed=%u stable=%llu total=%llu; original pixels passed\n",
                changed,(unsigned long long)stable_submits,1ull);
            if(last)nvk_image_destroy(last);if(big)nvk_image_destroy(big);
            constants.c0[0][0]=0;pixel.stipple_pattern[31]=0;extra_constants[0]=extra_geometry[0]=0;
        }
    }

    /* Physical buffer growth and reuse still invalidate the original range.
     * The unused payload tail exercises capacity without changing geometry. */
    const size_t large_bytes=17*1024*1024;
    void *large=resource(calloc(1,large_bytes));memcpy(large,vertices,sizeof vertices);
    draw.vertices=large;draw.vertex_bytes=large_bytes;draw.upload_generation=NULL;draw.upload_offset=NULL;
    query=draw.query;draw.query=NULL;
    for(unsigned i=0;i<9;i++)ok(nvk_draw(&draw));
    /* An idle ring segment can lack space without containing GPU work.
     * Only the real draw should advance the submission count. Active ring
     * rollover above and completed rollover here both preserve the pixels. */
    ok(nvk_wait(nvk_fence()));
    for(unsigned i=0;i<8;i++) {
        uint64_t submitted=g_nvk_timings[4];
        ok(nvk_draw(&draw));assert(g_nvk_timings[4]==submitted);
        ok(nvk_wait(nvk_fence()));assert(g_nvk_timings[4]==submitted+1);
    }

    draw.vertices=vertices;draw.vertex_bytes=sizeof vertices;draw.query=query;
    draw.upload_generation=&generation;draw.upload_offset=&upload_offset;
    ok(nvk_draw(&draw));assert(draw.uploaded==1);
    ok(nvk_query_result(draw.query,&samples,1)==1);assert(samples==0);free(large);
    /* Two draws with different clipping constants must keep both immutable
     * uniform ranges while sharing their descriptors in one submission. */
    query=draw.query;draw.query=NULL;draw.depth_test=draw.depth_write=0;
    ok(nvk_image_clear(color,black));
    pixel.bounds[0]=0;pixel.bounds[2]=16;ok(nvk_draw(&draw));
    pixel.bounds[0]=16;pixel.bounds[2]=32;ok(nvk_draw(&draw));
    ok(nvk_image_read(color,repeated,sizeof repeated[0]));
    assert(!memcmp(actual,repeated,sizeof actual));draw.query=query;
    /* Nonblocking query observation shares original completed serial state. */
    pixel.bounds[0]=0;pixel.bounds[2]=32;draw.depth_test=draw.depth_write=draw.stencil=0;
    for(unsigned query_case=0;query_case<3;query_case++) {
        ok(nvk_wait(nvk_fence()));
        NvkQuery *probe=resource(nvk_query_create());draw.query=probe;
        ok(nvk_image_clear(color,black));ok(nvk_draw(&draw));assert(nvk_submit());
        if(query_case==0) {
            ULONGLONG deadline=GetTickCount64()+5000;uint64_t result=0;int ready;
            do {ready=nvk_query_result(probe,&result,0);ok(ready>=0);
                if(!ready){assert(GetTickCount64()<deadline);SwitchToThread();}
            } while(!ready);
            assert(result==24*16);
        } else if(query_case==2) {
            uint64_t result=0;ok(nvk_query_result(probe,&result,1)==1);assert(result==24*16);
            ok(nvk_draw(&draw));assert(nvk_submit());
        }
        uint64_t before_destroy=g_nvk_timings[5];nvk_query_destroy(probe);draw.query=NULL;
        uint64_t expected=before_destroy+(query_case!=0);
        if(g_nvk_timings[5]!=expected) {
            fprintf(stderr,"[QUERY TIMELINE] case=%u waits=%llu expected=%llu\n",query_case,
                (unsigned long long)g_nvk_timings[5],(unsigned long long)expected);exit(5);
        }
        assert(g_nvk_timings[5]==expected);
        ok(nvk_image_read(color,repeated,sizeof repeated[0]));assert(!memcmp(actual,repeated,sizeof actual));
    }
    draw.query=query;
    fprintf(stderr,"[QUERY TIMELINE] final query384, nonblocking observation/destroy and unobserved/reused waits passed\n");
    /* Unused modules have no pipeline to retire. Their destruction must not
     * submit or wait for this unrelated pending original draw. */
    pixel.bounds[0]=0;pixel.bounds[2]=32;draw.query=NULL;
    ok(nvk_image_clear(color,black));ok(nvk_draw(&draw));
    NvkShader *vs_unused=resource(nvk_shader_create(d3d8_shaders_nv2a_output_source(),"main",VK_SHADER_STAGE_VERTEX_BIT));
    NvkShader *ps_unused=resource(nvk_shader_create(hlsl,"main",VK_SHADER_STAGE_FRAGMENT_BIT));
    uint64_t no_match_submits=g_nvk_timings[4],no_match_waits=g_nvk_timings[5];
    nvk_shader_destroy(ps_unused);nvk_shader_destroy(vs_unused);
    if(g_nvk_timings[4]!=no_match_submits || g_nvk_timings[5]!=no_match_waits) {
        fprintf(stderr,"[MODULE NO MATCH] unexpected submit/wait: %llu/%llu -> %llu/%llu\n",
            (unsigned long long)no_match_submits,(unsigned long long)no_match_waits,
            (unsigned long long)g_nvk_timings[4],(unsigned long long)g_nvk_timings[5]);exit(5);
    }
    assert(g_nvk_timings[4]==no_match_submits && g_nvk_timings[5]==no_match_waits);
    ok(nvk_image_read(color,repeated,sizeof repeated[0]));
    assert(!memcmp(actual,repeated,sizeof actual));draw.query=query;
    fprintf(stderr,"[MODULE NO MATCH] pending draw retained without submit/wait; original pixels passed\n");

    /* Retiring a transfer-only image leaves the active draw's descriptors valid. */
    draw.query=NULL;
    NvkImage *transfer=resource(nvk_image_create(8,8,1,VK_FORMAT_R8G8B8A8_UNORM,0));
    ok(nvk_image_clear(transfer,black));
    ok(nvk_wait(nvk_submit()));
    ok(nvk_image_clear(color,black));ok(nvk_draw(&draw));
    uint64_t descriptor_count=g_nvk_timings[6];
    nvk_image_destroy(transfer);
    ok(nvk_draw(&draw));
    if(g_nvk_timings[6]!=descriptor_count) {
        fprintf(stderr,"[IMAGE DESCRIPTORS] retiring a transfer-only image reallocated descriptors\n");exit(5);
    }
    ok(nvk_image_read(color,repeated,sizeof repeated[0]));
    assert(!memcmp(actual,repeated,sizeof actual));

    /* Retiring a sampled image must preserve bindings that do not reference it. */
    const char *sample_source=
        "Texture2D<float4> source : register(t0);"
        "float4 main() : SV_Target { return source.Load(int3(0,0,0)); }";
    NvkShader *sample_shader=resource(nvk_shader_create(sample_source,"main",VK_SHADER_STAGE_FRAGMENT_BIT));
    NvkImage *sampled=resource(nvk_image_create(1,1,1,VK_FORMAT_R8G8B8A8_UNORM,0));
    const float red[4]={1,0,0,1};ok(nvk_image_clear(sampled,red));
    NvkDraw textured=draw;textured.pixel=sample_shader;textured.textures[0].image=sampled;
    ok(nvk_image_clear(color,black));ok(nvk_draw(&textured));
    ok(nvk_image_read(color,repeated,sizeof repeated[0]));
    assert(repeated[10][10]==0xffff0000u);
    ok(nvk_image_clear(color,black));ok(nvk_draw(&draw));
    descriptor_count=g_nvk_timings[6];
    nvk_image_destroy(sampled);
    ok(nvk_draw(&draw));
    assert(g_nvk_timings[6]==descriptor_count);
    ok(nvk_image_read(color,repeated,sizeof repeated[0]));
    assert(!memcmp(actual,repeated,sizeof actual));
    /* New views need new bindings even when the driver recycles an old handle. */
    const float green_sample[4]={0,1,0,1};
    for(unsigned i=0;i<8;i++) {
        NvkImage *next=resource(nvk_image_create(1,1,1,VK_FORMAT_R8G8B8A8_UNORM,0));
        ok(nvk_image_clear(next,(i&1)?red:green_sample));
        textured.textures[0].image=next;
        descriptor_count=g_nvk_timings[6];
        ok(nvk_draw(&textured));
        assert(g_nvk_timings[6]==descriptor_count+1);
        ok(nvk_draw(&textured));
        assert(g_nvk_timings[6]==descriptor_count+1);
        ok(nvk_image_read(color,repeated,sizeof repeated[0]));
        assert(repeated[10][10]==((i&1)?0xffff0000u:0xff00ff00u));
        nvk_image_destroy(next);
    }
    nvk_shader_destroy(sample_shader);draw.query=query;
    fprintf(stderr,"[IMAGE DESCRIPTORS] unrelated bindings retained, replacement views sampled independently, pixels match\n");
    /* Retiring one module preserves another pipeline across submitted and
     * pending draws. Both pairs use the original shaders and pixel contract. */
    NvkShader *vs_other=resource(nvk_shader_create(d3d8_shaders_nv2a_output_source(),"main",VK_SHADER_STAGE_VERTEX_BIT));
    NvkShader *ps_other=resource(nvk_shader_create(hlsl,"main",VK_SHADER_STAGE_FRAGMENT_BIT));
    pixel.bounds[0]=0;pixel.bounds[2]=32;draw.vertex=vs_other;draw.pixel=ps_other;draw.query=NULL;
    ok(nvk_image_clear(color,black));ok(nvk_draw(&draw));assert(nvk_submit());
    nvk_shader_destroy(ps);ps=NULL;
    ok(nvk_image_clear(color,black));ok(nvk_draw(&draw));
    nvk_shader_destroy(vs);vs=NULL;
    ok(nvk_image_read(color,repeated,sizeof repeated[0]));
    assert(!memcmp(actual,repeated,sizeof actual));
    ok(nvk_image_clear(color,black));ok(nvk_draw(&draw));
    ok(nvk_image_read(color,repeated,sizeof repeated[0]));
    assert(!memcmp(actual,repeated,sizeof actual));
    vs=vs_other;ps=ps_other;draw.query=query;
    /* Distinct ranges with the same bucket hash must get separate sets.
     * Revisit the keys after growth without allocating replacement sets. */
    {
        NvkDraw ranges=draw;
        ranges.query=0;
        ranges.depth_test=ranges.depth_write=0;
        ranges.uniform_count=5;
        uint32_t block[100][4]={0};
        const uint64_t start_sets=g_nvk_timings[6];
        ok(nvk_image_clear(color,black));
        for(unsigned pass=0;pass<2;pass++) {
            for(unsigned i=0;i<32;i++) {
                ranges.uniforms[3]=(NvkUniform){block,(4+3*i)*16,2};
                ranges.uniforms[4]=(NvkUniform){block,(36-i)*16,3};
                ok(nvk_draw(&ranges));
            }
            assert(g_nvk_timings[6]==start_sets+32);
        }
        ok(nvk_image_read(color,repeated,sizeof repeated[0]));
        assert(!memcmp(actual,repeated,sizeof actual));
        fprintf(stderr,"[DESCRIPTOR COLLISION] 32 distinct ranges, reused sets and pixels passed\n");
    }
    /* The original program producer shares one block at bindings 1 and 9.
     * Keep dynamic pixel data correct while aliases use the same upload. */
    {
        NvkDraw shared_draw=draw;shared_draw.query=NULL;
        shared_draw.depth_test=shared_draw.depth_write=0;
        shared_draw.uniforms[3]=(NvkUniform){&constants,sizeof constants,1};
        shared_draw.uniforms[4]=(NvkUniform){&constants,sizeof constants,9};
        shared_draw.uniform_count=5;
        /* The same pointer can name both a prefix and a complete block.
         * Exercise the last slot with an alias of the complete block. */
        for(unsigned pass=0;pass<4;pass++) {
            if(pass==2) {
                shared_draw.uniforms[2]=(NvkUniform){&pixel,16,10};
                shared_draw.uniforms[5]=(NvkUniform){&pixel,sizeof pixel,2};
                shared_draw.uniforms[6]=(NvkUniform){&pixel,16,3};
                shared_draw.uniforms[7]=draw.uniforms[2];
                shared_draw.uniform_count=8;
            }
            unsigned wide=pass&1;
            pixel.bounds[0]=0;pixel.bounds[2]=wide?32:16;
            ok(nvk_image_clear(color,black));
            uint64_t copied=g_nvk_timings[7];ok(nvk_draw(&shared_draw));
            size_t stream=shared_draw.uploaded?shared_draw.vertex_bytes+(shared_draw.indices?shared_draw.count*4:0):0;
            size_t prefix=pass>=2?16:0;
            assert(g_nvk_timings[7]-copied<=stream+sizeof screen+sizeof constants+sizeof pixel+prefix);
            ok(nvk_image_read(color,repeated,sizeof repeated[0]));
            for(unsigned y=0;y<24;y++)for(unsigned x=0;x<32;x++)
                assert(repeated[y][x]==(x<(wide?32u:16u)?actual[y][x]:0xff000000u));
        }
        pixel.bounds[0]=0;pixel.bounds[2]=32;
        fprintf(stderr,"[SHARED UNIFORM] bindings 1/9, dynamic pixels and unique upload-byte bound passed\n");
    }

    HWND window=CreateWindowExW(0,L"STATIC",L"NINE direct Vulkan test",WS_OVERLAPPEDWINDOW,0,0,160,128,NULL,NULL,GetModuleHandleW(NULL),NULL);
    assert(window);
    CRITICAL_SECTION recording_lock;
    InitializeCriticalSection(&recording_lock);

    NvkImage *pending_color=resource(nvk_image_create(4,4,1,VK_FORMAT_B8G8R8A8_UNORM,0));
    const float pending_fill[4]={1,0,0,1};
    uint64_t pending_fence=0,upload_fence=0;
    for(unsigned i=0;i<6;i++) {
        unsigned w=i<3?128:96,h=i<3?96:72;
        SetWindowPos(window,NULL,0,0,w,h,SWP_NOMOVE|SWP_NOACTIVATE|SWP_NOZORDER);
        RECT client;GetClientRect(window,&client);int32_t bounds[4]={0,0,client.right,client.bottom};
        EnterCriticalSection(&recording_lock);
        if(i==0) {
            ok(nvk_image_clear(pending_color,pending_fill));
            pending_fence=nvk_fence();
        } else if(i==1) {
            uint32_t restored_pixels[24][32];
            for(unsigned y=0;y<24;y++)for(unsigned x=0;x<32;x++)restored_pixels[y][x]=0xff0000ffu;
            ok(nvk_image_upload(color,restored_pixels,sizeof restored_pixels[0]));
            upload_fence=nvk_fence();
        }
        int presented=2;
        for(unsigned retry=0;retry<100 && presented==2;retry++) {
            presented=nvk_window_present(window,color,client.right,client.bottom,bounds,i%2,&recording_lock);
            if(presented==2)Sleep(1);
        }
        ok(presented==1);
        if(i<2) {
            ok(nvk_image_clear(pending_color,pending_fill));
            /* Window-only work leaves the other recording open. An uploaded
             * front image must instead submit its producer before presenting. */
            if(i==0)assert(nvk_fence()==pending_fence);
            else assert(nvk_fence()==upload_fence+1);
        }
        LeaveCriticalSection(&recording_lock);
    }
    ok(nvk_wait(nvk_fence()));
    nvk_image_destroy(pending_color);
    EnterCriticalSection(&recording_lock);
    nvk_window_close();
    LeaveCriticalSection(&recording_lock);
    DeleteCriticalSection(&recording_lock);
    DestroyWindow(window);
    nvk_query_destroy(draw.query);nvk_shader_destroy(ps);nvk_shader_destroy(vs);
    nvk_image_destroy(depth);nvk_image_destroy(color);
}
static void check_image_retirement(void) {
    const float red[4]={1,0,0,1};
    const int32_t bounds[4]={0,0,8,8};
    const VkFormat format=VK_FORMAT_R8G8B8A8_UNORM;
    NvkImage *unused=resource(nvk_image_create(8,8,1,format,0));
    NvkImage *older=resource(nvk_image_create(8,8,1,format,0));
    NvkImage *source=resource(nvk_image_create(8,8,1,format,0));
    NvkImage *copy=resource(nvk_image_create(8,8,1,format,0));
    ok(nvk_image_clear(older,red));
    const uint64_t earlier=nvk_submit();
    assert(earlier);

    ok(nvk_image_clear(source,red));
    const uint64_t pending=nvk_fence();
    assert(pending>earlier && nvk_completed(pending,0)==0);
    nvk_image_destroy(unused);
    assert(nvk_completed(pending,0)==0);
    nvk_image_destroy(older);
    assert(nvk_completed(earlier,0)==1 && nvk_completed(pending,0)==0);

    ok(nvk_image_copy(source,copy,bounds,0));
    ok(nvk_wait(nvk_submit()));
    // The new copy reads source without changing its transfer-source layout.
    ok(nvk_image_copy(source,copy,bounds,0));
    const uint64_t last_use=nvk_fence();
    assert(nvk_completed(last_use,0)==0);
    nvk_image_destroy(source);
    assert(nvk_completed(last_use,0)==1);

    uint32_t pixels[8*8];
    ok(nvk_image_read(copy,pixels,8*4));
    for(unsigned i=0;i<8*8;i++)assert(pixels[i]==0xff0000ffu);
    nvk_image_destroy(copy);
    fprintf(stderr,"[IMAGE RETIREMENT] unrelated work stays pending and the same-layout copy completes\n");
}
static void check_sampler_pixels(void) {
    const char *vs="float4 main(float4 position : POSITION) : SV_Position { return position; }";
    const char *ps="Texture2D<float4> inputTexture : register(t0);"
                   "SamplerState sourceSampler : register(s0);"
                   "float4 main() : SV_Target { return inputTexture.SampleLevel(sourceSampler,float2(1.625,0.5),0); }";
    NvkShader *vertex=resource(nvk_shader_create(vs,"main",VK_SHADER_STAGE_VERTEX_BIT));
    NvkShader *pixel=resource(nvk_shader_create(ps,"main",VK_SHADER_STAGE_FRAGMENT_BIT));
    NvkImage *target=resource(nvk_image_create(4,4,1,VK_FORMAT_B8G8R8A8_UNORM,0));
    NvkImage *texture=resource(nvk_image_create(1,1,1,VK_FORMAT_B8G8R8A8_UNORM,0));
    const uint32_t green=0xff00ff00u;
    ok(nvk_image_upload(texture,&green,4));
    const float vertices[3][4]={{-1,-1,.5f,1},{3,-1,.5f,1},{-1,3,.5f,1}};
    NvkDraw draw={.color=target,.vertex=vertex,.pixel=pixel,.vertices=vertices,.vertex_bytes=sizeof vertices,
                  .stride=16,.count=3,.draw_count=3,.attribute_count=1,.topology=VK_PRIMITIVE_TOPOLOGY_TRIANGLE_LIST,
                  .color_mask=0xf,.depth_compare=VK_COMPARE_OP_ALWAYS};
    draw.attributes[0]=(VkVertexInputAttributeDescription){0,0,VK_FORMAT_R32G32B32A32_SFLOAT,0};
    draw.textures[0]=(NvkTexture){.image=texture,.u=VK_SAMPLER_ADDRESS_MODE_CLAMP_TO_EDGE,
        .v=VK_SAMPLER_ADDRESS_MODE_CLAMP_TO_EDGE,.w=VK_SAMPLER_ADDRESS_MODE_REPEAT,.filter=VK_FILTER_NEAREST};
    uint32_t pixels[16],sample=green;
    const uint32_t red_blocks[]={0x0000f800u,0};
    const uint32_t clear_blocks[]={0x001f0000u,0xffffffffu};
    const uint32_t alpha_blocks[]={0x00026428u,0u,0xf800001fu,0xffffffffu};
    for(unsigned trial=0;trial<16;++trial) {
        if(trial==4) {
            ok(nvk_image_upload_dxt(texture,red_blocks,sizeof red_blocks,NVK_DXT1));
            sample=0xffff0000u;
        } else if(trial==8) {
            ok(nvk_image_upload_dxt(texture,clear_blocks,sizeof clear_blocks,NVK_DXT1));
            sample=0;
        } else if(trial==12) {
            ok(nvk_image_upload_dxt(texture,alpha_blocks,sizeof alpha_blocks,NVK_DXT5));
            sample=0x34aa0055u;
        }
        draw.textures[0].u=(trial%4)==3 ? VK_SAMPLER_ADDRESS_MODE_CLAMP_TO_BORDER : VK_SAMPLER_ADDRESS_MODE_CLAMP_TO_EDGE;
        const float v=(trial%4)>=2?1.0f:0.0f;
        for(unsigned channel=0;channel<4;++channel)draw.textures[0].border[channel]=v;
        if((trial%4)==1)draw.textures[0].border[3]=1;
        ok(nvk_draw(&draw));ok(nvk_image_read(target,pixels,16));
        for(unsigned i=0;i<16;++i)assert(pixels[i]==((trial%4)==3?0xffffffffu:sample));
    }
    /* A shader reading the original vertex number must see IDs 0 through 2
     * even when a second upload starts a whole number of rows later. */
    const char *id_vs="float4 main(float4 p:POSITION,uint id:SV_VertexID):SV_Position {"
                      "return id<3?p:float4(0,0,0,1);}";
    draw.vertex=resource(nvk_shader_create(id_vs,"main",VK_SHADER_STAGE_VERTEX_BIT));
    const float black[4]={0,0,0,1};
    ok(nvk_image_clear(target,black));
    draw.color_mask=0;
    ok(nvk_draw(&draw));
    draw.color_mask=15;
    ok(nvk_draw(&draw));
    ok(nvk_image_read(target,pixels,16));
    for(unsigned i=0;i<16;++i)assert(pixels[i]==0xffffffffu);
    nvk_shader_destroy(draw.vertex);
    nvk_image_destroy(texture);nvk_image_destroy(target);
    nvk_shader_destroy(pixel);nvk_shader_destroy(vertex);
    fprintf(stderr,"[SAMPLER PIXELS] 256 Vulkan pixels passed for unused and sampled border colors\n");
}

int check_direct_vulkan(const char *compiler) {
    wchar_t path[2048];assert(MultiByteToWideChar(CP_ACP,0,compiler,-1,path,2048)>0);
    _putenv_s("RECOMP_GPU_TIMING","1");
    ok(nvk_initialize(path));
    assert(d3d8_GetD3D11Device()==NULL);
    check_original_shaders();check_images();check_original_draw();
    check_image_retirement();check_sampler_pixels();
    assert(d3d8_GetD3D11Device()==NULL);nvk_shutdown();
    fprintf(stderr,"[VULKAN NATIVE] original shader generation, actual pixels, pitch/copy, depth/stencil, exact occlusion completion and window presentation passed without a D3D device\n");
    return 0;
}
