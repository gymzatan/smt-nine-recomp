#include "wmv2_stream.h"
#include <cstring>
#include <limits>
#include <mfapi.h>
#include <mferror.h>
#include <mfidl.h>
#include <mftransform.h>
#include <new>
#include <wmcodecdsp.h>
#include <wrl/client.h>
using Microsoft::WRL::ComPtr;
#pragma comment(lib, "ole32.lib")
#pragma comment(lib, "mfplat.lib")
#pragma comment(lib, "mfuuid.lib")

struct Wmv2Stream {
    DWORD thread = GetCurrentThreadId();
    bool com = false, mf = false, begun = false;
    ComPtr<IMFTransform> transform;
    ComPtr<IMFMediaType> input_type, output_type;
    ComPtr<IMFSample> input_sample, output_sample;
    ComPtr<IMFMediaBuffer> input_buffer, output_buffer;
    MFT_INPUT_STREAM_INFO input = {};
    MFT_OUTPUT_STREAM_INFO output = {};
    Wmv2StreamInfo info = {};
    DWORD input_capacity = 0;
    uint64_t plane_bytes = 0;
    HRESULT close() {
        HRESULT first = S_OK;
        auto remember = [&](HRESULT hr) {
            if (FAILED(hr) && SUCCEEDED(first))
                first = hr;
        };
        if (transform && begun) {
            remember(transform->ProcessMessage(MFT_MESSAGE_NOTIFY_END_OF_STREAM, 0));
            remember(transform->ProcessMessage(MFT_MESSAGE_COMMAND_FLUSH, 0));
            remember(transform->ProcessMessage(MFT_MESSAGE_NOTIFY_END_STREAMING, 0));
            begun = false;
        }
        input_sample.Reset();
        output_sample.Reset();
        input_buffer.Reset();
        output_buffer.Reset();
        input_type.Reset();
        output_type.Reset();
        transform.Reset();
        if (mf) {
            remember(MFShutdown());
            mf = false;
        }
        if (com) {
            CoUninitialize();
            com = false;
        }
        return first;
    }
    ~Wmv2Stream() {
        close();
    }
};
static HRESULT aligned_buffer(DWORD bytes, DWORD alignment, IMFMediaBuffer **out) {
    if (alignment && (alignment & (alignment - 1)))
        return E_INVALIDARG;
    return MFCreateAlignedMemoryBuffer(bytes, alignment ? alignment - 1 : 0, out);
}
static bool destination_ok(uint8_t *p, ptrdiff_t stride, uint32_t width, uint32_t height) {
    if (!p || !width || !height)
        return false;
    uint64_t pitch = stride < 0 ? uint64_t(-(stride + 1)) + 1 : uint64_t(stride);
    if (pitch < width || pitch > uint64_t(PTRDIFF_MAX) / (height ? height : 1))
        return false;
    uint64_t distance = pitch * (height - 1);
    uintptr_t address = (uintptr_t)p;
    if (stride < 0 && address < distance)
        return false;
    if (address > UINTPTR_MAX - (width - 1))
        return false;
    if (stride >= 0 && distance > UINTPTR_MAX - address - (width - 1))
        return false;
    return true;
}
static HRESULT initialize(Wmv2Stream *s, uint32_t width, uint32_t height, const uint8_t codec[4]) {
    HRESULT hr = CoInitializeEx(nullptr, COINIT_MULTITHREADED);
    if (FAILED(hr))
        return hr;
    s->com = true;
    hr = MFStartup(MF_VERSION);
    if (FAILED(hr))
        return hr;
    s->mf = true;
    hr = CoCreateInstance(__uuidof(CWMVDecMediaObject), nullptr, CLSCTX_INPROC_SERVER,
                          IID_PPV_ARGS(&s->transform));
    if (FAILED(hr))
        return hr;
    hr = MFCreateMediaType(&s->input_type);
    if (FAILED(hr))
        return hr;
    hr = s->input_type->SetGUID(MF_MT_MAJOR_TYPE, MFMediaType_Video);
    if (FAILED(hr))
        return hr;
    hr = s->input_type->SetGUID(MF_MT_SUBTYPE, MFVideoFormat_WMV2);
    if (FAILED(hr))
        return hr;
    hr = MFSetAttributeSize(s->input_type.Get(), MF_MT_FRAME_SIZE, width, height);
    if (FAILED(hr))
        return hr;
    hr = MFSetAttributeRatio(s->input_type.Get(), MF_MT_FRAME_RATE, 30, 1);
    if (FAILED(hr))
        return hr;
    hr = s->input_type->SetBlob(MF_MT_USER_DATA, codec, 4);
    if (FAILED(hr))
        return hr;
    hr = s->transform->SetInputType(0, s->input_type.Get(), 0);
    if (FAILED(hr))
        return hr;
    for (DWORD index = 0;; ++index) {
        ComPtr<IMFMediaType> type;
        hr = s->transform->GetOutputAvailableType(0, index, &type);
        if (FAILED(hr))
            return hr;
        GUID subtype;
        hr = type->GetGUID(MF_MT_SUBTYPE, &subtype);
        if (FAILED(hr))
            return hr;
        if (subtype == MFVideoFormat_I420) {
            s->output_type = type;
            break;
        }
    }
    hr = s->transform->SetOutputType(0, s->output_type.Get(), 0);
    if (FAILED(hr))
        return hr;
    s->output_type.Reset();
    hr = s->transform->GetOutputCurrentType(0, &s->output_type);
    if (FAILED(hr))
        return hr;
    UINT32 actual_width = 0, actual_height = 0;
    hr = MFGetAttributeSize(s->output_type.Get(), MF_MT_FRAME_SIZE, &actual_width, &actual_height);
    if (FAILED(hr))
        return hr;
    if (actual_width != width || actual_height != height)
        return MF_E_INVALIDMEDIATYPE;
    UINT32 stored_stride = 0;
    LONG stride = 0;
    hr = s->output_type->GetUINT32(MF_MT_DEFAULT_STRIDE, &stored_stride);
    if (hr == MF_E_ATTRIBUTENOTFOUND) {
        hr = MFGetStrideForBitmapInfoHeader(MFVideoFormat_I420.Data1, width, &stride);
        if (FAILED(hr))
            return hr;
    } else {
        if (FAILED(hr))
            return hr;
        stride = (LONG)stored_stride;
    }
    if (stride < (LONG)width || stride <= 0 || (stride & 1))
        return MF_E_INVALIDMEDIATYPE;
    s->info.width = width;
    s->info.height = height;
    s->info.source_y_stride = (uint32_t)stride;
    s->info.source_uv_stride = (uint32_t)stride / 2;
    s->plane_bytes = uint64_t(stride) * height + uint64_t(stride / 2) * (height / 2) * 2;
    if (s->plane_bytes > MAXDWORD)
        return E_INVALIDARG;
    hr = s->transform->GetInputStreamInfo(0, &s->input);
    if (FAILED(hr))
        return hr;
    hr = s->transform->GetOutputStreamInfo(0, &s->output);
    if (FAILED(hr))
        return hr;
    s->info.input_flags = s->input.dwFlags;
    s->info.output_flags = s->output.dwFlags;
    s->info.output_buffer_bytes = s->output.cbSize;
    // Reuse is permitted only when the native contract releases input by ProcessOutput.
    if (s->input.dwFlags & MFT_INPUT_STREAM_HOLDS_BUFFERS)
        return E_NOTIMPL;
    hr = MFCreateSample(&s->input_sample);
    if (FAILED(hr))
        return hr;
    s->input_capacity = (DWORD)s->plane_bytes;
    if (s->input.cbSize > s->input_capacity)
        s->input_capacity = s->input.cbSize;
    hr = aligned_buffer(s->input_capacity, s->input.cbAlignment, &s->input_buffer);
    if (FAILED(hr))
        return hr;
    ++s->info.input_buffer_allocations;
    hr = s->input_sample->AddBuffer(s->input_buffer.Get());
    if (FAILED(hr))
        return hr;
    if (!(s->output.dwFlags & MFT_OUTPUT_STREAM_PROVIDES_SAMPLES)) {
        hr = MFCreateSample(&s->output_sample);
        if (FAILED(hr))
            return hr;
        DWORD bytes =
            s->output.cbSize > (DWORD)s->plane_bytes ? s->output.cbSize : (DWORD)s->plane_bytes;
        hr = aligned_buffer(bytes, s->output.cbAlignment, &s->output_buffer);
        if (FAILED(hr))
            return hr;
        ++s->info.output_buffer_allocations;
        hr = s->output_sample->AddBuffer(s->output_buffer.Get());
        if (FAILED(hr))
            return hr;
    }
    hr = s->transform->ProcessMessage(MFT_MESSAGE_NOTIFY_BEGIN_STREAMING, 0);
    if (FAILED(hr))
        return hr;
    s->begun = true;
    return s->transform->ProcessMessage(MFT_MESSAGE_NOTIFY_START_OF_STREAM, 0);
}
extern "C" HRESULT wmv2_stream_begin(uint32_t width, uint32_t height, const uint8_t codec[4],
                                     Wmv2Stream **out) {
    if (!out)
        return E_POINTER;
    *out = nullptr;
    if (!codec || !width || !height || (width & 1) || (height & 1) || width > LONG_MAX ||
        height > LONG_MAX || uint64_t(width) * height + uint64_t(width) * height / 2 > MAXDWORD)
        return E_INVALIDARG;
    Wmv2Stream *s = new (std::nothrow) Wmv2Stream;
    if (!s)
        return E_OUTOFMEMORY;
    HRESULT hr = initialize(s, width, height, codec);
    if (FAILED(hr)) {
        delete s;
        return hr;
    }
    *out = s;
    return hr;
}
extern "C" HRESULT wmv2_stream_get_info(Wmv2Stream *s, Wmv2StreamInfo *out) {
    if (!s || !out)
        return E_POINTER;
    if (s->thread != GetCurrentThreadId())
        return RPC_E_WRONG_THREAD;
    *out = s->info;
    return S_OK;
}
struct OutputPlanes {
    uint8_t *y, *u, *v;
    ptrdiff_t ys, us, vs;
};

