/// <reference types="vite/client" />

declare module "*.vue" {
  import type { DefineComponent } from "vue";
  const component: DefineComponent<Record<string, never>, Record<string, never>, unknown>;
  export default component;
}

declare module "../js/api.js" {
  export class ApiFailure extends Error {
    status: number;
    code: string;
    hint: string;
    constructor(message: string, opts?: { status?: number; code?: string; hint?: string });
  }
  export function findToken(): Promise<string | null>;
  export function setToken(value: string): void;
  export function forgetToken(): void;
  export function headers(extra?: Record<string, string>): Record<string, string>;
  export function failureOf(response: Response): Promise<ApiFailure>;
}
