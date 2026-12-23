/*=============================================================================
	UC2GL4Compat.cpp: UC2GLDrv's OpenGL functions on OpenGL 4.1 core, OpenGL ES
	3.0 and WebGL 2 (UC2GL4Compat.h).
=============================================================================*/

#include "UC2GLBinding.h"
#include "UC2GL4Compat.h"
#include "GL4Transcode.h"

#include <math.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <map>
#include <string>
#include <vector>

#ifndef GL_COMPLETION_STATUS_KHR
#define GL_COMPLETION_STATUS_KHR 0x91B1
#endif
#ifndef GL_TEXTURE_ASTC_DECODE_PRECISION_EXT
#define GL_TEXTURE_ASTC_DECODE_PRECISION_EXT 0x8F69
#endif
#ifndef GL_SYNC_GPU_COMMANDS_COMPLETE
#define GL_SYNC_GPU_COMMANDS_COMPLETE 0x9117
#define GL_SYNC_STATUS 0x9114
#define GL_SIGNALED 0x9119
#endif
#ifndef GL_RGB565
#define GL_RGB565 0x8D62
#endif

/*-----------------------------------------------------------------------------
	The context's functions.
-----------------------------------------------------------------------------*/

#define GL4_FUNCS(F) \
	F(void,ActiveTexture,(GLenum)) \
	F(void,AttachShader,(GLuint,GLuint)) \
	F(void,BindAttribLocation,(GLuint,GLuint,const GLchar*)) \
	F(void,BindBuffer,(GLenum,GLuint)) \
	F(void,BindFramebuffer,(GLenum,GLuint)) \
	F(void,BindVertexArray,(GLuint)) \
	F(void,ClearDepthf,(GLfloat)) \
	F(void,CompileShader,(GLuint)) \
	F(void,CompressedTexImage2D,(GLenum,GLint,GLenum,GLsizei,GLsizei,GLint,GLsizei,const GLvoid*)) \
	F(GLuint,CreateProgram,(void)) \
	F(GLuint,CreateShader,(GLenum)) \
	F(void,DeleteBuffers,(GLsizei,const GLuint*)) \
	F(void,DeleteProgram,(GLuint)) \
	F(void,DeleteShader,(GLuint)) \
	F(void,DeleteSync,(void*)) \
	F(void,Disable,(GLenum)) \
	F(void,DisableVertexAttribArray,(GLuint)) \
	F(void,DrawArrays,(GLenum,GLint,GLsizei)) \
	F(void,DrawElements,(GLenum,GLsizei,GLenum,const GLvoid*)) \
	F(void,Enable,(GLenum)) \
	F(void,EnableVertexAttribArray,(GLuint)) \
	F(void*,FenceSync,(GLenum,GLbitfield)) \
	F(void,GenVertexArrays,(GLsizei,GLuint*)) \
	F(GLint,GetAttribLocation,(GLuint,const GLchar*)) \
	F(void,GetFramebufferAttachmentParameteriv,(GLenum,GLenum,GLenum,GLint*)) \
	F(void,GetIntegerv,(GLenum,GLint*)) \
	F(void,GetProgramInfoLog,(GLuint,GLsizei,GLsizei*,GLchar*)) \
	F(void,GetProgramiv,(GLuint,GLenum,GLint*)) \
	F(void,GetShaderInfoLog,(GLuint,GLsizei,GLsizei*,GLchar*)) \
	F(void,GetShaderiv,(GLuint,GLenum,GLint*)) \
	F(const GLubyte*,GetString,(GLenum)) \
	F(const GLubyte*,GetStringi,(GLenum,GLuint)) \
	F(void,GetSynciv,(void*,GLenum,GLsizei,GLsizei*,GLint*)) \
	F(GLint,GetUniformLocation,(GLuint,const GLchar*)) \
	F(void,LinkProgram,(GLuint)) \
	F(void,PixelStorei,(GLenum,GLint)) \
	F(void,ReadPixels,(GLint,GLint,GLsizei,GLsizei,GLenum,GLenum,GLvoid*)) \
	F(void,ShaderSource,(GLuint,GLsizei,const GLchar* const*,const GLint*)) \
	F(void,TexImage2D,(GLenum,GLint,GLint,GLsizei,GLsizei,GLint,GLenum,GLenum,const GLvoid*)) \
	F(void,TexParameterf,(GLenum,GLenum,GLfloat)) \
	F(void,TexParameteri,(GLenum,GLenum,GLint)) \
	F(void,TexSubImage2D,(GLenum,GLint,GLint,GLint,GLsizei,GLsizei,GLenum,GLenum,const GLvoid*)) \
	F(void,Uniform1fv,(GLint,GLsizei,const GLfloat*)) \
	F(void,Uniform1i,(GLint,GLint)) \
	F(void,Uniform1iv,(GLint,GLsizei,const GLint*)) \
	F(void,Uniform3fv,(GLint,GLsizei,const GLfloat*)) \
	F(void,Uniform4fv,(GLint,GLsizei,const GLfloat*)) \
	F(void,Uniform4iv,(GLint,GLsizei,const GLint*)) \
	F(void,UniformMatrix3fv,(GLint,GLsizei,GLboolean,const GLfloat*)) \
	F(void,UniformMatrix4fv,(GLint,GLsizei,GLboolean,const GLfloat*)) \
	F(void,UseProgram,(GLuint)) \
	F(void,VertexAttrib4f,(GLuint,GLfloat,GLfloat,GLfloat,GLfloat)) \
	F(void,VertexAttribPointer,(GLuint,GLint,GLenum,GLboolean,GLsizei,const GLvoid*))

static struct
{
	#define GL4_DECLARE(Ret,Name,Parms) Ret (APIENTRY *Name) Parms;
	GL4_FUNCS(GL4_DECLARE)
	GL4_DECLARE(void,PolygonMode,(GLenum,GLenum))					// NULL on OpenGL ES
	GL4_DECLARE(void,MaxShaderCompilerThreads,(GLuint))				// NULL without the extension, and on WebGL
	#undef GL4_DECLARE
} GL;

/*-----------------------------------------------------------------------------
	State.
-----------------------------------------------------------------------------*/

enum { UNITS = 8, LIGHTS = 8, ATTRIBS = 16 };

// The conventional arrays' attributes: where drivers that alias them have them, away from the numbers the driver
// gives its own (UC2GLResource.h VA_*, UC2GLFFProgram.cpp FF_VA_Color2) in any program that uses both.
enum { LOC_Vertex = 0, LOC_Normal = 2, LOC_Color = 3, LOC_Color2 = 4, LOC_TexCoord = 8 };

struct FMat { GLfloat M[16]; };

struct FArray
{
	bool			On;
	GLuint			Buffer;
	GLint			Size;
	GLenum			Type;
	GLboolean		Normalized;
	GLsizei			Stride;
	const GLvoid*	Pointer;
	GLfloat			Value[4];	// without the array
};

struct FLightState
{
	bool	On;
	GLfloat	Diffuse[4], Position[4], Spot[4], Attenuation[4];	// eye space; Spot.w the cutoff's cosine, Attenuation.w the exponent
};

// The uniforms the layer gives every program that names them, by what they change with.
enum EGroup { GROUP_Matrix, GROUP_Texture, GROUP_Light, GROUP_Fog, GROUP_AlphaRef, GROUP_Bias, GROUP_Vertex, GROUP_MAX };

enum EBuiltin
{
	B_MVP, B_ModelView, B_Projection, B_NormalMatrix, B_TexMatrix, B_LightAmbient, B_LightDiffuse, B_LightPosition,
	B_LightSpot, B_LightAttenuation, B_FogColor, B_FogParams, B_AlphaRef, B_LodBias, B_VertexFlags, B_Emission, B_TexGen, B_FixedFlags, B_MAX
};
static const char* const BuiltinNames[B_MAX] =
{
	"uc4_MVP", "uc4_ModelView", "uc4_Projection", "uc4_NormalMatrix", "uc4_TexMatrix", "uc4_LightAmbient", "uc4_LightDiffuse", "uc4_LightPosition",
	"uc4_LightSpot", "uc4_LightAttenuation", "uc4_FogColor", "uc4_FogParams", "uc4_AlphaRef", "uc4_LodBias", "uc4_VertexFlags", "uc4_Emission", "uc4_TexGen", "uc4_FixedFlags"
};
static const char* const BuiltinDeclarations[B_MAX] =
{
	"uniform mat4 uc4_MVP;\n", "uniform mat4 uc4_ModelView;\n", "uniform mat4 uc4_Projection;\n", "uniform mat3 uc4_NormalMatrix;\n", "uniform mat4 uc4_TexMatrix[8];\n",
	"uniform vec4 uc4_LightAmbient;\n", "uniform vec4 uc4_LightDiffuse[8];\n", "uniform vec4 uc4_LightPosition[8];\n", "uniform vec4 uc4_LightSpot[8];\n", "uniform vec4 uc4_LightAttenuation[8];\n",
	"uniform vec4 uc4_FogColor;\n", "uniform vec4 uc4_FogParams;\n", "uniform float uc4_AlphaRef;\n", "uniform float uc4_LodBias[8];\n",
	"uniform ivec4 uc4_VertexFlags;\n", "uniform vec4 uc4_Emission;\n", "uniform int uc4_TexGen[8];\n", "uniform ivec4 uc4_FixedFlags;\n"
};

struct FShader
{
	GLenum						Type;
	GLuint						Name;
	std::string					Source;			// translated
	std::vector<std::string>	Attributes;		// the source's own
};

// A uniform as the driver knows it: its location is its index in FProgram::Uniforms.
struct FUniform
{
	enum EType { None, Int, Float1, Float3, Float4, Matrix3, Matrix4 };
	std::string				Name;
	EType					Type;
	GLint					Location;
	bool					Dirty;
	std::vector<GLfloat>	Data;			// an Int's value too: a sampler's unit
};

struct FProgram
{
	GLuint					Name;
	GLuint					VertexShader,
							FragmentShader;	// the layer's names
	std::map<std::string,GLuint> Bound;		// glBindAttribLocation
	bool					Linked,			// its link is asked for: the context's starts at once or when its turn comes
							Issued, Ready, Failed;
	void*					Fence;			// behind its link, without KHR_parallel_shader_compile
	int						PollFrame;		// the last frame that asked whether it is ready
	std::vector<FUniform>	Uniforms;
	GLint					Builtins[B_MAX];
	unsigned int			Versions[GROUP_MAX];
	unsigned int			Conventional,	// attribute locations that read the conventional arrays
							Generic;		// and the driver's own
};

