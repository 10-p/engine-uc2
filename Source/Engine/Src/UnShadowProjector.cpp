/*=============================================================================
	UnShaderProjector.cpp: Projected shadow rendering code.
	Copyright 2002 Epic Games, Inc. All Rights Reserved.
=============================================================================*/

#include "EnginePrivate.h"

IMPLEMENT_CLASS(UShadowBitmapMaterial);

// scion sz -
#define NEW_SHADOW_BLEND

// The light of a shadow that follows the lights ([ufront.Shadows] FollowLights, below).
struct FShadowLight
{
	AProjector*	Projector;	// whose shadow it is (compared only: the textures come from a pool)
	INT			Reach;		// its own MaxTraceDistance

	FRotator	Rotation;	// away from the light
	FVector		Rest;		// the part of the light that the shadow leaves, by colour

	// The sun that aims it (compared only) and where it is; whether it does, since when that is about to change.
	AActor*		Sun;
	FVector		SunAim;
	UBOOL		InSun;
	FLOAT		Since;
	FLOAT		SunPart;	// how far it has turned from above to the sun

	FLOAT		Time;
	UBOOL		Known;

	// What the texture shows (KeepShadow).
	FRotator	DrawnRotation;
	FLOAT		DrawnDistance, DrawnTime;
	UBOOL		Far;		// beyond the range it has in the original
};

static TMap<UShadowBitmapMaterial*,FShadowLight> GShadowLights;

//
//	UShadowBitmapMaterial::Destroy
//

void UShadowBitmapMaterial::Destroy()
{
	guard(UShadowBitmapMaterial::Destroy);

	GShadowLights.Remove( this );

	FAuxRenderTarget*&	ShadowTexture = *(FAuxRenderTarget**)&TextureInterfaces[0];
	FAuxRenderTarget*&	TempRenderTarget = *(FAuxRenderTarget**)&TextureInterfaces[1];

	if(ShadowTexture)
	{
		delete ShadowTexture;
		ShadowTexture = NULL;
	}

	if(TempRenderTarget)
	{
		delete TempRenderTarget;
		TempRenderTarget = NULL;
	}

	Super::Destroy();

	unguard;
}

//
//	UShadowBitmapMaterial::GetRenderInterface
//

FBaseTexture* UShadowBitmapMaterial::GetRenderInterface()
{
	static FSolidColorTexture	InvalidShadowTexture(FColor(127,127,127));

	if(Invalid)
		return &InvalidShadowTexture;
	else
		return *(FBaseTexture**)&TextureInterfaces[0];
}

//
//	FShadowBitmapRenderInterface
//

class FShadowBitmapRenderInterface : public FRenderInterface
{
public:

	BYTE				Darkness;
	const FVector*		Rest;	// what the shadow leaves of the light, by colour; NULL: its darkness alone
	FRenderInterface*	RI;

	// Constructor/destructor.

	FShadowBitmapRenderInterface(FRenderInterface* InRI,BYTE InDarkness,const FVector* InRest)
	{
		RI = InRI;
		Darkness = InDarkness;
		Rest = InRest;

		RI->PushState();
		RI->EnableLighting(0,0);
		// (the caster keeps its colour however far the light is)
		RI->SetDistanceFog(0,0.0f,1.0f,FColor(0,0,0));
		RI->SetCullMode( CM_CCW );
	}

	~FShadowBitmapRenderInterface()
	{
		RI->PopState();
	}

	// FRenderInterface interface.

	virtual void PushState()
	{
		RI->PushState();
	}

	virtual void PopState()
	{
		RI->PopState();
	}

	virtual UBOOL SetRenderTarget(FRenderTarget* RenderTarget)
	{
		return RI->SetRenderTarget(RenderTarget);
	}
	//scion jg -- Added for restoring previous state without Push/PopState()
	virtual void ResetRenderTarget(void)
	{
		RI->ResetRenderTarget();
	}

	virtual FRenderTarget* GetRenderTarget()
	{
		return RI->GetRenderTarget();
	}
	//scion jg -- Used to determine if we are back buffer rendering or not
	// which we never are with a shader render interface
	virtual UBOOL IsDefaultRenderTarget(void) { return 0; }


	virtual void SetViewport(INT X,INT Y,INT Width,INT Height)
	{
		RI->SetViewport(X,Y,Width,Height);
	}

	// scion sz -
	virtual void SetScreenSpaceOffset( FLOAT OffsetX, FLOAT OffsetY )
	{
		RI->SetScreenSpaceOffset( OffsetX, OffsetY );
	}

	//scion jg -- Added for resetting to previous state
	virtual void ResetViewport(void)
	{
		RI->ResetViewport();
	}

	virtual void GetViewport(INT* X,INT* Y,INT* Width,INT* Height)
	{
		RI->GetViewport(X,Y,Width,Height);
	}

	virtual void Clear(UBOOL UseColor,FColor Color,UBOOL UseDepth,FLOAT Depth,UBOOL UseStencil,DWORD Stencil)
	{
		RI->Clear(UseColor,Color,UseDepth,Depth,UseStencil,Stencil);
	}

	virtual void PushHit(const BYTE* Data,INT Count)
	{
		RI->PushHit(Data,Count);
	}

	virtual void PopHit(INT Count,UBOOL Force)
	{
		RI->PopHit(Count,Force);
	}

	virtual void SetCullMode(ECullMode CullMode)
	{
	}

	virtual ECullMode GetCullMode() 
	{ 
		return CM_None; 
	}

	virtual void SetAmbientLight(FColor Color)
	{
	}

	virtual void EnableLighting(UBOOL UseDynamic,UBOOL UseStatic,UBOOL Modulate2X,FBaseTexture* LightMap,UBOOL LightingOnly,const FSphere& LitSphere)
	{
	}

	virtual void SetLight(INT LightIndex,FDynamicLight* Light,FLOAT scale)
	{
	}

	virtual void SetNPatchTesselation( FLOAT Tesselation )
	{
	}

	virtual void SetDistanceFog(UBOOL Enable,FLOAT FogStart,FLOAT FogEnd,FColor Color)
	{
	}

	virtual void SetGlobalColor(FColor Color)
	{
	}

