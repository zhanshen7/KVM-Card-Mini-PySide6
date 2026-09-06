#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <d3d11.h>
#include <dxgi.h>
#include <dxgi1_2.h>

#include <algorithm>
#include <cstdint>
#include <cstdio>

template <typename T>
static void release_ptr(T *&value) {
    if (value) {
        value->Release();
        value = nullptr;
    }
}

struct VideoRenderer {
    HWND hwnd = nullptr;
    ID3D11Device *device = nullptr;
    ID3D11DeviceContext *context = nullptr;
    ID3D11VideoDevice *video_device = nullptr;
    ID3D11VideoContext *video_context = nullptr;
    IDXGISwapChain *swap_chain = nullptr;
    ID3D11VideoProcessorEnumerator *enumerator = nullptr;
    ID3D11VideoProcessor *processor = nullptr;
    UINT source_width = 0;
    UINT source_height = 0;
    UINT output_width = 0;
    UINT output_height = 0;
    char error[192] = {};
};

static void set_error(VideoRenderer *renderer, const char *operation, HRESULT hr) {
    if (!renderer) {
        return;
    }
    std::snprintf(
        renderer->error,
        sizeof(renderer->error),
        "%s failed (HRESULT 0x%08lx)",
        operation,
        static_cast<unsigned long>(hr));
}

static void release_pipeline(VideoRenderer *renderer) {
    release_ptr(renderer->processor);
    release_ptr(renderer->enumerator);
    release_ptr(renderer->swap_chain);
    release_ptr(renderer->video_context);
    release_ptr(renderer->video_device);
    release_ptr(renderer->context);
    release_ptr(renderer->device);
    renderer->source_width = 0;
    renderer->source_height = 0;
    renderer->output_width = 0;
    renderer->output_height = 0;
}

static HRESULT attach_device(VideoRenderer *renderer, ID3D11Texture2D *texture) {
    ID3D11Device *texture_device = nullptr;
    texture->GetDevice(&texture_device);
    if (!texture_device) {
        return E_NOINTERFACE;
    }
    if (renderer->device == texture_device) {
        texture_device->Release();
        return S_OK;
    }

    release_pipeline(renderer);
    renderer->device = texture_device;
    renderer->device->GetImmediateContext(&renderer->context);
    IDXGIDevice1 *dxgi_device = nullptr;
    if (SUCCEEDED(renderer->device->QueryInterface(
            __uuidof(IDXGIDevice1),
            reinterpret_cast<void **>(&dxgi_device)))) {
        dxgi_device->SetMaximumFrameLatency(1);
        dxgi_device->Release();
    }
    HRESULT hr = renderer->device->QueryInterface(
        __uuidof(ID3D11VideoDevice),
        reinterpret_cast<void **>(&renderer->video_device));
    if (FAILED(hr)) {
        return hr;
    }
    hr = renderer->context->QueryInterface(
        __uuidof(ID3D11VideoContext),
        reinterpret_cast<void **>(&renderer->video_context));
    return hr;
}

static HRESULT create_swap_chain(VideoRenderer *renderer, UINT width, UINT height) {
    IDXGIDevice *dxgi_device = nullptr;
    IDXGIAdapter *adapter = nullptr;
    IDXGIFactory *factory = nullptr;
    HRESULT hr = renderer->device->QueryInterface(
        __uuidof(IDXGIDevice),
        reinterpret_cast<void **>(&dxgi_device));
    if (SUCCEEDED(hr)) {
        hr = dxgi_device->GetAdapter(&adapter);
    }
    if (SUCCEEDED(hr)) {
        hr = adapter->GetParent(
            __uuidof(IDXGIFactory),
            reinterpret_cast<void **>(&factory));
    }
    if (SUCCEEDED(hr)) {
        DXGI_SWAP_CHAIN_DESC desc = {};
        desc.BufferDesc.Width = width;
        desc.BufferDesc.Height = height;
        desc.BufferDesc.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
        desc.SampleDesc.Count = 1;
        desc.BufferUsage = DXGI_USAGE_RENDER_TARGET_OUTPUT;
        desc.BufferCount = 2;
        desc.OutputWindow = renderer->hwnd;
        desc.Windowed = TRUE;
        desc.SwapEffect = DXGI_SWAP_EFFECT_DISCARD;
        hr = factory->CreateSwapChain(renderer->device, &desc, &renderer->swap_chain);
        if (SUCCEEDED(hr)) {
            factory->MakeWindowAssociation(renderer->hwnd, DXGI_MWA_NO_ALT_ENTER);
        }
    }
    release_ptr(factory);
    release_ptr(adapter);
    release_ptr(dxgi_device);
    return hr;
}

