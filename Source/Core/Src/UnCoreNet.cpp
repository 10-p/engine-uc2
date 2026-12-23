/*=============================================================================
	UnCoreNet.cpp: Core networking support.
	Copyright 1997-1999 Epic Games, Inc. All Rights Reserved.

	Revision history:
		* Created by Tim Sweeney
=============================================================================*/

#include "CorePrivate.h"

/*-----------------------------------------------------------------------------
	FPackageInfo implementation.
-----------------------------------------------------------------------------*/

//
// FPackageInfo constructor.
//
FPackageInfo::FPackageInfo( ULinkerLoad* InLinker )
:	Linker			( InLinker )
,	Parent			( InLinker ? InLinker->LinkerRoot : NULL )
,	Guid			( InLinker ? InLinker->Summary.Guid : FGuid(0,0,0,0) )
,	FileSize		( InLinker ? InLinker->Loader->TotalSize() : 0 )
,	DownloadSize	( InLinker ? InLinker->Loader->TotalSize() : 0 )
,	PackageFlags	( InLinker ? InLinker->Summary.PackageFlags : 0 )
,	ObjectBase		( INDEX_NONE )
,	ObjectCount		( INDEX_NONE )
,	NameBase		( INDEX_NONE )
,	NameCount		( INDEX_NONE )
,	LocalGeneration	( 0 )
,	RemoteGeneration( 0 )
,	URL				()
{
	guard(FPackageInfo::FPackageInfo);
	if( InLinker && *InLinker->Filename && (InLinker->Summary.PackageFlags & PKG_AllowDownload) )
		URL = *InLinker->Filename;
	unguard;
}

//
// FPackageInfo serializer.
//
CORE_API FArchive& operator<<( FArchive& Ar, FPackageInfo& I )
{
	guard(FPackageInfo<<);
	return Ar << I.Parent << I.Linker;
	unguard;
}

/*-----------------------------------------------------------------------------
	FFieldNetCache implementation.
-----------------------------------------------------------------------------*/

CORE_API FArchive& operator<<( FArchive& Ar, FFieldNetCache& F )
{
	return Ar << F.Field;
}

/*-----------------------------------------------------------------------------
	FClassNetCache implementation.
-----------------------------------------------------------------------------*/

FClassNetCache::FClassNetCache()
{}
FClassNetCache::FClassNetCache( UClass* InClass )
: Class( InClass )
{}
CORE_API FArchive& operator<<( FArchive& Ar, FClassNetCache& Cache )
{
	guard(FClassNetCache<<);
	return Ar << Cache.Class << Cache.Fields;
	if( Cache.Super )
		Ar << *Cache.Super;
	unguard;
}

/*-----------------------------------------------------------------------------
	UPackageMap implementation.
-----------------------------------------------------------------------------*/

//
// General.
//
void UPackageMap::Copy( UPackageMap* Other )
{
	guard(UPackageMap::Copy);

	//epic moelfke: delete the old pointers if necessary
	if (!bCopy)
	{
		delete List;
		delete LinkerMap;
		delete ClassFieldIndices;
		delete NameIndices;
	}
	List              = Other->List;
	LinkerMap         = Other->LinkerMap;
	MaxObjectIndex    = Other->MaxObjectIndex;
	MaxNameIndex      = Other->MaxNameIndex;
	ClassFieldIndices = Other->ClassFieldIndices;
	NameIndices       = Other->NameIndices;
	bCopy = 1; //epic moelfke: mark as a copy so we don't call delete on the pointers

	unguard;
}

// Before a change: a map that shares another's lists takes copies of its own.
void UPackageMap::Own()
{
	guard(UPackageMap::Own);
	if( bCopy )
	{
		List              = NEW TArray<FPackageInfo>( *List );
		LinkerMap         = NEW TMap<UObject*,INT>( *LinkerMap );
		ClassFieldIndices = NEW TMap<UObject*,FClassNetCache*>;
		NameIndices       = NEW TArray<INT>( *NameIndices );
		bCopy             = 0;
	}
	unguard;
}

