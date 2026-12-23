/*=============================================================================
	UC2GL4Drv.cpp: the native OpenGL 4.1 / OpenGL ES 3.0 / WebGL 2 binding of
	UC2GLDrv.

	Native: SDL2Drv creates the window and, from the attributes set here, the
	context. Web: the canvas belongs to the engine's worker, so the WebGL 2
	context is made here, directly on it, and the frame is presented with
	emscripten_webgl_commit_frame, as UC2GL4ESDrv does.
=============================================================================*/

#if defined(__EMSCRIPTEN__)
// Before the engine headers: emscripten/html5.h pulls in <time.h>, and UnFile.h defines clock(Timer) as a macro.
#include <emscripten.h>
#include <emscripten/html5.h>
#include <emscripten/html5_webgl.h>
#endif

#include "UC2GL4Drv.h"
#include "UC2GL4Compat.h"
#include "SDL.h"
#include <string.h>

/*-----------------------------------------------------------------------------
	Package and class.
-----------------------------------------------------------------------------*/

IMPLEMENT_PACKAGE(UC2GL4Drv);
IMPLEMENT_CLASS(UUC2GL4RenderDevice);

#if defined(__EMSCRIPTEN__)
static EMSCRIPTEN_WEBGL_CONTEXT_HANDLE GWebGL4Context = 0;
#endif

UUC2GL4RenderDevice::UUC2GL4RenderDevice()
{
}

void UUC2GL4RenderDevice::StaticConstructor()
{
	new(GetClass(),TEXT("UseOpenGLES"),RF_Public)UBoolProperty( CPP_PROPERTY(UseOpenGLES), TEXT("Options"), CPF_Config );
	UseOpenGLES = 0;
}

static void GL4LogStats()
{
	const FGL4CompatStats& Stats = GL4CompatStats();
	debugf( NAME_Init, TEXT("UC2GL4Drv: %i programs, %i failed; %i draws waited for theirs (%.1f ms, at most %.1f), %i were left out until it was ready; taking ready ones %.1f ms, at most %.1f"),
		Stats.Programs, Stats.Failed, Stats.Waited, (FLOAT)(Stats.WaitTime * 1000.0), (FLOAT)(Stats.LongestWait * 1000.0), Stats.LeftOut,
		(FLOAT)(Stats.TakeTime * 1000.0), (FLOAT)(Stats.LongestTake * 1000.0) );
}

void UUC2GL4RenderDevice::Exit( UViewport* Viewport )
{
	guard(UUC2GL4RenderDevice::Exit);
	GL4LogStats();
	Super::Exit( Viewport );
	unguard;
}

const TCHAR* UUC2GL4RenderDevice::BindingName()
{
#if defined(__EMSCRIPTEN__)
	return TEXT("WebGL 2");
#else
	return ESContext ? TEXT("OpenGL ES 3.0") : TEXT("OpenGL 4.1 core");
#endif
}

/*-----------------------------------------------------------------------------
	Context.
-----------------------------------------------------------------------------*/

void UUC2GL4RenderDevice::BindingSetContextAttributes()
{
#if !defined(__EMSCRIPTEN__)
#if defined(__ANDROID__)
	ESContext = 1;
#else
	if( !ValidContext )
		ESContext = UseOpenGLES;
#endif
	// The window's own framebuffer only receives the present pass.
	SDL_GL_SetAttribute( SDL_GL_RED_SIZE, 8 );
	SDL_GL_SetAttribute( SDL_GL_GREEN_SIZE, 8 );
	SDL_GL_SetAttribute( SDL_GL_BLUE_SIZE, 8 );
	SDL_GL_SetAttribute( SDL_GL_DEPTH_SIZE, 0 );
	SDL_GL_SetAttribute( SDL_GL_STENCIL_SIZE, 0 );
	SDL_GL_SetAttribute( SDL_GL_DOUBLEBUFFER, 1 );
	// Forward compatible: macOS has OpenGL 4.1 as such a context only.
	SDL_GL_SetAttribute( SDL_GL_CONTEXT_PROFILE_MASK, ESContext ? SDL_GL_CONTEXT_PROFILE_ES : SDL_GL_CONTEXT_PROFILE_CORE );
	SDL_GL_SetAttribute( SDL_GL_CONTEXT_MAJOR_VERSION, ESContext ? 3 : 4 );
	SDL_GL_SetAttribute( SDL_GL_CONTEXT_MINOR_VERSION, ESContext ? 0 : 1 );
	SDL_GL_SetAttribute( SDL_GL_CONTEXT_FLAGS, ESContext ? 0 : SDL_GL_CONTEXT_FORWARD_COMPATIBLE_FLAG );
#endif
}

