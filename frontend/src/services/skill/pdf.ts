import type { AxiosResponseTransformer } from 'axios';
import API from '@/services/api';
import Request from '@/services/request';
import type { SkillFileContent } from './type';

const PDF_MIME_TYPE = 'application/pdf';
const PDF_HEADER = '%PDF-';
const PDF_DATA_URL_PREFIX = /^data:application\/pdf;base64,/i;
const PDF_BASE64_HEADER = 'JVBERi';

export const isSkillPdf = (path: string, mimeType?: string | null): boolean => {
  const mediaType = mimeType?.split(';', 1)[0].trim().toLowerCase();
  if (mediaType === PDF_MIME_TYPE) return true;
  return (!mediaType || mediaType === 'application/octet-stream') && path.toLowerCase().endsWith('.pdf');
};

const decodePdfContent = (content: string | null | undefined): ArrayBuffer | null => {
  if (typeof content !== 'string') return null;
  const encoded = content.trim().replace(PDF_DATA_URL_PREFIX, '');
  if (!encoded.startsWith(PDF_BASE64_HEADER)) return null;

  let decoded: string;
  try {
    decoded = atob(encoded);
  } catch {
    return null;
  }
  if (!decoded.startsWith(PDF_HEADER)) return null;

  const bytes = new Uint8Array(decoded.length);
  for (let index = 0; index < decoded.length; index += 1) {
    bytes[index] = decoded.charCodeAt(index);
  }
  return bytes.buffer;
};

// Keep raw PDF bytes intact and let the shared request handler process JSON errors normally.
const parsePdfResponse: AxiosResponseTransformer = (data: unknown, headers): unknown => {
  const contentType = headers.getContentType();
  if (!(data instanceof ArrayBuffer) || typeof contentType !== 'string' || !/[+/]json\s*(?:;|$)/i.test(contentType)) {
    return data;
  }
  try {
    return JSON.parse(new TextDecoder().decode(data));
  } catch {
    return data;
  }
};

type SkillPdfResponse = { pdf: Blob } | { unavailableReason: string };

export const getSkillPdf = async (id: string, path: string, signal: AbortSignal): Promise<SkillPdfResponse> => {
  const response: ArrayBuffer | SkillFileContent | null = await Request.get(API.getSkillFile(id, path), undefined, {
    headers: { Accept: `${PDF_MIME_TYPE}, application/json` },
    responseType: 'arraybuffer',
    transformResponse: parsePdfResponse,
    signal,
  });

  let bytes: ArrayBuffer | null;
  if (response instanceof ArrayBuffer) {
    const header = new TextDecoder().decode(response.slice(0, PDF_HEADER.length));
    bytes = header === PDF_HEADER ? response : null;
  } else {
    if (response?.available !== true) {
      const reason = response?.unavailableReason;
      return { unavailableReason: typeof reason === 'string' && reason.trim() ? reason : 'This PDF is not available.' };
    }
    bytes = decodePdfContent(response.content) ?? decodePdfContent(response.body);
  }

  if (!bytes) return { unavailableReason: 'PDF content is not available for preview.' };
  return { pdf: new Blob([bytes], { type: PDF_MIME_TYPE }) };
};