void UPackageMap::CopyLinkers( UPackageMap* Other )
{
	guard(UPackageMap::CopyLinkers);

	if (Other->List)
	{
		for (INT i = 0; i < Other->List->Num(); i++)
		{
			if ((*Other->List)(i).Linker)
			{
				AddLinker((*Other->List)(i).Linker);
			}
		}
		Compute();
	}

	unguard;
}

UBOOL UPackageMap::SerializeName( FArchive& Ar, FName& Name )
{
	guard(UPackageMap::SerializeName);
	DWORD Index = Name.GetIndex()<NameIndices->Num() ? (*NameIndices)(Name.GetIndex()) : MaxNameIndex;
	Ar.SerializeInt( Index, MaxNameIndex+1 );
	if( Ar.IsLoading() )
	{
		Name = NAME_None;
		if( Index<MaxNameIndex && !Ar.IsError() )
		{
			for (INT i = 0; i < List->Num(); i++)
			{
				FPackageInfo& Info = (*List)(i);
				if( Index < (DWORD)Info.NameCount )
				{
					Name = Info.Linker->NameMap(Index);
					break;
				}
				Index -= Info.NameCount;
			}
		}
		return 1;
	}
	else return Index!=MaxNameIndex;
	unguard;
}
UBOOL UPackageMap::CanSerializeObject( UObject* Obj )
{
	guard(UPackageMap::SerializeObject);
	appErrorf(TEXT("Unexpected UPackageMap::CanSerializeObject"));
	return 1;
	unguard;
}
UBOOL UPackageMap::SerializeObject( FArchive& Ar, UClass* Class, UObject*& Obj )
{
	guard(UPackageMap::SerializeObject);
	appErrorf(TEXT("Unexpected UPackageMap::SerializeObject"));
	return 1;
	unguard;
}

//
// Get a package map's net cache for a class.
//
FClassNetCache* UPackageMap::GetClassNetCache( UClass* Class )
{
	guard(UPackageMap::GetClassNetCache);
	
	FClassNetCache* Result = ClassFieldIndices->FindRef(Class);
	if( !Result && ObjectToIndex(Class)!=INDEX_NONE )
	{
		Result                       = ClassFieldIndices->Set( Class, NEW FClassNetCache(Class) );
		Result->Super                = NULL;
		Result->RepConditionCount    = 0;
		Result->FieldsBase           = 0;
		if( Class->GetSuperClass() )
		{
			Result->Super		         = GetClassNetCache(Class->GetSuperClass());
		}
		if( Result->Super )	// (none when its package is not in the map)
		{
			Result->RepProperties        = Result->Super->RepProperties;
			Result->RepConditionCount    = Result->Super->RepConditionCount;
			Result->FieldsBase           = Result->Super->GetMaxIndex();
		}
		Result->Fields.Empty( Class->NetFields.Num() );
		{for( INT i=0; i<Class->NetFields.Num(); i++ )
		{
			// Add sandboxed items to net cache.
			UField* Field = Class->NetFields(i);
			if( ObjectToIndex(Field)!=INDEX_NONE )
			{
				INT ConditionIndex = INDEX_NONE;
				INT ThisIndex      = Result->GetMaxIndex();
                UProperty* ItP     = Cast<UProperty>(Field,CLASS_IsAUProperty);
				if( ItP && (ItP->RepOwner==ItP || ObjectToIndex(ItP->RepOwner)==INDEX_NONE) )
					ConditionIndex = Result->RepConditionCount++;
				new(Result->Fields)FFieldNetCache( Field, ThisIndex, ConditionIndex );
			}
		}}
		Result->Fields.Shrink();
		{for( TArray<FFieldNetCache>::TIterator It(Result->Fields); It; ++It )
			Result->FieldMap.Set( It->Field, &*It );}
		{for( TArray<FFieldNetCache>::TIterator It(Result->Fields); It; ++It )
		{
            UProperty* P = Cast<UProperty>(It->Field,CLASS_IsAUProperty);
			if( P )
			{
				if( It->ConditionIndex==INDEX_NONE )
					It->ConditionIndex = Result->GetFromField(P->RepOwner)->ConditionIndex;
				if( !(P->GetOwnerClass()->ClassFlags & CLASS_NativeReplication) )
					Result->RepProperties.AddItem(&*It);
			}
		}}
	}
	return Result;
	unguardf((TEXT("%s"),Class->GetFullName()));
}

