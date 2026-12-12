import type React from 'react';
import { createContext, type ReactNode, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';
import { getBasePath } from '@/config';
import SERVICES from '@/services';
import type { AgentItem } from '@/services/agent/type';
import type { ExternalProviderEntity } from '@/services/externalProvider/type';
import type { Federation, FederationRef } from '@/services/federation/type';
import { ServerConnection } from '@/services/mcp/type';
import type { ModelGatewaySelection, ModelSourceListItem } from '@/services/model/type';
import type { RequestErrorPayload } from '@/services/request';
import type { PermissionType, Server } from '@/services/server/type';
import type { SkillScanBriefResponse } from '@/services/skill/scanTypes';
import type { SkillMetadata } from '@/services/skill/type';
import type { SkillSyncSource } from '@/services/skillSyncSource/type';
import type { WorkflowItem } from '@/services/workflow/type';
import { getErrorMessage } from '@/utils/getErrorMessage';

import { collectExternalProviderResults } from './externalProviderResults';

export interface ServerInfo {
  id: string;
  name: string;
  title: string;
  permissions: PermissionType;
  path: string;
  description?: string;
  official?: boolean;
  enabled: boolean;
  tags?: string[];
  federation?: FederationRef | null;
  lastCheckedTime?: string;
  usersCount?: number;
  rating?: number;
  numTools?: number;
  url?: string;
  numStars?: number;
  isPython?: boolean;
  connectionState: ServerConnection;
  requiresOauth: boolean;
}

interface ServerStats {
  total: number;
  enabled: number;
  disabled: number;
}

interface AgentStats {
  total: number;
  enabled: number;
  disabled: number;
}

interface SkillStats {
  total: number;
  enabled: number;
  disabled: number;
}

interface ModelStats {
  total: number;
  aws_bedrock: number;
  azure_openai: number;
  openai: number;
  anthropic: number;
}

const EMPTY_MODEL_SELECTION: ModelGatewaySelection = {
  defaultWorkflowModelSourceId: null,
  embeddingModelSourceId: null,
  skillScanModelSourceId: null,
};

type SkillScanUpdate = {
  version: number;
  revision: number;
  summary: SkillScanBriefResponse;
};

const isEarlierScan = (
  incoming: SkillScanBriefResponse | null | undefined,
  current: SkillScanBriefResponse | null | undefined,
): boolean =>
  Boolean(
    incoming &&
      current?.scannedAt &&
      (!incoming.scannedAt || Date.parse(incoming.scannedAt) < Date.parse(current.scannedAt)),
  );

export interface FederationListStats {
  total: number;
  enabled: number;
  disabled: number;
}

interface WorkflowStats {
  total: number;
  enabled: number;
  disabled: number;
}

interface ServerContextType {
  // Server state
  servers: ServerInfo[];
  setServers: React.Dispatch<React.SetStateAction<ServerInfo[]>>;
  stats: ServerStats;
  serverLoading: boolean;
  serverError: string | null;

  // Agent state
  agents: AgentItem[];
  setAgents: React.Dispatch<React.SetStateAction<AgentItem[]>>;
  agentStats: AgentStats;
  agentLoading: boolean;
  agentError: string | null;

  // Skill state
  skills: SkillMetadata[];
  setSkills: React.Dispatch<React.SetStateAction<SkillMetadata[]>>;
  skillStats: SkillStats;
  skillLoading: boolean;
  skillError: string | null;

  // Model state
  models: ModelSourceListItem[];
  setModels: React.Dispatch<React.SetStateAction<ModelSourceListItem[]>>;
  modelStats: ModelStats;
  modelLoading: boolean;
  modelError: string | null;
  modelSelection: ModelGatewaySelection;
  setModelSelection: React.Dispatch<React.SetStateAction<ModelGatewaySelection>>;
  modelSelectionError: string | null;

  // Federation state
  federations: Federation[];
  setFederations: React.Dispatch<React.SetStateAction<Federation[]>>;
  externalProviders: ExternalProviderEntity[];
  federationStats: FederationListStats;
  federationsLoading: boolean;
  federationsError: string | null;

  // Workflow state
  workflows: WorkflowItem[];
  setWorkflows: React.Dispatch<React.SetStateAction<WorkflowItem[]>>;
  workflowStats: WorkflowStats;
  workflowLoading: boolean;
  workflowError: string | null;

  // Shared state
  viewMode: 'servers' | 'agents' | 'workflow' | 'external';
  setViewMode: (mode: 'servers' | 'agents' | 'workflow' | 'external') => void;
  activeFilter: string;
  setActiveFilter: (filter: string) => void;
  searchTerm: string;
  setSearchTerm: React.Dispatch<React.SetStateAction<string>>;
  committedQuery: string;
  setCommittedQuery: React.Dispatch<React.SetStateAction<string>>;

  // Actions
  refreshServerData: (notLoading?: boolean) => Promise<ServerInfo[]>;
  refreshAgentData: (notLoading?: boolean) => Promise<void>;
  refreshSkillData: (notLoading?: boolean, options?: { afterWrite?: boolean }) => Promise<boolean>;
  updateSkillMetadata: (metadata: SkillMetadata) => void;
  updateSkillScanSummary: (id: string, version: number, summary: SkillScanBriefResponse) => void;
  refreshModelData: (notLoading?: boolean) => Promise<void>;
  refreshFederationData: (notLoading?: boolean) => Promise<void>;
  refreshWorkflowData: (notLoading?: boolean) => Promise<void>;
  handleServerUpdate: (id: string, updates: Partial<ServerInfo>) => void;
  handleAgentUpdate: (id: string, updates: Partial<AgentItem>) => void;
  handleFederationUpdate: (id: string, updates: Partial<Federation>) => void;
  handleWorkflowUpdate: (id: string, updates: Partial<WorkflowItem>) => void;
  getServerStatusByPolling: (serverId: string, callback?: (state: ServerConnection | undefined) => void) => void;
  cancelPolling: (serverId?: string) => void;
}

const ServerContext = createContext<ServerContextType | undefined>(undefined);

export const useServer = () => {
  const context = useContext(ServerContext);
  if (context === undefined) {
    throw new Error('useServer must be used within an ServerProvider');
  }
  return context;
};

interface ServerProviderProps {
  children: ReactNode;
}

function startListRequest(latest: React.MutableRefObject<number>): () => boolean {
  const id = ++latest.current;
  return () => latest.current === id;
}

export const ServerProvider: React.FC<ServerProviderProps> = ({ children }) => {
  const [servers, setServers] = useState<ServerInfo[]>([]);
  const serverRequestRef = useRef(0);
  const [agents, setAgents] = useState<AgentItem[]>([]);
  const agentRequestRef = useRef(0);
  const [skills, setSkillsState] = useState<SkillMetadata[]>([]);
  const skillRequestRef = useRef(0);
  const skillRefreshRef = useRef<{ requestId: number; promise: Promise<boolean> } | null>(null);
  const skillListAccessDeniedRef = useRef(false);
  const skillScanRevisionRef = useRef(0);
  const skillScanUpdatesRef = useRef(new Map<string, SkillScanUpdate>());
  const [models, setModels] = useState<ModelSourceListItem[]>([]);
  const modelListRequestRef = useRef(0);
  const [modelSelection, setModelSelectionState] = useState<ModelGatewaySelection>(EMPTY_MODEL_SELECTION);
  const modelSelectionRequestRef = useRef(0);
  const [federations, setFederations] = useState<Federation[]>([]);
  const [skillSyncSources, setSkillSyncSources] = useState<SkillSyncSource[]>([]);
  const federationRequestRef = useRef(0);
  const [workflows, setWorkflows] = useState<WorkflowItem[]>([]);
  const workflowRequestRef = useRef(0);
  const [viewMode, setViewMode] = useState<'servers' | 'agents' | 'workflow' | 'external'>('servers');
  const [activeFilter, setActiveFilter] = useState<string>('all');
  const [searchTerm, setSearchTerm] = useState<string>('');
  const [committedQuery, setCommittedQuery] = useState<string>('');
  const [serverLoading, setServerLoading] = useState(true);
  const [agentLoading, setAgentLoading] = useState(true);
  const [skillLoading, setSkillLoading] = useState(true);
  const [modelLoading, setModelLoading] = useState(true);
  const [federationsLoading, setFederationsLoading] = useState(true);
  const [workflowLoading, setWorkflowLoading] = useState(true);
  const [serverError, setServerError] = useState<string | null>(null);
  const [agentError, setAgentError] = useState<string | null>(null);
  const [skillError, setSkillError] = useState<string | null>(null);
  const [modelError, setModelError] = useState<string | null>(null);
  const [modelSelectionError, setModelSelectionError] = useState<string | null>(null);
  const [federationsError, setFederationsError] = useState<string | null>(null);
  const [workflowError, setWorkflowError] = useState<string | null>(null);
  const timeoutRef = useRef<Record<string, NodeJS.Timeout>>({});

  const setModelSelection: React.Dispatch<React.SetStateAction<ModelGatewaySelection>> = useCallback(update => {
    modelSelectionRequestRef.current += 1;
    setModelSelectionState(update);
    setModelSelectionError(null);
  }, []);

  const setSkills: React.Dispatch<React.SetStateAction<SkillMetadata[]>> = useCallback(update => {
    if (skillListAccessDeniedRef.current) return;
    skillRequestRef.current += 1;
    setSkillsState(update);
    setSkillLoading(false);
  }, []);

  const updateSkillMetadata = useCallback(
    (metadata: SkillMetadata) => {
      setSkills(current => {
        const previous = current.find(skill => skill.id === metadata.id);
        if (previous && previous.version > metadata.version) return current;

        let scanSummary = metadata.scanSummary;
        if (
          previous?.version === metadata.version &&
          (!scanSummary || isEarlierScan(scanSummary, previous.scanSummary))
        ) {
          scanSummary = previous.scanSummary;
        } else if (!scanSummary && previous?.scanSummary?.scannedAt) {
          scanSummary = { ...previous.scanSummary, stale: true };
        }
        return [{ ...metadata, scanSummary }, ...current.filter(skill => skill.id !== metadata.id)];
      });
    },
    [setSkills],
  );

  const updateSkillScanSummary = useCallback((id: string, version: number, summary: SkillScanBriefResponse) => {
    if (skillListAccessDeniedRef.current) return;
    const previous = skillScanUpdatesRef.current.get(id);
    if (
      previous &&
      (previous.version > version || (previous.version === version && isEarlierScan(summary, previous.summary)))
    ) {
      return;
    }

    const revision = ++skillScanRevisionRef.current;
    skillScanUpdatesRef.current.set(id, { version, revision, summary });
    setSkillsState(current =>
      current.map(skill =>
        skill.id === id && skill.version === version && !isEarlierScan(summary, skill.scanSummary)
          ? { ...skill, scanSummary: summary }
          : skill,
      ),
    );
  }, []);

  // Calculate server stats
  const stats = useMemo<ServerStats>(
    () => ({
      total: servers.length,
      enabled: servers.filter(s => s.enabled).length,
      disabled: servers.filter(s => !s.enabled).length,
    }),
    [servers],
  );

  // Calculate agent stats
  const agentStats = useMemo<AgentStats>(
    () => ({
      total: agents.length,
      enabled: agents.filter(a => a.enabled).length,
      disabled: agents.filter(a => !a.enabled).length,
    }),
    [agents],
  );

  const skillStats = useMemo<SkillStats>(
    () => ({
      total: skills.length,
      enabled: skills.filter(skill => skill.enabled).length,
      disabled: skills.filter(skill => !skill.enabled).length,
    }),
    [skills],
  );

  const modelStats = useMemo<ModelStats>(
    () => ({
      total: models.length,
      aws_bedrock: models.filter(model => model.providerType === 'aws_bedrock').length,
      azure_openai: models.filter(model => model.providerType === 'azure_openai').length,
      openai: models.filter(model => model.providerType === 'openai').length,
      anthropic: models.filter(model => model.providerType === 'anthropic').length,
    }),
    [models],
  );

  // Calculate workflow stats
  const workflowStats = useMemo<WorkflowStats>(
    () => ({
      total: workflows.length,
      enabled: workflows.filter(w => w.enabled).length,
      disabled: workflows.filter(w => !w.enabled).length,
    }),
    [workflows],
  );

  const externalProviders = useMemo<ExternalProviderEntity[]>(
    () =>
      [
        ...federations.map(data => ({ backendKind: 'federation' as const, data })),
        ...skillSyncSources.map(data => ({ backendKind: 'skill-sync-source' as const, data })),
      ].sort((left, right) => {
        const leftTimestamp = new Date(left.data.updatedAt).getTime();
        const rightTimestamp = new Date(right.data.updatedAt).getTime();
        return (Number.isNaN(rightTimestamp) ? 0 : rightTimestamp) - (Number.isNaN(leftTimestamp) ? 0 : leftTimestamp);
      }),
    [federations, skillSyncSources],
  );

  // Calculate combined External Providers stats.
  const federationStats = useMemo<FederationListStats>(
    () => ({
      total: externalProviders.length,
      enabled: externalProviders.filter(provider => provider.data.status === 'active').length,
      disabled: externalProviders.filter(provider => provider.data.status !== 'active').length,
    }),
    [externalProviders],
  );

  const handleServerUpdate = (id: string, updates: Partial<ServerInfo>) => {
    setServers(prevServers => prevServers.map(server => (server.id === id ? { ...server, ...updates } : server)));
  };

  const constructServerData = (serversList: Server[]): ServerInfo[] => {
    return serversList.map((serverInfo: Server) => {
      return {
        id: serverInfo.id,
        name: serverInfo.serverName || 'Unknown Server',
        title: serverInfo.title,
        permissions: serverInfo.permissions,
        path: serverInfo.path,
        description: serverInfo.description || '',
        official: serverInfo.isOfficial || false,
        enabled: serverInfo.enabled !== undefined ? serverInfo.enabled : false,
        tags: serverInfo.tags || [],
        federation: serverInfo.federation,
        lastCheckedTime: serverInfo.lastConnected,
        usersCount: 0,
        rating: serverInfo.numStars || 0,
        numTools: serverInfo.numTools || 0,
        url: serverInfo.url,
        numStars: serverInfo.numStars || 0,
        isPython: serverInfo.isPython || false,
        requiresOauth: serverInfo.requiresOauth,
        connectionState: serverInfo.connectionState,
      };
    });
  };

  const refreshServerData = useCallback(async (notLoading?: boolean): Promise<ServerInfo[]> => {
    const isCurrent = startListRequest(serverRequestRef);
    try {
      if (!notLoading) setServerLoading(true);
      setServerError(null);
      const result = await SERVICES.SERVER.getServers();
      const transformedServers: ServerInfo[] = constructServerData(result?.servers || []);
      if (isCurrent()) setServers(transformedServers);
      return transformedServers;
    } catch (error: any) {
      const msg =
        error?.detail?.message ||
        (typeof error?.detail === 'string' ? error.detail : null) ||
        'Failed to fetch servers';
      if (isCurrent()) setServerError(msg);
      return [];
    } finally {
      if (isCurrent()) setServerLoading(false);
    }
  }, []);

  const handleAgentUpdate = (id: string, updates: Partial<AgentItem>) => {
    setAgents(prevAgents => prevAgents.map(agent => (agent.id === id ? { ...agent, ...updates } : agent)));
  };
  const refreshAgentData = useCallback(async (notLoading?: boolean) => {
    const isCurrent = startListRequest(agentRequestRef);
    try {
      if (!notLoading) setAgentLoading(true);
      setAgentError(null);
      const result = await SERVICES.AGENT.getAgentsList({});
      if (!isCurrent()) return;
      const agentsList = result?.agents || [];

      const transformedAgents: AgentItem[] = agentsList.map((agentInfo: any) => ({
        id: agentInfo.id,
        path: agentInfo.path,
        name: agentInfo.display_name || agentInfo.name || 'Unknown Agent',
        description: agentInfo.description || '',
        url: agentInfo.url || '',
        version: agentInfo.version || '',
        protocolVersion: agentInfo.protocolVersion || '',
        tags: agentInfo.tags || [],
        federation: agentInfo.federation,
        numSkills: agentInfo.numSkills || 0,
        skills: agentInfo.skills || [],
        enabled:
          agentInfo.is_enabled !== undefined
            ? agentInfo.is_enabled
            : agentInfo.enabled !== undefined
              ? agentInfo.enabled
              : false,
        permissions: agentInfo.permissions || { VIEW: false, EDIT: false, DELETE: false, SHARE: false },
        author: agentInfo.author || '',
        createdAt: agentInfo.createdAt || '',
        updatedAt: agentInfo.updatedAt || '',
        lastCheckedTime: agentInfo.wellKnown?.lastSyncAt ?? agentInfo.updatedAt ?? '',
      }));
      setAgents(transformedAgents);
    } catch (error: any) {
      const msg =
        error?.detail?.message || (typeof error?.detail === 'string' ? error.detail : null) || 'Failed to fetch agents';
      if (isCurrent()) setAgentError(msg);
    } finally {
      if (isCurrent()) setAgentLoading(false);
    }
  }, []);

  const refreshSkillData = useCallback(function refreshSkills(
    notLoading?: boolean,
    options?: { afterWrite?: boolean },
  ): Promise<boolean> {
    if (options?.afterWrite) skillRequestRef.current += 1;
    const requestId = skillRequestRef.current;
    const active = skillRefreshRef.current;
    if (active) {
      if (active.requestId === requestId) return active.promise;
      // List requests started before a local mutation may return an older snapshot.
      return active.promise.then(() => refreshSkills(notLoading));
    }

    const scanRevision = skillScanRevisionRef.current;
    if (!notLoading) setSkillLoading(true);
    const promise = (async () => {
      try {
        const result = await SERVICES.SKILL.getSkillsList();
        if (requestId !== skillRequestRef.current) return false;

        const scanUpdates = new Map(skillScanUpdatesRef.current);
        const versions = new Map(result.skills.map(skill => [skill.id, skill.version]));
        for (const [id, update] of scanUpdates) {
          const version = versions.get(id);
          if (version === undefined || version >= update.version) skillScanUpdatesRef.current.delete(id);
        }

        skillListAccessDeniedRef.current = false;
        setSkillsState(current => {
          const previousSkills = new Map(current.map(skill => [skill.id, skill]));
          return result.skills.map(skill => {
            const previous = previousSkills.get(skill.id);
            if (previous && previous.version > skill.version) return { ...previous, permissions: skill.permissions };

            let summary = skill.scanSummary;
            if (previous?.version === skill.version && isEarlierScan(summary, previous.scanSummary)) {
              summary = previous.scanSummary;
            }

            const update = scanUpdates.get(skill.id);
            if (
              update?.version === skill.version &&
              !isEarlierScan(update.summary, summary) &&
              (update.revision > scanRevision || isEarlierScan(summary, update.summary))
            ) {
              summary = update.summary;
            }
            return summary === skill.scanSummary ? skill : { ...skill, scanSummary: summary };
          });
        });
        setSkillError(null);
        return true;
      } catch (error: unknown) {
        const status = error && typeof error === 'object' ? (error as RequestErrorPayload).httpStatus : undefined;
        if (status === 401 || status === 403) {
          skillListAccessDeniedRef.current = true;
          skillScanUpdatesRef.current.clear();
          setSkillsState([]);
        } else if (requestId !== skillRequestRef.current) {
          return false;
        }
        setSkillError(getErrorMessage(error, 'Failed to fetch skills') || 'Failed to fetch skills');
        return false;
      } finally {
        skillRefreshRef.current = null;
        if (requestId === skillRequestRef.current) setSkillLoading(false);
      }
    })();
    skillRefreshRef.current = { requestId, promise };
    return promise;
  }, []);

  const refreshModelData = useCallback(async (notLoading?: boolean) => {
    const isCurrent = startListRequest(modelListRequestRef);
    const selectionRequestId = ++modelSelectionRequestRef.current;
    if (!notLoading) setModelLoading(true);
    setModelError(null);
    setModelSelectionError(null);
    try {
      const [modelsResult, selectionResult] = await Promise.allSettled([
        SERVICES.MODEL.getAllModelSources(),
        SERVICES.MODEL.getGatewaySelection(),
      ]);
      if (!isCurrent()) return;
      if (modelsResult.status === 'fulfilled') setModels(modelsResult.value);
      else setModelError(getErrorMessage(modelsResult.reason, 'Failed to fetch models'));

      if (selectionRequestId === modelSelectionRequestRef.current) {
        if (selectionResult.status === 'fulfilled') setModelSelectionState(selectionResult.value);
        else setModelSelectionError(getErrorMessage(selectionResult.reason, 'Failed to fetch default model status'));
      }
    } finally {
      if (isCurrent()) setModelLoading(false);
    }
  }, []);

  const handleFederationUpdate = (id: string, updates: Partial<Federation>) => {
    setFederations(prev => prev.map(fed => (fed.id === id ? { ...fed, ...updates } : fed)));
  };

  const handleWorkflowUpdate = (id: string, updates: Partial<WorkflowItem>) => {
    setWorkflows(prev => prev.map(w => (w.id === id ? { ...w, ...updates } : w)));
  };

  const refreshWorkflowData = useCallback(async (notLoading?: boolean) => {
    const isCurrent = startListRequest(workflowRequestRef);
    try {
      if (!notLoading) setWorkflowLoading(true);
      setWorkflowError(null);
      const result = await SERVICES.WORKFLOW.getWorkflowsList({});
      if (!isCurrent()) return;
      const workflowsList = result?.workflows || [];
      const transformedWorkflows: WorkflowItem[] = workflowsList.map((w: any) => ({
        // API-provided fields (camelCase, per Workflow type in services/workflow/type.ts)
        id: w.id,
        name: w.name || 'Unnamed Workflow',
        description: w.description || '',
        nodeCount: w.numNodes ?? 0,
        createdAt: w.createdAt || '',
        updatedAt: w.updatedAt || '',
        // Fields not yet returned by API — default values until backend adds support
        type: w.type || 'supervised',
        enabled: w.enabled ?? true,
        status: w.status || 'active',
        lastRunAt: w.lastRunAt,
        runCount: w.runCount ?? 0,
        permissions: w.permissions,
      }));
      setWorkflows(transformedWorkflows);
    } catch (error: any) {
      const msg =
        error?.message ||
        error?.detail?.message ||
        (typeof error?.detail === 'string' ? error.detail : null) ||
        'Failed to fetch workflows';
      if (isCurrent()) setWorkflowError(msg);
    } finally {
      if (isCurrent()) setWorkflowLoading(false);
    }
  }, []);

  const refreshFederationData = useCallback(async (notLoading?: boolean) => {
    const isCurrent = startListRequest(federationRequestRef);
    try {
      if (!notLoading) setFederationsLoading(true);
      setFederationsError(null);
      const [federationResult, skillSyncSourceResult] = await Promise.allSettled([
        SERVICES.FEDERATION.getFederations(),
        SERVICES.SKILL_SYNC_SOURCE.getSkillSyncSources(),
      ]);
      if (!isCurrent()) return;

      const results = collectExternalProviderResults(federationResult, skillSyncSourceResult);
      if (results.federations) setFederations(results.federations);
      if (results.skillSyncSources) setSkillSyncSources(results.skillSyncSources);
      if (results.error) setFederationsError(results.error);
    } catch {
      if (isCurrent()) setFederationsError('Failed to fetch external providers');
    } finally {
      if (isCurrent()) setFederationsLoading(false);
    }
  }, []);

  useEffect(() => {
    const isOnLoginPage = typeof window !== 'undefined' && window.location.pathname === `${getBasePath()}/login`;
    if (isOnLoginPage) {
      setServerLoading(false);
      setAgentLoading(false);
      setSkillLoading(false);
      setModelLoading(false);
      setFederationsLoading(false);
      setWorkflowLoading(false);
      return () => {
        Object.values(timeoutRef.current).forEach(timeout => {
          clearTimeout(timeout);
        });
        timeoutRef.current = {};
      };
    }
    refreshServerData();
    refreshAgentData();
    refreshSkillData();
    refreshModelData();
    refreshFederationData();
    refreshWorkflowData();
    return () => {
      Object.values(timeoutRef.current).forEach(timeout => {
        clearTimeout(timeout);
      });
      timeoutRef.current = {};
    };
  }, [
    refreshAgentData,
    refreshFederationData,
    refreshModelData,
    refreshServerData,
    refreshSkillData,
    refreshWorkflowData,
  ]);

  const getServerStatusById = useCallback(async (serverId: string): Promise<ServerConnection | undefined> => {
    try {
      const result = await SERVICES.MCP.getServerStatusById(serverId);
      handleServerUpdate(serverId, { connectionState: result.connectionState });
      return result.connectionState;
    } catch (error: any) {
      console.log('error', error);
    }
  }, []);

  const getServerStatusByPolling = useCallback(
    async (serverId: string, callback?: (state: ServerConnection | undefined) => void) => {
      // Clear existing timeout for this specific server if it exists
      if (timeoutRef.current[serverId]) {
        clearTimeout(timeoutRef.current[serverId]);
        delete timeoutRef.current[serverId];
      }

      const initialServer: ServerInfo | undefined = servers.find((server: ServerInfo) => server.id === serverId);
      if (!initialServer) return;

      const poll = async () => {
        const currentState = await getServerStatusById(serverId);

        if (currentState === ServerConnection.CONNECTING) {
          timeoutRef.current[serverId] = setTimeout(() => {
            poll();
          }, 5000);
        } else {
          // Stop polling for this server
          if (timeoutRef.current[serverId]) {
            clearTimeout(timeoutRef.current[serverId]);
            delete timeoutRef.current[serverId];

            // A failed refresh (e.g. oauth_required after a cancelled flow) must not skip the callback
            try {
              const result = await SERVICES.SERVER.refreshServer(serverId);
              handleServerUpdate(serverId, {
                lastCheckedTime: result.lastConnected,
                numTools: result.numTools,
              });
            } catch (error) {
              console.error(`Failed to refresh server ${serverId} after polling:`, error);
            }
          }
        }
        callback?.(currentState);
      };

      await poll();
    },
    [refreshServerData, servers],
  );

  const cancelPolling = useCallback((serverId?: string) => {
    if (serverId) {
      if (timeoutRef.current[serverId]) {
        clearTimeout(timeoutRef.current[serverId]);
        delete timeoutRef.current[serverId];
      }
    } else {
      Object.values(timeoutRef.current).forEach(timeout => {
        clearTimeout(timeout);
      });
      timeoutRef.current = {};
    }
  }, []);

  const value: ServerContextType = {
    servers,
    setServers,
    stats,
    serverLoading,
    serverError,

    agents,
    setAgents,
    agentStats,
    agentLoading,
    agentError,

    skills,
    setSkills,
    skillStats,
    skillLoading,
    skillError,

    models,
    setModels,
    modelStats,
    modelLoading,
    modelError,
    modelSelection,
    setModelSelection,
    modelSelectionError,

    federations,
    setFederations,
    externalProviders,
    federationStats,
    federationsLoading,
    federationsError,

    workflows,
    setWorkflows,
    workflowStats,
    workflowLoading,
    workflowError,

    viewMode,
    setViewMode,
    activeFilter,
    setActiveFilter,
    searchTerm,
    setSearchTerm,
    committedQuery,
    setCommittedQuery,

    refreshServerData,
    refreshAgentData,
    refreshSkillData,
    updateSkillMetadata,
    updateSkillScanSummary,
    refreshModelData,
    refreshFederationData,
    refreshWorkflowData,
    handleServerUpdate,
    handleAgentUpdate,
    handleFederationUpdate,
    handleWorkflowUpdate,
    getServerStatusByPolling,
    cancelPolling,
  };

  return <ServerContext.Provider value={value}>{children}</ServerContext.Provider>;
};
