#include <xmmintrin.h>
#include <stdio.h>
#include <stdlib.h>
#include "recomp_types.h"
#include "xbox_memory_layout.h"
#include <math.h>
#include "kernel/kernel.h"
#include "font_assets.h"

extern unsigned smt9_game_refresh_hz(void);
extern uint64_t xbox_ReadTimeStampCounter(void);
/* The host process owns this timer for the original game frame loop,
 * including the main guest root started by a cold checkpoint. */
static HANDLE s_frame_wait_timer;

int smt9_frame_wait_init(void)
{
    s_frame_wait_timer = CreateWaitableTimerW(NULL, FALSE, NULL);
    if (!s_frame_wait_timer)
        fprintf(stderr, "[BOOT] frame timer creation failed: %lu\n", GetLastError());
    return s_frame_wait_timer != NULL;
}

void smt9_frame_wait_shutdown(void)
{
    CloseHandle(s_frame_wait_timer);
    s_frame_wait_timer = NULL;
}

void smt9_game_frame_begin(void)
{
    uint64_t previous=(uint64_t)MEM32(0x00557228u)|((uint64_t)MEM32(0x0055722Cu)<<32);
    uint64_t period=733333333ull/smt9_game_refresh_hz();
    uint64_t deadline=previous-previous%period+period;
    uint64_t now=xbox_ReadTimeStampCounter();
    if(now>=deadline)return;
    guest_cpu_part();
    do{
        LARGE_INTEGER delay;
        delay.QuadPart = -(LONGLONG)(((deadline - now) * 10000000ull + 733333332ull) / 733333333ull);
        if (!SetWaitableTimer(s_frame_wait_timer, &delay, 0, NULL, NULL, FALSE) ||
            WaitForSingleObject(s_frame_wait_timer, INFINITE) != WAIT_OBJECT_0) {
            xbox_ReportFatalError("Frame timer wait", GetLastError());
            ExitProcess(5);
        }
        now=xbox_ReadTimeStampCounter();
    }while(now<deadline);
    guest_cpu_join();
}
float smt9_game_frame_interval(void)
{
    /* 16117F has already measured this interval before selecting its step.
     * Movie decoding can present below the selected refresh rate. Keep the
     * original movie script synchronized with that elapsed game clock. */
    if(MEM32(0x005548B0u))return MEMF(0x005571F8u);
    return 1.0f/smt9_game_refresh_hz();
}

extern float smt9_game_aspect(void);
float smt9_disc_anchor_x(float x)
{
    return x * (smt9_game_aspect() * 0.75f);
}

float smt9_battle_camera_constant(float original,unsigned role)
{
    unsigned hz=smt9_game_refresh_hz();
    if(hz==30)return original;
    float step=30.0f/hz;
    switch(role){
    case 0:case 2:return original*step;
    case 1:{
        float denominator=MEMF(0x0031B6E4u);
        return denominator*step*(1.0f-powf(1.0f-original/denominator,step));
    }
    case 3:return 1.0f/(1.0f-powf(1.0f-1.0f/original,step));
    default:fprintf(stderr,"[STOP] original battle camera constant role\n");exit(5);
    }
}
extern int smt9_is_japanese(void);
extern int smt9_is_chinese(void);
extern unsigned smt9_native_font_pages(void);
extern unsigned d3d8_RenderScale(void);
enum Smt9UiQuad {
    UI_QUAD_COLOR = 1,
    UI_QUAD_BATTLE_INFO,
    UI_QUAD_GRID_OR_SPRITE_STRIP,
    UI_QUAD_ITEM_ICON,
    UI_QUAD_COMMAND_PANEL,
    UI_QUAD_RTS_SPRITE,
    UI_QUAD_PLAIN_SPRITE,
    UI_QUAD_TEXTURED_SPRITE,
    UI_QUAD_FIELD_BACKDROP,
    UI_QUAD_TEXT_BATCH,
    UI_QUAD_FONT_QUAD,
    UI_QUAD_PLAIN_POLYLINE,
    UI_QUAD_TEXTURED_POLYLINE,
    UI_QUAD_SPRITE_10,
    UI_QUAD_SPRITE_8B0,
    UI_QUAD_VIDEO,
};

