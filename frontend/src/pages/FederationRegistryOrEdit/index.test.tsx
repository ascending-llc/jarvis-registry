// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { Link, MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, describe, expect, test, vi } from 'vitest';

import FederationCard from '@/components/FederationCard';
import { consumeGithubOauthIntent, saveGithubOauthIntent } from '@/services/externalProvider/oauthIntent';
import type { Federation } from '@/services/federation/type';
import type { SkillSyncSourceDetail } from '@/services/skillSyncSource/type';
import { CONCURRENT_MODIFICATION_ERROR, CONCURRENT_MODIFICATION_MESSAGE } from '@/utils/concurrentModification';

import FederationRegistryOrEdit from './index';

const EXTERNAL_PROVIDERS_LIST_PATH = '/?tab=external';
const conflict = { httpStatus: 409, detail: { error: CONCURRENT_MODIFICATION_ERROR } };

const mocks = vi.hoisted(() => ({
  scopes: ['skill-sync-write'],
  navigate: vi.fn(),
  showToast: vi.fn(),
  refreshFederationData: vi.fn(),
  handleFederationUpdate: vi.fn(),
  getSkillSyncSource: vi.fn(),
  createSkillSyncSource: vi.fn(),
  updateSkillSyncSource: vi.fn(),
  deleteSkillSyncSource: vi.fn(),
  syncSkillSyncSource: vi.fn(),
  getFederation: vi.fn(),
  syncHook: {
    syncView: {
      kind: 'idle',
      label: '',
      detail: null,
      tone: 'info',
      isBusy: false,
      action: 'sync',
      actionLabel: 'Sync',
    },
    startSync: vi.fn(),
    runSyncAction: vi.fn(),
    stopPolling: vi.fn(),
  },
}));

vi.mock('react-router-dom', async () => ({
  ...(await vi.importActual<typeof import('react-router-dom')>('react-router-dom')),
  useNavigate: () => mocks.navigate,
}));

vi.mock('@/services', () => ({
  default: {
    SKILL_SYNC_SOURCE: {
      getSkillSyncSource: mocks.getSkillSyncSource,
      updateSkillSyncSource: mocks.updateSkillSyncSource,
      deleteSkillSyncSource: mocks.deleteSkillSyncSource,
      createSkillSyncSource: mocks.createSkillSyncSource,
      syncSkillSyncSource: mocks.syncSkillSyncSource,
    },
    FEDERATION: { getFederation: mocks.getFederation },
  },
}));

vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({ user: { scopes: mocks.scopes } }),
}));

vi.mock('@/contexts/GlobalContext', () => ({
  useGlobal: () => ({ showToast: mocks.showToast }),
}));

vi.mock('@/contexts/ServerContext', () => ({
  useServer: () => ({
    refreshFederationData: mocks.refreshFederationData,
    handleFederationUpdate: mocks.handleFederationUpdate,
  }),
}));

vi.mock('@/hooks/useExternalProviderSync', () => ({
  GITHUB_SYNC_NEEDS_AUTHORIZATION_MESSAGE: 'GitHub authorization is required before syncing.',
  useExternalProviderSync: () => mocks.syncHook,
}));

const githubSource: SkillSyncSourceDetail = {
  id: 'src-1',
  providerType: 'github',
  displayName: 'Skills',
  description: 'Team skills',
  tags: ['prod'],
  owner: 'octocat',
  repo: 'skills',
  ref: 'main',
  paths: ['skills'],
  status: 'active',
  syncStatus: 'success',
  syncMessage: null,
  stats: { skillCount: 1, fileCount: 2 },
  lastSync: null,
  permissions: { VIEW: true, EDIT: true, DELETE: true, SHARE: true },
  createdAt: '2026-09-01T00:00:00Z',
  updatedAt: '2026-09-01T00:00:00Z',
  githubAppClientId: 'Iv1.client',
  hasClientSecret: true,
  authorization: { connected: true },
  recentJobs: [],
};