//
// Add a linker to this linker map.
//
INT UPackageMap::AddLinker( ULinkerLoad* Linker )
{
	guard(UPackageMap::AddLinker);

	// Skip if server only.
	if( Linker->Summary.PackageFlags & PKG_ServerSideOnly )
		return INDEX_NONE;

	// Skip if already on list.
	{for (INT i = 0; i < List->Num(); i++)
		if ((*List)(i).Parent == Linker->LinkerRoot)
			return i;}

	// Add to list.
	INT Index = List->Num();
	new(*List)FPackageInfo( Linker );

	// Recurse.
	{for( INT i=0; i<Linker->ImportMap.Num(); i++ )
		if( Linker->ImportMap(i).ClassName==NAME_Package && Linker->ImportMap(i).PackageIndex==0 )
			for( INT j=0; j<UObject::GObjLoaders.Num(); j++ )
				if( UObject::GetLoader(j)->LinkerRoot->GetFName()==Linker->ImportMap(i).ObjectName )
					AddLinker( UObject::GetLoader(j) );}

	return Index;
	unguard;
}

//
// Compute mapping info.
//
void UPackageMap::Compute()
{
	guard(UPackageMap::Compute);

	//epic moelfke: if we have copied information from another UPackageMap, don't recompute it
	if (!bCopy)
	{
		{for (INT i = 0; i < List->Num(); i++)
			check((*List)(i).Linker);}
		NameIndices->Empty(FName::GetMaxNames());
		NameIndices->Add(FName::GetMaxNames());
		{for (INT i = 0; i < NameIndices->Num(); i++)
			(*NameIndices)(i) = -1;}
		LinkerMap->Empty();
		MaxObjectIndex = 0;
		MaxNameIndex   = 0;
		{for (INT i = 0; i < (*List).Num(); i++)
		{
			FPackageInfo& Info    = (*List)(i);
			Info.ObjectBase       = MaxObjectIndex;
			Info.NameBase         = MaxNameIndex;
			Info.ObjectCount      = Info.Linker->ExportMap.Num();
			Info.NameCount        = Info.Linker->NameMap.Num();
			Info.LocalGeneration  = Info.Linker->Summary.Generations.Num();
			// Count only what the package file holds (its last generation), not the names and exports the
			// FScriptPatcher appends to a loaded linker (Engine/Src/UnScriptPatcher.cpp). Whether a package is
			// patched before this Compute depends on when it was loaded, which differs between a server (patches
			// what it has loaded at LoadMap, the rest after Listen) and a client (patches every USES package
			// before its Compute), so the counts would disagree, and with them every later ObjectBase/NameBase and
			// the bit width of the name index. Patched-in
			// objects are function locals and the patched-in names exist in other packages, so nothing that
			// replicates needs them. For an unpatched file the last generation equals the counts.
			if( Info.LocalGeneration>0 )
			{
				Info.ObjectCount  = Clamp( Info.Linker->Summary.Generations(Info.LocalGeneration-1).ExportCount, 0, Info.ObjectCount );
				Info.NameCount    = Clamp( Info.Linker->Summary.Generations(Info.LocalGeneration-1).NameCount,   0, Info.NameCount   );
			}
			if( Info.RemoteGeneration<=0 )
			{
				Info.RemoteGeneration = Info.LocalGeneration;
			}
			if( Info.RemoteGeneration<Info.LocalGeneration )
			{
				Info.ObjectCount  = Clamp( Info.Linker->Summary.Generations(Info.RemoteGeneration-1).ExportCount, 0, Info.ObjectCount );
				Info.NameCount    = Clamp( Info.Linker->Summary.Generations(Info.RemoteGeneration-1).NameCount,   0, Info.NameCount   );
			}
			MaxObjectIndex       += Info.ObjectCount;
			MaxNameIndex         += Info.NameCount;
			//debugf( TEXT("** Package %s: %i objs, %i names, gen %i-%i"), *Info.URL. Info.ObjectCount, Info.NameCount, Info.LocalGeneration, Info.RemoveGeneration );
			// Epic's line above, under DevNet and -UFRONTLOG (a client and a server must print the same table).
			if( GUfrontLog )
				debugf( NAME_DevNet, TEXT("PackageMap %i %s: base %i, %i objs (file %i), %i names (file %i), gen %i-%i"), i, Info.Parent ? Info.Parent->GetName() : TEXT("None"), Info.ObjectBase, Info.ObjectCount, Info.Linker->Summary.Generations.Num() ? Info.Linker->Summary.Generations.Last().ExportCount : -1, Info.NameCount, Info.Linker->Summary.Generations.Num() ? Info.Linker->Summary.Generations.Last().NameCount : -1, Info.LocalGeneration, Info.RemoteGeneration );
			for( INT j=0; j<Min(Info.Linker->NameMap.Num(),Info.NameCount); j++ )
				if( (*NameIndices)(Info.Linker->NameMap(j).GetIndex()) == -1 )
					(*NameIndices)(Info.Linker->NameMap(j).GetIndex()) = Info.NameBase + j;
			LinkerMap->Set(Info.Linker, i);
		}}
	}
	unguard;
}

