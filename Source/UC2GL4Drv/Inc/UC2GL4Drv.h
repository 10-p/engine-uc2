/*=============================================================================
	UC2GL4Drv.h: UC2GL4Drv.UC2GL4RenderDevice, the native OpenGL 4.1 core,
	OpenGL ES 3.0 and WebGL 2 binding of UC2GLDrv.

	UUC2GLRenderDevice is the renderer; this subclass only changes what it is
	bound to (UC2GLBinding.h). To the renderer it is a desktop binding: IsGLES
	is 0 on every context.
=============================================================================*/

#ifndef _INC_UC2GL4DRV
#define _INC_UC2GL4DRV

#include "UC2GLDrv.h"

#define AUTO_INITIALIZE_REGISTRANTS_UC2GL4DRV UUC2GL4RenderDevice::StaticClass();

class UUC2GL4RenderDevice : public UUC2GLRenderDevice
{
	DECLARE_CLASS(UUC2GL4RenderDevice,UUC2GLRenderDevice,CLASS_Config,UC2GL4Drv)
public:
	// An OpenGL ES 3.0 context on the desktop too; elsewhere it is always one.
	UBOOL UseOpenGLES;
	UBOOL ESContext;	// what the context is asked to be

	UUC2GL4RenderDevice();
	// The config properties are the base class's plus UseOpenGLES; the values come from this class's own ini
	// section, [UC2GL4Drv.UC2GL4RenderDevice].
	void StaticConstructor();

	virtual void Exit( UViewport* Viewport );

	// UUC2GLRenderDevice binding.
	virtual const TCHAR* BindingName();
	virtual void BindingSetContextAttributes();
	virtual UBOOL BindingCreateContext( UViewport* Viewport, UBOOL Fullscreen, INT NewX, INT NewY, UBOOL bSaveSize );
	virtual UBOOL BindingInit();
	virtual void* BindingGetProcAddress( const char* Name );
	virtual void* BindingGetRawProcAddress( const char* Name );
	virtual UBOOL BindingContextAlive();
	virtual void BindingGetDrawableSize( UViewport* Viewport, INT& Width, INT& Height );
	virtual void BindingSetSwapInterval( INT Interval );
	virtual void BindingSwap( UViewport* Viewport );
	virtual void BindingMainFramebuffer( GLuint Framebuffer );
	virtual UBOOL BindingHasPolygonMode();
	virtual UBOOL BindingWantsOneSize();
	virtual UBOOL BindingReadsDepth();
};

#endif
/*-----------------------------------------------------------------------------
	The End.
-----------------------------------------------------------------------------*/
