/*============================================================================
	MasterServerUplink.cpp - game server to master server uplink

	Revision history:
		* Created by Jack Porter
============================================================================*/

#include "UnIpDrv.h"
#include "UnTcpNetDriver.h"

/*-----------------------------------------------------------------------------
	FNATHeartbeatLink
-----------------------------------------------------------------------------*/

class FNATHeartbeatLink : public FUdpLink
{
	BYTE HeartbeatType;
public:
	// tors
	FNATHeartbeatLink(FSocketData InSocketData, BYTE InHeartbeatType)
	:	FUdpLink(InSocketData)
	,	HeartbeatType(InHeartbeatType)
	{}
	FNATHeartbeatLink(BYTE InHeartbeatType)
	:	HeartbeatType(InHeartbeatType)
	{}

	// FUdpLink interface.
	virtual void OnReceivedData( FIpAddr SrcAddr, BYTE* Data, INT Count )
	{}

	// FNATHeartbeatLink interface.
	FSocketData* GetSocketData()
	{
		return &SocketData;
	}
	virtual void SendHeartbeat( FIpAddr MasterServerAddr, INT Code )
	{
		FArchiveUdpWriter ArSend(this, MasterServerAddr);
		ArSend << HeartbeatType << Code;
		ArSend.Flush();
	}
};

/*-----------------------------------------------------------------------------
	FServerQueryInterface
-----------------------------------------------------------------------------*/

class FServerQueryInterface : public FNATHeartbeatLink
{
protected:
	class FMasterServerUplinkLink* Uplink;
public:
	FServerQueryInterface( INT InPort, class FMasterServerUplinkLink* InUplink )
	:	FNATHeartbeatLink(HB_QueryInterface)
	,	Uplink(InUplink)
	{
		BindPort(InPort);
	}

	virtual void OnReceivedData( FIpAddr SrcAddr, BYTE* Data, INT Count );
	void Answer( FIpAddr SrcAddr, BYTE* Data, INT Count );
	void SendPing( FArchive& Ar );
	void SendSmallPing( FArchive& Ar );
	void SendRules( FArchive& Ar );
	void SendPlayers( FArchive& Ar );
};

/*-----------------------------------------------------------------------------
	FServerQueryInterface
-----------------------------------------------------------------------------*/

class FServerLANInterface : public FServerQueryInterface
{
	FServerQueryInterface* ReplyInterface;
public:
	FServerLANInterface( INT Port, class FMasterServerUplinkLink* InUplink, FServerQueryInterface* InReplyInterface );
	virtual void OnReceivedData( FIpAddr SrcAddr, BYTE* Data, INT Count );
};


/*-----------------------------------------------------------------------------
	FMasterServerUplinkLink
-----------------------------------------------------------------------------*/

#define REFRESH_TIME 60.f

enum EMastserServerUplinkState
{
	MSUS_WaitingChallenge		= 0,
	MSUS_WaitingApproval		= 1,
	MSUS_WaitingForUDPResponse  = 2,
	MSUS_ChannelOpen			= 3,
};

class FMasterServerUplinkLink : public FTcpLink
{
	FServerQueryInterface*		QueryInterface;			// Native query interface / NAT heartbeat.
	FServerLANInterface*		LANInterface;			// LAN query interface
	FNATHeartbeatLink*			GameHeartbeat;			// NAT heartbeat for game protocol port
	FNATHeartbeatLink*			GSQueryHeartbeat;		// NAT heartbeat for gamespy query port.

	EMastserServerUplinkState	UplinkState;
	AMasterServerUplink*		Actor;
	TArray<FString>				OutstandingChallenges;	// CD Key challenge clients we're waiting for
	TArray<FString>				StatsBuffer;
	DOUBLE						LastRefreshTime;
	UBOOL						ConnectionFailed;
	UBOOL						ShouldTryReconnect;
	INT							HeartbeatPeriod;
	DOUBLE						LastHeartbeatTime;
	FIpAddr						RemoteHost;
	DWORD						QueryNatPort;
	DWORD						GameNatPort;
	DWORD						GamespyNatPort;

	FString						MasterServerName;
	INT							MasterServerPort;

