// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, test, vi } from 'vitest';
import SERVICES from '@/services';
import type { AgentItem } from '@/services/agent/type';

import AgentCard from './AgentCard';

vi.mock('@/services', () => ({ default: { AGENT: { refreshAgent: vi.fn(), toggleAgentState: vi.fn() } } }));
vi.mock('@/contexts/GlobalContext', () => ({ useGlobal: () => ({ showToast: vi.fn() }) }));
vi.mock('@/contexts/ServerContext', () => ({ useServer: () => ({ handleAgentUpdate: vi.fn() }) }));
vi.mock('react-router-dom', () => ({ useNavigate: () => vi.fn() }));
vi.mock('./AgentConnectionModal', () => ({ default: () => null }));

const agent: AgentItem = {
  id: 'agent-1',
  name: 'Sample agent',
  path: 'sample-agent',
  description: '',
  url: 'https://example.org/agent',
  version: '1',
  protocolVersion: '0.3',
  tags: [],
  numSkills: 0,
  enabled: false,
  permissions: { VIEW: true, EDIT: true, DELETE: true, SHARE: true },
  author: '',
  createdAt: '',
  updatedAt: '',
};

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

test('an imported agent shows its provider, disables refresh and keeps its toggle', async () => {
  render(<AgentCard agent={{ ...agent, federation: { id: 'fed-1', providerType: 'aws_agentcore' } }} />);
  expect(screen.getByRole('img', { name: 'AWS AgentCore' })).toBeTruthy();
  expect(screen.queryByRole('button', { name: 'Edit agent' })).toBeNull();
  const refresh = screen.getByRole('button', {
    name: 'Refresh agent skills',
    description: 'Managed by its federation',
  });
  expect(refresh.hasAttribute('disabled')).toBe(true);
  fireEvent.click(refresh);
  expect(SERVICES.AGENT.refreshAgent).not.toHaveBeenCalled();

  fireEvent.click(screen.getByRole('checkbox'));
  await waitFor(() => expect(SERVICES.AGENT.toggleAgentState).toHaveBeenCalledWith(agent.id, { enabled: true }));
});

test('tags do not grant a provider badge or change native agent actions', () => {
  const tagged = { ...agent, federation: null, tags: ['federated', 'azure', 'foundry'] };
  const { rerender } = render(<AgentCard agent={tagged} />);
  expect(screen.queryByRole('img', { name: 'Azure AI Foundry' })).toBeNull();
  expect(screen.getByRole('button', { name: 'Edit agent' })).toBeTruthy();
  expect(screen.getByRole('button', { name: 'Refresh agent skills' }).hasAttribute('disabled')).toBe(false);

  rerender(<AgentCard agent={{ ...agent, federation: { id: null, providerType: 'azure_ai_foundry' } }} />);
  expect(screen.getByRole('img', { name: 'Azure AI Foundry' })).toBeTruthy();
  expect(screen.queryByRole('button', { name: 'Edit agent' })).toBeNull();
});