const awsFederation: Federation = {
  id: 'fed-1',
  providerType: 'aws_agentcore',
  displayName: 'AgentCore',
  description: null,
  status: 'active',
  syncStatus: 'success',
  providerConfig: { region: 'us-east-1', assumeRoleArn: 'arn:aws:iam::123456789012:role/registry' },
  stats: { mcpServerCount: 0, agentCount: 0, toolCount: 0, importedTotal: 0, unimportedTotal: 0 },
  version: 1,
  createdBy: 'user-1',
  updatedBy: 'user-1',
  createdAt: '2026-09-01T00:00:00Z',
  updatedAt: '2026-09-01T00:00:00Z',
  permissions: { VIEW: true, EDIT: true, DELETE: true, SHARE: true },
};

const renderAt = (entry: string, options?: { reactStrictMode: boolean }) =>
  render(
    <MemoryRouter initialEntries={[entry]} future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
      <FederationRegistryOrEdit />
    </MemoryRouter>,
    options,
  );

/** Waits for the detail to load (the form replaces the spinner) and returns the description input. */
const descriptionInput = () => screen.findByLabelText('Description');

const clickButton = (name: string) => fireEvent.click(screen.getByRole('button', { name }));

const expectExitToProvidersList = async () => {
  await waitFor(() => expect(mocks.navigate).toHaveBeenCalledWith(EXTERNAL_PROVIDERS_LIST_PATH, { replace: true }));
  expect(mocks.navigate).not.toHaveBeenCalledWith(-1);
};

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.restoreAllMocks();
  mocks.scopes = ['skill-sync-write'];
  sessionStorage.clear();
});