	friend class FServerQueryInterface;
	friend class FServerLANInterface;
public:
	FMasterServerUplinkLink( AMasterServerUplink* InActor )
	:	FTcpLink()
	,	UplinkState(MSUS_WaitingChallenge)
	,	Actor(InActor)
	,	ConnectionFailed(0)
	,	ShouldTryReconnect(1)
	,	QueryInterface(NULL)
	,	LANInterface(NULL)
	,	GameHeartbeat(NULL)
	,	GSQueryHeartbeat(NULL)
	,	HeartbeatPeriod(0)
	,	QueryNatPort(0)
	,	GameNatPort(0)
	,	GamespyNatPort(0)
	,	MasterServerPort(0)
	{
		guard(FMasterServerUplinkLink::FMasterServerUplinkLink)

		SetLinkMode( TCPLINK_FArchive );
		LastRefreshTime = -REFRESH_TIME;
		LastHeartbeatTime = appSeconds();

		// Game protocol port NAT heartbeat.
		UTcpNetDriver* NetDriver = Cast<UTcpNetDriver>( Actor->XLevel->NetDriver );
		check(NetDriver);
		GameHeartbeat = NEW FNATHeartbeatLink( NetDriver->GetSocketData(), HB_GamePort );

		// Gamespy query port NAT heartbeat.
		if( Actor->GamespyQueryLink )
			GSQueryHeartbeat = NEW FNATHeartbeatLink( Actor->GamespyQueryLink->GetSocketData(), HB_GamespyQueryPort );

		// Create the query interfaces
		QueryInterface = NEW FServerQueryInterface( NetDriver->GetSocketData().Port+1, this );
        if (Actor->LANServerPort >= 0)
		    LANInterface = NEW FServerLANInterface( Actor->LANServerPort, this, QueryInterface );

		unguard;
	}

	virtual ~FMasterServerUplinkLink()
	{
		guard(FMasterServerUplinkLink::~FMasterServerUplinkLink)
		if( LANInterface )
			delete LANInterface;
		if( QueryInterface )
			delete QueryInterface;
		if( GameHeartbeat )
			delete GameHeartbeat;
		if( GSQueryHeartbeat )
			delete GSQueryHeartbeat;
		unguard;
	}

	void TryConnect()
	{
		// restore state
		UplinkState = MSUS_WaitingChallenge;
		ConnectionFailed = 0;
		ShouldTryReconnect = 1;

		Actor->eventGetMasterServer( MasterServerName, MasterServerPort );
		Resolve( *MasterServerName );
	}

	void OnResolved( FIpAddr a )
	{
		a.Port = MasterServerPort;
		RemoteHost = a;
		warnf(TEXT("MasterServerUplink: Resolved %s as %s."), *MasterServerName, *RemoteHost.GetString(0) );
		Connect( a );
	}

	void OnResolveFailed()
	{
		warnf(TEXT("MasterServerUplink: Failed to resolve master server %s."), *MasterServerName );
		ConnectionFailed = 1;
		Actor->CurrentMasterServer++;
		Actor->SaveConfig();
	}

	void OnConnectionSucceeded()
	{
		warnf(TEXT("MasterServerUplink: Connection to %s established."), *MasterServerName);
	}

	void OnConnectionFailed()
	{
		warnf(TEXT("MasterServerUplink: Uplink failed to connect to master server %s."), *MasterServerName);
		ConnectionFailed = 1;
		Actor->CurrentMasterServer++;
		Actor->SaveConfig();
	}

	void OnClosed()
	{
		ConnectionFailed = 1;
	}

	void OnChannelOpened()
	{
		// Refresh MS's server state
		CheckRefresh();

		// Send any pending stats.
		if( StatsBuffer.Num() )
		{
			for( INT i=0;i<StatsBuffer.Num();i++ )
				SendStatLine( *StatsBuffer(i) );
			StatsBuffer.Empty();
		}
	}