	virtual void SetTransform(ETransformType Type,const FMatrix& Matrix)
	{
		RI->SetTransform(Type,Matrix);
	}

	virtual void SetZBias(INT ZBias)
	{
		RI->SetZBias(ZBias);
	}

	virtual void SetStencilOp(ECompareFunction Test,DWORD Ref,DWORD Mask,EStencilOp FailOp,EStencilOp ZFailOp,EStencilOp PassOp,DWORD WriteMask)
	{
		RI->SetStencilOp(Test,Ref,Mask,FailOp,ZFailOp,PassOp,WriteMask);
	}
	virtual void ResetStencilOp(void)
	{
		RI->ResetStencilOp();
	}

	virtual void EnableStencil(UBOOL bEnable)
	{
		RI->EnableStencil(bEnable);
	}

	virtual void EnableDepth(UBOOL bEnable)
	{
		RI->EnableDepth(bEnable);
	}

	virtual void SetPrecacheMode( EPrecacheMode PrecacheMode )
	{
		RI->SetPrecacheMode( PrecacheMode );
	}

	virtual INT SetMaterial(UMaterial* Material,FString* ErrorString,UMaterial** ErrorMaterial,INT* NumPasses)
	{
		DECLARE_STATIC_UOBJECT(
			UConstantColor,
			ShadowColor,
			{
			}
			);

			// scion sz - added in order to disable ztest/zwrite (faster)
		DECLARE_STATIC_UOBJECT(
			UFinalBlend,
			ShadowCastBlend,
			{
				ShadowCastBlend->FrameBufferBlending = FB_Overwrite;				
				ShadowCastBlend->ZWrite = 0;
				ShadowCastBlend->ZTest = 0;
				ShadowCastBlend->Material = ShadowColor;
			}
			);

#if defined(_XBOX) && defined(NEW_SHADOW_BLEND)
		ShadowColor->Color = FColor(Darkness,Darkness,Darkness,255);		
#else
#if defined(NEW_SHADOW_BLEND)
		// The Xbox branch above, chosen at run time by a device with the
		// XboxShadows capability (UnRenDev.h): the caster is drawn in ShadowDarkness grey, its
		// opacity ignored, as on Xbox. The blend's material is set back to the constant colour
		// because the PC branch below may have left its shader there.
		if( RenDevHasXboxShadows() )
		{
			ShadowColor->Color = FColor(Darkness,Darkness,Darkness,255);
			if( Rest )
			{
				// 127 leaves a surface as it is, ShadowDarkness takes the most.
				ShadowColor->Color = FColor(
					appRound( 127.0f + (Darkness - 127.0f) * (1.0f - Rest->X) ),
					appRound( 127.0f + (Darkness - 127.0f) * (1.0f - Rest->Y) ),
					appRound( 127.0f + (Darkness - 127.0f) * (1.0f - Rest->Z) ),
					255 );
			}
			ShadowCastBlend->Material = ShadowColor;
		}
		else
#endif
		{
		UShader*	Shader = Cast<UShader>(Material);
		ShadowColor->Color = FColor(127,127,127,255 - Darkness);
		if( Rest )
		{
			ShadowColor->Color = FColor(
				appRound( 127.0f * (1.0f - Darkness / 255.0f * (1.0f - Rest->X)) ),
				appRound( 127.0f * (1.0f - Darkness / 255.0f * (1.0f - Rest->Y)) ),
				appRound( 127.0f * (1.0f - Darkness / 255.0f * (1.0f - Rest->Z)) ),
				255 );
		}
		if(Shader)
		{
			DECLARE_STATIC_UOBJECT(
			UShader,
			ShadowShader,
			{
			}
			);

			ShadowShader->Diffuse = ShadowColor;
			ShadowShader->Opacity = Shader->Opacity;

			ShadowCastBlend->Material = ShadowShader;
		}
		}
#endif // defined(_XBOX) && defined(NEW_SHADOW_BLEND)		

		return RI->SetMaterial(ShadowCastBlend);
	}

	virtual void AddVertexShaderEnum( QWORD VertexShaderEnum )
	{
        RI->AddVertexShaderEnum( VertexShaderEnum );
	}

	virtual INT SetVertexStreams(QWORD VertexShaderEnum,FVertexStream** Streams,INT NumStreams)
	{
		return RI->SetVertexStreams(VertexShaderEnum,Streams,NumStreams);
	}

	virtual INT SetDynamicStream(QWORD VertexShaderEnum,FVertexStream* Stream)
	{
		return RI->SetDynamicStream(VertexShaderEnum,Stream);
	}

	virtual INT SetIndexBuffer(FIndexBuffer* IndexBuffer,INT BaseIndex)
	{
		return RI->SetIndexBuffer(IndexBuffer,BaseIndex);
	}

	virtual INT SetDynamicIndexBuffer(FIndexBuffer* IndexBuffer,INT BaseIndex)
	{
		return RI->SetDynamicIndexBuffer(IndexBuffer,BaseIndex);
	}

	virtual void DrawPrimitive(EPrimitiveType PrimitiveType,INT FirstIndex,INT NumPrimitives,INT MinIndex = INDEX_NONE,INT MaxIndex = INDEX_NONE)
	{
		RI->DrawPrimitive(PrimitiveType,FirstIndex,NumPrimitives,MinIndex,MaxIndex);
	}

	virtual DWORD GetMaterialVertexShaderType(UMaterial* Material) 
	{ 
		return 0; 
	}

	virtual void SetSkinBones( INT FirstBoneDestIndex, FCoords* FirstBone, INT BoneCount ) 
	{
        RI->SetSkinBones( FirstBoneDestIndex, FirstBone, BoneCount );
	}

#ifdef _XBOX
	// scion sz - passthrough functionality to FD3DRenderInterface

	virtual void DrawPrimitiveUP(QWORD VertexShaderEnum,EPrimitiveType PrimitiveType, INT NumPrimitives,FVertexStream* pVBStream,FIndexBuffer* pIBStream = NULL) 
	{
		RI->DrawPrimitiveUP( VertexShaderEnum, PrimitiveType, NumPrimitives, pVBStream, pIBStream );
	}

