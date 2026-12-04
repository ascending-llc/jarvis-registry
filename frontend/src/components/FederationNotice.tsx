import type { FederationRef, ProviderType } from '@/services/federation/type';

const providerNames: Record<ProviderType, string> = {
  aws_agentcore: 'AWS AgentCore',
  azure_ai_foundry: 'Azure AI Foundry',
};

export default function FederationNotice({ federation }: { federation: FederationRef }) {
  const provider = federation.providerType && providerNames[federation.providerType];
  return (
    <p className='mt-0.5 text-base text-[var(--jarvis-muted)]'>
      Managed by its {provider && `${provider} `}federation. Changes come from federation sync.
    </p>
  );
}