	void OnDataReceived()
	{
		guard(FMasterServerUplinkLink::OnDataReceived);
		while( DataAvailable() )
		{
			switch( UplinkState )
			{
			case MSUS_WaitingChallenge:
				{
					guard(MSUS_WaitingChallenge);
					FString Challenge;
					*ArRecv << Challenge;
					INT Version = ENGINE_VERSION;
					*ArSend << Version;
					INT MatchID = -1;
					*ArSend << MatchID;
					BYTE Platform = GRunningOS;
					*ArSend << Platform;
					FString Language = UObject::GetLanguage();
					*ArSend << Language;

					ArSend->Flush();
					UplinkState = MSUS_WaitingApproval;
					unguard;
				}
				break;
			case MSUS_WaitingApproval:
				{
					guard(MSUS_WaitingApproval);
					FString Approval;
					*ArRecv << Approval;

					if( Approval == TEXT("APPROVED") )
					{
						// Server was approved.  Send our configuration and wait for
						// command to send UDP heartbeats.
						SendServerConfig();
						UplinkState = MSUS_WaitingForUDPResponse;
					}
					else
					if( Approval == TEXT("UPGRADE") )
					{
						INT UpgradeVersion;
						*ArRecv << UpgradeVersion;
						warnf(TEXT("MasterServerUplink: Rejected.  Must upgrade to version %d."), UpgradeVersion);
						ShouldTryReconnect = 0;
						ConnectionFailed = 1;
					}
					else
					if( Approval == TEXT("MSLIST") )
					{
						TArray<FString> MasterServers;
						TArray<INT>		MasterServerPorts;
						*ArRecv << MasterServers << MasterServerPorts;

						for( INT i=0;i<5;i++ )
						{
							if( i < MasterServers.Num() )
								Actor->MasterServerAddress[i] = MasterServers(i);
							else
								Actor->MasterServerAddress[i] = TEXT("");

							if( i < MasterServerPorts.Num() )
								Actor->MasterServerPort[i] = MasterServerPorts(i);
							else
								Actor->MasterServerPort[i] = 0;
						}
						Actor->CurrentMasterServer = 0;
						Actor->SaveConfig();

						ShouldTryReconnect = 1;
						ConnectionFailed = 1;
					}
					else
					if( Approval == TEXT("DENIED") )
					{
						warnf(TEXT("MasterServerUplink: Master server rejected authentication request."));
						warnf(TEXT("Check your CD key."));
						ShouldTryReconnect = 0;
						ConnectionFailed = 1;
					}
					else
					{
						// master server busy, or i didn't understand its response
						Actor->CurrentMasterServer++;
						Actor->SaveConfig();
						ShouldTryReconnect = 1;
						ConnectionFailed = 1;
					}
					unguard;
				}
				break;
			case MSUS_WaitingForUDPResponse:
				{
					guard(MSUS_WaitingForUDPResponse);
					BYTE Success;
					*ArRecv << Success;
					if( Success )
					{
						*ArRecv << HeartbeatPeriod;
						*ArRecv << QueryNatPort << GameNatPort << GamespyNatPort;
						UplinkState = MSUS_ChannelOpen;
						OnChannelOpened();
					}
					else
					{
						BYTE HeartbeatType;
						INT HeartbeatCode;
						*ArRecv << HeartbeatType << HeartbeatCode;
						warnf(TEXT("Master server requests heartbeat %d with code %d"), HeartbeatType, HeartbeatCode);
						switch( HeartbeatType )
						{
						case HB_QueryInterface:
							QueryInterface->SendHeartbeat(RemoteHost, HeartbeatCode);
							break;
						case HB_GamePort:
							GameHeartbeat->SendHeartbeat(RemoteHost, HeartbeatCode);
							break;
						case HB_GamespyQueryPort:
							if( GSQueryHeartbeat )
								GSQueryHeartbeat->SendHeartbeat(RemoteHost, HeartbeatCode);
							break;
						}
					}
					unguard;
				}
				break;
			case MSUS_ChannelOpen:
				{
					guard(MSUS_ChannelOpen);
                    BYTE Command;
					*ArRecv << Command;
					switch( Command )
					{
					case MTS_ClientChallenge:
						{
							FString Client;
							FString ClientChallenge;
							*ArRecv << Client;
							*ArRecv << ClientChallenge;
						}
						break;
					case MTS_ClientAuthFailed:
						{
							FString Client;
							*ArRecv << Client;
							ClientAuthFailed( *Client );
						}
						break;
					case MTS_Shutdown:
						{
							Close();
							ConnectionFailed = 1;
						}
						break;
					case MTS_MatchID:
						{
							INT MatchID;
							*ArRecv << MatchID;
							warnf(TEXT("Master server assigned our MatchID: %d"), MatchID);
							// save in the GRI.
							Actor->MatchID = MatchID;
							if( Actor->Level->Game && Actor->Level->Game->GameReplicationInfo )
								Actor->Level->Game->GameReplicationInfo->MatchID = MatchID;
						}
						break;
					default:
						warnf(TEXT("MSUS_ChannelOpen: received unknown command %d"), Command);
					}
					unguard;
				}
				break;
			}
		}
		unguard;
	}