describe('FederationRegistryOrEdit exit navigation', () => {
  describe('GitHub source', () => {
    const githubEditUrl = '/federation-edit?id=src-1&provider=github';

    test('Update with changes saves, then goes to the External Providers tab', async () => {
      mocks.getSkillSyncSource.mockResolvedValue(githubSource);
      mocks.updateSkillSyncSource.mockResolvedValue({ ...githubSource, description: 'Updated' });
      renderAt(githubEditUrl);

      fireEvent.change(await descriptionInput(), { target: { value: 'Updated' } });
      clickButton('Update');

      await expectExitToProvidersList();
      expect(mocks.updateSkillSyncSource).toHaveBeenCalledWith(
        'src-1',
        expect.objectContaining({ description: 'Updated' }),
      );
    });

    test('Update without changes skips the save and goes to the External Providers tab', async () => {
      mocks.getSkillSyncSource.mockResolvedValue(githubSource);
      renderAt(githubEditUrl);

      await descriptionInput();
      clickButton('Update');

      await expectExitToProvidersList();
      expect(mocks.showToast).toHaveBeenCalledWith('No changes to save', 'info');
      expect(mocks.updateSkillSyncSource).not.toHaveBeenCalled();
    });

    test('a conflicting update replaces the draft with the latest provider settings', async () => {
      mocks.getSkillSyncSource.mockResolvedValueOnce(githubSource).mockResolvedValueOnce({
        ...githubSource,
        description: 'Updated elsewhere',
      });
      mocks.updateSkillSyncSource.mockRejectedValueOnce(conflict);
      renderAt(githubEditUrl);

      fireEvent.change(await descriptionInput(), { target: { value: 'My draft' } });
      clickButton('Update');

      expect(await screen.findByDisplayValue('Updated elsewhere')).toBeTruthy();
      expect(mocks.getSkillSyncSource).toHaveBeenCalledTimes(2);
      expect(mocks.updateSkillSyncSource).toHaveBeenCalledOnce();
      expect(mocks.showToast).toHaveBeenCalledExactlyOnceWith(CONCURRENT_MODIFICATION_MESSAGE, 'info');
      expect(mocks.navigate).not.toHaveBeenCalled();
    });

    test('a delete conflict discards validation errors along with the draft', async () => {
      vi.spyOn(window, 'confirm').mockReturnValue(true);
      mocks.getSkillSyncSource
        .mockResolvedValueOnce(githubSource)
        .mockResolvedValueOnce({ ...githubSource, displayName: 'Renamed elsewhere' });
      mocks.deleteSkillSyncSource.mockRejectedValueOnce(conflict);
      renderAt(githubEditUrl);

      fireEvent.change(await screen.findByLabelText(/Display Name/), { target: { value: '' } });
      clickButton('Update');
      expect(screen.getByText('Display Name is required')).toBeTruthy();

      clickButton('Delete external provider');
      expect(await screen.findByDisplayValue('Renamed elsewhere')).toBeTruthy();
      expect(screen.queryByText('Display Name is required')).toBeNull();
    });

    test('returns to the provider list when a delete conflict reload confirms removal', async () => {
      vi.spyOn(window, 'confirm').mockReturnValue(true);
      mocks.getSkillSyncSource.mockResolvedValueOnce(githubSource).mockRejectedValueOnce({ httpStatus: 404 });
      mocks.deleteSkillSyncSource.mockRejectedValueOnce(conflict);
      renderAt(githubEditUrl);

      await descriptionInput();
      clickButton('Delete external provider');

      await expectExitToProvidersList();
      expect(mocks.deleteSkillSyncSource).toHaveBeenCalledExactlyOnceWith('src-1');
      expect(mocks.getSkillSyncSource).toHaveBeenCalledTimes(2);
      expect(mocks.refreshFederationData).toHaveBeenCalledExactlyOnceWith(true);
      expect(mocks.showToast).toHaveBeenCalledExactlyOnceWith(CONCURRENT_MODIFICATION_MESSAGE, 'info');
    });

    test('a failed reload after a conflict reports the read failure and keeps the provider open', async () => {
      mocks.getSkillSyncSource
        .mockResolvedValueOnce(githubSource)
        .mockRejectedValueOnce({ httpStatus: 503, detail: 'Registry unavailable' });
      mocks.syncSkillSyncSource.mockRejectedValueOnce(conflict);
      renderAt(githubEditUrl);

      await descriptionInput();
      clickButton('Test Connection');

      await waitFor(() => expect(mocks.showToast).toHaveBeenCalledWith('Registry unavailable', 'error'));
      expect(mocks.showToast).toHaveBeenCalledWith(CONCURRENT_MODIFICATION_MESSAGE, 'info');
      expect(mocks.getSkillSyncSource).toHaveBeenCalledTimes(2);
      expect(mocks.navigate).not.toHaveBeenCalled();
    });

    test('a failed conflict reload prevents stale writes until a successful manual reload', async () => {
      mocks.getSkillSyncSource
        .mockResolvedValueOnce(githubSource)
        .mockRejectedValueOnce({ httpStatus: 503, detail: 'Registry unavailable' })
        .mockResolvedValueOnce({ ...githubSource, description: 'Stored description' });
      mocks.updateSkillSyncSource.mockRejectedValueOnce(conflict);
      renderAt(githubEditUrl);

      fireEvent.change(await descriptionInput(), { target: { value: 'Stale draft' } });
      clickButton('Update');
      expect(await screen.findByRole('alert')).toBeTruthy();
      expect(screen.queryByLabelText('Description')).toBeNull();
      for (const name of ['Update', 'Delete external provider', 'Share external provider', 'Test Connection']) {
        expect(screen.queryByRole('button', { name })).toBeNull();
      }

      clickButton('Reload details');
      expect(await screen.findByDisplayValue('Stored description')).toBeTruthy();
      expect(screen.getByRole<HTMLButtonElement>('button', { name: 'Update' }).disabled).toBe(false);
      expect(mocks.getSkillSyncSource).toHaveBeenCalledTimes(3);
      expect(mocks.updateSkillSyncSource).toHaveBeenCalledOnce();
      expect(mocks.navigate).not.toHaveBeenCalled();
    });

    test('a dry-run conflict on OAuth return reloads once and stops the pending sync intent', async () => {
      mocks.getSkillSyncSource.mockResolvedValueOnce(githubSource).mockResolvedValueOnce({
        ...githubSource,
        description: 'Changed during authorization',
      });
      mocks.syncSkillSyncSource.mockRejectedValueOnce(conflict);
      saveGithubOauthIntent('src-1', 'sync');
      renderAt(`${githubEditUrl}&status=connected`);

      expect(await screen.findByDisplayValue('Changed during authorization')).toBeTruthy();
      expect(mocks.syncSkillSyncSource).toHaveBeenCalledExactlyOnceWith('src-1', { dryRun: true });
      expect(mocks.syncHook.startSync).not.toHaveBeenCalled();
      expect(mocks.getSkillSyncSource).toHaveBeenCalledTimes(2);
      expect(mocks.showToast).toHaveBeenCalledWith(CONCURRENT_MODIFICATION_MESSAGE, 'info');
      expect(mocks.showToast).not.toHaveBeenCalledWith(expect.anything(), 'error');
    });

    test.each(['Test Connection', 'OAuth sync'])('%s ignores a late success after a conflict reload', async action => {
      let finishTest!: () => void;
      mocks.syncSkillSyncSource.mockImplementationOnce(
        () =>
          new Promise(resolve => {
            finishTest = () => resolve({ ok: true });
          }),
      );
      mocks.getSkillSyncSource
        .mockResolvedValueOnce(githubSource)
        .mockResolvedValueOnce({ ...githubSource, repo: 'updated-repo' });
      mocks.updateSkillSyncSource.mockRejectedValueOnce(conflict);

      const oauthSync = action === 'OAuth sync';
      if (oauthSync) saveGithubOauthIntent('src-1', 'sync');
      renderAt(oauthSync ? `${githubEditUrl}&status=connected` : githubEditUrl);
      const description = await descriptionInput();
      if (!oauthSync) clickButton('Test Connection');
      expect(mocks.syncSkillSyncSource).toHaveBeenCalledExactlyOnceWith('src-1', { dryRun: true });
      fireEvent.change(description, { target: { value: 'Local draft' } });
      clickButton('Update');
      await screen.findByDisplayValue('updated-repo');
      expect(screen.getByRole<HTMLButtonElement>('button', { name: 'Test Connection' }).disabled).toBe(false);

      await act(async () => finishTest());
      expect(screen.getByText('Not tested yet')).toBeTruthy();
      expect(mocks.syncHook.startSync).not.toHaveBeenCalled();
      expect(mocks.getSkillSyncSource).toHaveBeenCalledTimes(2);
    });

    test('a late 404 from the conflict reload cannot close a different provider', async () => {
      let rejectReload!: (error: unknown) => void;
      mocks.getSkillSyncSource
        .mockResolvedValueOnce(githubSource)
        .mockImplementationOnce(
          () =>
            new Promise((_resolve, reject) => {
              rejectReload = reject;
            }),
        )
        .mockResolvedValueOnce({ ...githubSource, id: 'src-2', description: 'Second source' });
      mocks.updateSkillSyncSource.mockRejectedValueOnce(conflict);
      render(
        <MemoryRouter
          initialEntries={[githubEditUrl]}
          future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
        >
          <Link to='/federation-edit?id=src-2&provider=github'>Open second source</Link>
          <FederationRegistryOrEdit />
        </MemoryRouter>,
      );

      fireEvent.change(await descriptionInput(), { target: { value: 'My draft' } });
      clickButton('Update');
      await waitFor(() => expect(mocks.getSkillSyncSource).toHaveBeenCalledTimes(2));
      expect(screen.queryByRole('button', { name: 'Update' })).toBeNull();
      expect(screen.queryByRole('button', { name: 'Delete external provider' })).toBeNull();
      fireEvent.click(screen.getByRole('link', { name: 'Open second source' }));
      expect(await screen.findByDisplayValue('Second source')).toBeTruthy();
      await act(async () => rejectReload({ httpStatus: 404 }));

      expect(screen.getByDisplayValue('Second source')).toBeTruthy();
      expect(mocks.navigate).not.toHaveBeenCalled();
      expect(mocks.refreshFederationData).not.toHaveBeenCalled();
    });

    test('a late update conflict cannot discard a new draft after revisiting the same source', async () => {
      let rejectUpdate!: (error: unknown) => void;
      mocks.updateSkillSyncSource.mockImplementationOnce(
        () =>
          new Promise((_resolve, reject) => {
            rejectUpdate = reject;
          }),
      );
      mocks.getSkillSyncSource
        .mockResolvedValueOnce(githubSource)
        .mockResolvedValueOnce({ ...githubSource, id: 'src-2', description: 'Second source' })
        .mockResolvedValueOnce(githubSource);
      render(
        <MemoryRouter
          initialEntries={[githubEditUrl]}
          future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
        >
          <Link to='/federation-edit?id=src-2&provider=github'>Open second source</Link>
          <Link to={githubEditUrl}>Open first source</Link>
          <FederationRegistryOrEdit />
        </MemoryRouter>,
      );
      fireEvent.change(await descriptionInput(), { target: { value: 'First draft' } });
      clickButton('Update');
      fireEvent.click(screen.getByRole('link', { name: 'Open second source' }));
      await screen.findByDisplayValue('Second source');
      fireEvent.click(screen.getByRole('link', { name: 'Open first source' }));
      fireEvent.change(await descriptionInput(), { target: { value: 'New draft' } });
      await act(async () => rejectUpdate(conflict));

      expect(screen.getByDisplayValue('New draft')).toBeTruthy();
      expect(mocks.getSkillSyncSource).toHaveBeenCalledTimes(3);
      expect(mocks.showToast).not.toHaveBeenCalled();
      expect(mocks.navigate).not.toHaveBeenCalled();
    });

    test('Cancel goes to the External Providers tab', async () => {
      mocks.getSkillSyncSource.mockResolvedValue(githubSource);
      renderAt(githubEditUrl);

      await descriptionInput();
      clickButton('Cancel');

      await expectExitToProvidersList();
    });

    test('OAuth resumes the sync intent once with the current source under Strict Mode', async () => {
      mocks.getSkillSyncSource.mockResolvedValue(githubSource);
      mocks.syncSkillSyncSource.mockResolvedValue({ ok: true });
      saveGithubOauthIntent('src-1', 'sync');
      renderAt(`${githubEditUrl}&status=connected`, { reactStrictMode: true });

      await waitFor(() =>
        expect(mocks.syncHook.startSync).toHaveBeenCalledExactlyOnceWith({ allowAuthorizationRedirect: false }),
      );
      expect(mocks.syncSkillSyncSource).toHaveBeenCalledExactlyOnceWith('src-1', { dryRun: true });
    });

    test('Update right after the OAuth callback goes to the External Providers tab', async () => {
      mocks.getSkillSyncSource.mockResolvedValue(githubSource);
      mocks.syncSkillSyncSource.mockResolvedValue({ ok: true });
      mocks.updateSkillSyncSource.mockResolvedValue({ ...githubSource, description: 'Updated' });
      renderAt(`${githubEditUrl}&status=connected`);

      // The callback effect test-connects, then reloads the detail.
      await waitFor(() => expect(mocks.syncSkillSyncSource).toHaveBeenCalledWith('src-1', { dryRun: true }));
      await waitFor(() => expect(mocks.getSkillSyncSource).toHaveBeenCalledTimes(2));
      fireEvent.change(await descriptionInput(), { target: { value: 'Updated' } });
      clickButton('Update');

      await expectExitToProvidersList();
      expect(mocks.updateSkillSyncSource).toHaveBeenCalledWith(
        'src-1',
        expect.objectContaining({ description: 'Updated' }),
      );
    });
  });

  test('a non-GitHub provider goes back in history on Cancel', async () => {
    mocks.scopes = ['federations-write'];
    mocks.getFederation.mockResolvedValue(awsFederation);
    renderAt('/federation-edit?id=fed-1');

    await descriptionInput();
    clickButton('Cancel');

    expect(mocks.navigate).toHaveBeenCalledWith(-1);
    expect(mocks.navigate).not.toHaveBeenCalledWith(EXTERNAL_PROVIDERS_LIST_PATH, expect.anything());
  });
});