	virtual void RunPushBuffer(FPushBuffer* pPushBuffer,UBOOL bUseIndexStream = 0,UBOOL bCommit = 1)
	{
		RI->RunPushBuffer( pPushBuffer, bUseIndexStream, bCommit );
	}
	
	virtual DWORD* BeginPush(DWORD dwSizeNeeded,UBOOL bCommitStates = 1, UBOOL bSetTexCoords = 1)
	{
        return RI->BeginPush( dwSizeNeeded, bCommitStates, bSetTexCoords );
	}
	
	virtual DWORD* BeginPush(DWORD dwSizeNeeded,QWORD VertexShaderEnum,	FVertexStream* pVBStream,UBOOL bCommitStates = 1,UBOOL bSetTexCoords = 1)
	{
		return RI->BeginPush( dwSizeNeeded, VertexShaderEnum,	pVBStream, bCommitStates, bSetTexCoords );
	}

	virtual void EndPush(DWORD* pEndPointer)
	{
		RI->EndPush( pEndPointer );
	}

	virtual DWORD InsertFence(void)
	{
		return RI->InsertFence();
	}
#endif
	//scion jg -- Allows the direct setting of a renderstate bypassing the deferred commit
	virtual void SetRenderStateDirect(BYTE State,DWORD Value)
	{
		RI->SetRenderStateDirect(State,Value);
	}
	//jg -- Occlusion query support
	virtual UBOOL BeginOcclusionQuery(void)
	{
		return RI->BeginOcclusionQuery();
	}
	virtual UBOOL EndOcclusionQuery(DWORD QueryNum)
	{
		return RI->EndOcclusionQuery(QueryNum);
	}
	virtual UBOOL GetOcclusionQueryResults(DWORD QueryNum,DWORD& dwPixels)
	{
		return RI->GetOcclusionQueryResults(QueryNum,dwPixels);
	}
	//jg -- So we can set vertex shader constants
	virtual void SetVertexShaderConstant(INT Register,const void* pConstantData,DWORD ConstantCount)
	{
		RI->SetVertexShaderConstant(Register,pConstantData,ConstantCount);
	}
};

//
//  FShadowSceneNode
//
class ENGINE_API FShadowSceneNode : public FActorSceneNode
{
public:

	// Constructor.
    FShadowSceneNode(UViewport* InViewport,FRenderTarget* InRenderTarget,AActor* InActor,AActor* CameraActor,FVector CameraLocation,FRotator CameraRotation,FLOAT CameraFOV) : FActorSceneNode(InViewport,InRenderTarget,InActor,CameraActor,CameraLocation,CameraRotation,CameraFOV)
    {
    }

    virtual UBOOL FilterAttachment(AActor* AttachedActor)
    {
		if( AttachedActor && 
		(!AttachedActor->bActorShadows || AttachedActor->bDeleteMe) ) {
            	return 0;
		}

		// scion sz - never draw post process items as casting geometry
		FDynamicActor* DynActor = AttachedActor->GetActorRenderData();
		if( DynActor->IsPostProcess != POSTPROCESS_NONE ) {
			return 0;
		}

        return FActorSceneNode::FilterAttachment(AttachedActor);
    }

	virtual FSceneNode* GetLodSceneNode()
	{
		if(Viewport->LodSceneNode)
			return Viewport->LodSceneNode;
		else
			return this;
	}

	virtual UBOOL IsShadowSceneNode()
	{
		return 1;
	}
};

/* scion ======================================================================
 * UShadowBitmapMaterial::ClearShadowBitmap
 * Author: jg
 * 
 * On the xbox this clears the shadow bitmap by drawing to it. On the PC it
 * uses RI->Clear(). This is needed because you cannot take any depth/stencil
 * buffer actions on an L8 render target. If you do it generates GHEs.
 *
 * input:	Target -- The bitmap to clear
 *			RI -- The render interface to draw with
 *			ClearColor -- the color to clear to
 *
 * ============================================================================
 */
void UShadowBitmapMaterial::ClearShadowBitmap(FRenderTarget* Target,
	FRenderInterface* RI,FColor ClearColor)
{
	guard(UShadowBitmapMaterial::ClearShadowBitmap);
#ifndef _XBOX
	// Not clearing depth just color. Don't clear stencil either
	RI->Clear(1,ClearColor,0,1.0f,0,0xFF);
#else
	DECLARE_STATIC_UOBJECT(UProxyBitmapMaterial,ShadowClearBM,
	{
		// Set the color to clear to
		static FSolidColorTexture ClearColorTex(FColor(255,255,255,255));
		// Update the texture interface for this call
		ShadowClearBM->SetTextureInterface(&ClearColorTex);
	});
	DECLARE_STATIC_UOBJECT(UFinalBlend,ShadowClear,
	{
		ShadowClear->Material = ShadowClearBM;
		ShadowClear->FrameBufferBlending = FB_Overwrite;
		ShadowClear->ZWrite = 0;
		ShadowClear->ZTest = 0;
		ShadowClear->TwoSided = 1;
		// Alpha blending on L8 causes GHE
		ShadowClear->OverrideAlpha = 1;
		ShadowClear->AlphaEnable = 0;
	});
	static FColor ColorBk(0,0,0,0);
	RI->SetAmbientLight(ColorBk);
	// Draw the constant color to the render target without touching
	// the depth buffer
	FCanvasUtil(Target,RI).DrawTile(0,0,Target->GetWidth(),
		Target->GetHeight(),0,0,0,0,1,ShadowClear,
		ClearColor);
#endif
	unguard;
}

/*-----------------------------------------------------------------------------
	[ufront.Shadows] of the system ini. Without the keys both switches are on, the range and the resolution are the
	game's.

	ForceProjected: every character casts a projected shadow, not only the local player (the others have a blob).
	The split screen's detail levels still ask for blobs.

	FollowLights: the shadow of a character falls as in the original, or away from the sun where a sun reaches it, from
	infinity as with Unreal Engine 3. Its darkness and its tint follow the light there is.

	CullDistance: how far away a character's shadow is seen (the original: 500 units, where it ends at once).
	FadeExponent: the shape of the fade up to there, 1 - (distance / CullDistance) ^ FadeExponent.

	Resolution: the size of the texture of a character's shadow.
-----------------------------------------------------------------------------*/