static HRESULT rebuild_pipeline(
    VideoRenderer *renderer,
    UINT source_width,
    UINT source_height,
    UINT output_width,
    UINT output_height) {
    release_ptr(renderer->processor);
    release_ptr(renderer->enumerator);

    HRESULT hr = S_OK;
    if (!renderer->swap_chain) {
        hr = create_swap_chain(renderer, output_width, output_height);
    } else if (
        renderer->output_width != output_width ||
        renderer->output_height != output_height) {
        hr = renderer->swap_chain->ResizeBuffers(
            2,
            output_width,
            output_height,
            DXGI_FORMAT_B8G8R8A8_UNORM,
            0);
    }
    if (FAILED(hr)) {
        return hr;
    }

    D3D11_VIDEO_PROCESSOR_CONTENT_DESC desc = {};
    desc.InputFrameFormat = D3D11_VIDEO_FRAME_FORMAT_PROGRESSIVE;
    desc.InputFrameRate.Numerator = 60;
    desc.InputFrameRate.Denominator = 1;
    desc.InputWidth = source_width;
    desc.InputHeight = source_height;
    desc.OutputFrameRate.Numerator = 60;
    desc.OutputFrameRate.Denominator = 1;
    desc.OutputWidth = output_width;
    desc.OutputHeight = output_height;
    desc.Usage = D3D11_VIDEO_USAGE_PLAYBACK_NORMAL;
    hr = renderer->video_device->CreateVideoProcessorEnumerator(
        &desc,
        &renderer->enumerator);
    if (SUCCEEDED(hr)) {
        hr = renderer->video_device->CreateVideoProcessor(
            renderer->enumerator,
            0,
            &renderer->processor);
    }
    if (SUCCEEDED(hr)) {
        renderer->source_width = source_width;
        renderer->source_height = source_height;
        renderer->output_width = output_width;
        renderer->output_height = output_height;
    }
    return hr;
}

extern "C" __declspec(dllexport) VideoRenderer *kvm_d3d11_create(void *hwnd) {
    if (!hwnd || !IsWindow(static_cast<HWND>(hwnd))) {
        return nullptr;
    }
    VideoRenderer *renderer = new VideoRenderer();
    renderer->hwnd = static_cast<HWND>(hwnd);
    return renderer;
}

extern "C" __declspec(dllexport) void kvm_d3d11_destroy(VideoRenderer *renderer) {
    if (!renderer) {
        return;
    }
    release_pipeline(renderer);
    delete renderer;
}

extern "C" __declspec(dllexport) const char *kvm_d3d11_error(
    VideoRenderer *renderer) {
    return renderer ? renderer->error : "renderer is not initialized";
}