static struct FState
{
	FGL4GetProc		GetProc;
	FGL4Log			Log;
	FGL4Clock		Clock;
	bool			IsES, Parallel, Started, ASTCPrecision;		// Parallel: KHR_parallel_shader_compile
	GLenum			TranscodeFormat;	// what DXT textures are transcoded to without S3TC (GL4Transcode.h), or 0
	std::string		Version, Extensions;
	FGL4CompatStats	Stats;

	std::map<GLuint,FShader>	Shaders;
	std::map<GLuint,FProgram*>	Programs;
	FProgram*		Current;
	FProgram*		Default;		// for a draw without a program
	std::vector<FProgram*>		Pending;	// linking in the background, in the order they were asked for
	int				Frame;
	double			FrameStart,
					HoldUntil,		// until then every draw waits for its program
					FrameTake;		// what taking ready programs has cost the frame, in seconds
	GLuint			FixedVertex;	// the fixed-function vertex stage
	GLuint			UsedProgram, MainFramebuffer, DrawFramebuffer;

	GLenum			MatrixMode;
	FMat			ModelView, Projection, Texture[UNITS];
	int				Unit, ClientUnit;
	FLightState		Light[LIGHTS];
	GLfloat			LightAmbient[4], Diffuse[4], Emission[4];
	bool			Lighting, ColorMaterial, Fog, AlphaTest,
					Textured;		// unit 0
	GLfloat			FogStart, FogEnd, FogColor[4];
	GLenum			AlphaFunc;
	GLfloat			AlphaRef, LodBias[UNITS];
	GLenum			TexGenMode[UNITS];
	bool			TexGen[UNITS];
	unsigned int	Versions[GROUP_MAX];

	FArray			Conventional[ATTRIBS], Generic[ATTRIBS], Applied[ATTRIBS];
	bool			AppliedValid[ATTRIBS];
	GLuint			ArrayBuffer, AppliedBuffer;
	GLint			UnpackAlignment;
	std::vector<unsigned char> Scratch, Transcoded;
} S;

static void Logf( const char* Format, ... )
{
	char Text[2048];
	va_list Args;
	va_start( Args, Format );
	vsnprintf( Text, sizeof(Text), Format, Args );
	va_end( Args );
	S.Log( Text );
}

static void Touch( EGroup Group ) { S.Versions[Group]++; }

/*-----------------------------------------------------------------------------
	Matrices. Column vectors, as OpenGL's.
-----------------------------------------------------------------------------*/

static const FMat Identity = {{ 1,0,0,0, 0,1,0,0, 0,0,1,0, 0,0,0,1 }};

static FMat Multiply( const FMat& A, const FMat& B )
{
	FMat R;
	for( int c=0; c<4; c++ )
		for( int r=0; r<4; r++ )
			R.M[c*4+r] = A.M[r]*B.M[c*4] + A.M[4+r]*B.M[c*4+1] + A.M[8+r]*B.M[c*4+2] + A.M[12+r]*B.M[c*4+3];
	return R;
}

static void Transform( const FMat& A, const GLfloat* V, GLfloat* Out )
{
	for( int r=0; r<4; r++ )
		Out[r] = A.M[r]*V[0] + A.M[4+r]*V[1] + A.M[8+r]*V[2] + A.M[12+r]*V[3];
}

// The inverse transpose of the upper left 3x3.
static void NormalMatrix( const FMat& A, GLfloat* N )
{
	const GLfloat* M = A.M;
	const GLfloat C[9] =
	{
		M[5]*M[10]-M[6]*M[9], M[6]*M[8]-M[4]*M[10], M[4]*M[9]-M[5]*M[8],
		M[2]*M[9]-M[1]*M[10], M[0]*M[10]-M[2]*M[8], M[1]*M[8]-M[0]*M[9],
		M[1]*M[6]-M[2]*M[5], M[2]*M[4]-M[0]*M[6], M[0]*M[5]-M[1]*M[4]
	};
	const GLfloat Det = M[0]*C[0] + M[1]*C[1] + M[2]*C[2], Scale = Det != 0.f ? 1.f / Det : 0.f;
	for( int i=0; i<9; i++ )
		N[i] = C[i] * Scale;
}

/*-----------------------------------------------------------------------------
	GLSL.
-----------------------------------------------------------------------------*/

static bool IsIdent( char C ) { return (C >= 'a' && C <= 'z') || (C >= 'A' && C <= 'Z') || (C >= '0' && C <= '9') || C == '_'; }

static bool Names( const std::string& Source, const char* Name )
{
	const size_t Len = strlen( Name );
	for( size_t At = Source.find( Name ); At != std::string::npos; At = Source.find( Name, At + 1 ) )
		if( (At == 0 || !IsIdent( Source[At-1] )) && (At + Len >= Source.size() || !IsIdent( Source[At+Len] )) )
			return true;
	return false;
}

static std::string Header( GLenum Type )
{
	std::string H = S.IsES ? "#version 300 es\n" : "#version 410 core\n";
	if( S.IsES )
		H += "precision highp float;\nprecision highp int;\nprecision highp sampler2D;\nprecision highp samplerCube;\n";
	return H;
}

// Declares the layer's uniforms, attributes and varyings a translated source names.
static std::string Declarations( GLenum Type, const std::string& Source )
{
	std::string D;
	for( int i=0; i<B_MAX; i++ )
		if( Names( Source, BuiltinNames[i] ) )
			D += BuiltinDeclarations[i];
	const char* const Direction = Type == GL_VERTEX_SHADER ? "out" : "in";
	static const char* const Varyings[4][2] = { { "uc4_FrontColor", "vec4 uc4_FrontColor" }, { "uc4_FrontSecondaryColor", "vec4 uc4_FrontSecondaryColor" }, { "uc4_TexCoord", "vec4 uc4_TexCoord[8]" }, { "uc4_EyeZ", "float uc4_EyeZ" } };
	for( int i=0; i<4; i++ )
		if( Names( Source, Varyings[i][0] ) )
			D += std::string(Direction) + " " + Varyings[i][1] + ";\n";
	if( Type == GL_VERTEX_SHADER )
	{
		static const struct { const char* Name; int Location; } Attributes[4] = { { "uc4_Vertex", LOC_Vertex }, { "uc4_Normal", LOC_Normal }, { "uc4_Color", LOC_Color }, { "uc4_SecondaryColor", LOC_Color2 } };
		char Text[96];
		for( int i=0; i<4; i++ )
			if( Names( Source, Attributes[i].Name ) )
			{
				snprintf( Text, sizeof(Text), "layout(location = %i) in %s %s;\n", Attributes[i].Location, i == 1 ? "vec3" : "vec4", Attributes[i].Name );
				D += Text;
			}
		for( int i=0; i<UNITS; i++ )
		{
			char Name[32];
			snprintf( Name, sizeof(Name), "uc4_MultiTexCoord%i", i );
			if( Names( Source, Name ) )
			{
				snprintf( Text, sizeof(Text), "layout(location = %i) in vec4 %s;\n", LOC_TexCoord + i, Name );
				D += Text;
			}
		}
		// One surface has one depth in every program.
		D += "invariant gl_Position;\n";
	}
	else
		D += "out vec4 uc4_FragColor;\n";
	return D;
}

// The end of the bracket that opens at Open.
static size_t Closing( const std::string& T, size_t Open )
{
	int Depth = 0;
	for( size_t i=Open; i<T.size(); i++ )
	{
		if( T[i] == '(' )
			Depth++;
		else if( T[i] == ')' && --Depth == 0 )
			return i;
	}
	return std::string::npos;
}

