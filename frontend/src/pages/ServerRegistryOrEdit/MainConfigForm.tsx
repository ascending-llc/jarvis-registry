import { useEffect, useRef, useState } from 'react';
import { HiBolt, HiCheckCircle } from 'react-icons/hi2';
import FormFields from '@/components/FormFields';
import { useGlobal } from '@/contexts/GlobalContext';
import SERVICES from '@/services';
import type { GetServersDetailResponse } from '@/services/server/type';
import { getErrorMessage } from '@/utils/getErrorMessage';
import AuthenticationConfig from './AuthenticationConfig';
import type { ServerConfig } from './types';

interface MainConfigFormProps {
  formData: ServerConfig;
  serverDetail: GetServersDetailResponse | null;
  autoFillOAuthOnLoad: boolean;
  canChangeEndpoints?: boolean;
  onSecretChange?: (field: 'key' | 'clientSecret') => void;
  isEditMode?: boolean;
  updateField: (field: keyof ServerConfig, value: any) => void;
  errors?: Record<string, string | undefined>;
  isReadOnly?: boolean;
}

const MainConfigForm: React.FC<MainConfigFormProps> = ({
  formData,
  serverDetail,
  autoFillOAuthOnLoad,
  canChangeEndpoints = true,
  onSecretChange,
  isEditMode,
  updateField,
  errors,
  isReadOnly,
}) => {
  const endpointsDisabled = isReadOnly || !canChangeEndpoints;
  const showOwnerOnlyEndpointHint = Boolean(isEditMode && !isReadOnly && !canChangeEndpoints);
  const { showToast } = useGlobal();
  const urlTest = useRef<AbortController | null>(null);
  const [urlTestStatus, setUrlTestStatus] = useState<'idle' | 'testing' | 'passed'>('idle');

  useEffect(() => {
    setUrlTestStatus('idle');
    return () => urlTest.current?.abort();
  }, [formData.url, formData.type]);

  const handleUpdateField = (field: keyof ServerConfig, value: any) => {
    updateField(field, value);
  };

  const handleTestUrl = async () => {
    if (urlTestStatus === 'testing') {
      urlTest.current?.abort();
      setUrlTestStatus('idle');
      return;
    }

    const controller = new AbortController();
    urlTest.current = controller;
    const { signal } = controller;
    setUrlTestStatus('testing');
    try {
      const result = await SERVICES.SERVER.testServerUrl({ url: formData.url, transport: formData.type }, { signal });
      if (signal.aborted) return;
      setUrlTestStatus(result.success ? 'passed' : 'idle');
      showToast(result.message, result.success ? 'success' : 'error');
    } catch (error: unknown) {
      if (signal.aborted) return;
      setUrlTestStatus('idle');
      showToast(getErrorMessage(error, 'Unknown error'), 'error');
    }
  };

  const handleAuthChange = (newConfig: any) => {
    updateField('authConfig', newConfig);
  };

  return (
    <div className='space-y-8'>
      {/* Section Basic Information */}
      <section>
        <h3 className='text-lg font-semibold text-[var(--jarvis-text-strong)] mb-2'>Basic Information</h3>
        <div className='space-y-6'>
          {/* Title */}
          <FormFields.InputField
            label='Title'
            name='title'
            id='title'
            required
            disabled={isReadOnly}
            placeholder='e.g., My Knowledge Base'
            value={formData.title}
            onChange={e => handleUpdateField('title', e.target.value)}
            error={errors?.title}
          />

          {/* Description */}
          <FormFields.InputField
            label='Description (optional)'
            name='description'
            id='description'
            disabled={isReadOnly}
            placeholder='what does this server do and what tools it exposes'
            value={formData.description}
            onChange={e => handleUpdateField('description', e.target.value)}
            helperText="Be specific about capabilities (e.g., 'Exposes tools for querying PostgreSQL databases')"
          />

          {/* Path */}
          <FormFields.InputField
            label='Path'
            name='path'
            id='path'
            required
            disabled={isReadOnly}
            placeholder='/my-server'
            value={formData.path}
            onChange={e => handleUpdateField('path', e.target.value)}
            onBlur={e => handleUpdateField('path', e.target.value.toLowerCase())}
            helperText='Unique URL path prefix (must start with /)'
            error={errors?.path}
          />
        </div>
      </section>

      {/* Section Network Configuration */}
      <section>
        <h3 className='text-lg font-semibold text-[var(--jarvis-text-strong)] mb-2'>Network Configuration</h3>
        <div className='space-y-6'>
          {/* MCP Server URL */}
          <div>
            <FormFields.InputField
              label='MCP Server URL'
              type='url'
              name='url'
              id='url'
              required
              disabled={endpointsDisabled}
              placeholder='https://server.example.com:81'
              value={formData.url || ''}
              onChange={e => handleUpdateField('url', e.target.value)}
              helperText='Internal URL where your MCP server is running'
              suffix={
                serverDetail?.federation ? undefined : (
                  <button
                    type='button'
                    onClick={handleTestUrl}
                    disabled={endpointsDisabled || !formData.url}
                    className='btn-input-suffix'
                    title={urlTestStatus === 'testing' ? 'Cancel test' : 'Test URL'}
                  >
                    {urlTestStatus === 'testing' ? (
                      <div className='animate-spin rounded-full h-4 w-4 border-b-2 border-[color:var(--jarvis-border)]' />
                    ) : urlTestStatus === 'passed' ? (
                      <HiCheckCircle className='h-5 w-5 text-[var(--jarvis-success-text)]' aria-hidden='true' />
                    ) : (
                      <HiBolt className='h-5 w-5' aria-hidden='true' />
                    )}
                  </button>
                )
              }
              error={errors?.url}
            />
            {showOwnerOnlyEndpointHint && (
              <p className='mt-1 text-xs text-[var(--jarvis-muted)]'>
                Only owners can change the server URL or OAuth endpoints.
              </p>
            )}
          </div>

          {/* Server Type */}
          <FormFields.RadioGroupField
            label='Server Type'
            value={formData.type}
            onChange={val => handleUpdateField('type', val)}
            options={[
              { label: 'Streamable HTTPS', value: 'streamable-http' },
              { label: 'SSE', value: 'sse' },
            ]}
            disabled={isReadOnly}
          />
        </div>
      </section>

      {/* Custom Settings */}
      <section>
        <h3 className='text-lg font-semibold text-[var(--jarvis-text-strong)]'>Custom Settings</h3>
        <span className='block text-xs text-[var(--jarvis-muted)] mb-4'>
          Configure advanced options for this MCP server.
        </span>
        <FormFields.KeyValueListField
          value={
            formData.headers === null
              ? []
              : Object.entries(formData.headers).map(([key, val]) => ({ key, value: String(val) }))
          }
          onChange={val => {
            const newHeaders = Object.fromEntries(val.map(v => [v.key, v.value]));
            handleUpdateField('headers', newHeaders);
          }}
          disabled={endpointsDisabled}
          maxItems={5}
          className='mt-2'
          validateEmpty={!!errors?.headers}
        />
        {showOwnerOnlyEndpointHint && (
          <p className='mt-1 text-xs text-[var(--jarvis-muted)]'>Only owners can change custom headers.</p>
        )}
        <p className='mt-2 text-xs text-[var(--jarvis-muted)]'>
          Don&apos;t put credentials in custom headers. They are stored unencrypted. Only owners can see or change them.
        </p>
      </section>

      {/* Section Authentication */}
      <AuthenticationConfig
        config={formData.authConfig}
        onChange={handleAuthChange}
        errors={errors}
        path={formData.path}
        mcpUrl={formData.url}
        isEditMode={isEditMode}
        isReadOnly={isReadOnly}
        canChangeEndpoints={canChangeEndpoints}
        onSecretChange={onSecretChange}
        hasOauth={!!serverDetail?.oauth}
        autoFillOnLoad={autoFillOAuthOnLoad}
      />

      {/* Section Metadata */}
      <section>
        <h3 className='text-lg font-semibold text-[var(--jarvis-text-strong)] mb-2'>Metadata</h3>
        <div className='space-y-6'>
          {/* Tags */}
          <FormFields.InputField
            label='Tags (optional)'
            name='tags'
            id='tags'
            disabled={isReadOnly}
            placeholder='tag1,tag2,tag3'
            value={formData.tags?.join(',') || ''}
            onChange={e => {
              const val = e.target.value;
              const tagsArray = val ? val.split(',') : [];
              handleUpdateField('tags', tagsArray);
            }}
          />

          {/* Trust Checkbox */}
          <FormFields.CheckboxField
            label='I trust this application'
            name='trustServer'
            id='trustServer'
            required
            disabled={isReadOnly}
            checked={formData.trustServer}
            onChange={e => {
              handleUpdateField('trustServer', e.target.checked);
            }}
            description='Custom connectors are not verified by Jarvis'
            error={errors?.trustServer}
          />
        </div>
      </section>
    </div>
  );
};

export default MainConfigForm;