UBOOL UUC2GL4RenderDevice::BindingCreateContext( UViewport* Viewport, UBOOL Fullscreen, INT NewX, INT NewY, UBOOL bSaveSize )
{
#if defined(__EMSCRIPTEN__)
	// The engine draws at the canvas's size in DEVICE pixels, whatever the ini or the caller
	// asks for: the canvas's CSS box is the page's business, and a frame of another size would
	// be resampled by the browser (the ini's 640x480 stretched over a 1024x768 box).
	// Both calls are answered by the browser's main thread.
	{
		double CssW = 0.0, CssH = 0.0;
		if( emscripten_get_element_css_size( "#canvas", &CssW, &CssH ) == EMSCRIPTEN_RESULT_SUCCESS )
		{
			double	Ratio	= emscripten_get_device_pixel_ratio();
			// Odd widths too (the viewport does not round the width to even on the web): a 1023-CSS-pixel
			// box at 125 % is 1279 device pixels, not 1278.
			INT		W		= (INT)(CssW * Ratio + 0.5),
					H		= (INT)(CssH * Ratio + 0.5);
			if( W >= 320 && H >= 200 && (W != NewX || H != NewY) )
			{
				if( GUfrontLog )
					debugf( NAME_Init, TEXT("UC2GL4Drv: the canvas is %ix%i device pixels (CSS %.0fx%.0f, ratio %.2f): drawing at that size instead of %ix%i"), W, H, CssW, CssH, Ratio, NewX, NewY );
				NewX = W;
				NewY = H;
			}
		}
	}
	// SDL: the window (the canvas) and its size, no GL.
	if( !Viewport->ResizeViewport( Fullscreen ? BLIT_Fullscreen : 0, NewX, NewY, bSaveSize ) )
		return 0;
	if( GWebGL4Context > 0 )
	{
		emscripten_webgl_make_context_current( GWebGL4Context );
		return 1;
	}
	EmscriptenWebGLContextAttributes Attrs;
	emscripten_webgl_init_context_attributes( &Attrs );
	// WebGL 2 = OpenGL ES 3.0.
	Attrs.majorVersion					= 2;
	Attrs.minorVersion					= 0;
	// The canvas only receives the present pass: the scene has its own framebuffer object
	// with depth and stencil, and the picture is opaque.
	Attrs.alpha							= 0;
	Attrs.depth							= 0;
	Attrs.stencil						= 0;
	Attrs.antialias						= 0;
	Attrs.premultipliedAlpha			= 0;
	Attrs.preserveDrawingBuffer			= 0;
	Attrs.powerPreference				= EM_WEBGL_POWER_PREFERENCE_HIGH_PERFORMANCE;
	Attrs.enableExtensionsByDefault		= 1;
	// The frame is ours to present (emscripten_webgl_commit_frame in BindingSwap).
	Attrs.explicitSwapControl			= 1;
	Attrs.renderViaOffscreenBackBuffer	= 1;
	GWebGL4Context = emscripten_webgl_create_context( "#canvas", &Attrs );
	if( GWebGL4Context <= 0 )
	{
		debugf( NAME_Warning, TEXT("UC2GL4Drv: could not create a WebGL 2 context on the engine's thread (result %i)"), (INT)GWebGL4Context );
		GWebGL4Context = 0;
		return 0;
	}
	if( emscripten_webgl_make_context_current( GWebGL4Context ) != EMSCRIPTEN_RESULT_SUCCESS )
	{
		debugf( NAME_Init, TEXT("UC2GL4Drv: could not make the WebGL context current") );
		return 0;
	}
	return 1;
#else
	// SDL2Drv creates the GL window and context for BLIT_OpenGL, from the attributes above.
	if( Viewport->ResizeViewport( (Fullscreen ? BLIT_Fullscreen : 0) | BLIT_OpenGL, NewX, NewY, bSaveSize ) )
		return 1;
	if( ESContext || ValidContext )
		return 0;
	debugf( NAME_Init, TEXT("UC2GL4Drv: no OpenGL 4.1 core context: trying OpenGL ES 3.0") );
	UseOpenGLES = 1;
	BindingSetContextAttributes();
	UseOpenGLES = 0;
	return Viewport->ResizeViewport( (Fullscreen ? BLIT_Fullscreen : 0) | BLIT_OpenGL, NewX, NewY, bSaveSize );
#endif
}

UBOOL UUC2GL4RenderDevice::BindingContextAlive()
{
#if defined(__EMSCRIPTEN__)
	return GWebGL4Context > 0 && emscripten_webgl_get_current_context() == GWebGL4Context;
#else
	return SDL_GL_GetCurrentContext() != NULL;
#endif
}

void UUC2GL4RenderDevice::BindingGetDrawableSize( UViewport* Viewport, INT& Width, INT& Height )
{
#if defined(__EMSCRIPTEN__)
	int W = 0, H = 0;
	if( GWebGL4Context > 0 && emscripten_webgl_get_drawing_buffer_size( GWebGL4Context, &W, &H ) == EMSCRIPTEN_RESULT_SUCCESS && W > 0 && H > 0 )
	{
		Width	= W;
		Height	= H;
	}
#else
	SDL_Window* Window = (SDL_Window*)Viewport->GetWindow();
	if( Window )
		SDL_GL_GetDrawableSize( Window, &Width, &Height );
#endif
}

