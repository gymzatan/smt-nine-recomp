struct SeedModule {
    ShaderDigest key;
    uint32_t stage;
    char entry[64];
};
struct SeedPipeline {
    uint32_t vertex,geometry,pixel;
    uint32_t stride,topology,color_format,depth_format,attribute_count,color_mask,blend;
    uint32_t source_blend,destination_blend,blend_op;
    VkVertexInputAttributeDescription attributes[16];
};
struct SeedHeader {
    ShaderDigest compiler;
    uint32_t modules,pipelines;
};
static_assert(sizeof(SeedModule)==100 && sizeof(SeedPipeline)==308 && sizeof(SeedHeader)==40,
              "Embedded Vulkan pipeline seed layout differs");

struct SeedModules {
    std::vector<NvkShader> values;
    ~SeedModules() {
        if(values.empty())return;
        // Roll back a partial preparation before destroying its shader modules.
        retire_pipelines();
        for(const auto &shader:values)
            if(shader.module)vkDestroyShaderModule(context.device,shader.module,nullptr);
    }
};
void prepare_pipeline_seed(const ShaderDigest *cache_digest) {
    const HRSRC resource=FindResourceW(nullptr,L"SMT9_VULKAN_PIPELINES",MAKEINTRESOURCEW(10));
    if(!resource || bundled_shaders.empty())return;
    const auto length=SizeofResource(nullptr,resource);
    const auto handle=LoadResource(nullptr,resource);
    const auto *data=handle?static_cast<const uint8_t *>(LockResource(handle)):nullptr;
    if(!data || length<sizeof(SeedHeader))return;
    ShaderDigest seed;
    if(!shader_digest(data,length,seed))return;
    const bool prepared_cache=cache_digest && pipeline_seed_matches(*cache_digest,seed);
    SeedHeader header;
    std::memcpy(&header,data,sizeof header);
    if(header.compiler!=context.shader_compiler_digest || !header.modules || !header.pipelines ||
       sizeof header+uint64_t(header.modules)*sizeof(SeedModule)+
           uint64_t(header.pipelines)*sizeof(SeedPipeline)!=length)return;
    std::vector<SeedModule> modules(header.modules);
    std::vector<SeedPipeline> recipes(header.pipelines);
    std::memcpy(modules.data(),data+sizeof header,modules.size()*sizeof(SeedModule));
    std::memcpy(recipes.data(),data+sizeof header+modules.size()*sizeof(SeedModule),
                recipes.size()*sizeof(SeedPipeline));
    constexpr uint32_t no_geometry=UINT32_MAX;
    const auto valid_stage=[&](uint32_t id,uint32_t stage) {
        return id<modules.size() && modules[id].stage==stage;
    };
    for(const auto &recipe:recipes) {
        if(!valid_stage(recipe.vertex,VK_SHADER_STAGE_VERTEX_BIT) ||
           !valid_stage(recipe.pixel,VK_SHADER_STAGE_FRAGMENT_BIT) ||
           (recipe.geometry!=no_geometry && !valid_stage(recipe.geometry,VK_SHADER_STAGE_GEOMETRY_BIT)) ||
           recipe.attribute_count>std::size(recipe.attributes))return;
        for(uint32_t i=0;i<recipe.attribute_count;i++) {
            const auto &a=recipe.attributes[i];
            if(a.binding>1 || (a.binding==1 && (a.format!=VK_FORMAT_R32G32B32A32_SFLOAT ||
               a.offset%16 || a.offset>=16*std::size(recipe.attributes))))return;
        }
    }

    SeedModules shaders;
    shaders.values.resize(modules.size());
    for(size_t i=0;i<modules.size();i++) {
        const auto &input=modules[i];
        auto &shader=shaders.values[i];
        const auto *end=static_cast<const char *>(std::memchr(input.entry,0,sizeof input.entry));
        const auto bundled=bundled_shaders.find(input.key);
        if(!end || end==input.entry || bundled==bundled_shaders.end())return;
        shader.code=bundled->second;
        shader.stage=static_cast<VkShaderStageFlagBits>(input.stage);
        shader.entry.assign(input.entry,end);
        shader.cache_key=input.key;
    }
    for(auto &shader:shaders.values) {
        VkShaderModuleCreateInfo info{VK_STRUCTURE_TYPE_SHADER_MODULE_CREATE_INFO};
        info.codeSize=shader.code.size()*sizeof(uint32_t);info.pCode=shader.code.data();
        CHECK(vkCreateShaderModule(context.device,&info,nullptr,&shader.module));
        reflect_shader(&shader);
        shader.prepared=true;
    }
    for(const auto &recipe:recipes) {
        NvkImage color{},depth{};
        color.format=static_cast<VkFormat>(recipe.color_format);
        depth.format=static_cast<VkFormat>(recipe.depth_format);
        NvkDraw draw{};
        draw.color=&color;
        if(depth.format!=VK_FORMAT_UNDEFINED)draw.depth=&depth;
        draw.vertex=&shaders.values[recipe.vertex];
        if(recipe.geometry!=no_geometry)draw.geometry=&shaders.values[recipe.geometry];
        draw.pixel=&shaders.values[recipe.pixel];
        draw.stride=recipe.stride;
        draw.topology=static_cast<VkPrimitiveTopology>(recipe.topology);
        draw.attribute_count=recipe.attribute_count;
        std::copy_n(recipe.attributes,recipe.attribute_count,draw.attributes);
        // The pipeline key and vertex input both depend on the current-attribute stream.
        for(uint32_t i=0;i<draw.attribute_count;i++) {
            const auto &a=draw.attributes[i];
            if(a.binding==1)draw.current_bytes=std::max(draw.current_bytes,a.offset+16u);
        }
        draw.color_mask=recipe.color_mask;
        draw.blend=recipe.blend;
        draw.source_blend=static_cast<VkBlendFactor>(recipe.source_blend);
        draw.destination_blend=static_cast<VkBlendFactor>(recipe.destination_blend);
        draw.blend_op=static_cast<VkBlendOp>(recipe.blend_op);
        pipeline(draw);
    }
    // Retain the same shader handles used in the pipeline keys so the first draw can reuse them.
    prepared_shaders.swap(shaders.values);
    for(const auto &module:modules)bundled_shaders.erase(module.key);
    pipeline_seed_digest=seed;
    pipeline_seed_ready=true;
    if(!prepared_cache && !pipeline_cache_path.empty()) {
        PipelineCacheGuard guard;
        pipeline_cache_save_locked();
    }
    std::fprintf(stderr,"[GPU Vulkan native] prepared %u recorded pipelines\n",header.pipelines);
}