//
// GLSL 1.20, as the driver writes it, to GLSL 4.10 or GLSL ES 3.00. The texture units' level-of-detail bias goes into
// the lookups of the samplers named after their unit (u_tex<unit>).
//
static std::string Translate( GLenum Type, const std::string& Source, std::vector<std::string>& Attributes )
{
	const bool Vertex = Type == GL_VERTEX_SHADER;
	std::string T;
	T.reserve( Source.size() * 2 );
	for( size_t i=0; i<Source.size(); )
	{
		if( Source.compare( i, 8, "#version" ) == 0 )
		{
			while( i < Source.size() && Source[i] != '\n' )
				i++;
			continue;
		}
		if( Source[i] == '/' && i + 1 < Source.size() && Source[i+1] == '/' )
		{
			// Comments stay out: they name what is replaced below.
			while( i < Source.size() && Source[i] != '\n' )
				i++;
			continue;
		}
		if( !IsIdent( Source[i] ) )
		{
			T += Source[i++];
			continue;
		}
		size_t End = i;
		while( End < Source.size() && IsIdent( Source[End] ) )
			End++;
		std::string Word = Source.substr( i, End - i );
		i = End;

		if( Word == "attribute" )
		{
			// "attribute <type> <name>;"
			size_t Semicolon = Source.find( ';', i ), From = Semicolon;
			while( From > i && IsIdent( Source[From-1] ) )
				From--;
			Attributes.push_back( Source.substr( From, Semicolon - From ) );
			T += "in";
		}
		else if( Word == "varying" )
			T += Vertex ? "out" : "in";
		else if( Word == "ftransform" )
		{
			T += "(uc4_MVP * uc4_Vertex)";
			i = Closing( Source, Source.find( '(', i ) ) + 1;
		}
		else if( Word.compare( 0, 3, "gl_" ) == 0 )
		{
			static const struct { const char *From, *Member, *To; } Table[] =
			{
				{ "gl_Vertex",				NULL,			"uc4_Vertex" },
				{ "gl_Normal",				NULL,			"uc4_Normal" },
				{ "gl_FrontColor",			NULL,			"uc4_FrontColor" },
				{ "gl_FrontSecondaryColor",	NULL,			"uc4_FrontSecondaryColor" },
				{ "gl_TexCoord",			NULL,			"uc4_TexCoord" },
				{ "gl_ModelViewMatrix",		NULL,			"uc4_ModelView" },
				{ "gl_ProjectionMatrix",	NULL,			"uc4_Projection" },
				{ "gl_NormalMatrix",		NULL,			"uc4_NormalMatrix" },
				{ "gl_TextureMatrix",		NULL,			"uc4_TexMatrix" },
				{ "gl_FragColor",			NULL,			"uc4_FragColor" },
				{ "gl_LightModel",			".ambient",		"uc4_LightAmbient" },
				{ "gl_Fog",					".color",		"uc4_FogColor" },
				{ "gl_Fog",					".start",		"uc4_FogParams.x" },
				{ "gl_Fog",					".end",			"uc4_FogParams.y" },
				{ "gl_Fog",					".scale",		"uc4_FogParams.z" },
			};
			bool Done = false;
			for( size_t k=0; k<sizeof(Table)/sizeof(Table[0]) && !Done; k++ )
				if( Word == Table[k].From && (!Table[k].Member || Source.compare( i, strlen(Table[k].Member), Table[k].Member ) == 0) )
				{
					T += Table[k].To;
					if( Table[k].Member )
						i += strlen( Table[k].Member );
					Done = true;
				}
			if( Done )
				;
			else if( Word == "gl_Color" )
				T += Vertex ? "uc4_Color" : "uc4_FrontColor";
			else if( Word == "gl_SecondaryColor" )
				T += Vertex ? "uc4_SecondaryColor" : "uc4_FrontSecondaryColor";
			else if( Word.compare( 0, 16, "gl_MultiTexCoord" ) == 0 )
				T += "uc4_" + Word.substr( 3 );
			else if( Word == "gl_LightSource" )
			{
				// gl_LightSource[i].diffuse
				size_t Bracket = Source.find( ']', i );
				std::string Index = Source.substr( i, Bracket + 1 - i );
				i = Bracket + 1;
				const bool Diffuse = Source.compare( i, 8, ".diffuse" ) == 0;
				T += (Diffuse ? "uc4_LightDiffuse" : "uc4_LightPosition") + Index;
				i += Diffuse ? 8 : 9;
			}
			else
				T += Word;
		}
		else if( Word == "texture2D" || Word == "texture2DProj" || Word == "textureCube" )
		{
			T += Word == "texture2DProj" ? "textureProj" : "texture";
			// The bias of the unit: "u_tex<unit>" is the first argument.
			size_t Open = i;
			while( Open < Source.size() && (Source[Open] == ' ' || Source[Open] == '\t') )
				Open++;
			size_t Arg = Open + 1;
			while( Arg < Source.size() && Source[Arg] == ' ' )
				Arg++;
			const size_t Close = Source[Open] == '(' ? Closing( Source, Open ) : std::string::npos;
			if( Vertex || Close == std::string::npos || Source.compare( Arg, 5, "u_tex" ) || Source[Arg+5] < '0' || Source[Arg+5] > '7' || IsIdent( Source[Arg+6] ) )
				continue;
			int Commas = 0, Depth = 0;
			for( size_t k=Open+1; k<Close; k++ )
			{
				Depth += Source[k] == '(' ? 1 : Source[k] == ')' ? -1 : 0;
				Commas += Source[k] == ',' && !Depth;
			}
			std::vector<std::string> None;
			std::string Inner = Translate( Type, Source.substr( Open, Close - Open ), None );
			T += Inner + (Commas > 1 ? " + uc4_LodBias[" : ", uc4_LodBias[") + Source[Arg+5] + "])";
			i = Close + 1;
		}
		else
			T += Word;
	}
	return T;
}

// A whole shader: header, declarations, the source, and the alpha test after a fragment shader's main().
static std::string Finish( GLenum Type, std::string Body )
{
	if( Type == GL_FRAGMENT_SHADER )
	{
		size_t Main = std::string::npos;
		for( size_t At = Body.find( "void main" ); At != std::string::npos; At = Body.find( "void main", At + 1 ) )
			if( !IsIdent( Body[At+9] ) )
				Main = At;
		if( Main != std::string::npos )
		{
			Body.replace( Main + 5, 4, "uc4_main" );
			Body += "\nvoid main()\n{\n\tuc4_main();\n\tif( uc4_AlphaRef >= 0.0 && !(uc4_FragColor.a > uc4_AlphaRef) )\n\t\tdiscard;\n}\n";
		}
	}
	return Header( Type ) + Declarations( Type, Body ) + Body;
}

static const char FixedVertexSource[] =
	"void main()\n"
	"{\n"
	"	gl_Position = (uc4_MVP * uc4_Vertex);\n"
	"	vec4 Eye = uc4_ModelView * uc4_Vertex;\n"
	"	uc4_EyeZ = Eye.z;\n"
	"	vec3 Normal = uc4_NormalMatrix * uc4_Normal;\n"
	"	Normal *= inversesqrt(max(dot(Normal, Normal), 1.0e-20));\n"
	// VertexFlags: 1 lit, 2 the vertex color is the emission | the lights | the units with coordinates
	"	if( (uc4_VertexFlags.x & 1) != 0 )\n"
	"	{\n"
	"		vec3 Sum = ((uc4_VertexFlags.x & 2) != 0 ? uc4_Color.rgb : uc4_Emission.rgb) + uc4_LightAmbient.rgb;\n"
	"		for( int i=0; i<8; i++ )\n"
	"		{\n"
	"			if( (uc4_VertexFlags.y & (1 << i)) == 0 )\n"
	"				continue;\n"
	"			vec3 L = uc4_LightPosition[i].xyz;\n"
	"			float Scale = 1.0;\n"
	"			if( uc4_LightPosition[i].w != 0.0 )\n"
	"			{\n"
	"				L -= Eye.xyz;\n"
	"				float D = length(L);\n"
	"				Scale = 1.0 / max(uc4_LightAttenuation[i].x + D * (uc4_LightAttenuation[i].y + D * uc4_LightAttenuation[i].z), 1.0e-20);\n"
	"			}\n"
	"			L *= inversesqrt(max(dot(L, L), 1.0e-20));\n"
	"			if( uc4_LightSpot[i].w > -1.5 )\n"
	"			{\n"
	"				float C = dot(-L, uc4_LightSpot[i].xyz);\n"
	"				Scale *= C < uc4_LightSpot[i].w ? 0.0 : pow(max(C, 1.0e-6), uc4_LightAttenuation[i].w);\n"
	"			}\n"
	"			Sum += uc4_LightDiffuse[i].rgb * (max(dot(Normal, L), 0.0) * Scale);\n"
	"		}\n"
	"		uc4_FrontColor = vec4(clamp(Sum, 0.0, 1.0), 1.0);\n"
	"	}\n"
	"	else\n"
	"		uc4_FrontColor = uc4_Color;\n"
	"	uc4_FrontSecondaryColor = vec4(uc4_SecondaryColor.rgb, 1.0);\n"
	"	vec4 Coord[8];\n"
	"	Coord[0] = uc4_MultiTexCoord0; Coord[1] = uc4_MultiTexCoord1; Coord[2] = uc4_MultiTexCoord2; Coord[3] = uc4_MultiTexCoord3;\n"
	"	Coord[4] = uc4_MultiTexCoord4; Coord[5] = uc4_MultiTexCoord5; Coord[6] = uc4_MultiTexCoord6; Coord[7] = uc4_MultiTexCoord7;\n"
	"	for( int i=0; i<8; i++ )\n"
	"	{\n"
	"		if( i >= uc4_VertexFlags.z )\n"
	"		{\n"
	"			uc4_TexCoord[i] = vec4(0.0, 0.0, 0.0, 1.0);\n"
	"			continue;\n"
	"		}\n"
	"		if( uc4_TexGen[i] == 1 )\n"
	"			Coord[i].xyz = Eye.xyz;\n"
	"		else if( uc4_TexGen[i] == 2 )\n"
	"			Coord[i].xyz = Normal;\n"
	"		else if( uc4_TexGen[i] == 3 )\n"
	"			Coord[i].xyz = reflect(normalize(Eye.xyz), Normal);\n"
	"		uc4_TexCoord[i] = uc4_TexMatrix[i] * Coord[i];\n"
	"	}\n"
	"}\n";

static GLuint Compile( GLenum Type, const std::string& Source )
{
	GLuint Name = GL.CreateShader( Type );
	const GLchar* Text = Source.c_str();
	GL.ShaderSource( Name, 1, &Text, NULL );
	GL.CompileShader( Name );
	return Name;
}

/*-----------------------------------------------------------------------------
	Programs.
-----------------------------------------------------------------------------*/

static GLuint APIENTRY CreateShader( GLenum Type )
{
	const GLuint Name = GL.CreateShader( Type );
	FShader& Shader = S.Shaders[Name];
	Shader.Type = Type;
	Shader.Name = Name;
	return Name;
}

static void APIENTRY ShaderSource( GLuint Name, GLsizei Count, const GLchar* const* Strings, const GLint* Lengths )
{
	FShader& Shader = S.Shaders[Name];
	std::string Source;
	for( GLsizei i=0; i<Count; i++ )
		Source += Lengths && Lengths[i] >= 0 ? std::string( Strings[i], Lengths[i] ) : std::string( Strings[i] );
	Shader.Attributes.clear();
	Shader.Source = Finish( Shader.Type, Translate( Shader.Type, Source, Shader.Attributes ) );
	const GLchar* Text = Shader.Source.c_str();
	GL.ShaderSource( Name, 1, &Text, NULL );
}

static void APIENTRY GetShaderiv( GLuint Name, GLenum What, GLint* Value )
{
	if( What == GL_COMPILE_STATUS && S.Started )
		*Value = GL_TRUE;	// an error shows when the program is linked
	else
		GL.GetShaderiv( Name, What, Value );
}

static void APIENTRY GetShaderInfoLog( GLuint Name, GLsizei Size, GLsizei* Length, GLchar* Text )
{
	GL.GetShaderInfoLog( Name, Size, Length, Text );
	Logf( "UC2GL4Drv: shader source:\n%.1900s", S.Shaders[Name].Source.c_str() );
}

static void APIENTRY DeleteShader( GLuint Name )
{
	if( Name )
	{
		S.Shaders.erase( Name );
		GL.DeleteShader( Name );
	}
}

static GLuint APIENTRY CreateProgram()
{
	FProgram* P = new FProgram();
	P->Name = GL.CreateProgram();
	for( int i=0; i<B_MAX; i++ )
		P->Builtins[i] = -1;
	S.Programs[P->Name] = P;
	return P->Name;
}