static HRESULT submit(Wmv2Stream *s, const void *raw, uint32_t bytes, uint32_t pts,
                      const OutputPlanes *dest) {
    if (!s)
        return E_POINTER;
    if (s->thread != GetCurrentThreadId())
        return RPC_E_WRONG_THREAD;
    const auto &i = s->info;
    if (dest && (!destination_ok(dest->y, dest->ys, i.width, i.height) ||
                 !destination_ok(dest->u, dest->us, i.width / 2, i.height / 2) ||
                 !destination_ok(dest->v, dest->vs, i.width / 2, i.height / 2)))
        return E_INVALIDARG;
    if ((raw == nullptr) != (bytes == 0) || (bytes & 3))
        return E_INVALIDARG;
    if (raw && (uintptr_t)raw > UINTPTR_MAX - (bytes - 1))
        return E_INVALIDARG;
    HRESULT hr;
    if (raw) {
        if (bytes > s->input_capacity) {
            ComPtr<IMFMediaBuffer> next;
            hr = aligned_buffer(bytes, s->input.cbAlignment, &next);
            if (FAILED(hr))
                return hr;
            hr = s->input_sample->RemoveAllBuffers();
            if (FAILED(hr))
                return hr;
            hr = s->input_sample->AddBuffer(next.Get());
            if (FAILED(hr))
                return hr;
            s->input_buffer = next;
            s->input_capacity = bytes;
            ++s->info.input_buffer_allocations;
        }
        BYTE *packet = nullptr;
        hr = s->input_buffer->Lock(&packet, nullptr, nullptr);
        if (FAILED(hr))
            return hr;
        const BYTE *source = (const BYTE *)raw;
        for (uint32_t n = 0; n < bytes; n += 4) {
            uint32_t word;
            memcpy(&word, source + n, 4);
            word = _byteswap_ulong(word);
            memcpy(packet + n, &word, 4);
        }
        bool intra = !(packet[0] & 0x80);
        hr = s->input_buffer->Unlock();
        if (FAILED(hr))
            return hr;
        hr = s->input_buffer->SetCurrentLength(bytes);
        if (FAILED(hr))
            return hr;
        hr = s->input_sample->SetSampleTime((LONGLONG)pts * 10000);
        if (FAILED(hr))
            return hr;
        hr = s->input_sample->SetUINT32(MFSampleExtension_CleanPoint, intra ? TRUE : FALSE);
        if (FAILED(hr))
            return hr;
        hr = s->transform->ProcessInput(0, s->input_sample.Get(), 0);
        if (FAILED(hr))
            return hr;
    }
    MFT_OUTPUT_DATA_BUFFER output = {};
    DWORD status = 0;
    output.pSample = s->output_sample.Get();
    if (s->output_buffer) {
        hr = s->output_buffer->SetCurrentLength(0);
        if (FAILED(hr))
            return hr;
    }
    hr = s->transform->ProcessOutput(0, 1, &output, &status);
    if (output.pEvents)
        output.pEvents->Release();
    ComPtr<IMFSample> owned;
    if (!s->output_sample && output.pSample)
        owned.Attach(output.pSample);
    if (FAILED(hr))
        return hr;
    if (!output.pSample)
        return E_UNEXPECTED;
    LONGLONG output_pts = 0;
    hr = output.pSample->GetSampleTime(&output_pts);
    if (FAILED(hr))
        return hr;
    ComPtr<IMFMediaBuffer> buffer;
    DWORD count = 0;
    hr = output.pSample->GetBufferCount(&count);
    if (FAILED(hr))
        return hr;
    if (count != 1)
        return MF_E_INVALIDMEDIATYPE;
    hr = output.pSample->GetBufferByIndex(0, &buffer);
    if (FAILED(hr))
        return hr;
    BYTE *planes = nullptr;
    DWORD length = 0;
    hr = buffer->Lock(&planes, nullptr, &length);
    if (FAILED(hr))
        return hr;
    if (length < s->plane_bytes) {
        HRESULT unlock = buffer->Unlock();
        return FAILED(unlock) ? unlock : MF_E_BUFFERTOOSMALL;
    }
    if (dest) {
        const BYTE *py = planes, *pu = py + size_t(i.source_y_stride) * i.height,
                   *pv = pu + size_t(i.source_uv_stride) * (i.height / 2);
        const size_t y_bytes = size_t(i.width) * i.height;
        if (i.source_y_stride == i.width && dest->ys == i.width &&
            dest->us == i.width / 2 && dest->vs == i.width / 2 &&
            (uintptr_t)dest->u - (uintptr_t)dest->y == y_bytes &&
            (uintptr_t)dest->v - (uintptr_t)dest->u == y_bytes / 4) {
            memcpy(dest->y, planes, (size_t)s->plane_bytes);
        } else {
            for (uint32_t n = 0; n < i.height; n++)
                memcpy(dest->y + ptrdiff_t(n) * dest->ys, py + size_t(n) * i.source_y_stride, i.width);
            for (uint32_t n = 0; n < i.height / 2; n++) {
                memcpy(dest->u + ptrdiff_t(n) * dest->us, pu + size_t(n) * i.source_uv_stride, i.width / 2);
                memcpy(dest->v + ptrdiff_t(n) * dest->vs, pv + size_t(n) * i.source_uv_stride, i.width / 2);
            }
        }
    }
    hr = buffer->Unlock();
    if (SUCCEEDED(hr))
        s->info.last_output_pts_100ns = output_pts;
    return hr;
}
extern "C" HRESULT wmv2_stream_submit(Wmv2Stream *s, const void *raw, uint32_t bytes, uint32_t pts,
                                      uint8_t *y, ptrdiff_t ys, uint8_t *u, ptrdiff_t us,
                                      uint8_t *v, ptrdiff_t vs) {
    const OutputPlanes dest = {y, u, v, ys, us, vs};
    return submit(s, raw, bytes, pts, &dest);
}

extern "C" HRESULT wmv2_stream_preroll(Wmv2Stream *s, const void *raw, uint32_t bytes, uint32_t pts) {
    return submit(s, raw, bytes, pts, nullptr);
}

extern "C" HRESULT wmv2_stream_destroy(Wmv2Stream *s) {
    if (!s)
        return E_POINTER;
    if (s->thread != GetCurrentThreadId())
        return RPC_E_WRONG_THREAD;
    HRESULT hr = s->close();
    delete s;
    return hr;
}