//
// Mapping functions.
//
INT UPackageMap::ObjectToIndex( UObject* Object )
{
	guard(UPackageMap::ObjectToIndex);
	if( Object && Object->GetLinker() && Object->_LinkerIndex!=INDEX_NONE )
	{
		INT* Found = LinkerMap->Find(Object->GetLinker());
		if( Found )
		{
			FPackageInfo& Info = (*List)(*Found);
			if( Object->_LinkerIndex<Info.ObjectCount )
				return Info.ObjectBase + Object->_LinkerIndex;
		}
	}
	return INDEX_NONE;
	unguard;
}
UBOOL UPackageMap::SupportsPackage( UObject* InOuter )
{
	guard(UPackageMap::SupportsPackage);

	for (INT i = 0; i < List->Num(); i++)
	{
		if ((*List)(i).Parent == InOuter)
		{
			return 1;
		}
	}
	return 0;

	unguard;
}
UObject* UPackageMap::IndexToObject( INT Index, UBOOL Load )
{
	guard(UPackageMap::IndexToObject);
	if( Index>=0 )
	{
		for (INT i = 0; i < List->Num(); i++)
		{
			FPackageInfo& Info = (*List)(i);
			if( Index < Info.ObjectCount )
			{
				UObject* Result = Info.Linker->ExportMap(Index)._Object;
				if( !Result && Load )
				{
					GIsNetObjectLoad++;
					UObject::BeginLoad();
					Result = Info.Linker->CreateExport(Index);
					UObject::EndLoad();
					GIsNetObjectLoad--;
				}
				return Result;
			}
			Index -= Info.ObjectCount;
		}
	}
	return NULL;
	unguard;
}
void UPackageMap::Serialize( FArchive& Ar )
{
	guard(UPackageMap::Serialize);
	Super::Serialize( Ar );
	Ar << *List << *LinkerMap << *ClassFieldIndices;
	unguard;
}
void UPackageMap::Destroy()
{
	guard(UPackageMap::Destroy);

	Super::Destroy();
	
	//epic moelfke: if we're not a copy, need to delete the data
	if (!bCopy)
	{
		for (TMap<UObject*,FClassNetCache*>::TIterator It(*ClassFieldIndices); It; ++It)
		{
			delete It.Value();
		}
		delete List;
		delete LinkerMap;
		delete ClassFieldIndices;
		delete NameIndices;
	}
	List = NULL;
	LinkerMap = NULL;
	ClassFieldIndices = NULL;
	NameIndices = NULL;

	unguard;
}
IMPLEMENT_CLASS(UPackageMap);

/*----------------------------------------------------------------------------
	The End.
----------------------------------------------------------------------------*/