static FProgram* Find( GLuint Name )
{
	std::map<GLuint,FProgram*>::iterator It = S.Programs.find( Name );
	return It == S.Programs.end() ? NULL : It->second;
}

static void APIENTRY AttachShader( GLuint Program, GLuint Shader )
{
	FProgram* P = Find( Program );
	if( P )
		(S.Shaders[Shader].Type == GL_VERTEX_SHADER ? P->VertexShader : P->FragmentShader) = Shader;
}

static void APIENTRY BindAttribLocation( GLuint Program, GLuint Index, const GLchar* Name )
{
	FProgram* P = Find( Program );
	if( P )
		P->Bound[Name] = Index;
}

static void AddUniforms( FProgram* P, const std::string& Source )
{
	// "uniform [precision] <type> <name>[...];" of the driver's own.
	for( size_t At = Source.find( "uniform " ); At != std::string::npos; At = Source.find( "uniform ", At + 1 ) )
	{
		size_t End = Source.find( ';', At ), Bracket = Source.find( '[', At );
		if( End == std::string::npos )
			break;
		size_t To = Bracket < End ? Bracket : End, From = To;
		while( From > At && IsIdent( Source[From-1] ) )
			From--;
		const std::string Name = Source.substr( From, To - From );
		bool Known = Name.compare( 0, 4, "uc4_" ) == 0;
		for( size_t i=0; i<P->Uniforms.size(); i++ )
			Known = Known || P->Uniforms[i].Name == Name;
		if( Known )
			continue;
		FUniform U;
		U.Name		= Name;
		U.Type		= FUniform::None;
		U.Location	= -1;
		U.Dirty		= false;
		P->Uniforms.push_back( U );
	}
}

static void Issue( FProgram* P )
{
	GL.LinkProgram( P->Name );
	// It signals once the commands ahead of it have run, the link's with them.
	if( !S.Parallel )
		P->Fence = GL.FenceSync( GL_SYNC_GPU_COMMANDS_COMPLETE, 0 );
	P->Issued = true;
}

// Takes the program out of those that link.
static void Forget( FProgram* P )
{
	if( P->Fence )
		GL.DeleteSync( P->Fence );
	P->Fence = NULL;
	for( size_t i=0; i<S.Pending.size(); i++ )
		if( S.Pending[i] == P )
		{
			S.Pending.erase( S.Pending.begin() + i );
			break;
		}
}

static void APIENTRY LinkProgram( GLuint Program )
{
	FProgram* P = Find( Program );
	if( !P )
		return;
	const FShader* Vertex = P->VertexShader ? &S.Shaders[P->VertexShader] : NULL;
	GL.AttachShader( P->Name, Vertex ? Vertex->Name : S.FixedVertex );
	if( P->FragmentShader )
		GL.AttachShader( P->Name, P->FragmentShader );
	for( std::map<std::string,GLuint>::iterator It=P->Bound.begin(); It!=P->Bound.end(); ++It )
		GL.BindAttribLocation( P->Name, It->second, It->first.c_str() );
	P->Uniforms.clear();
	if( Vertex )
		AddUniforms( P, Vertex->Source );
	if( P->FragmentShader )
		AddUniforms( P, S.Shaders[P->FragmentShader].Source );
	P->Linked	= true;
	P->Issued	= P->Ready = P->Failed = false;
	S.Stats.Programs++;
	Forget( P );
	// A browser links programs in the queue that also draws, and a driver may link on the frame's own thread: one at a
	// time keeps it short.
#ifdef __EMSCRIPTEN__
	const bool AtOnce = false;
#else
	const bool AtOnce = S.Parallel;
#endif
	if( AtOnce || S.Pending.empty() )
		Issue( P );
	S.Pending.push_back( P );
}

// Whether the program can draw, waiting for its link if asked to.
static bool MakeReady( FProgram* P, bool Wait )
{
	if( P->Ready )
		return true;
	if( P->Failed || !P->Linked )
		return false;
	if( !Wait )
	{
		// Asking is a round trip to the driver, and taking a ready program is work there: a frame asks once for each,
		// and takes no more when that has cost it this long.
		const double TakeBudget = 0.003;
		if( !P->Issued || P->PollFrame == S.Frame || S.FrameTake > TakeBudget )
			return false;
		P->PollFrame = S.Frame;
		GLint Done = 1;
		if( S.Parallel )
			GL.GetProgramiv( P->Name, GL_COMPLETION_STATUS_KHR, &Done );
		else if( P->Fence )
		{
			GL.GetSynciv( P->Fence, GL_SYNC_STATUS, 1, NULL, &Done );
			Done = Done == GL_SIGNALED;
		}
		if( !Done )
			return false;
	}
	const double Start = S.Clock();
	if( !P->Issued )
		Issue( P );
	Forget( P );
	GLint Status = 0;
	GL.GetProgramiv( P->Name, GL_LINK_STATUS, &Status );
	if( !Status )
	{
		char Text[1024] = "";
		GL.GetProgramInfoLog( P->Name, sizeof(Text)-1, NULL, Text );
		Logf( "UC2GL4Drv: a program does not link: %s", Text );
		std::map<GLuint,FShader>::iterator Fragment = S.Shaders.find( P->FragmentShader );
		if( Fragment != S.Shaders.end() )
			Logf( "UC2GL4Drv: its fragment shader:\n%.1900s", Fragment->second.Source.c_str() );
		P->Failed = true;
		S.Stats.Failed++;
		return false;
	}
	for( int i=0; i<B_MAX; i++ )
		P->Builtins[i] = GL.GetUniformLocation( P->Name, BuiltinNames[i] );
	for( int i=0; i<GROUP_MAX; i++ )
		P->Versions[i] = 0;
	for( size_t i=0; i<P->Uniforms.size(); i++ )
	{
		P->Uniforms[i].Location	= GL.GetUniformLocation( P->Name, P->Uniforms[i].Name.c_str() );
		P->Uniforms[i].Dirty	= P->Uniforms[i].Type != FUniform::None;
	}
	P->Conventional = P->Generic = 0;
	static const char* const Conventional[4] = { "uc4_Vertex", "uc4_Normal", "uc4_Color", "uc4_SecondaryColor" };
	for( int i=0; i<4+UNITS; i++ )
	{
		char Name[32];
		if( i >= 4 )
			snprintf( Name, sizeof(Name), "uc4_MultiTexCoord%i", i - 4 );
		const GLint Location = GL.GetAttribLocation( P->Name, i < 4 ? Conventional[i] : Name );
		if( Location >= 0 )
			P->Conventional |= 1u << Location;
	}
	for( std::map<std::string,GLuint>::iterator It=P->Bound.begin(); It!=P->Bound.end(); ++It )
	{
		const GLint Location = GL.GetAttribLocation( P->Name, It->first.c_str() );
		if( Location >= 0 )
			P->Generic |= 1u << Location;
	}
	if( !Wait )
	{
		const double Time = S.Clock() - Start;
		S.Stats.TakeTime += Time;
		S.FrameTake += Time;
		if( Time > S.Stats.LongestTake )
			S.Stats.LongestTake = Time;
	}
	P->Ready = true;
	return true;
}

static void APIENTRY GetProgramiv( GLuint Program, GLenum What, GLint* Value )
{
	FProgram* P = Find( Program );
	if( What == GL_LINK_STATUS && P )
		*Value = S.Started || MakeReady( P, true ) ? GL_TRUE : GL_FALSE;
	else
		GL.GetProgramiv( Program, What, Value );
}

static void APIENTRY DeleteProgram( GLuint Program )
{
	FProgram* P = Find( Program );
	if( !P )
		return;
	if( S.Current == P )
		S.Current = NULL;
	if( S.UsedProgram == P->Name )
	{
		GL.UseProgram( 0 );
		S.UsedProgram = 0;
	}
	// A browser reports an error for a program deleted while it links.
	GLint Status = 0;
	if( P->Issued && !P->Ready && !P->Failed )
		GL.GetProgramiv( P->Name, GL_LINK_STATUS, &Status );
	Forget( P );
	GL.DeleteProgram( P->Name );
	S.Programs.erase( Program );
	delete P;
}

static void APIENTRY UseProgram( GLuint Program )
{
	S.Current = Program ? Find( Program ) : NULL;
}

static GLint APIENTRY GetUniformLocation( GLuint Program, const GLchar* Name )
{
	FProgram* P = Find( Program );
	for( size_t i=0; P && i<P->Uniforms.size(); i++ )
		if( P->Uniforms[i].Name == Name )
			return (P->Ready && P->Uniforms[i].Location < 0) ? -1 : (GLint)i;
	return -1;
}

static void SetUniform( GLint Location, FUniform::EType Type, const GLfloat* Data, int Count )
{
	if( Location < 0 || !S.Current || Location >= (GLint)S.Current->Uniforms.size() )
		return;
	FUniform& U = S.Current->Uniforms[Location];
	if( U.Type == Type && (int)U.Data.size() == Count && memcmp( &U.Data[0], Data, Count * sizeof(GLfloat) ) == 0 )
		return;
	U.Type	= Type;
	U.Dirty	= true;
	U.Data.assign( Data, Data + Count );
}

static void APIENTRY Uniform1i( GLint L, GLint V ) { const GLfloat F = (GLfloat)V; SetUniform( L, FUniform::Int, &F, 1 ); }
static void APIENTRY Uniform1f( GLint L, GLfloat V ) { SetUniform( L, FUniform::Float1, &V, 1 ); }
static void APIENTRY Uniform1fv( GLint L, GLsizei N, const GLfloat* V ) { SetUniform( L, FUniform::Float1, V, N ); }
static void APIENTRY Uniform3fv( GLint L, GLsizei N, const GLfloat* V ) { SetUniform( L, FUniform::Float3, V, N*3 ); }
static void APIENTRY Uniform4fv( GLint L, GLsizei N, const GLfloat* V ) { SetUniform( L, FUniform::Float4, V, N*4 ); }
static void APIENTRY Uniform4f( GLint L, GLfloat X, GLfloat Y, GLfloat Z, GLfloat W ) { const GLfloat V[4] = { X, Y, Z, W }; SetUniform( L, FUniform::Float4, V, 4 ); }
static void APIENTRY UniformMatrix3fv( GLint L, GLsizei N, GLboolean, const GLfloat* V ) { SetUniform( L, FUniform::Matrix3, V, N*9 ); }
static void APIENTRY UniformMatrix4fv( GLint L, GLsizei N, GLboolean, const GLfloat* V ) { SetUniform( L, FUniform::Matrix4, V, N*16 ); }