static UBOOL GShadowCfgParsed	= 0;
static UBOOL GShadowForce		= 1;	// ForceProjected
static UBOOL GShadowFollow		= 1;	// FollowLights
#define SHADOW_CULL_DISTANCE 500.0f	// ShadowProjector.uc default
static FLOAT GShadowCullDist	= SHADOW_CULL_DISTANCE;	// CullDistance
static FLOAT GShadowFadeExp		= 6.0f;	// FadeExponent
static INT	 GShadowResolution	= 256;	// Resolution (ShadowBitmapMaterial.uc default)

static void ParseShadowCfg()
{
	GShadowCfgParsed = 1;
	GConfig->GetBool( TEXT("ufront.Shadows"), TEXT("ForceProjected"), GShadowForce );
	GConfig->GetBool( TEXT("ufront.Shadows"), TEXT("FollowLights"), GShadowFollow );
	GConfig->GetFloat( TEXT("ufront.Shadows"), TEXT("CullDistance"), GShadowCullDist );
	GConfig->GetFloat( TEXT("ufront.Shadows"), TEXT("FadeExponent"), GShadowFadeExp );
	GConfig->GetInt( TEXT("ufront.Shadows"), TEXT("Resolution"), GShadowResolution );
	GShadowCullDist = Clamp( GShadowCullDist, 1.0f, 65536.0f );
	GShadowFadeExp = Clamp( GShadowFadeExp, 0.1f, 16.0f );
	GShadowResolution = 1 << appCeilLogTwo( Clamp(GShadowResolution,32,1024) );
	debugf( NAME_Init, TEXT("[ufront.Shadows] forceProjected=%i followLights=%i cullDistance=%f fadeExponent=%f resolution=%i"),
		GShadowForce, GShadowFollow, GShadowCullDist, GShadowFadeExp, GShadowResolution );
}

// The farthest a shadow's light is put, which stands for infinity.
#define SHADOW_LIGHT_FAR 32768.0f

#define SHADOW_SUN_SHARE	0.2f	// the part of a caster's light that a sun must give to aim the shadow
#define SHADOW_BASE_LIGHT	0.1f	// light from all sides that every place has, besides its zone's
#define SHADOW_PALEST		0.9f	// how much of its light a shadow takes away: where that light hardly counts,
#define SHADOW_DARKEST		1.0f	// and where there is no other
#define SHADOW_TURN_WAIT	0.25f	// seconds a sun must be there, or be gone, before the shadow turns,
#define SHADOW_TURN_TIME	0.5f	// and those that it turns for
#define SHADOW_FAR_TIME		0.04f	// seconds between two drawings of the shadow of a caster beyond the range of the original

// How far a shadow has turned from above to its sun, eased at both ends.
static FLOAT GetSunTurn( const FShadowLight& Light )
{
	return Light.SunPart * Light.SunPart * (3.0f - 2.0f * Light.SunPart);
}

