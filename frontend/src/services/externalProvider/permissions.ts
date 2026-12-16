export function getProviderWriteAccess(scopes: readonly string[] = []) {
  const canWriteFederations = scopes.includes('federations-write');
  const canWriteSkillSync = scopes.includes('skill-sync-write');
  return {
    canWriteFederations,
    canWriteSkillSync,
    canRegisterExternal: canWriteFederations || canWriteSkillSync,
  };
}