/*-----------------------------------------------------------------------------
	Fixed-function state.
-----------------------------------------------------------------------------*/

static void APIENTRY MatrixMode( GLenum Mode ) { S.MatrixMode = Mode; }
static void APIENTRY LoadMatrixf( const GLfloat* M )
{
	FMat& Matrix = S.MatrixMode == GL_MODELVIEW ? S.ModelView : S.MatrixMode == GL_PROJECTION ? S.Projection : S.Texture[S.Unit];
	if( memcmp( &Matrix, M, sizeof(FMat) ) )
	{
		memcpy( &Matrix, M, sizeof(FMat) );
		Touch( S.MatrixMode == GL_TEXTURE ? GROUP_Texture : GROUP_Matrix );
	}
}
static void APIENTRY LoadIdentity() { LoadMatrixf( Identity.M ); }

static void APIENTRY Lightfv( GLenum Light, GLenum What, const GLfloat* V )
{
	FLightState& L = S.Light[(Light - GL_LIGHT0) & 7];
	if( What == GL_DIFFUSE )
		memcpy( L.Diffuse, V, sizeof(L.Diffuse) );
	else if( What == GL_POSITION )
		Transform( S.ModelView, V, L.Position );
	else if( What == GL_SPOT_DIRECTION )
	{
		const GLfloat D[4] = { V[0], V[1], V[2], 0.f };
		GLfloat E[4];
		Transform( S.ModelView, D, E );
		const GLfloat Length = sqrtf( E[0]*E[0] + E[1]*E[1] + E[2]*E[2] );
		for( int i=0; i<3; i++ )
			L.Spot[i] = Length > 0.f ? E[i] / Length : 0.f;
	}
	Touch( GROUP_Light );
}
static void APIENTRY Lightf( GLenum Light, GLenum What, GLfloat V )
{
	FLightState& L = S.Light[(Light - GL_LIGHT0) & 7];
	switch( What )
	{
	case GL_SPOT_CUTOFF:			L.Spot[3] = V > 90.f ? -2.f : cosf( V * 3.14159265358979f / 180.f );	break;
	case GL_SPOT_EXPONENT:			L.Attenuation[3] = V;	break;
	case GL_CONSTANT_ATTENUATION:	L.Attenuation[0] = V;	break;
	case GL_LINEAR_ATTENUATION:		L.Attenuation[1] = V;	break;
	case GL_QUADRATIC_ATTENUATION:	L.Attenuation[2] = V;	break;
	}
	Touch( GROUP_Light );
}
static void APIENTRY LightModelfv( GLenum What, const GLfloat* V )
{
	if( What == GL_LIGHT_MODEL_AMBIENT )
		memcpy( S.LightAmbient, V, sizeof(S.LightAmbient) );
	Touch( GROUP_Light );
}
static void APIENTRY LightModeli( GLenum, GLint ) {}
static void APIENTRY ColorMaterial( GLenum, GLenum ) {}		// the driver's is the emission
static void APIENTRY Materialfv( GLenum, GLenum What, const GLfloat* V )
{
	// The driver's diffuse and ambient are white.
	if( What == GL_EMISSION )
	{
		memcpy( S.Emission, V, sizeof(S.Emission) );
		Touch( GROUP_Vertex );
	}
}
static void APIENTRY Fogf( GLenum What, GLfloat V )
{
	(What == GL_FOG_START ? S.FogStart : S.FogEnd) = V;
	Touch( GROUP_Fog );
}
static void APIENTRY Fogfv( GLenum What, const GLfloat* V )
{
	if( What == GL_FOG_COLOR )
		memcpy( S.FogColor, V, sizeof(S.FogColor) );
	Touch( GROUP_Fog );
}
static void APIENTRY Fogi( GLenum, GLint ) {}
static void APIENTRY Hint( GLenum, GLenum ) {}
static void APIENTRY ShadeModel( GLenum ) {}
static void APIENTRY AlphaFunc( GLenum Func, GLfloat Ref )
{
	if( S.AlphaFunc != Func || S.AlphaRef != Ref )
		Touch( GROUP_AlphaRef );
	S.AlphaFunc	= Func;		// GL_GREATER is the driver's only one
	S.AlphaRef	= Ref;
}
static void APIENTRY TexGeni( GLenum Coord, GLenum, GLint Mode )
{
	if( Coord == GL_S && S.TexGenMode[S.Unit] != (GLenum)Mode )
	{
		S.TexGenMode[S.Unit] = Mode;
		Touch( GROUP_Vertex );
	}
}
static void APIENTRY TexGenfv( GLenum, GLenum, const GLfloat* ) {}		// the driver's planes are the identity
static void APIENTRY TexEnvf( GLenum Target, GLenum What, GLfloat V )
{
	if( Target == GL_TEXTURE_FILTER_CONTROL && What == GL_TEXTURE_LOD_BIAS && S.LodBias[S.Unit] != V )
	{
		S.LodBias[S.Unit] = V;
		Touch( GROUP_Bias );
	}
}
static void APIENTRY TexEnvi( GLenum, GLenum, GLint ) {}				// every pass has its program
static void APIENTRY TexEnvfv( GLenum, GLenum, const GLfloat* ) {}

// Whether Cap is one the context does not have; the layer keeps the ones that matter.
static bool LegacyCap( GLenum Cap, bool On )
{
	#define SET_CAP(Value,Group) { if( (Value) != On ) { (Value) = On; Touch( Group ); } return true; }
	switch( Cap )
	{
	case GL_LIGHTING:			SET_CAP( S.Lighting, GROUP_Vertex )
	case GL_COLOR_MATERIAL:		SET_CAP( S.ColorMaterial, GROUP_Vertex )
	case GL_FOG:				SET_CAP( S.Fog, GROUP_Vertex )
	case GL_ALPHA_TEST:			SET_CAP( S.AlphaTest, GROUP_AlphaRef )
	case GL_TEXTURE_GEN_S:		SET_CAP( S.TexGen[S.Unit], GROUP_Vertex )
	case GL_TEXTURE_2D:
		if( S.Unit == 0 )
			SET_CAP( S.Textured, GROUP_Vertex )
		return true;
	case GL_TEXTURE_CUBE_MAP:
	case GL_TEXTURE_GEN_T:
	case GL_TEXTURE_GEN_R:
	case GL_TEXTURE_GEN_Q:
	case GL_NORMALIZE:
	case GL_COLOR_SUM:
		return true;
	case GL_MULTISAMPLE:
	case GL_POLYGON_OFFSET_LINE:
	case GL_POLYGON_OFFSET_POINT:
		return S.IsES;
	}
	if( Cap >= GL_LIGHT0 && Cap < GL_LIGHT0 + LIGHTS )
		SET_CAP( S.Light[Cap - GL_LIGHT0].On, GROUP_Vertex )
	#undef SET_CAP
	return false;
}
static void APIENTRY Enable( GLenum Cap )	{ if( !LegacyCap( Cap, true ) )		GL.Enable( Cap ); }
static void APIENTRY Disable( GLenum Cap )	{ if( !LegacyCap( Cap, false ) )	GL.Disable( Cap ); }

static void APIENTRY PolygonMode( GLenum Face, GLenum Mode )
{
	if( GL.PolygonMode )
		GL.PolygonMode( Face, Mode );
}

/*-----------------------------------------------------------------------------
	Vertex arrays.
-----------------------------------------------------------------------------*/

static void SetArray( FArray& A, GLint Size, GLenum Type, GLboolean Normalized, GLsizei Stride, const GLvoid* Pointer )
{
	A.Buffer		= S.ArrayBuffer;
	A.Size			= Size;
	A.Type			= Type;
	A.Normalized	= Normalized;
	A.Stride		= Stride;
	A.Pointer		= Pointer;
}
static void APIENTRY VertexPointer( GLint Size, GLenum Type, GLsizei Stride, const GLvoid* P )			{ SetArray( S.Conventional[LOC_Vertex], Size, Type, GL_FALSE, Stride, P ); }
static void APIENTRY NormalPointer( GLenum Type, GLsizei Stride, const GLvoid* P )						{ SetArray( S.Conventional[LOC_Normal], 3, Type, GL_FALSE, Stride, P ); }
static void APIENTRY ColorPointer( GLint Size, GLenum Type, GLsizei Stride, const GLvoid* P )			{ SetArray( S.Conventional[LOC_Color], Size, Type, GL_TRUE, Stride, P ); }
static void APIENTRY SecondaryColorPointer( GLint Size, GLenum Type, GLsizei Stride, const GLvoid* P )	{ SetArray( S.Conventional[LOC_Color2], Size, Type, GL_TRUE, Stride, P ); }
static void APIENTRY TexCoordPointer( GLint Size, GLenum Type, GLsizei Stride, const GLvoid* P )		{ SetArray( S.Conventional[LOC_TexCoord + S.ClientUnit], Size, Type, GL_FALSE, Stride, P ); }
static void ClientState( GLenum Array, bool On )
{
	int Location;
	switch( Array )
	{
	case GL_VERTEX_ARRAY:			Location = LOC_Vertex;						break;
	case GL_NORMAL_ARRAY:			Location = LOC_Normal;						break;
	case GL_COLOR_ARRAY:			Location = LOC_Color;						break;
	case GL_SECONDARY_COLOR_ARRAY:	Location = LOC_Color2;						break;
	case GL_TEXTURE_COORD_ARRAY:	Location = LOC_TexCoord + S.ClientUnit;		break;
	default:						return;
	}
	if( S.Conventional[Location].On != On )
	{
		S.Conventional[Location].On = On;
		if( Location >= LOC_TexCoord )
			Touch( GROUP_Vertex );
	}
}
static void APIENTRY EnableClientState( GLenum Array )	{ ClientState( Array, true ); }
static void APIENTRY DisableClientState( GLenum Array )	{ ClientState( Array, false ); }
static void APIENTRY ClientActiveTexture( GLenum Unit )	{ S.ClientUnit = (Unit - GL_TEXTURE0) & 7; }
static void APIENTRY Color4f( GLfloat R, GLfloat G, GLfloat B, GLfloat A )
{
	const GLfloat V[4] = { R, G, B, A };
	memcpy( S.Conventional[LOC_Color].Value, V, sizeof(V) );
}
static void APIENTRY VertexAttribPointer( GLuint Index, GLint Size, GLenum Type, GLboolean Normalized, GLsizei Stride, const GLvoid* P )
{
	if( Index < ATTRIBS )
		SetArray( S.Generic[Index], Size, Type, Normalized, Stride, P );
}
static void APIENTRY EnableVertexAttribArray( GLuint Index )	{ if( Index < ATTRIBS ) S.Generic[Index].On = true; }
static void APIENTRY DisableVertexAttribArray( GLuint Index )	{ if( Index < ATTRIBS ) S.Generic[Index].On = false; }
static void APIENTRY VertexAttrib4f( GLuint Index, GLfloat X, GLfloat Y, GLfloat Z, GLfloat W )
{
	const GLfloat V[4] = { X, Y, Z, W };
	if( Index < ATTRIBS )
		memcpy( S.Generic[Index].Value, V, sizeof(V) );
}