	virtual UBOOL Poll( INT WaitTime )
	{
		guard(FMasterServerUplinkLink::Poll);

		UBOOL Result = FTcpLink::Poll( WaitTime );

		// answer queries
		if( LANInterface )
			LANInterface->Poll();
		if( QueryInterface )
			QueryInterface->Poll();

		if( ConnectionFailed )
		{
			Actor->eventConnectionFailed(ShouldTryReconnect);
			ConnectionFailed = 0;
		}
		else
		{
			// See if any CD key challenges have been answered.
			CheckOutstandingChallenges();

			// See if we need to update the masterserver's copy of our server state.
			CheckRefresh();

			// See if we need to send any heartbeats;
			CheckUDPHeartbeats();
		}

		return Result;
		unguard;
	}

	void CheckOutstandingChallenges()
	{
		guard(FMasterServerUplinkLink::CheckOutstandingChallenges);
		if( OutstandingChallenges.Num() )
		{
			UNetDriver* NetDriver = Actor->XLevel->NetDriver;
			if( NetDriver )
			{
				for( INT conn=0;conn<NetDriver->ClientConnections.Num(); conn++ )
				{
					if( NetDriver->ClientConnections(conn)->CDKeyResponse != TEXT("") )
					{
						INT idx = OutstandingChallenges.FindItemIndex( NetDriver->ClientConnections(conn)->LowLevelGetRemoteAddress() );
						if( idx != INDEX_NONE )
						{
							// Send response to master server.
							BYTE Command = STM_ClientResponse;
							FString Client = OutstandingChallenges(idx);
							FString CDKeyHash = NetDriver->ClientConnections(conn)->CDKeyHash;
							FString Response = NetDriver->ClientConnections(conn)->CDKeyResponse;
							*ArSend << Command << Client << CDKeyHash << Response;
							ArSend->Flush();
							OutstandingChallenges.Remove(idx);
						}
					}
				}
			}
		}
		unguard;
	}

	void CheckRefresh()
	{
		guard(FMasterServerUplinkLink::CheckRefresh);

		if( appSeconds() - LastRefreshTime > REFRESH_TIME )
		{
			LastRefreshTime = appSeconds();
			Actor->eventRefresh();

			if( UplinkState==MSUS_ChannelOpen && (LinkState==LINK_Connected || LinkState==LINK_ClosePending) )
			{
				TArray<FString> Clients;
				UNetDriver* NetDriver = Actor->XLevel->NetDriver;
				if( NetDriver )
					for( INT conn=0;conn<NetDriver->ClientConnections.Num(); conn++ )
						if( NetDriver->ClientConnections(conn)->Actor )
							Clients(Clients.AddZeroed()) = NetDriver->ClientConnections(conn)->LowLevelGetRemoteAddress();

				// Send the clients and game state to the master server.
				BYTE Command = STM_GameState;
				check(Clients.Num());
				*ArSend << Command << Clients << Actor->ServerState;
				ArSend->Flush();
				//warnf(TEXT("Sending gamestate - clients: %d"), Clients.Num() );
			}
		}
		unguard;
	}

	void CheckUDPHeartbeats()
	{
		guard(FMasterServerUplinkLink::CheckUDPHeartbeats);

		if( UplinkState != MSUS_ChannelOpen )
			return;
		if( LinkState != LINK_Connected && LinkState != LINK_ClosePending )
			return;

		if( Actor->ServerBehindNAT && HeartbeatPeriod && (appSeconds() - LastHeartbeatTime > HeartbeatPeriod) )
		{
			LastHeartbeatTime = appSeconds();

			// send UDP heartbeats.
			QueryInterface->SendHeartbeat(RemoteHost, 0);
			GameHeartbeat->SendHeartbeat(RemoteHost, 0);
			if( GSQueryHeartbeat )
				GSQueryHeartbeat->SendHeartbeat(RemoteHost, 0);
		}

		unguard;
	}

	UBOOL SendStatLine( const TCHAR* StatLine )
	{
		guard(SendStatLine);
		if( UplinkState == MSUS_ChannelOpen )
		{
			BYTE Command = STM_Stats;
			FString StatLineStr = StatLine;
			*ArSend << Command << StatLineStr;
			ArSend->Flush();
			//warnf(TEXT("sent stats line >>%s<<"), StatLine);
		}
		else
		{
			//warnf(TEXT("buffering stats line >>%s<<"), StatLine);
			StatsBuffer(StatsBuffer.AddZeroed()) = StatLine;
		}

		return 1;
		unguard;
	}

