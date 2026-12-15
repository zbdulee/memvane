import {defineConfig, type Plugin} from 'vite';
import preact from '@preact/preset-vite';
import {fileURLToPath} from 'node:url';
import {uiSourceDigest} from './source-digest.mjs';

// The digest of the build's inputs, checked against ui/src by the static guard.
const sourceDigest: Plugin = {
  name: 'memvane-source-digest',
  generateBundle() {
    const root = fileURLToPath(new URL('.', import.meta.url));
    this.emitFile({type: 'asset', fileName: 'source-digest.txt', source: `${uiSourceDigest(root)}\n`});
  },
};

// ui/dist/ is committed and served as-is by the plugin, so the build must be
// byte-stable: fixed file names, no source maps, no license comments (their
// URLs would trip the static guard against external addresses).
export default defineConfig({
  base: './',
  plugins: [preact(), sourceDigest],
  esbuild: {legalComments: 'none'},
  build: {
    outDir: 'dist',
    emptyOutDir: true,
    sourcemap: false,
    cssCodeSplit: false,
    modulePreload: false,
    reportCompressedSize: false,
    rollupOptions: {
      output: {
        entryFileNames: 'assets/app.js',
        chunkFileNames: 'assets/[name].js',
        assetFileNames: 'assets/[name][extname]',
      },
    },
  },
});