static void APIENTRY BindBuffer( GLenum Target, GLuint Buffer )
{
	if( Target == GL_ARRAY_BUFFER )
	{
		S.ArrayBuffer = Buffer;
		if( S.AppliedBuffer == Buffer )
			return;
		S.AppliedBuffer = Buffer;
	}
	GL.BindBuffer( Target, Buffer );
}
static void APIENTRY DeleteBuffers( GLsizei Count, const GLuint* Buffers )
{
	// The arrays of a deleted buffer are not what they were applied as.
	for( GLsizei n=0; n<Count; n++ )
	{
		for( int i=0; i<ATTRIBS; i++ )
			if( S.Applied[i].Buffer == Buffers[n] )
				S.AppliedValid[i] = false;
		if( S.ArrayBuffer == Buffers[n] )
			S.ArrayBuffer = 0;
		if( S.AppliedBuffer == Buffers[n] )
			S.AppliedBuffer = 0;
	}
	GL.DeleteBuffers( Count, Buffers );
}

/*-----------------------------------------------------------------------------
	Drawing.
-----------------------------------------------------------------------------*/

static void ApplyBuiltins( FProgram* P )
{
	#define GROUP(Name) if( P->Versions[Name] != S.Versions[Name] && ((P->Versions[Name] = S.Versions[Name]), true) )
	const GLint* L = P->Builtins;
	GROUP( GROUP_Matrix )
	{
		if( L[B_MVP] >= 0 )
			GL.UniformMatrix4fv( L[B_MVP], 1, GL_FALSE, Multiply( S.Projection, S.ModelView ).M );
		if( L[B_ModelView] >= 0 )
			GL.UniformMatrix4fv( L[B_ModelView], 1, GL_FALSE, S.ModelView.M );
		if( L[B_Projection] >= 0 )
			GL.UniformMatrix4fv( L[B_Projection], 1, GL_FALSE, S.Projection.M );
		if( L[B_NormalMatrix] >= 0 )
		{
			GLfloat N[9];
			NormalMatrix( S.ModelView, N );
			GL.UniformMatrix3fv( L[B_NormalMatrix], 1, GL_FALSE, N );
		}
	}
	GROUP( GROUP_Texture )
		if( L[B_TexMatrix] >= 0 )
			GL.UniformMatrix4fv( L[B_TexMatrix], UNITS, GL_FALSE, S.Texture[0].M );
	GROUP( GROUP_Light )
	{
		GLfloat Diffuse[LIGHTS*4], Position[LIGHTS*4], Spot[LIGHTS*4], Attenuation[LIGHTS*4];
		for( int i=0; i<LIGHTS; i++ )
		{
			memcpy( Diffuse + i*4, S.Light[i].Diffuse, 16 );
			memcpy( Position + i*4, S.Light[i].Position, 16 );
			memcpy( Spot + i*4, S.Light[i].Spot, 16 );
			memcpy( Attenuation + i*4, S.Light[i].Attenuation, 16 );
		}
		if( L[B_LightAmbient] >= 0 )		GL.Uniform4fv( L[B_LightAmbient], 1, S.LightAmbient );
		if( L[B_LightDiffuse] >= 0 )		GL.Uniform4fv( L[B_LightDiffuse], LIGHTS, Diffuse );
		if( L[B_LightPosition] >= 0 )		GL.Uniform4fv( L[B_LightPosition], LIGHTS, Position );
		if( L[B_LightSpot] >= 0 )			GL.Uniform4fv( L[B_LightSpot], LIGHTS, Spot );
		if( L[B_LightAttenuation] >= 0 )	GL.Uniform4fv( L[B_LightAttenuation], LIGHTS, Attenuation );
	}
	GROUP( GROUP_Fog )
	{
		const GLfloat Params[4] = { S.FogStart, S.FogEnd, S.FogEnd != S.FogStart ? 1.f / (S.FogEnd - S.FogStart) : 0.f, 0.f };
		if( L[B_FogColor] >= 0 )	GL.Uniform4fv( L[B_FogColor], 1, S.FogColor );
		if( L[B_FogParams] >= 0 )	GL.Uniform4fv( L[B_FogParams], 1, Params );
	}
	GROUP( GROUP_AlphaRef )
		if( L[B_AlphaRef] >= 0 )
		{
			const GLfloat Ref = S.AlphaTest && S.AlphaFunc != GL_ALWAYS ? S.AlphaRef : -1.f;
			GL.Uniform1fv( L[B_AlphaRef], 1, &Ref );
		}
	GROUP( GROUP_Bias )
		if( L[B_LodBias] >= 0 )
			GL.Uniform1fv( L[B_LodBias], UNITS, S.LodBias );
	GROUP( GROUP_Vertex )
	{
		if( L[B_VertexFlags] >= 0 )
		{
			GLint Flags[4] = { (S.Lighting ? 1 : 0) | (S.ColorMaterial ? 2 : 0), 0, 0, 0 }, Gen[UNITS];
			for( int i=0; i<LIGHTS; i++ )
				Flags[1] |= S.Light[i].On ? 1 << i : 0;
			for( int i=0; i<UNITS; i++ )
			{
				Gen[i] = !S.TexGen[i] ? 0 : S.TexGenMode[i] == GL_EYE_LINEAR ? 1 : S.TexGenMode[i] == GL_NORMAL_MAP ? 2 : 3;
				if( Gen[i] || S.Conventional[LOC_TexCoord + i].On )
					Flags[2] = i + 1;
			}
			GL.Uniform4iv( L[B_VertexFlags], 1, Flags );
			if( L[B_TexGen] >= 0 )
				GL.Uniform1iv( L[B_TexGen], UNITS, Gen );
		}
		if( L[B_FixedFlags] >= 0 )
		{
			const GLint Flags[4] = { S.Textured, S.Fog, 0, 0 };
			GL.Uniform4iv( L[B_FixedFlags], 1, Flags );
		}
		if( L[B_Emission] >= 0 )
			GL.Uniform4fv( L[B_Emission], 1, S.Emission );
	}
	#undef GROUP
}

static void ApplyUniforms( FProgram* P )
{
	for( size_t i=0; i<P->Uniforms.size(); i++ )
	{
		FUniform& U = P->Uniforms[i];
		if( !U.Dirty )
			continue;
		U.Dirty = false;
		if( U.Location < 0 )
			continue;
		const GLfloat* D = &U.Data[0];
		const GLsizei N = (GLsizei)U.Data.size();
		switch( U.Type )
		{
		case FUniform::Int:		GL.Uniform1i( U.Location, (GLint)D[0] );						break;
		case FUniform::Float1:	GL.Uniform1fv( U.Location, N, D );								break;
		case FUniform::Float3:	GL.Uniform3fv( U.Location, N/3, D );							break;
		case FUniform::Float4:	GL.Uniform4fv( U.Location, N/4, D );							break;
		case FUniform::Matrix3:	GL.UniformMatrix3fv( U.Location, N/9, GL_FALSE, D );			break;
		case FUniform::Matrix4:	GL.UniformMatrix4fv( U.Location, N/16, GL_FALSE, D );			break;
		default:																				break;
		}
	}
}

static void ApplyArrays( FProgram* P )
{
	for( int i=0; i<ATTRIBS; i++ )
	{
		const bool	Conventional	= (P->Conventional >> i) & 1,
					Used			= Conventional || ((P->Generic >> i) & 1);
		const FArray& Want			= Conventional ? S.Conventional[i] : S.Generic[i];
		FArray& Have				= S.Applied[i];
		const bool On				= Used && Want.On && Want.Buffer;
		if( Have.On != On )
		{
			if( On )
				GL.EnableVertexAttribArray( i );
			else
				GL.DisableVertexAttribArray( i );
			Have.On = On;
		}
		if( On )
		{
			if( !S.AppliedValid[i] || Have.Buffer != Want.Buffer || Have.Size != Want.Size || Have.Type != Want.Type || Have.Normalized != Want.Normalized || Have.Stride != Want.Stride || Have.Pointer != Want.Pointer )
			{
				if( S.AppliedBuffer != Want.Buffer )
				{
					GL.BindBuffer( GL_ARRAY_BUFFER, Want.Buffer );
					S.AppliedBuffer = Want.Buffer;
				}
				GL.VertexAttribPointer( i, Want.Size, Want.Type, Want.Normalized, Want.Stride, Want.Pointer );
				Have.Buffer = Want.Buffer; Have.Size = Want.Size; Have.Type = Want.Type; Have.Normalized = Want.Normalized; Have.Stride = Want.Stride; Have.Pointer = Want.Pointer;
				S.AppliedValid[i] = true;
			}
		}
		else if( Used && memcmp( Have.Value, Want.Value, sizeof(Have.Value) ) )
		{
			memcpy( Have.Value, Want.Value, sizeof(Have.Value) );
			GL.VertexAttrib4f( i, Want.Value[0], Want.Value[1], Want.Value[2], Want.Value[3] );
		}
	}
	// What the driver has bound: its next upload goes there.
	if( S.AppliedBuffer != S.ArrayBuffer )
	{
		GL.BindBuffer( GL_ARRAY_BUFFER, S.ArrayBuffer );
		S.AppliedBuffer = S.ArrayBuffer;
	}
}

// A frame this long is a level load. It waits for all it draws, and so do the frames of the time after it: the level
// appears whole.
static const double PauseTime = 0.5, HoldTime = 1.0;