	UNetConnection* FindClient( const TCHAR* ClientIP )
	{
		guard(FMasterServerUplinkLink::FindClient);
		UNetDriver* NetDriver = Actor->XLevel->NetDriver;
        if( NetDriver )
		{
			for( INT i=0;i<NetDriver->ClientConnections.Num(); i++ )
				if( !appStrcmp( *NetDriver->ClientConnections(i)->LowLevelGetRemoteAddress(), ClientIP ) )
					return NetDriver->ClientConnections(i);
		}
		return NULL;
		unguard;
	}

	APlayerController* FindClientActor( const TCHAR* ClientIP )
	{
		guard(FMasterServerUplinkLink::FindClientActor);
		UNetDriver* NetDriver = Actor->XLevel->NetDriver;
        if( NetDriver )
		{
			for( INT i=0;i<NetDriver->ClientConnections.Num(); i++ )
				if( !appStrcmp( *NetDriver->ClientConnections(i)->LowLevelGetRemoteAddress(), ClientIP ) )
					return Cast<APlayerController>(NetDriver->ClientConnections(i)->Actor);
		}
		return NULL;
		unguard;
	}

	void ClientAuthFailed( const TCHAR* ClientIP )
	{
		guard(FMasterServerUplinkLink::ClientAuthFailed);

		OutstandingChallenges.RemoveItem(FString(ClientIP));

		UNetConnection* Conn = FindClient(ClientIP);
		if( Conn )
		{
			warnf(TEXT("Client %s failed auth.  disconnecting"), ClientIP );
			Conn->Actor->eventClientMessage( FString(TEXT("Your CD key is invalid or in use by another player.")), NAME_None );
			Conn->Actor->eventClientOpenMenu(FString(TEXT("Xinterface.UT2BadCDKeyMsg")),false,TEXT(""),TEXT(""));
			//!! localize.

			// Disconnect the player.
			delete Conn;
		}
		else
		{
			// Couldn't find the client to disconnect.
			warnf(TEXT("Disconnect of client %s failed"), ClientIP );

			// Tell the master server about it.
			BYTE Command = STM_ClientDisconnectFailed;
			FString StrClient = ClientIP;
			*ArSend << Command << StrClient;
			ArSend->Flush();
		}
		unguard;
	}

	void SendServerConfig()
	{
		UBOOL NAT = Actor->ServerBehindNAT;
		UBOOL Gamespy = GSQueryHeartbeat != NULL;
		*ArSend << NAT << Gamespy;
		ArSend->Flush();
	}
};

/*-----------------------------------------------------------------------------
	FServerQueryInterface implementaion
-----------------------------------------------------------------------------*/

#define MAX_QUERY_PACKET_THRESHOLD 450

void FServerQueryInterface::OnReceivedData( FIpAddr SrcAddr, BYTE* Data, INT Count )
{
	guard(FServerQueryInterface::OnReceivedData);
	if( AllowStatusAnswer( SrcAddr.Addr ) )
		Answer( SrcAddr, Data, Count );
	unguard;
}

void FServerQueryInterface::Answer( FIpAddr SrcAddr, BYTE* Data, INT Count )
{
	guard(FServerQueryInterface::Answer);

//	warnf(TEXT("Received %d bytes from %s"), Count, *SrcAddr.GetString(1) );

	FArchiveUdpReader ArRecv( Data, Count );
	FArchiveUdpWriter ArSend( this, SrcAddr );
	BYTE Command;
	ArRecv << Command;
	if( !ArRecv.IsError() && ArRecv.AtEnd() )
	{
		switch( Command )
		{
		case QI_Ping:
	//		warnf(TEXT("Sending ping response to %s"), *SrcAddr.GetString(1) );
			SendPing( ArSend );
			break;
		case QI_Rules:
	//		warnf(TEXT("Sending rules response to %s"), *SrcAddr.GetString(1) );
			SendRules( ArSend );
			break;
		case QI_Players:
			SendPlayers( ArSend );
			break;
		case QI_RulesAndPlayers:
			SendRules( ArSend );
			SendPlayers( ArSend );
			break;
		case QI_SmallPing:
			SendSmallPing( ArSend );
			break;
		default:
			warnf(TEXT("Unknown ping request command: %d"), Command);
			break;
		}
	}
	unguard;
}

void FServerQueryInterface::SendSmallPing( FArchive& ArSend )
{
	BYTE Command = QI_SmallPing;
	BYTE Data = 'P';
	ArSend << Command << Data;
	ArSend.Flush();
}

