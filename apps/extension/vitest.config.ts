import { defineConfig } from 'vitest/config';

// Plain Node: the code under test (protocol, native client, desktop queue) takes its browser
// pieces as arguments; IndexedDB comes from fake-indexeddb.
export default defineConfig({
  test: { include: ['tests/**/*.test.ts'], environment: 'node' },
});