//
// The light of a caster's shadow. The shadow falls from above, whatever lamps there are, unless a sun reaches the caster
// and gives a good part of its light: then it falls away from the sun, the strongest one. It turns between the two in a
// moment, once the change has lasted.
//
// It is as dark as its light stands out on the floor: darker with a stronger light, darker with darker surroundings, and
// it takes the colour of its light away. From above that light is what all of them give, the more the higher they are.
//
static void FindShadowLight( AActor* Actor, FVector Top, FShadowLight& Out )
{
	guard(FindShadowLight);
	extern INT GetCachedActorLights( AActor* Actor, DOUBLE CurrentTime, FDynamicLight** Lights, FLOAT* Shares, INT MaxLights );
	enum { MAX_LIGHTS = 16 };

	FDynamicLight*	Lights[MAX_LIGHTS];
	FLOAT			Shares[MAX_LIGHTS];
	FVector			Directions[MAX_LIGHTS], Colors[MAX_LIGHTS];
	AActor*			Suns[MAX_LIGHTS];
	UClient*		Client	= Actor->XLevel->Engine->Client;
	const DOUBLE	Time	= Client && Client->Viewports.Num() ? Client->Viewports(0)->CurrentTime : 0.0;
	const FVector	Center	= Actor->Location;
	const FVector	Luminance( 0.3f, 0.59f, 0.11f );
	INT				Num		= 0;

	FVector			Around	= Actor->Region.Zone ? Actor->Region.Zone->AmbientVector : FVector(0,0,0);

	const INT NumLights = GetCachedActorLights( Actor, Time, Lights, Shares, MAX_LIGHTS );
	for( INT i=0; i<NumLights; i++ )
	{
		// The lights of the level, at a steady brightness: a shot or a flicker does not throw the shadow about.
		FDynamicLight*	Light		= Lights[i];
		AActor*			LightActor	= Light->Actor;
		if( Light->Dynamic || LightActor->LightType == LT_None )
			continue;
		if( LightActor->LightEffect == LE_Ambient )
		{
			// (drawn at half its colour, from all sides)
			Around += FVector(FGetHSV( LightActor->LightHue, LightActor->LightSaturation, 255 )) * (0.5f * Shares[i] * LightActor->Level->Brightness * LightActor->LightBrightness / 255.0f);
			continue;
		}
		const UBOOL		Sun			= LightActor->LightEffect == LE_Sunlight;
		const FVector	ToLight		= Sun ? -Light->Direction : Light->Position - Center;
		const FLOAT		Distance	= ToLight.Size();
		if( (!Sun && Distance < 1.0f) || ToLight.Z <= 0.0f )
			continue;
		// (twice, as the light is drawn: SampleIntensity gives it for a lightmap)
		const FLOAT		Intensity	= 2.0f * Light->SampleIntensity( Center, ToLight / Distance ) * Shares[i] * LightActor->Level->Brightness * LightActor->LightBrightness / 255.0f;
		if( Intensity <= 0.0f )
			continue;
		Directions[Num] = ToLight / Distance;
		Colors[Num] = FVector(FGetHSV( LightActor->LightHue, LightActor->LightSaturation, 255 )) * (Intensity * Directions[Num].Z);
		Suns[Num++] = Sun ? LightActor : NULL;
	}

	// What the floor gets, what of it comes from above, and the strongest sun. (the one that aims the shadow is preferred)
	FVector	Total = Around + FVector(SHADOW_BASE_LIGHT,SHADOW_BASE_LIGHT,SHADOW_BASE_LIGHT), Above(0,0,0);
	INT		Sun = INDEX_NONE;
	FLOAT	SunPower = 0.0f;
	for( INT i=0; i<Num; i++ )
	{
		Total += Colors[i];
		Above += Colors[i] * Directions[i].Z;
		const FLOAT Power = Suns[i] ? (Colors[i] | Luminance) * (Suns[i] == Out.Sun ? 1.5f : 1.0f) : 0.0f;
		if( Power > SunPower )
		{
			SunPower = Power;
			Sun = i;
		}
	}

	// A new caster, or one that was out of sight, has its light at once.
	const FLOAT Now		= Actor->Level->TimeSeconds;
	const FLOAT Passed	= Now - Out.Time;
	const UBOOL Fresh	= !Out.Known || Passed < 0.0f || Passed > 0.5f;
	if( Fresh )
	{
		Out.InSun	= 0;
		Out.SunPart	= 0.0f;
	}

	// Whether the sun is there: it gives a part of the light, two thirds of that keep it. Another sun takes over from above.
	const UBOOL Wanted = Sun != INDEX_NONE && (Out.SunPart <= 0.0f || Suns[Sun] == Out.Sun)
		&& (Colors[Sun] | Luminance) > (Total | Luminance) * SHADOW_SUN_SHARE * (Out.InSun ? 0.667f : 1.0f);
	if( !Wanted == !Out.InSun )
		Out.Since = Now;
	else if( Fresh || Now >= Out.Since + SHADOW_TURN_WAIT )
	{
		Out.InSun = Wanted;
		Out.Since = Now;
		if( Wanted )
			Out.Sun = Suns[Sun];
	}
	Out.SunPart = Fresh ? (Out.InSun ? 1.0f : 0.0f) : Clamp( Out.SunPart + (Out.InSun ? Passed : -Passed) / SHADOW_TURN_TIME, 0.0f, 1.0f );
	Out.Time	= Now;
	Out.Known	= 1;

	FVector Blocked = Above, Aim = Top;
	if( Out.SunPart > 0.0f )
	{
		const UBOOL	Seen = Sun != INDEX_NONE && Suns[Sun] == Out.Sun;
		const FLOAT	Part = GetSunTurn( Out );
		if( Seen )
			Out.SunAim = Directions[Sun];
		Blocked += ((Seen ? Colors[Sun] : FVector(0,0,0)) - Above) * Part;
		const FLOAT	Turn = appAcos( Clamp(Aim | Out.SunAim,-1.0f,1.0f) );
		Aim = Turn > 0.01f ? (Aim * appSin((1.0f - Part) * Turn) + Out.SunAim * appSin(Part * Turn)).SafeNormal() : Out.SunAim;
	}

	const FLOAT		Ease = Fresh ? 1.0f : 1.0f - appExp( -2.0f * Passed / SHADOW_TURN_TIME );
	const FVector	Rest(
		1.0f - SHADOW_PALEST - (SHADOW_DARKEST - SHADOW_PALEST) * Clamp(Blocked.X / Max(Total.X,0.0001f),0.0f,1.0f),
		1.0f - SHADOW_PALEST - (SHADOW_DARKEST - SHADOW_PALEST) * Clamp(Blocked.Y / Max(Total.Y,0.0001f),0.0f,1.0f),
		1.0f - SHADOW_PALEST - (SHADOW_DARKEST - SHADOW_PALEST) * Clamp(Blocked.Z / Max(Total.Z,0.0001f),0.0f,1.0f) );
	Out.Rest += (Rest - Out.Rest) * Ease;

	// (to the steps of the sine table, so that the shadow is drawn and projected along the same line)
	Out.Rotation = (-Aim).Rotation();
	Out.Rotation.Pitch &= ~3;
	Out.Rotation.Yaw &= ~3;
	Out.Rotation.Roll = 0;
	unguard;
}

// How much more a surface takes of the shadow than its angle to the light gives (FProjectorRenderInfo::Facing): level ground
// takes all of a shadow that follows the lights, however low the sun is.
FLOAT ufrontShadowFacing( AProjector* Projector )
{
	UShadowBitmapMaterial* Texture = Cast<UShadowBitmapMaterial>(Projector->ProjTexture);
	FShadowLight* Light = Texture ? GShadowLights.Find(Texture) : NULL;
	return Light && Light->Projector == Projector ? 1.0f / Max(-Light->Rotation.Vector().Z,0.2f) : 1.0f;
}