// Everything the draw needs; false when it is left out.
static bool Prepare()
{
	FProgram* P = S.Current ? S.Current : S.Default;
	if( !P->Ready )
	{
		const bool MayLeaveOut = S.Clock() > S.HoldUntil && S.Clock() - S.FrameStart < PauseTime && S.DrawFramebuffer == S.MainFramebuffer && S.MainFramebuffer;
		if( !MakeReady( P, false ) )
		{
			if( P->Failed )
				return false;
			if( MayLeaveOut )
			{
				S.Stats.LeftOut++;
				return false;
			}
			const double Start = S.Clock();
			const bool Ready = MakeReady( P, true );
			const double Time = S.Clock() - Start;
			S.Stats.Waited++;
			S.Stats.WaitTime += Time;
			if( Time > S.Stats.LongestWait )
				S.Stats.LongestWait = Time;
			if( !Ready )
				return false;
		}
	}
	if( S.UsedProgram != P->Name )
	{
		GL.UseProgram( P->Name );
		S.UsedProgram = P->Name;
	}
	ApplyUniforms( P );
	ApplyBuiltins( P );
	ApplyArrays( P );
	return true;
}

static void APIENTRY DrawArrays( GLenum Mode, GLint First, GLsizei Count )
{
	if( Prepare() )
		GL.DrawArrays( Mode, First, Count );
}
static void APIENTRY DrawElements( GLenum Mode, GLsizei Count, GLenum Type, const GLvoid* Indices )
{
	if( Prepare() )
		GL.DrawElements( Mode, Count, Type, Indices );
}
static void APIENTRY DrawRangeElements( GLenum Mode, GLuint, GLuint, GLsizei Count, GLenum Type, const GLvoid* Indices )
{
	DrawElements( Mode, Count, Type, Indices );
}

/*-----------------------------------------------------------------------------
	Textures and pixels.
-----------------------------------------------------------------------------*/

static void APIENTRY ActiveTexture( GLenum Unit )
{
	S.Unit = (Unit - GL_TEXTURE0) & 7;
	GL.ActiveTexture( Unit );
}

static void APIENTRY PixelStorei( GLenum What, GLint Value )
{
	if( What == GL_UNPACK_ALIGNMENT )
		S.UnpackAlignment = Value;
	GL.PixelStorei( What, Value );
}

// Luminance and alpha, which a core context lacks, and BGRA, which OpenGL ES lacks, as RGBA.
static bool NeedsRGBA( GLenum Format, GLenum Type )
{
	return Format == GL_LUMINANCE || Format == GL_ALPHA || Format == GL_LUMINANCE_ALPHA || (S.IsES && Format == GL_BGRA && Type != GL_UNSIGNED_SHORT_5_6_5);
}

static const GLvoid* ToRGBA( GLsizei Width, GLsizei Height, GLenum Format, const GLvoid* Data )
{
	if( !Data )
		return NULL;
	const int	Size	= Format == GL_BGRA ? 4 : Format == GL_LUMINANCE_ALPHA ? 2 : 1,
				Align	= S.UnpackAlignment > 0 ? S.UnpackAlignment : 4,
				Pitch	= (Width * Size + Align - 1) / Align * Align;
	S.Scratch.resize( (size_t)Width * Height * 4 + 4 );
	unsigned char* Dest = &S.Scratch[0];
	for( GLsizei y=0; y<Height; y++ )
	{
		const unsigned char* Src = (const unsigned char*)Data + (size_t)y * Pitch;
		for( GLsizei x=0; x<Width; x++, Src+=Size, Dest+=4 )
			switch( Format )
			{
			case GL_BGRA:		Dest[0] = Src[2]; Dest[1] = Src[1]; Dest[2] = Src[0]; Dest[3] = Src[3];	break;
			case GL_LUMINANCE:	Dest[0] = Dest[1] = Dest[2] = Src[0]; Dest[3] = 255;					break;
			case GL_ALPHA:		Dest[0] = Dest[1] = Dest[2] = 0; Dest[3] = Src[0];						break;
			default:			Dest[0] = Dest[1] = Dest[2] = Src[0]; Dest[3] = Src[1];					break;
			}
	}
	return &S.Scratch[0];
}

static void APIENTRY TexImage2D( GLenum Target, GLint Level, GLint Internal, GLsizei Width, GLsizei Height, GLint Border, GLenum Format, GLenum Type, const GLvoid* Data )
{
	if( NeedsRGBA( Format, Type ) )
	{
		Data		= ToRGBA( Width, Height, Format, Data );
		Internal	= GL_RGBA8;
		Format		= GL_RGBA;
		Type		= GL_UNSIGNED_BYTE;
	}
	else if( Format == GL_RGB && Type == GL_UNSIGNED_SHORT_5_6_5 )
		Internal = GL_RGB565;
	else if( Format == GL_RGBA || Format == GL_BGRA )
		Internal = GL_RGBA8;
	GL.TexImage2D( Target, Level, Internal, Width, Height, Border, Format, Type, Data );
}

static void APIENTRY TexSubImage2D( GLenum Target, GLint Level, GLint X, GLint Y, GLsizei Width, GLsizei Height, GLenum Format, GLenum Type, const GLvoid* Data )
{
	if( NeedsRGBA( Format, Type ) )
	{
		Data	= ToRGBA( Width, Height, Format, Data );
		Format	= GL_RGBA;
		Type	= GL_UNSIGNED_BYTE;
	}
	GL.TexSubImage2D( Target, Level, X, Y, Width, Height, Format, Type, Data );
}

static void APIENTRY CompressedTexImage2D( GLenum Target, GLint Level, GLenum Internal, GLsizei Width, GLsizei Height, GLint Border, GLsizei Size, const GLvoid* Data )
{
	const int DXT = Internal == GL_COMPRESSED_RGBA_S3TC_DXT1_EXT ? 1 : Internal == GL_COMPRESSED_RGBA_S3TC_DXT3_EXT ? 3 : Internal == GL_COMPRESSED_RGBA_S3TC_DXT5_EXT ? 5 : 0;
	if( S.TranscodeFormat && DXT )
	{
		Internal	= S.TranscodeFormat;
		Size		= GL4TranscodeSize( Width, Height );
		S.Transcoded.resize( Size );
		if( !GL4TranscodeDXT( Data, DXT, Width, Height, Internal, &S.Transcoded[0] ) )
		{
			Logf( "UC2GL4Drv: a %ix%i texture could not be transcoded", Width, Height );
			memset( &S.Transcoded[0], 0, Size );
		}
		Data = &S.Transcoded[0];
		// DXT data has no more than eight bits a channel; the GPU samples ASTC faster at that than at its own sixteen.
		if( S.ASTCPrecision && Level == 0 )
			GL.TexParameteri( Target == GL_TEXTURE_2D ? GL_TEXTURE_2D : GL_TEXTURE_CUBE_MAP, GL_TEXTURE_ASTC_DECODE_PRECISION_EXT, GL_RGBA8 );
	}
	GL.CompressedTexImage2D( Target, Level, Internal, Width, Height, Border, Size, Data );
}

static void APIENTRY TexParameteri( GLenum Target, GLenum What, GLint Value )
{
	if( What == GL_GENERATE_MIPMAP || What == GL_DEPTH_TEXTURE_MODE || (S.IsES && What == GL_TEXTURE_LOD_BIAS) )
		return;
	if( Value == GL_CLAMP || (S.IsES && Value == GL_CLAMP_TO_BORDER) )
		Value = GL_CLAMP_TO_EDGE;
	GL.TexParameteri( Target, What, Value );
}

static void APIENTRY ReadPixels( GLint X, GLint Y, GLsizei Width, GLsizei Height, GLenum Format, GLenum Type, GLvoid* Data )
{
	const bool Swap = S.IsES && Format == GL_BGRA;
	GL.ReadPixels( X, Y, Width, Height, Swap ? GL_RGBA : Format, Type, Data );
	if( Swap && Data )
	{
		unsigned char* P = (unsigned char*)Data;
		for( size_t i=0; i<(size_t)Width*Height; i++, P+=4 )
		{
			const unsigned char R = P[0];
			P[0] = P[2];
			P[2] = R;
		}
	}
}

static void APIENTRY ClearDepth( GLclampd Depth ) { GL.ClearDepthf( (GLfloat)Depth ); }

static void APIENTRY BindFramebuffer( GLenum Target, GLuint Framebuffer )
{
	if( Target != GL_READ_FRAMEBUFFER )
		S.DrawFramebuffer = Framebuffer;
	GL.BindFramebuffer( Target, Framebuffer );
}

/*-----------------------------------------------------------------------------
	Queries.
-----------------------------------------------------------------------------*/

static const GLubyte* APIENTRY GetString( GLenum What )
{
	if( What == GL_EXTENSIONS )
		return (const GLubyte*)S.Extensions.c_str();
	if( What == GL_VERSION )
		return (const GLubyte*)S.Version.c_str();
	return GL.GetString( What );
}

static void APIENTRY GetIntegerv( GLenum What, GLint* Value )
{
	if( What == GL_MAX_TEXTURE_UNITS || What == GL_MAX_TEXTURE_COORDS )
		*Value = UNITS;
	else
		GL.GetIntegerv( What, Value );
}

/*-----------------------------------------------------------------------------
	Start.
-----------------------------------------------------------------------------*/