/* The Win64 bridge calls this integer selector with live guest FP state. */
uint64_t smt9_select_original_ui_quad(uint32_t sp)
{
    const uint32_t caller = MEM32(sp);
    enum Smt9UiQuad kind;
    switch (caller) {
    case 0x001C4A3Bu:
    case 0x00110102u:
    case 0x001357E7u:
    case 0x001482D5u:
    case 0x000F4F82u:
    case 0x00105EECu:
    case 0x00105F08u:
        kind = UI_QUAD_COLOR; break;
    case 0x00188D78u:
    case 0x00188E20u:
    case 0x00188EC8u:
    case 0x00188F70u:
        kind = UI_QUAD_BATTLE_INFO; break;
    case 0x000F559Cu:
    case 0x001452C5u:
        kind = UI_QUAD_GRID_OR_SPRITE_STRIP; break;
    case 0x001C4CF4u:
        kind = UI_QUAD_ITEM_ICON; break;
    case 0x001C4888u:
        kind = UI_QUAD_COMMAND_PANEL; break;
    case 0x001CCD3Bu:
        kind = UI_QUAD_RTS_SPRITE; break;
    case 0x001102DCu:
    case 0x00110305u:
    case 0x00146153u:
        kind = UI_QUAD_PLAIN_SPRITE; break;
    case 0x0014617Au:
        kind = UI_QUAD_TEXTURED_SPRITE; break;
    case 0x000F49CEu:
        kind = UI_QUAD_FIELD_BACKDROP; break;
    case 0x000118CAu:
        kind = UI_QUAD_TEXT_BATCH; break;
    case 0x00150EE2u:
        kind = UI_QUAD_FONT_QUAD; break;
    case 0x00148225u:
        kind = UI_QUAD_PLAIN_POLYLINE; break;
    case 0x0014850Bu:
        kind = UI_QUAD_TEXTURED_POLYLINE; break;
    case 0x0015390Bu:
        kind = UI_QUAD_SPRITE_10; break;
    case 0x00157DEEu:
        kind = UI_QUAD_SPRITE_8B0; break;
    case 0x0015D750u:
        kind = UI_QUAD_VIDEO; break;
    default: return 0;
    }
    return ((uint64_t)kind << 32) | caller;
}