//
// Called by AProjector::CalcMatrix, each time a projector attaches. A shadow that follows the lights keeps its size
// where the caster is; the light's distance decides the angle.
//
void ufrontAimShadow( AProjector* Projector, FLOAT& Angle )
{
	guard(ufrontAimShadow);
	AShadowProjector* Shadow = Cast<AShadowProjector>(Projector);
	if( !Shadow || !Shadow->ShadowTexture )
		return;
	if( !GShadowCfgParsed )
		ParseShadowCfg();

	// The own shadow of a character, not one a map aims itself (the creatures of its background).
	UShadowBitmapMaterial*	Texture	= Shadow->ShadowTexture;
	APawn*					Pawn	= Cast<APawn>(Shadow->ShadowActor);
	UBOOL					Own		= Pawn && Pawn->PlayerShadow == Shadow && !Texture->Invalid,
							Blobs	= 0;
	UClient*				Client	= Shadow->XLevel->Engine->Client;
	if( Own && Texture->UScaledSize != GShadowResolution )
	{
		// (before the texture is first drawn; the projection keeps its size)
		Shadow->DrawScale *= (FLOAT)Texture->UScaledSize / GShadowResolution;
		Texture->UScaledSize = Texture->VScaledSize = Texture->USize = Texture->VSize = Texture->UClamp = Texture->VClamp = GShadowResolution;
	}
	for( INT i=0; Client && i<Client->Viewports.Num(); i++ )
		Blobs |= Client->Viewports(i)->bForceBlobShadows;
	if( !Own || Blobs )
	{
		GShadowLights.Remove( Texture );
		return;
	}

	// The range that the script gives every shadow; UpdateShadow hands it on to the texture.
	if( Shadow->CullDistance == SHADOW_CULL_DISTANCE )
		Shadow->CullDistance = Texture->CullDistance = GShadowCullDist;

	if( GShadowForce && Shadow->bBlobShadow )
	{
		// (as UCPawn.SetupPlayerShadow aims the local player's)
		Shadow->bBlobShadow = Texture->bBlobShadow = 0;
		Shadow->LightDirection = Texture->LightDirection = FVector(0.2f,0,1).SafeNormal();
		Shadow->Rotation = (-Shadow->LightDirection).Rotation();
	}
	if( !GShadowFollow || Shadow->bBlobShadow )
	{
		GShadowLights.Remove( Texture );
		return;
	}

	FShadowLight Light;
	const FShadowLight* Before = GShadowLights.Find(Texture);
	if( Before && Before->Projector == Shadow )
		Light = *Before;
	else
	{
		appMemzero( &Light, sizeof(Light) );
		Light.Projector	= Shadow;
		Light.Reach		= Shadow->MaxTraceDistance;
	}
	const FVector Top = Shadow->LightDirection.SafeNormal();
	FindShadowLight( Pawn, Top, Light );
	GShadowLights.Set( Texture, Light );

	// It reaches as far down as from its own light, and so fades alike, however low the sun is.
	Shadow->MaxTraceDistance = appRound( Light.Reach * Top.Z / Max(-Light.Rotation.Vector().Z,0.33f) );

	// The shadow's own light is near, so that the shadow is a little larger than its caster. A sun is infinitely far.
	const FLOAT Near		= 1.0f / Max( Shadow->LightDistance, 1.0f );
	const FLOAT Distance	= 1.0f / Max( Near * (1.0f - GetSunTurn(Light)), 1.0f / SHADOW_LIGHT_FAR );

	Angle = 2.0f * appAtan( 0.5f * Shadow->DrawScale * Texture->USize / Distance ) * 180.0f / PI;
	Shadow->Rotation			= Light.Rotation;
	Texture->LightDirection		= -Light.Rotation.Vector();
	Texture->LightDistance		= Distance;
	Texture->LightFOV			= Angle;
	unguard;
}

// Whether a shadow's texture still serves, which spares drawing its caster once more: beyond the range of the original it
// is drawn 25 times a second. The shadow itself always moves with its caster.
static UBOOL KeepShadow( UShadowBitmapMaterial* Texture )
{
	FShadowLight* Light = GShadowLights.Find( Texture );
	if( !Light )
		return 0;
	const FLOAT Now = Texture->ShadowActor->Level->TimeSeconds;
	if( Light->Far && Now >= Light->DrawnTime && Now < Light->DrawnTime + SHADOW_FAR_TIME && Light->DrawnDistance == Texture->LightDistance && Light->DrawnRotation == Light->Rotation )
		return 1;
	Light->DrawnTime		= Now;
	Light->DrawnDistance	= Texture->LightDistance;
	Light->DrawnRotation	= Light->Rotation;
	return 0;
}

//
//	UShadowBitmapMaterial::Get
//

