import { defineConfig } from 'wxt';

export default defineConfig({
  manifest: {
    name: 'JustCreate',
    description: 'Save images, screenshots, videos, posts and pages to your JustCreate library.',
    // Minimal set: <all_urls> host access already covers tab URLs, screenshots and script injection.
    // nativeMessaging: the desktop app's host (com.justcreate.app), when captures go there.
    permissions: ['contextMenus', 'storage', 'scripting', 'alarms', 'nativeMessaging'],
    // Needed to read images across sites, take screenshots without a click, and reach the API.
    host_permissions: ['<all_urls>'],
    action: { default_title: 'JustCreate' },
    commands: {
      'save-page': {
        suggested_key: { default: 'Alt+Shift+S' },
        description: 'Save the current page (detects YouTube videos and X posts)',
      },
      'screenshot-region': {
        suggested_key: { default: 'Alt+Shift+R' },
        description: 'Screenshot a region of the page',
      },
    },
  },
});
