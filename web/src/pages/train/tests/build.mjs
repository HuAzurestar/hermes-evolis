// Test entry only: mount the page under the fixture's existing React shell.
// Run from web/ with node src/pages/train/tests/build.mjs <fresh-output>.
import { build } from "vite";
import { existsSync } from "node:fs";
import { resolve } from "node:path";
const outDir = resolve(process.argv[2]);
if (existsSync(outDir)) throw new Error("Use a fresh test directory");
await build({
  build: { outDir, emptyOutDir: false },
  plugins: [
    {
      name: "train-test-entry",
      enforce: "pre",
      load(id) {
        if (id !== resolve("src/main.tsx")) return null;
        return `import { createRoot } from 'react-dom/client';
        import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
        import Train from './pages/Train';
        import { dashboardBase } from './route';
        import './style.css';
        createRoot(document.getElementById('root')).render(
          <QueryClientProvider client={new QueryClient()}>
            <main className="p-4"><Train profile="default" root={dashboardBase()+'/p/default'} send={request => window.fetch(request)}/></main>
          </QueryClientProvider>);`;
      },
    },
  ],
});
