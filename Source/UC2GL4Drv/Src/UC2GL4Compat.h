/*=============================================================================
	UC2GL4Compat.h: the OpenGL functions UC2GLDrv calls, on OpenGL 4.1 core,
	OpenGL ES 3.0 and WebGL 2.

	Those have no fixed-function state and another GLSL. Here is what the driver
	still uses of the old: matrices, lights, fog, alpha test, texture coordinate
	generation and vertex arrays are kept as state and reach the programs as
	uniforms and attributes; GLSL 1.20 sources are translated; a fragment program
	without a vertex shader gets one that does the fixed-function vertex stage.

	Programs link in the background where the context can tell when one is done
	(KHR_parallel_shader_compile). A draw into the main framebuffer, which is
	drawn again whole every frame, is left out until its program is ready; any
	other draw waits for it, and so does every draw of the first frame after a
	level load.
=============================================================================*/

#ifndef _INC_UC2GL4COMPAT
#define _INC_UC2GL4COMPAT

struct FGL4CompatStats
{
	int		Programs,			// linked or linking
			Failed,
			Waited,				// draws that waited for their program
			LeftOut;			// draws left out until it was ready
	double	WaitTime,			// seconds: those draws, and the longest of them;
			LongestWait,
			TakeTime,			// taking programs that were ready, and the longest of those
			LongestTake;
};

typedef void* (*FGL4GetProc)( const char* Name );
typedef void (*FGL4Log)( const char* Text );
typedef double (*FGL4Clock)();

// Starts on the current context; 0 (and what is missing in the log) when it is not one of the three.
bool GL4CompatInit( FGL4GetProc GetProc, FGL4Log Log, FGL4Clock Clock, bool WaitForPrograms );

// The function the driver calls by this OpenGL name: the layer's own or the context's.
void* GL4CompatGetProc( const char* Name );

// The framebuffer whose draws may be left out for a frame. From the first call on, a shader's compile status is
// not waited for: the ones made before it are the driver's own checks at the start.
void GL4CompatMainFramebuffer( unsigned int Framebuffer );

// After every presented frame: takes the programs whose turn it is.
void GL4CompatEndFrame();

bool GL4CompatIsES();
const FGL4CompatStats& GL4CompatStats();

#endif
