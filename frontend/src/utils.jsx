/**
 * utils.jsx — Compatibility shim.
 *
 * The real implementation has moved to utils.ts (TypeScript).
 * All existing .jsx tab files import from './utils' — Vite's module resolution
 * will prefer utils.ts over this file automatically, so no component changes
 * are needed. This shim is kept as a safety net for any direct .jsx reference.
 */
export * from './utils.ts';