UBitmapMaterial* UShadowBitmapMaterial::Get(FTime Time,UViewport* Viewport)
{
	guard(UShadowBitmapMaterial::Get);

	// scion sz - scale texture resolution
	if( USize != UScaledSize ) {
		USize = UClamp = UScaledSize;
	}
	if( VSize != VScaledSize ) {
		VSize = VClamp = VScaledSize;
	}	

#ifndef _XBOX
	//scion jg -- Must be powers of 2 on PC no linear support and no L8
	// Only a size the PC cannot do falls back to 256. A power of two from 32 to 1024 is kept, as the Xbox
	// kept every size: the game's own shadows ask for 256 (every player shadow is SD_Normal; an ambient creature
	// can ask for SD_Low..SD_SuperHigh, 128..1024), and a mod's shadow material asks for its own (jcbShadows'
	// resolution setting).
	if( !(USize==VSize && USize>=32 && USize<=1024 && (USize & (USize-1))==0) )
		USize = VSize = 256;
	UClamp = USize;
	VClamp = VSize;
#endif

	if( bBlobShadow || Invalid || Viewport->bForceBlobShadows )
		return BlobShadow;

	if(Dirty && ShadowActor && KeepShadow(this))
		Dirty = 0;

	if(Dirty && ShadowActor) 
	{
		BEGIN_D3D_EVENT(BDE)(PIX_SHADOW,TEXT("%s"),ShadowActor->GetName());
		FLOAT SavedLastRenderTime = ShadowActor->LastRenderTime; 
	    
		FRenderInterface*	RI = Viewport->RI;
		FAuxRenderTarget*&	ShadowTexture = *(FAuxRenderTarget**)&TextureInterfaces[0];
		FAuxRenderTarget*&	TempRenderTarget = *(FAuxRenderTarget**)&TextureInterfaces[1];

		FVector		SavedLocation = Viewport->Actor->Location;
		FRotator	SavedRotation = Viewport->Actor->Rotation;
		INT			SavedSizeX = Viewport->SizeX,
					SavedSizeY = Viewport->SizeY;
		FLOAT		SavedScaleX = Viewport->ScaleX,
					SavedScaleY = Viewport->ScaleY;
		FLOAT		SavedScaleFOVX = Viewport->ScaleFOVX,
					SavedScaleFOVY = Viewport->ScaleFOVY;
		DWORD		SavedShowFlags = Viewport->Actor->ShowFlags;
		UBOOL		SavedCinematics = Viewport->bRenderCinematics;

        AActor*		CameraActor = Viewport->Actor;
	    FVector		CameraLocation;
	    FRotator	CameraRotation;
        FLOAT FovBias  = 1.0f;
        if( CameraActor )
        {
            CameraLocation = CameraActor->Location;
            CameraRotation = CameraActor->Rotation;
            FovBias = appTan( Viewport->Actor->FovAngle*(PI/360.f) );
            Viewport->Actor->eventPlayerCalcView( 0.f, CameraActor, CameraLocation, CameraRotation, 0 );
        }

		USkeletalMeshInstance*	MeshInstance = (ShadowActor->IsDTMesh() && ShadowActor->Mesh) ? Cast<USkeletalMeshInstance>(ShadowActor->Mesh->MeshGetInstance(ShadowActor)) : NULL;

		FVector ShadowLocation = MeshInstance ? MeshInstance->GetBoneCoords(0).Origin : ShadowActor->Location + FVector(0,0,5),
				FrustumOrigin = ShadowLocation + LightDirection * LightDistance;

		// distance fade shadows
		FShadowLight*	Followed	= GShadowLights.Find( this );
		float			ShadowAtten	= 1.0f;
		if( CameraActor && CullDistance > 0.0f )
		{
			const float effectiveDist = (ShadowLocation - CameraLocation).Size() * FovBias;
			ShadowAtten = 1.0f - Clamp<FLOAT>( appPow(effectiveDist / CullDistance, GShadowFadeExp), 0.0f, 1.0f );
			if( Followed )
				Followed->Far = effectiveDist > SHADOW_CULL_DISTANCE;
		}
		const FVector Rest = FVector(1,1,1) - (FVector(1,1,1) - (Followed ? Followed->Rest : FVector(0,0,0))) * ShadowAtten;

		Viewport->Actor->Location = FrustumOrigin;
		Viewport->Actor->Rotation = Followed ? Followed->Rotation : (-LightDirection).Rotation();
		Viewport->SizeX = USize-4;	// scion sz - shrink viewport by 2 pixels 
		Viewport->SizeY = VSize-4;	// scion sz - shrink viewport by 2 pixels
		Viewport->ScaleX = Viewport->ScaleY = 1.0f;
		Viewport->ScaleFOVX = Viewport->ScaleFOVY = 1.0f;
		Viewport->bRenderCinematics = 0;
		Viewport->Actor->ShowFlags &= ~SHOW_Projectors;		

		// Render the shadow into a temporary texture.

		RI->PushState();

		//scion jg -- Disable z-buffer
		RI->EnableDepth(0);
		//scion jg -- Don't write to the stencil buffer
		RI->EnableStencil(0);

		// scion sz - only create color buffer for render target (less memory)
		if(!TempRenderTarget)
			TempRenderTarget = NEW FAuxRenderTarget(USize,VSize,(ETextureFormat)Format,FRenderTarget::RT_CREATE_COLOR);

		if(RI->SetRenderTarget(TempRenderTarget))
		{
			// Render the actor into the shadow texture.
			// disable projectors and light calculations
			UBOOL	StoredAcceptProjectors	= ShadowActor->bAcceptsProjectors;
			INT		StoredRendMap			= Viewport->Actor->RendMap;
			Viewport->Actor->RendMap		= REN_PlainTex;
			ShadowActor->bAcceptsProjectors	= 0;

			FShadowBitmapRenderInterface	ShadowRI(RI,ShadowDarkness,Followed || ShadowAtten < 1.0f ? &Rest : NULL);
			FShadowSceneNode				SceneNode(Viewport,TempRenderTarget,ShadowActor,Viewport->Actor,Viewport->Actor->Location,Viewport->Actor->Rotation,LightFOV);

			//scion jg -- Use the special clear function
			ClearShadowBitmap(TempRenderTarget,RI,FColor(127,127,127,255));
			
			// scion sz - shrink viewport by 2 pixel in all directions so that edges are always clear of shadow
			// why 2 pixels instead of 1?  Because of D3DTEXF_LINEAR filtering on textures.
			RI->SetViewport( 2, 2, USize-4, VSize-4 );

			// render casting geometry
			SceneNode.Render(&ShadowRI);

			Viewport->Actor->RendMap		= StoredRendMap;
			ShadowActor->bAcceptsProjectors	= StoredAcceptProjectors;

			//scion jg -- Pop the viewport change
			RI->ResetViewport();

			RI->PopState();

			// Blur the shadow into the shadow texture.

			RI->PushState();

			// scion sz - only create color buffer for render target (less memory)
			if(!ShadowTexture)
				ShadowTexture = NEW FAuxRenderTarget(USize,VSize,(ETextureFormat)Format,FRenderTarget::RT_CREATE_COLOR);

			if(RI->SetRenderTarget(ShadowTexture))
			{

// scion sz - do shadow texture blur using a 4 tap blur pixel shader
// Epic's "#if defined(_XBOX) && defined(NEW_SHADOW_BLEND)" ... "#else" ... "#endif": the
// Xbox branch runs for a device with the XboxShadows capability (UnRenDev.h;
// it draws through PS_ShadowBlur), PC's nine canvas tiles otherwise. Both bodies unchanged.
#if defined(NEW_SHADOW_BLEND)
				if( RenDevHasXboxShadows() )
				{
				//scion jg -- Use the special clear function
				ClearShadowBitmap(ShadowTexture,RI,FColor(255,255,255,255));

				DECLARE_STATIC_UOBJECT(	UTexMatrix,	TexOffset0, {} );
				DECLARE_STATIC_UOBJECT(	UTexMatrix,	TexOffset1, {} );
				DECLARE_STATIC_UOBJECT(	UTexMatrix,	TexOffset2, {} );
				DECLARE_STATIC_UOBJECT(	UTexMatrix,	TexOffset3, {} );
				DECLARE_STATIC_UOBJECT(	UProxyBitmapMaterial, ShadowBitmapMaterial, {} );
				// scion sz - trying a 1221 horizontal filter
				static FColorFloat Filter[] =
				{
					1.f/6.f,1.f/6.f,1.f/6.f,1.f/6.f,
					2.f/6.f,2.f/6.f,2.f/6.f,2.f/6.f,
					2.f/6.f,2.f/6.f,2.f/6.f,2.f/6.f,
					1.f/6.f,1.f/6.f,1.f/6.f,1.f/6.f
				};
				DECLARE_STATIC_UOBJECT(	UPSBlurMaterial, PixelShaderBlurMaterial, 
				{
					PixelShaderBlurMaterial->BlurSourceMaterial = ShadowBitmapMaterial;
					PixelShaderBlurMaterial->BlurSourceOffset0 = Cast<UTexModifier>(TexOffset0);
					PixelShaderBlurMaterial->BlurSourceOffset1 = Cast<UTexModifier>(TexOffset1);
					PixelShaderBlurMaterial->BlurSourceOffset2 = Cast<UTexModifier>(TexOffset2);
					PixelShaderBlurMaterial->BlurSourceOffset3 = Cast<UTexModifier>(TexOffset3);
					//scion jg -- Use the darken blur
					PixelShaderBlurMaterial->BlurBlendMode = BLUR_SHADOW;					
					for( INT i=0; i < 4; i++ )
					{
						PixelShaderBlurMaterial->Weights[i] = Filter[i];
					}					
				} );

				static FLOAT U1[4] = {0.0f, 0.0f, 0.0f, 0.0f};
				static FLOAT V1[4] = {0.0f, 0.0f, 0.0f, 0.0f};
				static FLOAT U2[4] = {1.0f,	1.0f, 1.0f,	1.0f};
				static FLOAT V2[4] = {1.0f,	1.0f, 1.0f,	1.0f};

				FLOAT offsetX=1.0f/USize;
				//FLOAT offsetY=1.0f/VSize;

				TexOffset0->Matrix.M[2][0] = offsetX;
				TexOffset1->Matrix.M[2][0] = -offsetX/3.f;
				TexOffset2->Matrix.M[2][0] = offsetX/3.f;
				TexOffset3->Matrix.M[2][0] = -offsetX;

				ShadowBitmapMaterial->SetTextureInterface(TempRenderTarget);				

				DECLARE_STATIC_UOBJECT(
				UFinalBlend,
					BlurBlend,
				{
					BlurBlend->FrameBufferBlending = FB_Overwrite;
					BlurBlend->Material = PixelShaderBlurMaterial;
					BlurBlend->ZWrite = 0;
					BlurBlend->ZTest = 0;
					//scion jg -- Alpha blending on an L8 render target causes a GHE
					BlurBlend->OverrideAlpha = 1;
					BlurBlend->AlphaEnable = 0;
				}
				);

				RI->EnableLighting(0,1);

				FScreenPrimUtil ShadowCanvas(ShadowTexture,RI);
				ShadowCanvas.DrawTile(
					0.f, 0.f, USize, VSize,
					U1, V1,	U2, V2,
					0.0f,
					BlurBlend,
					FColor(255,255,255,255)
					);
				ShadowCanvas.Flush();
#ifdef _XBOX
				RI->InsertFence();
#endif
				}
				else
#endif // defined(NEW_SHADOW_BLEND)
				{
				//scion jg -- Clear color only, not the depth/stencil
				RI->Clear( 1, FColor(0,0,0),0,0.f,0,0xFF );

				FLOAT	Filter[3][3] = 
				{
					{ 1, 1, 1 },
					{ 1, 1, 1 },
					{ 1, 1, 1 }
				};
				FLOAT	FilterSum = 0.0f;

				for(INT Y = 0;Y < 3;Y++)
					for(INT X = 0;X < 3;X++)
						FilterSum += Filter[X][Y];

				DECLARE_STATIC_UOBJECT(
					UProxyBitmapMaterial,
					ShadowBitmapMaterial,
					{
					}
					);

				ShadowBitmapMaterial->SetTextureInterface(TempRenderTarget);

				DECLARE_STATIC_UOBJECT(	UTexMatrix,	ShadowBitmapMaterialTexMatrix, {} );
				ShadowBitmapMaterialTexMatrix->Material = ShadowBitmapMaterial;				

				DECLARE_STATIC_UOBJECT(
					UFinalBlend,
					BlurBlend,
					{
						BlurBlend->FrameBufferBlending = FB_ShadowBlend;
						BlurBlend->Material = ShadowBitmapMaterialTexMatrix;
						BlurBlend->ZWrite = 0;
						BlurBlend->ZTest = 0;
					}
					);

				RI->EnableLighting(0,1);

				//scion jg -- Only create the various internal matrices once
				// rather than nine times. This will also batch the vertices
				// making for one commit (and push buffer write) instead of nine.
				FCanvasUtil ShadowCanvas(ShadowTexture,RI);
				for(INT Y = 0;Y < 3;Y++)
				{
					for(INT X = 0;X < 3;X++)
					{
						ShadowCanvas.DrawTile(
							0,
							0,
							USize,
							VSize,
							-X * 1.5f + 1 * 1.5f,
							-Y * 1.5f + 1 * 1.5f,
							-X * 1.5f + USize + 1 * 1.5f,
							-Y * 1.5f + VSize + 1 * 1.5f,
							1.0f,
							BlurBlend,
							FColor(FPlane(1,1,1,Filter[X][Y] / FilterSum))
							);
					}
				}

				ShadowCanvas.Flush();
				RI->SetMaterial(NULL);
				}

				Invalid = 0;
				//scion jg -- Pop the render target change
				RI->ResetRenderTarget();
			}
			else
				Invalid = 1;

			//scion jg -- Pop the render target change
			RI->ResetRenderTarget();
		}
		else
			Invalid = 1;

		//scion jg -- Clean out our stencil change
		RI->EnableStencil(1);
		//scion jg -- Re-enable z-buffer
		RI->EnableDepth(1);

		RI->PopState();

		Viewport->Actor->Location = SavedLocation;
		Viewport->Actor->Rotation = SavedRotation;
		Viewport->SizeX = SavedSizeX;
		Viewport->SizeY = SavedSizeY;
		Viewport->ScaleX = SavedScaleX;
		Viewport->ScaleY = SavedScaleY;
		Viewport->ScaleFOVX = SavedScaleFOVX;
		Viewport->ScaleFOVY = SavedScaleFOVY;
		Viewport->bRenderCinematics = SavedCinematics;
		Viewport->Actor->ShowFlags = SavedShowFlags;

		Dirty = 0;
    	ShadowActor->LastRenderTime = SavedLastRenderTime; 
		END_D3D_EVENT;
	}

	if( Invalid )
		return BlobShadow;
	else
		return this;

	unguard;
}