void smt9_apply_original_ui_quad(uint64_t selection, uint32_t sp, uint32_t bx, uint32_t si,
                                 uint32_t di, uint32_t bp)
{
    const enum Smt9UiQuad kind = (enum Smt9UiQuad)(selection >> 32);
    uint32_t caller=(uint32_t)selection,buffer=0;int texture=0,extra=1,video=0,background=0,texel_endpoints=0,direct=0;unsigned font_scale=1,vertices=4;
    float texture_width=512,texture_height=512;
    if(kind==UI_QUAD_COLOR){
        /* Original color quads and menu guide strips share XYZRHW+diffuse mapping. */
        unsigned stride=20;
        if(smt9_game_aspect()==4.0f/3.0f)return;
        if(caller==0x00110102u){
            if(MEM32(sp+4)!=7 || MEM32(sp+8)!=4 || MEM32(sp+16)!=20){fprintf(stderr,"[STOP] original direct color quad contract\n");exit(5);}
            buffer=MEM32(sp+12);
        }else if(caller==0x00105EECu || caller==0x00105F08u){
            /* 1059A0 rebuilds eight connector vertices, submitted as two strips. */
            unsigned first=caller==0x00105EECu?0:4;
            if(MEM32(sp+4)!=6 || MEM32(sp+8)!=first || MEM32(sp+12)!=4){fprintf(stderr,"[STOP] original dialogue connector contract\n");exit(5);}
            buffer=(MEM32(MEM32(di+4)+4)|0x80000000u)+first*20;
        }else if(caller==0x000F4F82u){
            /* F4F90 rebuilds this original color VB before each panel draw. */
            if(MEM32(sp+4)!=6 || MEM32(sp+8)!=0 || MEM32(sp+12)!=4){fprintf(stderr,"[STOP] original panel color fill contract\n");exit(5);}
            buffer=MEM32(MEM32(si+8)+4)|0x80000000u;
        }else if(caller==0x001482D5u){
            vertices=MEM32(sp+12);stride=28;
            if(MEM32(sp+4)!=6 || MEM32(sp+8)!=0 || vertices<3){fprintf(stderr,"[STOP] original menu polyline contract\n");exit(5);}
            buffer=MEM32(bx+0x18);
        }else if(caller==0x001357E7u){
            vertices=6;
            if(MEM32(sp+4)!=6 || MEM32(sp+8)!=vertices || MEM32(sp+16)!=20){fprintf(stderr,"[STOP] original menu guide strip contract\n");exit(5);}
            buffer=MEM32(sp+12);
        }else{
            if(MEM32(sp+4)!=8 || MEM32(sp+8)!=0 || MEM32(sp+12)!=4){fprintf(stderr,"[STOP] original command highlight contract\n");exit(5);}
            buffer=MEM32(MEM32(si+4)+4)|0x80000000u;
        }
        float xmin=INFINITY,xmax=-INFINITY,ymin=INFINITY,ymax=-INFINITY;
        for(unsigned i=0;i<vertices;i++){
            uint32_t vertex=buffer+i*stride;float x=MEMF(vertex),y=MEMF(vertex+4);
            if(x<xmin)xmin=x;if(x>xmax)xmax=x;if(y<ymin)ymin=y;if(y>ymax)ymax=y;
        }
        if(xmax-xmin>=640 && ymax-ymin>=480)return;
        /* F4E70 also draws the original 639x479 field fade. */
        if(caller==0x000F4F82u && xmax-xmin>=639 && ymax-ymin>=479)return;
        float factor=(4.0f/3.0f)/smt9_game_aspect();
        for(unsigned i=0;i<vertices;i++){
            uint32_t vertex=buffer+i*stride;
            MEMF(vertex)=320+(MEMF(vertex)-320)*factor;
        }
        return;
    }
    if(kind==UI_QUAD_BATTLE_INFO){
        /* Original 188C87 battle information lines share the font's UI mapping. */
        buffer=MEM32(MEM32(bx+0x300)+4)|0x80000000u;
        float factor=(4.0f/3.0f)/smt9_game_aspect();
        for(unsigned i=0;i<2;i++){
            uint32_t vertex=buffer+i*20;
            MEMF(vertex)=320+(MEMF(vertex)-320)*factor;
        }
        return;
    }
    if(kind==UI_QUAD_GRID_OR_SPRITE_STRIP){
        /* EF1B0's original 80x30 backdrop grid shares EEF90's source and pan.
         * 1450CF rebuilds 22 vertices for a sprite's entry/exit animation.
         * Portrait strips and the grid use the existing UI X mapping. */
        if(caller==0x001452C5u){
            if(MEM32(sp+4)!=9 || MEM32(sp+8)!=0 || MEM32(sp+12)!=22){fprintf(stderr,"[STOP] original sprite strip contract\n");exit(5);}
            /* 1450CF retains the same original sprite manager as 145A39. */
            if(MEM32(MEM32(bp-0x30)+4)==0x003B2480u)return;
            buffer=MEM32(MEM32(bp-12)+4)|0x80000000u;
        }else buffer=MEM32(MEM32(si+8)+4)|0x80000000u;
        vertices=MEM32(sp+12);
        float factor=(4.0f/3.0f)/smt9_game_aspect();
        if(factor==1.0f)return;
        for(unsigned i=0;i<vertices;i++){
            uint32_t vertex=buffer+i*28;
            MEMF(vertex)=320+(MEMF(vertex)-320)*factor;
        }
        return;
    }
    switch(kind){
    case UI_QUAD_ITEM_ICON:
        /* 190AC6 and 19264C rebuild item icons with 1C4A75 before drawing.
         * Their 28-byte quads share the surrounding panel's UI X mapping. */
        if(smt9_game_aspect()==4.0f/3.0f)return;
        if(MEM32(sp+4)!=8 || MEM32(sp+8)!=0 || MEM32(sp+12)!=4){fprintf(stderr,"[STOP] original item icon contract\n");exit(5);}
        buffer=MEM32(MEM32(si+0x14)+4)|0x80000000u;
        break;
    case UI_QUAD_COMMAND_PANEL:
        /* 1958EE rebuilds command panels with 1C3D5F before 195FD2 draws them.
         * The original 1C4800 frame retains this at its saved stack slot. */
        if(smt9_game_aspect()==4.0f/3.0f)return;
        if(MEM32(sp+4)!=8 || MEM32(sp+8)!=0 || MEM32(sp+12)!=4){fprintf(stderr,"[STOP] original command panel contract\n");exit(5);}
        buffer=MEM32(MEM32(MEM32(sp+0x1c)+8)+4)|0x80000000u;
        break;
    case UI_QUAD_RTS_SPRITE:
        /* CBBEF rebuilds its four screen-space sprite vertices via CB94F
         * before CCCFE submits them. The CA7C5 world-mesh caller is separate. */
        if(MEM32(sp+20)!=0x001CBD5Cu)return;
        if(MEM32(si+0x50)!=0x144u || MEM32(si+0x54)!=28 || MEM32(sp+4)!=6){fprintf(stderr,"[STOP] original RTS sprite contract format=%X stride=%u primitive=%u count=%u parent=%X object=%X\n",MEM32(si+0x50),MEM32(si+0x54),MEM32(sp+4),MEM32(sp+12),MEM32(sp+20),si);exit(5);}
        if(smt9_game_aspect()==4.0f/3.0f)return;
        buffer=MEM32(MEM32(si+0x48)+4)|0x80000000u;
        break;
    case UI_QUAD_PLAIN_SPRITE:
        /* 110106 rebuilds the random encounter gauge frame on its stack.
         * Its textured and plain branches share the fill's UI X mapping. */
        /* 145A39 also submits untextured 28-byte quads for menu scroll thumbs. */
        buffer=MEM32(sp+12);direct=1;
        if(MEM32(sp+4)!=7 || MEM32(sp+16)!=28){fprintf(stderr,"[STOP] original untextured sprite quad contract\n");exit(5);}
        break;
    case UI_QUAD_TEXTURED_SPRITE:
        /* 145A39 submits its stack quad through the original DrawVerticesUP.
         * Its GetLevelDesc result and UVs use width/height minus one. */
        buffer=MEM32(sp+12);texture=1;extra=0;texel_endpoints=1;direct=1;
        texture_width=(float)MEM32(sp+0x13c);texture_height=(float)MEM32(sp+0x140);
        if(MEM32(sp+4)!=7 || MEM32(sp+16)!=28 || texture_width<=1 || texture_height<=1){fprintf(stderr,"[STOP] original sprite quad contract\n");exit(5);}
        break;
    case UI_QUAD_FIELD_BACKDROP:
        /* EEF90 draws the original field backdrop and its transition image
         * through F46F0. Its completed quad uses the original Lock result. */
        background=MEM32(sp+0x44)==0x000EF0C1u || MEM32(sp+0x44)==0x000EF1A5u;
        buffer=MEM32(MEM32(si+8)+4)|0x80000000u;break;
    case UI_QUAD_TEXT_BATCH:vertices=MEM32(sp+12);if(vertices!=MEM32(bx+0x44)*4 || vertices>4096){fprintf(stderr,"[STOP] original UI batch count\n");exit(5);}buffer=MEM32(bx+0x40)-vertices*28;texture=1;break;
    case UI_QUAD_FONT_QUAD:buffer=MEM32(sp+12);direct=1;texture=1;extra=MEM32(bx+0x64)==2;if(!extra && smt9_is_chinese())font_scale=d3d8_RenderScale();break;
    case UI_QUAD_PLAIN_POLYLINE:buffer=MEM32(bx+0x18);break;
    case UI_QUAD_TEXTURED_POLYLINE:buffer=MEM32(bx+0x18);texture=1;texture_width=MEMF(0x0031B57Cu);texture_height=MEMF(0x00333FCCu);break;
    case UI_QUAD_SPRITE_10:buffer=MEM32(bx+0x10);texture=1;break;
    case UI_QUAD_SPRITE_8B0:buffer=MEM32(bx+0x8b0);texture=1;break;
    case UI_QUAD_VIDEO:buffer=MEM32(si+0x0c);video=1;break;
    default:return;
    }
    if(!buffer || !vertices || MEM32(sp+(direct?8:12))!=vertices){fprintf(stderr,"[STOP] original UI quad contract at %08X\n",caller);exit(5);}
    for(unsigned quad=0;quad<vertices/4;quad++,buffer+=4*28){
    __m128 minimum = _mm_set1_ps(INFINITY);
    __m128 maximum = _mm_set1_ps(-INFINITY);
    for (unsigned i = 0; i < 4; ++i) {
        uint32_t vertex = buffer + i * 28;
        float x = MEMF(vertex), y = MEMF(vertex + 4);
        float u = MEMF(vertex + 20), v = MEMF(vertex + 24);
        __m128 coordinates = _mm_setr_ps(x, y, u, v);
        /* Keep the previous value for equal or unordered coordinates. */
        minimum = _mm_min_ps(coordinates, minimum);
        maximum = _mm_max_ps(coordinates, maximum);
    }
    float low[4], high[4];
    _mm_storeu_ps(low, minimum);
    _mm_storeu_ps(high, maximum);
    float xmin = low[0], ymin = low[1], umin = low[2], vmin = low[3];
    float xmax = high[0], ymax = high[1], umax = high[2], vmax = high[3];
    /* These exact callers are the original font, panel and icon producers.
     * Full-screen fills cover the selected aspect; other UI keeps its shape. */
    /* 145A39 also draws standing portraits as full-height, narrow quads. */
    int fullscreen=ymax-ymin>=480 && (!texel_endpoints || xmax-xmin>=640);
    int status_backdrop=0;
    /* 112B74 registers its two backdrop sprites with list base 3B2480.
     * 145A39 saves that original manager at draw-stack +5C, even when
     * 1463D7 queues an inline sprite copy. Keep both background tiles wide;
     * the character list remains proportional, including shared atlases. */
    if(texel_endpoints){
        uint32_t list=MEM32(MEM32(sp+0x5C)+4);
        /* 13EA8A registers the status menu and its two 512-high background
         * tiles. The status manager submits them as X=0..512 and 512..640.
         * Keep their authored width and the existing atlas sampling. */
        if(list==0x003BFE40u && ymin==0 && ymax==512 && MEM32(si+0x20)==512){
            uint32_t texture_id=MEM32(si+4), width=MEM32(si+0x1C);
            status_backdrop=(texture_id==3 && width==512 && xmin==0 && xmax==512) ||
                            (texture_id==0 && width==128 && xmin==512 && xmax==640);
        }
        /* 215180 registers title list 530408. Its texture0/1 records with
         * source height480 are the two backdrop tiles; the same list's
         * Press Start and menu records keep their proportional UI mapping.
         * These original source fields also survive a queued inline copy. */
        if(list==0x003B2480u || (list==0x00530408u &&
           MEM32(si+4)<2 && MEM32(si+0x20)==480))fullscreen=1;
    }
    /* Keep 145A39's tiled full-screen backdrop exactly as requested.
     * Only its panels, portraits and icons need atlas edge correction. */
    if(texel_endpoints && !fullscreen){
        float scale_u=(texture_width-1)/texture_width,scale_v=(texture_height-1)/texture_height;
        for(unsigned i=0;i<4;i++){
            uint32_t vertex=buffer+i*28;
            MEMF(vertex+20)*=scale_u;MEMF(vertex+24)*=scale_v;
        }
        umin*=scale_u;umax*=scale_u;vmin*=scale_v;vmax*=scale_v;
    }
    float factor=(4.0f/3.0f)/smt9_game_aspect();
    /* The original phase caption starts beyond the right edge at X=640.
     * Keep that font position anchored to the right edge when widening UI. */
    float ui_origin=caller==0x000118CAu && xmin>=640 ? 640 : 320;
    /* 215220 registers the original 60-byte title sprite table. These are
     * its Press Start and three menu labels/highlights, before the intro art. */
    if(texel_endpoints && si>=0x00530480u && si<=0x00530624u &&
       (si-0x00530408u)%0x3Cu==0)ui_origin=NINE_TITLE_UI_ORIGIN;
    float inset_u=0.5f/(texture_width*font_scale),trim_u=extra/texture_width+inset_u;
    float inset_v=0.5f/(texture_height*font_scale),trim_v=extra/texture_height+inset_v;
    for(unsigned i=0;i<4;i++){
        uint32_t vertex=buffer+i*28;
        if(background)MEMF(vertex+20)=(umin+umax)*0.5f+(MEMF(vertex+20)-(umin+umax)*0.5f)/factor;
        else if((!fullscreen || video) && !status_backdrop)MEMF(vertex)=ui_origin+(MEMF(vertex)-ui_origin)*factor;
        if(fullscreen && texture && !texel_endpoints)MEMF(vertex+4)=240+(MEMF(vertex+4)-240)/factor;
        if(texture && !fullscreen){
            if(umax-umin>inset_u+trim_u)MEMF(vertex+20)=umin+inset_u+(MEMF(vertex+20)-umin)*(umax-umin-inset_u-trim_u)/(umax-umin);
            if(vmax-vmin>inset_v+trim_v)MEMF(vertex+24)=vmin+inset_v+(MEMF(vertex+24)-vmin)*(vmax-vmin-inset_v-trim_v)/(vmax-vmin);
        }
    }
    static uint32_t seen[7];
    static unsigned count;
    if(quad==0 && count<7){
        unsigned n=0;
        while(n<count && seen[n]!=caller)n++;
        if(n==count){
            seen[count++]=caller;
            fprintf(stderr,"[UI PRODUCER] caller=%08X buffer=%08X size=%gx%g uv=%g,%g,%g,%g fullscreen=%d\n",
                caller,buffer,xmax-xmin,ymax-ymin,umin,vmin,umax,vmax,fullscreen);
        }
    }
    }
}
static void prepare_original_ui_quad(uint32_t sp, uint32_t bx, uint32_t si, uint32_t di, uint32_t bp)
{
    const uint64_t selection = smt9_select_original_ui_quad(sp);
    if (selection) smt9_apply_original_ui_quad(selection, sp, bx, si, di, bp);
}
static void prepare_original_speech_anchor(uint32_t sp)
{
    uint32_t caller=MEM32(sp);
    if(caller!=0x006EC256u && caller!=0x006EC26Du && caller!=0x0018C795u && caller!=0x0018C906u)return;
    float factor=(4.0f/3.0f)/smt9_game_aspect();
    if(factor==1)return;
    /* 106FE0/105930 consume a projected world point, separate from the UI.
     * Express only the point in UI coordinates before the original connector
     * interpolates it; the shared draw mapping then restores its screen X. */
    uint32_t point=MEM32(sp+4);
    MEMF(point)=320+(MEMF(point)-320)/factor;
}
static void prepare_original_preview_viewport(uint32_t sp)
{
    uint32_t caller=MEM32(sp);
    if(caller==0x0010E033u){
        uint32_t viewport=MEM32(sp+4);
        /* 10DFBD reuses the original static square preview rectangle.
         * Always derive X/width from that rectangle, never from last frame. */
        if(viewport!=0x00333FD0u)return;
        if(MEM32(viewport+4)!=224 || MEM32(viewport+12)!=112){
            fprintf(stderr,"[STOP] original sword preview viewport contract\n");exit(5);
        }
        float factor=(4.0f/3.0f)/smt9_game_aspect();
        MEM32(viewport)=(uint32_t)floorf(320+(200-320)*factor+0.5f);
        MEM32(viewport+8)=(uint32_t)floorf(112*factor+0.5f);
        return;
    }
    if(caller==0x001427E9u){
        /* 14276E recreates the status viewport. Its animated effects must
         * share the body's mapped c36 origin and horizontal scale. */
        uint32_t viewport=MEM32(sp+4);
        if(MEM32(viewport)!=60 || MEM32(viewport+4)!=84 ||
           MEM32(viewport+8)!=168 || MEM32(viewport+12)!=184){
            fprintf(stderr,"[STOP] original status preview viewport contract\n");exit(5);
        }
        float factor=(4.0f/3.0f)/smt9_game_aspect();
        MEM32(viewport)=(uint32_t)floorf(320+(60-320)*factor+0.5f);
        MEM32(viewport+8)=(uint32_t)floorf(168*factor+0.5f);
        return;
    }
    if(caller!=0x000F826Fu && caller!=0x000F8709u)return;
    if(smt9_game_aspect()==4.0f/3.0f)return;
    /* F8070/F84E0 recreate the male/female preview viewport each draw.
     * Use the same horizontal mapping as its surrounding original UI. */
    uint32_t viewport=MEM32(sp+4);
    if(MEM32(viewport)!=208 || MEM32(viewport+4)!=88 ||
       MEM32(viewport+8)!=144 || MEM32(viewport+12)!=288){
        fprintf(stderr,"[STOP] original appearance preview viewport contract\n");exit(5);
    }
    float factor=(4.0f/3.0f)/smt9_game_aspect();
    MEM32(viewport)=(uint32_t)floorf(320+(208-320)*factor+0.5f);
    MEM32(viewport+8)=(uint32_t)floorf(144*factor+0.5f);
    static int seen;
    if(!seen){seen=1;fprintf(stderr,"[UI PRODUCER] appearance preview caller=%08X viewport=%u,%u,%u,%u\n",caller,MEM32(viewport),MEM32(viewport+4),MEM32(viewport+8),MEM32(viewport+12));}
}
static void prepare_original_preview_projection(uint32_t sp)
{
    uint32_t caller=MEM32(sp);
    if(caller!=0x000F819Eu && caller!=0x000F8638u && caller!=0x001427AEu && caller!=0x0010DFFFu)return;
    /* Original appearance and status producers set screen origin and X/Y
     * scale ratio before 16370 uploads c36. Keep their Y and depth intact. */
    uint32_t position=MEM32(sp+4);
    float factor=(4.0f/3.0f)/smt9_game_aspect();
    MEMF(position)=320+(MEMF(position)-320)*factor;
    if(caller==0x001427AEu || caller==0x0010DFFFu)MEMF(sp+8)*=factor;
    else {
        /* Appearance uses the field shader's independent c36 axes. Its
         * original scalar was ratio*scale for both axes, including at 4:3. */
        MEMF(sp+12)*=MEMF(sp+8);
        MEMF(sp+8)=factor;
    }
    static unsigned seen;
    unsigned bit=caller==0x0010DFFFu?8:caller==0x001427AEu?4:caller==0x000F8638u?2:1;
    if(!(seen&bit)){seen|=bit;fprintf(stderr,"[UI PRODUCER] preview projection caller=%08X origin=%g,%g ratio=%g scale=%g\n",caller,MEMF(position),MEMF(position+4),MEMF(sp+8),MEMF(sp+12));}
}
void smt9_prepare_window_transition(uint32_t object)
{
    /* 10D6C8 has copied the original window rectangle into its animation.
     * Its mesh generators use that same rectangle for screen XY and for
     * sampling the captured UI texture. Both must match the visible UI. */
    float factor=(4.0f/3.0f)/smt9_game_aspect();
    if(factor==1)return;
    if(MEM32(object+0x50)>=640 && MEM32(object+0x54)>=480)return;
    MEMF(object+0x3C)=320+(MEMF(object+0x3C)-320)*factor;
    MEM32(object+0x50)=(uint32_t)floorf(MEM32(object+0x50)*factor+0.5f);
}
/* The native generator uses this same return site for direct calls. */
#define SMT9_CALL_ARGUMENT_RETURN_00220ED1 0x000EE7A2u

