#ifndef NINE_NV2A_VULKAN_H
#define NINE_NV2A_VULKAN_H
#include <stdint.h>
#include <stddef.h>
#include <wchar.h>
#include "vulkan/vulkan_core.h"

#ifdef __cplusplus
extern "C" {
#endif

typedef struct NvkImage NvkImage;
typedef struct NvkShader NvkShader;
typedef struct NvkQuery NvkQuery;

/* Callers serialize this device with the original graphics-context lock.
 * These handles contain Vulkan resources only; no D3D device is created. */
int nvk_initialize(const wchar_t *compiler_path);
const char *nvk_error(void);
void nvk_shutdown(void);
/* Best-effort normal-exit snapshot; never waits for the renderer or GPU. */
void nvk_save_pipeline_cache(void);
uint64_t nvk_submit(void);
uint64_t nvk_fence(void);
int nvk_wait(uint64_t serial);
/* Without submit_pending, only already submitted commands can complete. */
int nvk_completed(uint64_t serial,int submit_pending);

NvkImage *nvk_image_create(unsigned width,unsigned height,unsigned layers,
                          VkFormat format,int cube);
/* Volume slices are z-major, each containing height rows at the upload/read pitch. */
NvkImage *nvk_image_create_volume(unsigned width,unsigned height,unsigned depth,VkFormat format);
VkFormat nvk_image_format(const NvkImage *image);
void nvk_image_destroy(NvkImage *image);
/* Depth reconstruction only: consumes previous after its original release wait.
 * Returned allocation has no valid guest content and requires the original upload/clear. */
NvkImage *nvk_depth_image_replace(NvkImage *previous,unsigned width,unsigned height);
int nvk_image_upload(NvkImage *image,const void *pixels,size_t pitch);
/* Fill packed rows immediately. The writer must not call into this device. */
typedef void (*NvkTextureWriter)(void *destination,size_t pitch,const void *source);
int nvk_image_upload_written(NvkImage *image,NvkTextureWriter write,const void *source);
/* The base-level blocks are decoded to the original BGRA bytes. */
typedef enum NvkDxtFormat { NVK_DXT1, NVK_DXT5 } NvkDxtFormat;
int nvk_image_upload_dxt(NvkImage *image,const void *blocks,size_t bytes,NvkDxtFormat format);
int nvk_image_read(NvkImage *image,void *pixels,size_t pitch);
/* Read the same [left, top, right, bottom) rectangle of every layer or slice. */
int nvk_image_read_rect(NvkImage *image,void *pixels,size_t pitch,const int32_t bounds[4]);
enum { NVK_COLOR_READ_COUNT = 4 };
typedef struct NvkImageRead {
    NvkImage *image;
    int32_t bounds[4];
    void *destination;
    size_t pitch;
    void (*publish)(void *destination,const void *packed_rows,size_t row_bytes);
} NvkImageRead;
/* Publish in request order after one completion wait. A publisher consumes
 * staging rows synchronously and must not call back into this device. */
int nvk_images_read(const NvkImageRead *reads,unsigned count);
/* Reads return tightly packed float/stencil tuples at (x*read_step,y*read_step).
 * Image dimensions must be divisible by read_step; uploads require step 1. */
int nvk_depth_transfer(NvkImage *image,void *pixels,int upload,unsigned read_step);
/* Publish the mapped float-depth and byte-stencil planes after the original wait.
 * Rows contain physical_width pixels; consume synchronously without device calls. */
typedef void (*NvkDepthPublisher)(void *destination,const void *depth,const void *stencil,size_t physical_width,unsigned read_step);
int nvk_depth_read_published(NvkImage *image,void *destination,unsigned read_step,NvkDepthPublisher publish);
/* Read logical rectangles of one image using one transfer and one wait.
 * Unrequested planes are passed to the publisher as NULL. */
enum { NVK_DEPTH_READ_COUNT = 3 };
typedef struct NvkDepthRead {
    unsigned x,y,width,height;
    VkImageAspectFlags aspects;
    void *destination;
    NvkDepthPublisher publish;
} NvkDepthRead;
int nvk_depth_read_regions(NvkImage *image,const NvkDepthRead *reads,unsigned count,unsigned read_step);
int nvk_depth_stencil_upload_written(NvkImage *image,NvkTextureWriter write,const void *source);
int nvk_image_clear(NvkImage *image,const float rgba[4]);
int nvk_depth_clear(NvkImage *image,VkImageAspectFlags aspects,float depth,
                    unsigned stencil,const int32_t bounds[4]);
int nvk_image_copy(NvkImage *source,NvkImage *destination,
                   const int32_t bounds[4],int linear);
int nvk_image_copy_rect(NvkImage *source,NvkImage *destination,
                        const int32_t source_bounds[4],const int32_t destination_bounds[4],int linear);

/* Source is emitted by the existing NV2A translators. Binding namespaces are
 * VS b0..3, GS b9..10, PS b16..17, textures t24..27, samplers s28..31. */
NvkShader *nvk_shader_create(const char *source,const char *entry,
                             VkShaderStageFlagBits stage);
void nvk_shader_destroy(NvkShader *shader);
typedef struct NvkVertexStreams {
    uint32_t current_slots,stride,offsets[16];
} NvkVertexStreams;
/* Current slots index the packed row in ascending mask order. Their mask
 * and the validated packed28 format determine the FIFO's byte offsets. */
unsigned nvk_shader_vertex_attributes(NvkShader *shader,uint32_t input_mask,
                                      const NvkVertexStreams *split,
                                      VkVertexInputAttributeDescription attributes[16]);
/* Same device's support for float4 position, BGRA UNORM and float2 UV. */
int nvk_packed28_vertex_input_supported(void);

typedef struct NvkUniform {
    const void *data;
    size_t bytes;
    unsigned binding;
} NvkUniform;
typedef struct NvkTexture {
    NvkImage *image;
    VkSamplerAddressMode u,v,w;
    VkFilter filter;
    float border[4];
} NvkTexture;
typedef struct NvkDraw {
    NvkImage *color,*depth;
    NvkShader *vertex,*geometry,*pixel;
    const void *vertices;
    size_t vertex_bytes;
    unsigned stride,count;
    unsigned draw_first,draw_count;
    const uint32_t *indices;
    /* Called synchronously only when this draw must upload index bytes. */
    void (*prepare_indices)(void *context);
    void *indices_context;
    /* Existing converted-vertex cache owns these range identities. */
    uint64_t *upload_generation;
    uint32_t *upload_offset;
    unsigned uploaded,upload_started;
    VkPrimitiveTopology topology;
    unsigned attribute_count;
    VkVertexInputAttributeDescription attributes[16];
    unsigned uniform_count;
    NvkUniform uniforms[12];
    NvkTexture textures[4];
    VkBool32 depth_test,depth_write,blend,stencil,wireframe;
    VkCompareOp depth_compare;
    VkStencilOpState stencil_state;
    VkBlendFactor source_blend,destination_blend;
    VkBlendOp blend_op;
    VkBool32 logic;
    VkLogicOp logic_op;
    VkColorComponentFlags color_mask;
    NvkQuery *query;
    /* Appended float4 current attributes share the original vertex upload. */
    uint32_t current_bytes;
} NvkDraw;
/* For a filled strip whose vertices snap to one guest X column, check the
 * actual viewport and raster sample positions before omitting the draw. */
int nvk_fill_column_misses_samples(const NvkImage *color,unsigned guest_width,unsigned column_x16);
int nvk_draw(NvkDraw *draw);
/* The FIFO builds one non-indexed strip directly in the upload arena. Keep
 * its range live from the guest snapshot through command recording. */
typedef struct NvkVertexSnapshot {
    void *mapped;
    uint64_t generation;
    uint32_t offset;
} NvkVertexSnapshot;
int nvk_begin_vertex_snapshot(NvkVertexSnapshot *snapshot,size_t bytes);
void nvk_end_vertex_snapshot(NvkVertexSnapshot *snapshot);
/* Read the actual host-visible upload selected by its existing range identity. */
int nvk_read_upload(uint64_t generation,uint32_t offset,void *output,size_t bytes);
NvkQuery *nvk_query_create(void);
int nvk_query_result(NvkQuery *query,uint64_t *samples,int wait);
void nvk_query_destroy(NvkQuery *query);
/* One window thread owns presentation and close. Enter with the recording
 * lock held once; the driver present releases and then reacquires it.
 * 0 fails, 1 presents, 2 retains the request for the existing retry. */
struct _RTL_CRITICAL_SECTION;
int nvk_window_present(void *window,NvkImage *image,unsigned width,
                        unsigned height,const int32_t bounds[4],int vsync,
                        struct _RTL_CRITICAL_SECTION *recording_lock);
void nvk_window_close(void);

#ifdef __cplusplus
}
#endif
#endif