void UUC2GL4RenderDevice::BindingSetSwapInterval( INT Interval )
{
#if !defined(__EMSCRIPTEN__)
	SDL_GL_SetSwapInterval( Interval );
#endif
}

void UUC2GL4RenderDevice::BindingSwap( UViewport* Viewport )
{
	if( GUfrontLog )
	{
		// The tests read these after a run that does not exit.
		static INT Logged = 0;
		static DOUBLE LogTime = 0.0;
		if( GL4CompatStats().Programs != Logged && appSeconds() - LogTime > 5.0 )
		{
			Logged	= GL4CompatStats().Programs;
			LogTime	= appSeconds();
			GL4LogStats();
		}
	}
#if defined(__EMSCRIPTEN__)
	emscripten_webgl_commit_frame();
#else
	SDL_GL_SwapWindow( (SDL_Window*)Viewport->GetWindow() );
#endif
	GL4CompatEndFrame();
}

/*-----------------------------------------------------------------------------
	Entry points.
-----------------------------------------------------------------------------*/

#if defined(__EMSCRIPTEN__)
extern "C" void emscripten_glGetBufferSubData( GLenum Target, GLintptr Offset, GLsizeiptr Size, void* Data );
#endif

static void* GL4GetProc( const char* Name )
{
#if defined(__EMSCRIPTEN__)
	// Emscripten's WebGL 2 lookup has no glGetBufferSubData (WebGL 2's getBufferSubData); the linked one serves.
	if( !strcmp( Name, "glGetBufferSubData" ) )
		return (void*)&emscripten_glGetBufferSubData;
	return emscripten_webgl_get_proc_address( Name );
#else
	return SDL_GL_GetProcAddress( Name );
#endif
}

static void GL4Log( const char* Text )
{
	debugf( NAME_Init, TEXT("%s"), appFromAnsi(Text) );
}

static double GL4Clock()
{
	return appSeconds();
}

UBOOL UUC2GL4RenderDevice::BindingInit()
{
	// -WAITFORSHADERS: no draw is left out, for pictures that are compared.
	return GL4CompatInit( GL4GetProc, GL4Log, GL4Clock, ParseParam( appCmdLine(), TEXT("WAITFORSHADERS") ) != 0 );
}

void* UUC2GL4RenderDevice::BindingGetProcAddress( const char* Name )
{
	return GL4CompatGetProc( Name );
}

void* UUC2GL4RenderDevice::BindingGetRawProcAddress( const char* Name )
{
	return GL4GetProc( Name );
}

void UUC2GL4RenderDevice::BindingMainFramebuffer( GLuint Framebuffer )
{
	GL4CompatMainFramebuffer( Framebuffer );

	// The post-process effects draw into targets of their own, where a draw waits for its program: these start to link
	// here, not when an effect first shows. (Each with the vertex shader the engine's effect asks for.)
	static const struct { BYTE PixelShader; DWORD Variant; QWORD VertexShader; } Effects[] =
	{
		{ PS_Blur,						0,		0x55000000021ULL },
		{ PS_Blur,						64,		0x55000000021ULL },
		{ PS_Blur,						128,	0x55000000021ULL },
		{ PS_Blur,						192,	0x55000000021ULL },
		{ PS_DepthOfField,				0,		0x7000021ULL },
		{ PS_MotionBlur,				0,		0x3f000021ULL },
		{ PS_BloomSelect,				0,		0x1ff000021ULL },
		{ PS_EmissiveSelectBlur,		0,		0x55000000021ULL },
		{ PS_LuminanceTexIndex,			0,		0x1ff000021ULL },
		{ PS_Distortion,				0,		0x1000000000021ULL },
		{ PS_AdditiveDistortion,		0,		0x1ff0000a1ULL },
		{ PS_DistortionAccum,			0,		0x500003f0000a1ULL },
		{ PS_ShadowBlur,				0,		0x55000000021ULL },
		{ PS_ColorRemap,				0,		0x4000007000021ULL },
	};
	for( INT i=0; UsePixelShaders && i<ARRAY_COUNT(Effects); i++ )
		if( PixelShaderState[Effects[i].PixelShader] == PSS_Ready )
			GetProgram( Effects[i].PixelShader, Effects[i].Variant, Effects[i].VertexShader );
}

UBOOL UUC2GL4RenderDevice::BindingHasPolygonMode()
{
	return !GL4CompatIsES();
}

UBOOL UUC2GL4RenderDevice::BindingReadsDepth()
{
	return !GL4CompatIsES();
}

UBOOL UUC2GL4RenderDevice::BindingWantsOneSize()
{
#if defined(__EMSCRIPTEN__)
	return 1;
#else
	return 0;
#endif
}

/*-----------------------------------------------------------------------------
	The End.
-----------------------------------------------------------------------------*/