/* Native calls pass the live Xbox arguments without writing the C register file. */
void smt9_apply_call_arguments(uint32_t target, uint32_t sp, uint32_t bx, uint32_t si,
                               uint32_t di, uint32_t bp)
{
    if(target==0x00105930u || target==0x00106FE0u){prepare_original_speech_anchor(sp);return;}
    if(target==0x002EDE10u){prepare_original_preview_viewport(sp);return;}
    if(target==0x002F03E0u || target==0x002F00D0u){prepare_original_ui_quad(sp, bx, si, di, bp);return;}
    if(target==0x002218D0u && MEM32(sp)==0x000EE3B9u){
        /* Keep EE1E0's widescreen zoom inside the available backdrop width
         * before its pan bounds and both scene camera consumers run. */
        float factor=(4.0f/3.0f)/smt9_game_aspect();
        float minimum=2*MEMF(0x0031B58Cu)/(MEMF(0x0031B5A8u)*factor);
        if(factor<1 && MEMF(si+0xd8)<minimum)MEMF(si+0xd8)=minimum;
        return;
    }
    if(target==0x00016100u){
        prepare_original_preview_projection(sp);
        /* 16370 uploads c36 from the original viewport set by 16100. */
        if(MEM32(sp)==0x000EE537u && MEM32(sp+8)==0x3F400000u){
            float factor=(4.0f/3.0f)/smt9_game_aspect();
            float zoom=MEMF(si+0xd8),center=MEMF(0x0031B58Cu);
            float half=center/(zoom*factor),width=MEMF(0x0031B5A8u);
            float pan=MEMF(si+0xcc);
            /* EE1E0's original pan bounds, enlarged for the wider source
             * window before its two camera consumers read the same pan. */
            if(pan<half)pan=half;if(pan>width-half)pan=width-half;
            MEMF(si+0xcc)=pan;
            MEMF(MEM32(sp+4))=center-(pan-center)*zoom*factor;
            /* Original c36.x scaled both axes. The native field shader now
             * reads c36.y for Y; these inputs keep original 4:3 pixels exact. */
            MEMF(sp+8)=factor;
            MEMF(sp+12)*=0.75f;
        }
        return;
    }
    if(target==0x00220ED1u){
        /* EE5E0's fixed camera shares the field backdrop's pan origin. */
        if(MEM32(sp)==SMT9_CALL_ARGUMENT_RETURN_00220ED1)MEMF(sp+8)*=(4.0f/3.0f)/smt9_game_aspect();
        return;
    }
    /* The original perspective routine consumes FOV, aspect, near and far.
     * Preserve its calculation and square auxiliary viewports; adjust only
     * the game's 4:3 scene cameras, including the original RTS camera. */
    if(target==0x00012AB5u){
        if(!smt9_is_chinese() && MEM32(sp)==0x00150CC8u)MEM32(sp+12)=smt9_native_font_pages();
        return;
    }
    uint32_t aspect=MEM32(sp+12);
    static uint32_t callers[64],aspects[64];static unsigned count;
    unsigned i=0;for(;i<count;i++)if(callers[i]==MEM32(sp)&&aspects[i]==aspect)break;
    if(i==count && count<64){callers[count]=MEM32(sp);aspects[count++]=aspect;fprintf(stderr,"[PERSPECTIVE PRODUCER] caller=%08X output=%08X fov=%g aspect=%g bits=%08X\n",MEM32(sp),MEM32(sp+4),MEMF(sp+8),MEMF(sp+12),aspect);}
    /* EE1E0 maps the player's position into the backdrop's original pixel
     * coordinates. It is the pan controller, not the display projection. */
    if(aspect==0x3FAAAAABu && MEM32(sp)!=0x000EE3B9u)MEMF(sp+12)=smt9_game_aspect();
}