describe('external provider access', () => {
  test.each([
    'aws_agentcore',
    'azure_ai_foundry',
  ] as const)('%s requires the write scope even on a direct edit link', async providerType => {
    mocks.getFederation.mockResolvedValue({ ...awsFederation, providerType });
    renderAt('/federation-edit?id=fed-1');

    expect((await descriptionInput()).hasAttribute('disabled')).toBe(true);
    for (const name of ['Update', 'Sync', 'Test Connection', 'Delete external provider', 'Share external provider']) {
      expect(screen.queryByRole('button', { name })).toBeNull();
    }
  });

  test('write and share are checked independently against the matching ACL', async () => {
    mocks.scopes = ['federations-write', 'federations-share'];
    mocks.getFederation.mockResolvedValue({
      ...awsFederation,
      permissions: { VIEW: true, EDIT: false, DELETE: false, SHARE: true },
    });
    renderAt('/federation-edit?id=fed-1');

    expect((await descriptionInput()).hasAttribute('disabled')).toBe(true);
    expect(screen.getByRole('button', { name: 'Share external provider' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Update' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Delete external provider' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Sync' })).toBeNull();
  });

  test('a writer with the right ACL can update, test and delete a cloud provider', async () => {
    mocks.scopes = ['federations-write'];
    mocks.getFederation.mockResolvedValue(awsFederation);
    renderAt('/federation-edit?id=fed-1');

    expect((await descriptionInput()).hasAttribute('disabled')).toBe(false);
    for (const name of ['Update', 'Test Connection', 'Delete external provider']) {
      expect(screen.getByRole('button', { name })).toBeTruthy();
    }
    expect(screen.queryByRole('button', { name: 'Share external provider' })).toBeNull();
  });

  test.each([
    { scopes: ['skills-write'], hasWriteAcl: true },
    { scopes: ['federations-write'], hasWriteAcl: true },
    { scopes: ['skill-sync-write'], hasWriteAcl: false },
  ])('GitHub writes require both scope and ACL ($scopes, write ACL $hasWriteAcl)', async ({ scopes, hasWriteAcl }) => {
    mocks.scopes = scopes;
    const source = {
      ...githubSource,
      permissions: { ...githubSource.permissions, EDIT: hasWriteAcl, DELETE: hasWriteAcl },
    };
    mocks.getSkillSyncSource.mockResolvedValue(source);
    saveGithubOauthIntent(source.id, 'sync');
    renderAt('/federation-edit?id=src-1&provider=github&status=connected');

    expect((await descriptionInput()).hasAttribute('disabled')).toBe(true);
    // Sharing a GitHub source needs skill-sync-write as well as the SHARE ACL.
    expect(screen.queryByRole('button', { name: 'Share external provider' }) !== null).toBe(
      scopes.includes('skill-sync-write'),
    );
    for (const name of ['Update', 'Sync', 'Test Connection', 'Delete external provider', 'Reconnect GitHub']) {
      expect(screen.queryByRole('button', { name })).toBeNull();
    }
    expect(consumeGithubOauthIntent(source.id)).toBeNull();
    expect(mocks.syncSkillSyncSource).not.toHaveBeenCalled();
    expect(mocks.syncHook.startSync).not.toHaveBeenCalled();

    render(<FederationCard externalProvider={{ backendKind: 'skill-sync-source', data: source }} />);
    expect(screen.queryByRole('button', { name: 'Edit external provider' })).toBeNull();
    expect(screen.getByRole<HTMLButtonElement>('button', { name: 'Sync external provider' }).disabled).toBe(true);
  });

  test('a skill sync writer sees only GitHub when returning from cloud details and can create a source', async () => {
    mocks.getFederation.mockResolvedValue(awsFederation);
    render(
      <MemoryRouter
        initialEntries={['/federation-registry?id=fed-1']}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <Link to='/federation-registry'>New provider</Link>
        <FederationRegistryOrEdit />
      </MemoryRouter>,
    );
    expect(await screen.findByLabelText(/AWS Region/)).toBeTruthy();
    fireEvent.click(screen.getByRole('link', { name: 'New provider' }));
    expect(await screen.findByRole('button', { name: /GitHub.*Sync skills/ })).toBeTruthy();
    expect(screen.queryByRole('button', { name: /AWS AgentCore/ })).toBeNull();
    expect(screen.queryByRole('button', { name: /Azure AI Foundry/ })).toBeNull();
    for (const [label, value] of [
      [/Display Name/, 'New source'],
      [/^Owner/, 'octocat'],
      [/^Repo \*/, 'skills'],
      [/GitHub App Client ID/, 'Iv1.client'],
      [/GitHub App Client Secret/, 'example'],
    ] as const) {
      fireEvent.change(screen.getByLabelText(label), { target: { value } });
    }
    clickButton('Register External');
    await waitFor(() =>
      expect(mocks.createSkillSyncSource).toHaveBeenCalledWith(
        expect.objectContaining({ owner: 'octocat', repo: 'skills' }),
      ),
    );
  });

  test.each([
    { scopes: ['federations-write'], github: false },
    { scopes: ['skill-sync-write', 'federations-write'], github: true },
  ])('the create form defaults to AWS with $scopes', async ({ scopes, github }) => {
    mocks.scopes = scopes;
    renderAt('/federation-registry');

    expect(await screen.findByLabelText(/^Region/)).toBeTruthy();
    expect(screen.getByRole('button', { name: /Azure AI Foundry/ })).toBeTruthy();
    expect(Boolean(screen.queryByRole('button', { name: /GitHub.*Sync skills/ }))).toBe(github);
  });

  test.each([
    { scopes: [] },
    { scopes: ['skills-write'] },
  ])('a create link with $scopes returns to the provider list', async ({ scopes }) => {
    mocks.scopes = scopes;
    render(
      <MemoryRouter
        initialEntries={['/federation-registry']}
        future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
      >
        <Routes>
          <Route path='/federation-registry' element={<FederationRegistryOrEdit />} />
          <Route path='/' element={<p>Provider list</p>} />
        </Routes>
      </MemoryRouter>,
    );
    expect(await screen.findByText('Provider list')).toBeTruthy();
  });

  test('card actions follow the cloud write scope and allow skill source management', () => {
    const cloudCard = <FederationCard externalProvider={{ backendKind: 'federation', data: awsFederation }} />;
    const { rerender } = render(cloudCard);
    expect(screen.queryByRole('button', { name: 'Edit external provider' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Sync external provider' })).toBeNull();

    rerender(<FederationCard externalProvider={{ backendKind: 'skill-sync-source', data: githubSource }} />);
    clickButton('Sync external provider');
    expect(mocks.syncHook.runSyncAction).toHaveBeenCalledOnce();
    expect(screen.getByRole('button', { name: 'Edit external provider' })).toBeTruthy();

    mocks.scopes = ['federations-write'];
    rerender(cloudCard);
    clickButton('Sync external provider');
    expect(mocks.syncHook.runSyncAction).toHaveBeenCalledTimes(2);
    expect(screen.getByRole('button', { name: 'Edit external provider' })).toBeTruthy();
  });
});