bool GL4CompatInit( FGL4GetProc GetProc, FGL4Log Log, FGL4Clock Clock )
{
	for( std::map<GLuint,FProgram*>::iterator It=S.Programs.begin(); It!=S.Programs.end(); ++It )
		delete It->second;
	S			= FState();
	S.GetProc	= GetProc;
	S.Log		= Log;
	S.Clock		= Clock;
	S.Frame		= 1;
	S.FrameStart= Clock();

	#define GL4_LOAD(Ret,Name,Parms) \
		*(void**)&GL.Name = GetProc( "gl" #Name ); \
		if( !GL.Name ) \
		{ \
			Logf( "UC2GL4Drv: the context has no gl" #Name ); \
			return false; \
		}
	GL4_FUNCS(GL4_LOAD)
	#undef GL4_LOAD
	*(void**)&GL.MaxShaderCompilerThreads = GetProc( "glMaxShaderCompilerThreadsKHR" );
	if( !GL.MaxShaderCompilerThreads )
		*(void**)&GL.MaxShaderCompilerThreads = GetProc( "glMaxShaderCompilerThreadsARB" );

	const char* Version = (const char*)GL.GetString( GL_VERSION );
	if( !Version )
		return false;
	S.IsES = strncmp( Version, "OpenGL ES", 9 ) == 0;
	const double Number = atof( Version + strcspn( Version, "0123456789" ) );
	if( Number < (S.IsES ? 2.99 : 4.09) )
	{
		Logf( "UC2GL4Drv: needs OpenGL 4.1 or OpenGL ES 3.0; the context is %s", Version );
		return false;
	}
	// The driver reads a desktop version number: OpenGL ES 3.0 has what it asks of 3.3.
	S.Version = S.IsES ? std::string( "3.3 " ) + Version : Version;
	*(void**)&GL.PolygonMode = S.IsES ? NULL : GetProc( "glPolygonMode" );

	GLint Count = 0;
	GL.GetIntegerv( GL_NUM_EXTENSIONS, &Count );
	for( GLint i=0; i<Count; i++ )
	{
		const char* Extension = (const char*)GL.GetStringi( GL_EXTENSIONS, i );
		if( Extension )
			S.Extensions += std::string( Extension ) + " ";
	}
	// Every pass has its program, so the driver has each operation of the texture environment.
	S.Extensions += "GL_ATI_texture_env_combine3 ";
	#define HAS(Name) (S.Extensions.find( Name " " ) != std::string::npos)
	// The driver has S3TC when its DXT textures can stay compressed: as they are or transcoded. (WebGL and ANGLE have
	// names of their own; OpenGL ES 3.0 has ETC2, but WebGL 2 only by its extension.)
	const bool HasS3TC = HAS( "GL_EXT_texture_compression_s3tc" ) || HAS( "GL_WEBGL_compressed_texture_s3tc" )
		|| (HAS( "GL_ANGLE_texture_compression_dxt3" ) && HAS( "GL_ANGLE_texture_compression_dxt5" ));
#ifdef __EMSCRIPTEN__
	const bool HasETC2 = HAS( "GL_WEBGL_compressed_texture_etc" );
#else
	const bool HasETC2 = S.IsES;
#endif
	S.TranscodeFormat = HasS3TC ? 0 : GL4TranscodeFormat( HAS( "GL_KHR_texture_compression_astc_ldr" ) || HAS( "GL_WEBGL_compressed_texture_astc" ), HasETC2 );
	S.ASTCPrecision = S.TranscodeFormat == GL4_ASTC_4x4 && HAS( "GL_EXT_texture_compression_astc_decode_mode" );
	if( (HasS3TC || S.TranscodeFormat) && !HAS( "GL_EXT_texture_compression_s3tc" ) )
		S.Extensions += "GL_EXT_texture_compression_s3tc ";
	S.Parallel = HAS( "GL_KHR_parallel_shader_compile" ) || HAS( "GL_ARB_parallel_shader_compile" );
	if( S.Parallel && GL.MaxShaderCompilerThreads )
		GL.MaxShaderCompilerThreads( 0xffffffff );

	// OpenGL ES encodes what is written to an sRGB window unless told not to; the picture is encoded already.
	if( S.IsES && HAS( "GL_EXT_sRGB_write_control" ) )
	{
		GLint Encoding = 0;
		GL.BindFramebuffer( GL_FRAMEBUFFER, 0 );
		GL.GetFramebufferAttachmentParameteriv( GL_FRAMEBUFFER, GL_BACK, GL_FRAMEBUFFER_ATTACHMENT_COLOR_ENCODING, &Encoding );
		if( Encoding == GL_SRGB )
			GL.Disable( GL_FRAMEBUFFER_SRGB );
	}
	if( !S.IsES )
		GL.Enable( GL_TEXTURE_CUBE_MAP_SEAMLESS );
	#undef HAS

	GLuint VertexArray = 0;
	GL.GenVertexArrays( 1, &VertexArray );
	GL.BindVertexArray( VertexArray );

	// OpenGL's initial state.
	S.MatrixMode		= GL_MODELVIEW;
	S.ModelView			= S.Projection = Identity;
	S.AlphaFunc			= GL_ALWAYS;
	S.FogEnd			= 1.f;
	S.UnpackAlignment	= 4;
	for( int i=0; i<UNITS; i++ )
	{
		S.Texture[i]	= Identity;
		S.TexGenMode[i]	= GL_EYE_LINEAR;
	}
	for( int i=0; i<LIGHTS; i++ )
	{
		S.Light[i].Attenuation[0]	= 1.f;
		S.Light[i].Spot[3]			= -2.f;
	}
	for( int i=0; i<GROUP_MAX; i++ )
		S.Versions[i] = 1;		// a new program has 0
	for( int i=0; i<ATTRIBS; i++ )
		S.Conventional[i].Value[3] = S.Generic[i].Value[3] = S.Applied[i].Value[3] = 1.f;
	S.Conventional[LOC_Normal].Value[2] = 1.f;
	for( int i=0; i<4; i++ )
		S.Conventional[LOC_Color].Value[i] = 1.f;

	S.FixedVertex = Compile( GL_VERTEX_SHADER, Finish( GL_VERTEX_SHADER, FixedVertexSource ) );
	GLint Status = 0;
	GL.GetShaderiv( S.FixedVertex, GL_COMPILE_STATUS, &Status );
	if( !Status )
	{
		char Text[1024] = "";
		GL.GetShaderInfoLog( S.FixedVertex, sizeof(Text)-1, NULL, Text );
		Logf( "UC2GL4Drv: the vertex stage does not compile: %s", Text );
		return false;
	}

	// A draw without a program: the color, times the first unit's texture, fogged.
	const GLuint Fragment = CreateShader( GL_FRAGMENT_SHADER );
	const GLchar* Text =
		"uniform sampler2D u_tex0;\n"
		"void main()\n"
		"{\n"
		"	vec4 C = gl_Color;\n"
		"	if( uc4_FixedFlags.x != 0 )\n"
		"		C *= texture2DProj( u_tex0, gl_TexCoord[0] );\n"
		"	if( uc4_FixedFlags.y != 0 )\n"
		"		C.rgb = mix( gl_Fog.color.rgb, C.rgb, clamp( (gl_Fog.end - abs( uc4_EyeZ )) * gl_Fog.scale, 0.0, 1.0 ) );\n"
		"	gl_FragColor = C;\n"
		"}\n";
	ShaderSource( Fragment, 1, &Text, NULL );
	GL.CompileShader( Fragment );
	const GLuint Program = CreateProgram();
	AttachShader( Program, Fragment );
	LinkProgram( Program );
	S.Default = Find( Program );
	if( !MakeReady( S.Default, true ) )
		return false;
	Logf( "UC2GL4Drv: %s, programs link %s, DXT textures %s", S.IsES ? "GLSL ES 3.00" : "GLSL 4.10", S.Parallel ? "in parallel" : "one at a time",
		HasS3TC ? "go to the GPU as they are" : S.TranscodeFormat == GL4_ASTC_4x4 ? "are transcoded to ASTC 4x4" : S.TranscodeFormat ? "are transcoded to ETC2" : "are decompressed" );
	return true;
}

void* GL4CompatGetProc( const char* Name )
{
	#define OWN(Function) if( !strcmp( Name, "gl" #Function ) ) return (void*)&Function;
	OWN(ActiveTexture) OWN(AlphaFunc) OWN(AttachShader) OWN(BindAttribLocation) OWN(BindBuffer) OWN(BindFramebuffer) OWN(ClearDepth) OWN(CompressedTexImage2D)
	OWN(ClientActiveTexture) OWN(Color4f) OWN(ColorMaterial) OWN(ColorPointer) OWN(CreateProgram) OWN(CreateShader) OWN(DeleteBuffers)
	OWN(DeleteProgram) OWN(DeleteShader) OWN(Disable) OWN(DisableClientState) OWN(DisableVertexAttribArray) OWN(DrawArrays) OWN(DrawElements)
	OWN(DrawRangeElements) OWN(Enable) OWN(EnableClientState) OWN(EnableVertexAttribArray) OWN(Fogf) OWN(Fogfv) OWN(Fogi) OWN(GetIntegerv)
	OWN(GetProgramiv) OWN(GetShaderInfoLog) OWN(GetShaderiv) OWN(GetString) OWN(GetUniformLocation) OWN(Hint) OWN(LightModelfv) OWN(LightModeli)
	OWN(Lightf) OWN(Lightfv) OWN(LinkProgram) OWN(LoadIdentity) OWN(LoadMatrixf) OWN(Materialfv) OWN(MatrixMode) OWN(NormalPointer)
	OWN(PixelStorei) OWN(PolygonMode) OWN(ReadPixels) OWN(SecondaryColorPointer) OWN(ShadeModel) OWN(ShaderSource) OWN(TexCoordPointer)
	OWN(TexEnvf) OWN(TexEnvfv) OWN(TexEnvi) OWN(TexGenfv) OWN(TexGeni) OWN(TexImage2D) OWN(TexParameteri) OWN(TexSubImage2D) OWN(Uniform1f)
	OWN(Uniform1fv) OWN(Uniform1i) OWN(Uniform3fv) OWN(Uniform4f) OWN(Uniform4fv) OWN(UniformMatrix3fv) OWN(UniformMatrix4fv) OWN(UseProgram)
	OWN(VertexAttrib4f) OWN(VertexAttribPointer) OWN(VertexPointer)
	#undef OWN
	return S.GetProc( Name );
}

void GL4CompatMainFramebuffer( unsigned int Framebuffer )
{
	S.MainFramebuffer	= Framebuffer;
	S.Started			= true;
}

void GL4CompatEndFrame()
{
	const double Now = S.Clock();
	if( Now - S.FrameStart >= PauseTime )
		S.HoldUntil = Now + HoldTime;
	S.FrameStart	= Now;
	S.FrameTake		= 0.0;
	S.Frame++;
	// Programs no draw asks for yet are taken too, in their turn.
	if( !S.Pending.empty() && S.Pending[0]->Issued )
		MakeReady( S.Pending[0], false );
	if( !S.Pending.empty() && !S.Pending[0]->Issued )
		Issue( S.Pending[0] );
}

bool GL4CompatIsES()
{
	return S.IsES;
}

const FGL4CompatStats& GL4CompatStats()
{
	return S.Stats;
}

/*-----------------------------------------------------------------------------
	The End.
-----------------------------------------------------------------------------*/