void recomp_call_arguments(uint32_t target)
{
    smt9_apply_call_arguments(target, g_esp, g_ebx, g_esi, g_edi, g_ebp);
}

#ifdef RECOMP_CALL_ARGUMENT_TARGET
__declspec(noinline) void recomp_check_call_arguments(uint32_t target)
{
    if (RECOMP_ARGUMENT_TARGET_MATCH(target))
        recomp_call_arguments(target);
}
#endif

recomp_func_t recomp_lookup_manual(uint32_t xbox_va)
{
    (void)xbox_va;
    return (recomp_func_t)0;
}

static void fail_call(const char *reason, uint32_t va)
{
    fprintf(stderr, "[STOP] %s at VA 0x%08X, ESP 0x%08X, calls %llu\n",
            reason, va, g_esp, (unsigned long long)g_icall_count);
    if ((uint64_t)g_esp + 3 * sizeof(uint32_t) <= xbox_GetMappedSize()) {
        const uint32_t *sp = (const uint32_t *)(
            (uintptr_t)xbox_GetMemoryOffset() + g_esp);
        fprintf(stderr, "  original stack: return=0x%08X arg0=0x%08X arg1=0x%08X\n",
                sp[0], sp[1], sp[2]);
    }
    const uint64_t trace_end = g_icall_count;
    for (unsigned i = 0; i < ICALL_TRACE_SIZE; ++i)
        fprintf(stderr, "  recent[%u] 0x%08X\n", i,
                g_icall_trace[(trace_end + i) & (ICALL_TRACE_SIZE - 1)]);
    fflush(stderr);
    exit(2);
}

void recomp_icall_fail_log(uint32_t va)
{
    fail_call("unresolved call", va);
}

void recomp_icall_not_code_log(uint32_t va)
{
    fail_call("call outside guest code", va);
}

void recomp_unimpl(const char *instruction, uint32_t va)
{
    fprintf(stderr, "[STOP] unsupported instruction `%s` at VA 0x%08X\n",
            instruction, va);
    fflush(stderr);
    exit(3);
}