void FServerQueryInterface::SendPing( FArchive& ArSend )
{
	BYTE Command = QI_Ping;
	ArSend << Command;
	FServerResponseLine PingResponse = Uplink->Actor->ServerState;
	PingResponse.PlayerInfo.Empty();
	PingResponse.ServerInfo.Empty();
	ArSend << PingResponse;
	ArSend.Flush();
}

void FServerQueryInterface::SendRules( FArchive& ArSend )
{
	BYTE Command = QI_Rules;
	TArray<FKeyValuePair>& ServerInfo = Uplink->Actor->ServerState.ServerInfo;
	ArSend << Command;
	for( INT i=0;i<ServerInfo.Num();i++ )
	{
		if( ArSend.Tell() > MAX_QUERY_PACKET_THRESHOLD )
		{
			ArSend.Flush();
			ArSend << Command;
		}
		ArSend << ServerInfo(i);
	}
	ArSend.Flush();
}

void FServerQueryInterface::SendPlayers( FArchive& ArSend )
{
	BYTE Command = QI_Players;

	TArray<FPlayerResponseLine>& PlayerInfo = Uplink->Actor->ServerState.PlayerInfo;

	if( PlayerInfo.Num() )
	{
		ArSend << Command;
		for( INT i=0;i<PlayerInfo.Num();i++ )
		{
			if( ArSend.Tell() > MAX_QUERY_PACKET_THRESHOLD )
			{
				ArSend.Flush();
				ArSend << Command;
			}
			ArSend << PlayerInfo(i);
		}
		ArSend.Flush();
	}
}

/*-----------------------------------------------------------------------------
	FServerLANInterface implementaion
-----------------------------------------------------------------------------*/

FServerLANInterface::FServerLANInterface( INT InPort, class FMasterServerUplinkLink* InUplink, FServerQueryInterface* InReplyInterface )
:	FServerQueryInterface( InPort, InUplink )
,	ReplyInterface(InReplyInterface)
{
    if (Uplink->Actor->LANPort >= 0)
    {
	    // on statup, broadcast our info in case anyone is listening on the server.
    	Uplink->Actor->eventRefresh();
    	FIpAddr Addr;
    	Addr.Addr = INADDR_BROADCAST;
    	Addr.Port = Uplink->Actor->LANPort;
    	FArchiveUdpWriter ArSend( ReplyInterface, Addr );
    	SendPing( ArSend );
    }
}

void FServerLANInterface::OnReceivedData( FIpAddr SrcAddr, BYTE* Data, INT Count )
{
	guard(FServerLANInterface::OnReceivedData);
	if( !AllowStatusAnswer( SrcAddr.Addr ) )
		return;
	Uplink->Actor->eventRefresh();
	ReplyInterface->Answer( SrcAddr, Data, Count );
	unguard;
}


/*-----------------------------------------------------------------------------
	AMasterServerUplink
-----------------------------------------------------------------------------*/

void AMasterServerUplink::execReconnect( FFrame& Stack, RESULT_DECL )
{
	P_FINISH;
	if( !LinkPtr )
		LinkPtr = (PTRINT)(NEW FMasterServerUplinkLink(this));
	else
		((FMasterServerUplinkLink*)LinkPtr)->Close();

	if( DoUplink )
		((FMasterServerUplinkLink*)LinkPtr)->TryConnect();
	else
		warnf(TEXT("MasterServerUplink: DoUplink is False, not connecting to Epic master server"));
}

void AMasterServerUplink::execLogStatLine( FFrame& Stack, RESULT_DECL )
{
	P_GET_STR(StatLine);
	P_FINISH;
	if( !LinkPtr )
		LinkPtr = (PTRINT)(NEW FMasterServerUplinkLink(this));
	*(UBOOL*)Result = ((FMasterServerUplinkLink*)LinkPtr)->SendStatLine( *StatLine );
}

UBOOL AMasterServerUplink::Poll( INT WaitTime )
{
	guard(AMasterServerClient::Poll);
	if( LinkPtr )
		return ((FMasterServerUplinkLink*)LinkPtr)->Poll(WaitTime);
	return 0;
	unguard;
}

void AMasterServerUplink::Destroy()
{
	if( LinkPtr )
		delete ((FMasterServerUplinkLink*)LinkPtr);
	LinkPtr = 0;
	Super::Destroy();
}

void AMasterServerUplink::PostScriptDestroyed()
{
	if( LinkPtr )
		delete ((FMasterServerUplinkLink*)LinkPtr);
	LinkPtr = 0;
	Super::PostScriptDestroyed();
}

IMPLEMENT_CLASS(AMasterServerUplink);