extern "C" __declspec(dllexport) int kvm_d3d11_present(
    VideoRenderer *renderer,
    void *texture_pointer,
    unsigned int array_slice,
    unsigned int source_width,
    unsigned int source_height) {
    if (!renderer || !texture_pointer || !IsWindow(renderer->hwnd)) {
        return -1;
    }
    auto *texture = static_cast<ID3D11Texture2D *>(texture_pointer);
    D3D11_TEXTURE2D_DESC texture_desc = {};
    texture->GetDesc(&texture_desc);
    if (texture_desc.Format != DXGI_FORMAT_NV12 || array_slice >= texture_desc.ArraySize) {
        set_error(renderer, "unsupported decoder texture", E_INVALIDARG);
        return -1;
    }

    RECT client = {};
    if (!GetClientRect(renderer->hwnd, &client)) {
        set_error(renderer, "GetClientRect", HRESULT_FROM_WIN32(GetLastError()));
        return -1;
    }
    const UINT output_width = std::max<LONG>(1, client.right - client.left);
    const UINT output_height = std::max<LONG>(1, client.bottom - client.top);
    HRESULT hr = attach_device(renderer, texture);
    if (FAILED(hr)) {
        set_error(renderer, "attach D3D11 decoder device", hr);
        return -1;
    }
    if (
        !renderer->processor ||
        renderer->source_width != source_width ||
        renderer->source_height != source_height ||
        renderer->output_width != output_width ||
        renderer->output_height != output_height) {
        hr = rebuild_pipeline(
            renderer,
            source_width,
            source_height,
            output_width,
            output_height);
        if (FAILED(hr)) {
            set_error(renderer, "create D3D11 video pipeline", hr);
            return -1;
        }
    }

    ID3D11Texture2D *back_buffer = nullptr;
    ID3D11VideoProcessorInputView *input_view = nullptr;
    ID3D11VideoProcessorOutputView *output_view = nullptr;
    hr = renderer->swap_chain->GetBuffer(
        0,
        __uuidof(ID3D11Texture2D),
        reinterpret_cast<void **>(&back_buffer));
    if (SUCCEEDED(hr)) {
        D3D11_VIDEO_PROCESSOR_INPUT_VIEW_DESC input_desc = {};
        input_desc.ViewDimension = D3D11_VPIV_DIMENSION_TEXTURE2D;
        input_desc.Texture2D.MipSlice = 0;
        input_desc.Texture2D.ArraySlice = array_slice;
        hr = renderer->video_device->CreateVideoProcessorInputView(
            texture,
            renderer->enumerator,
            &input_desc,
            &input_view);
    }
    if (SUCCEEDED(hr)) {
        D3D11_VIDEO_PROCESSOR_OUTPUT_VIEW_DESC output_desc = {};
        output_desc.ViewDimension = D3D11_VPOV_DIMENSION_TEXTURE2D;
        output_desc.Texture2D.MipSlice = 0;
        hr = renderer->video_device->CreateVideoProcessorOutputView(
            back_buffer,
            renderer->enumerator,
            &output_desc,
            &output_view);
    }
    if (SUCCEEDED(hr)) {
        RECT source_rect = {
            0,
            0,
            static_cast<LONG>(source_width),
            static_cast<LONG>(source_height)};
        const double source_ratio = static_cast<double>(source_width) / source_height;
        const double output_ratio = static_cast<double>(output_width) / output_height;
        RECT destination_rect = {0, 0, static_cast<LONG>(output_width), static_cast<LONG>(output_height)};
        if (output_ratio > source_ratio) {
            const LONG width = static_cast<LONG>(output_height * source_ratio);
            destination_rect.left = (static_cast<LONG>(output_width) - width) / 2;
            destination_rect.right = destination_rect.left + width;
        } else {
            const LONG height = static_cast<LONG>(output_width / source_ratio);
            destination_rect.top = (static_cast<LONG>(output_height) - height) / 2;
            destination_rect.bottom = destination_rect.top + height;
        }
        D3D11_VIDEO_COLOR background = {};
        background.RGBA.A = 1.0f;
        renderer->video_context->VideoProcessorSetOutputBackgroundColor(
            renderer->processor,
            FALSE,
            &background);
        renderer->video_context->VideoProcessorSetStreamFrameFormat(
            renderer->processor,
            0,
            D3D11_VIDEO_FRAME_FORMAT_PROGRESSIVE);
        renderer->video_context->VideoProcessorSetStreamSourceRect(
            renderer->processor,
            0,
            TRUE,
            &source_rect);
        renderer->video_context->VideoProcessorSetStreamDestRect(
            renderer->processor,
            0,
            TRUE,
            &destination_rect);
        D3D11_VIDEO_PROCESSOR_STREAM stream = {};
        stream.Enable = TRUE;
        stream.pInputSurface = input_view;
        hr = renderer->video_context->VideoProcessorBlt(
            renderer->processor,
            output_view,
            0,
            1,
            &stream);
    }
    release_ptr(output_view);
    release_ptr(input_view);
    release_ptr(back_buffer);
    if (FAILED(hr)) {
        set_error(renderer, "D3D11 video present", hr);
        return -1;
    }
    hr = renderer->swap_chain->Present(0, DXGI_PRESENT_DO_NOT_WAIT);
    if (hr == DXGI_ERROR_WAS_STILL_DRAWING) {
        return 0;
    }
    if (FAILED(hr)) {
        set_error(renderer, "DXGI Present", hr);
        return -1;
    }
    renderer->error[0] = '\0';
    return 1;
}
