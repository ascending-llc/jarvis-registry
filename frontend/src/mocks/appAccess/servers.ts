import type { GetAuthMeResponse } from '@/services/auth/type';
import { ServerConnection } from '@/services/mcp/type';
import type { Server } from '@/services/server/type';

export const user: GetAuthMeResponse = {
  username: 'Ryo',
  userId: 'preview-user',
  email: 'ryo@example.com',
  scopes: ['user-read', 'server-read', 'server-write'],
  tokenScopes: [],
  groups: [],
  authMethod: 'preview',
  provider: 'local',
  canModifyServers: true,
  isAdmin: false,
};

const now = new Date().toISOString();

function server(
  id: string,
  title: string,
  path: string,
  description: string,
  tags: string[],
  numTools: number,
  requiresOauth = false,
): Server {
  return {
    id,
    title,
    path,
    description,
    tags,
    numTools,
    serverName: title,
    type: 'streamable-http',
    url: `https://example.com${path}`,
    enabled: true,
    requiresOauth,
    connectionState: ServerConnection.CONNECTED,
    capabilities: 'tools',
    tools: '',
    author: user.username,
    headers: null,
    status: 'active',
    permissions: { VIEW: true, EDIT: true, DELETE: true, SHARE: true },
    numStars: 0,
    initDuration: 0,
    lastConnected: now,
    createdAt: now,
    updatedAt: now,
  };
}

export const servers = [
  server(
    'aws',
    'aws-mcpserver',
    '/aws-mcp',
    'Explore cloud resources, review costs and inspect AWS service health.',
    ['aws', 'cloud'],
    12,
    true,
  ),
  server(
    'github',
    'GitHub',
    '/github',
    'Search repositories, read issues and review pull requests.',
    ['git', 'code'],
    8,
    true,
  ),
  server('time', 'Time', '/time', 'Check the local time and convert dates between time zones.', ['utilities'], 2),
];
