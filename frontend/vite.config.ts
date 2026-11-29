import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { defineConfig } from 'vitest/config';
import type { Plugin } from 'vite';
import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';
import { VitePWA } from 'vite-plugin-pwa';
import { medicationOcrModelPath } from './src/prescriptionPhoto';

// 고정 버전 언어 모델만 개발 서버와 빌드에서 같은 주소로 제공한다.
function medicationOcrModels(): Plugin {
  const require = createRequire(import.meta.url);
  const files = new Map(
    ['kor', 'eng'].map(function resolveModel(language) {
      const name = `${language}.traineddata.gz`;
      return [
        name,
        require.resolve(
          `@tesseract.js-data/${language}/4.0.0_best_int/${name}`,
        ),
      ];
    }),
  );
  return {
    name: 'medication-ocr-models',
    // 개발 서버에서 두 정적 모델 요청만 처리한다.
    configureServer(server) {
      server.middlewares.use(
        medicationOcrModelPath,
        function serveModel(request, response, next) {
          const file = files.get(request.url?.slice(1) ?? '');
          if (request.method !== 'GET' || !file) return next();
          response.setHeader('Content-Type', 'application/gzip');
          response.end(readFileSync(file));
        },
      );
    },
    // 다른 빌드 산출물의 이름이나 캐시 규칙을 변경하지 않는다.
    generateBundle() {
      for (const [name, path] of files) {
        this.emitFile({
          type: 'asset',
          fileName: `${medicationOcrModelPath.slice(1)}/${name}`,
          source: readFileSync(path),
        });
      }
    },
  };
}

export default defineConfig({
  // 개발 중 첫 PDF 클릭의 의존성 재최적화로 보고서 선택이 초기화되지 않게 한다.
  optimizeDeps: { include: ['jspdf'] },
  plugins: [
    react(),
    tailwindcss(),
    medicationOcrModels(),
    VitePWA({
      strategies: 'injectManifest',
      srcDir: 'src',
      filename: 'sw.ts',
      registerType: 'prompt',
      injectRegister: false,
      includeAssets: [],
      manifest: {
        id: '/',
        name: 'MEDKIT · 우리집 약품함',
        short_name: 'MEDKIT',
        description: '보관 약품과 복약 기록을 확인하는 스마트 약품함',
        lang: 'ko',
        start_url: '/',
        scope: '/',
        display: 'standalone',
        theme_color: '#206d5c',
        background_color: '#f5f7f4',
        icons: [
          { src: '/icon-192.png', sizes: '192x192', type: 'image/png' },
          {
            src: '/icon-512.png',
            sizes: '512x512',
            type: 'image/png',
            purpose: 'any maskable',
          },
        ],
      },
      injectManifest: {
        globPatterns: ['**/*.{js,css,html,svg,png,woff2}'],
        // 사진 등록을 시작하기 전까지 큰 OCR 실행 파일은 캐시하지 않는다.
        globIgnores: ['**/tesseract-core-*.js', '**/worker.min-*.js'],
        // 원본 SVG는 고정 파일명이라 별도 캐시 버전을 붙인다.
        dontCacheBustURLsMatching: /\/assets\/.*-[A-Za-z0-9_-]{8}\./,
      },
    }),
  ],
  build: { target: 'es2020' },
  test: { include: ['src/**/*.test.ts'], environment: 'node' },
});
